"""Short cache for public reads that many requests ask for at once.

A theme page and a crawler both repeat taxonomy, facets, and item lists.
Caching the finished value lets those requests share one database checkout
and leaves pooled connections for article detail.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextvars import ContextVar
import gzip
import json
import logging
import time
from collections.abc import Awaitable, Callable

from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response
from pydantic import BaseModel

from ..database import SessionLocal, get_session

log = logging.getLogger(__name__)

TTL_SECONDS = 30
STALE_SECONDS = 300
_MAX_ENTRIES = 2048
_GZIP_MIN_BYTES = 1000
_accepts_gzip: ContextVar[bool] = ContextVar("read_cache_accepts_gzip", default=False)
_slots = asyncio.Semaphore(8)
_heavy_slots = asyncio.Semaphore(3)
# key -> (fresh_until, stale_until, value)
_values: OrderedDict[tuple, tuple[float, float, object]] = OrderedDict()
_inflight: dict[tuple, asyncio.Task] = {}
# Generation counters prevent an in-flight load started before `invalidate()`
# from writing pre-mutation stale data back into the cache.
_global_gen: int = 0
_prefix_gen: dict[object, int] = {}


def _key_gen(key: tuple) -> tuple[int, int]:
    prefix = key[0] if key else None
    return _global_gen, _prefix_gen.get(prefix, 0)


def reset() -> None:
    global _global_gen
    _global_gen += 1
    _prefix_gen.clear()
    _values.clear()
    for task in list(_inflight.values()):
        if not task.done():
            task.cancel()
    _inflight.clear()


def invalidate(*prefixes: str) -> None:
    if not prefixes:
        reset()
        return
    prefix_set = set(prefixes)
    for prefix in prefix_set:
        _prefix_gen[prefix] = _prefix_gen.get(prefix, 0) + 1
    for key in [k for k in _values if k and k[0] in prefix_set]:
        _values.pop(key, None)
    # Detach in-flight tasks for invalidated prefixes so new callers immediately
    # trigger a fresh load instead of coalescing onto pre-mutation reads.
    for key in [k for k in _inflight if k and k[0] in prefix_set]:
        _inflight.pop(key, None)


def _start_refresh(
    key: tuple,
    load: Callable[..., Awaitable[object]],
    ttl: float,
    stale_ttl: float,
    pool: str = "default",
) -> asyncio.Task:
    task = _inflight.get(key)
    if task is None or task.done():
        gen = _key_gen(key)
        task = asyncio.create_task(_load(key, load, ttl, stale_ttl, pool, gen))
        _inflight[key] = task

        def _cleanup(done_task: asyncio.Task) -> None:
            if _inflight.get(key) is done_task:
                _inflight.pop(key, None)
            if not done_task.cancelled():
                exc = done_task.exception()
                if exc is not None:
                    log.debug("read_cache refresh failed for %s: %s", key[0] if key else key, exc)

        task.add_done_callback(_cleanup)
    return task


async def get(
    key: tuple,
    load: Callable[..., Awaitable[object]],
    ttl: float = TTL_SECONDS,
    stale_ttl: float = STALE_SECONDS,
    pool: str = "default",
):
    now = time.monotonic()
    cached = _values.get(key)
    if cached:
        fresh_until, stale_until, value = cached
        if fresh_until > now:
            _values.move_to_end(key)
            return value
        if stale_until > now:
            _values.move_to_end(key)
            # Serve warm stale data immediately while refreshing once in the background.
            _start_refresh(key, load, ttl, stale_ttl, pool)
            return value
    task = _start_refresh(key, load, ttl, stale_ttl, pool)
    return await asyncio.shield(task)


def _encode_json_bytes(value: object) -> bytes:
    if isinstance(value, BaseModel):
        return value.model_dump_json().encode("utf-8")
    if isinstance(value, list) and value and isinstance(value[0], BaseModel):
        parts = [item.model_dump_json() for item in value]
        return ("[" + ",".join(parts) + "]").encode("utf-8")
    return json.dumps(
        jsonable_encoder(value),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")


async def get_json(
    key: tuple,
    load: Callable[..., Awaitable[object]],
    ttl: float = TTL_SECONDS,
    stale_ttl: float = STALE_SECONDS,
    pool: str = "default",
) -> Response:
    """Cache pre-serialized UTF-8 JSON bytes (and gzip copy) to skip per-hit encoding."""
    async def load_encoded(session) -> tuple[bytes, bytes | None]:
        raw = _encode_json_bytes(await load(session))
        compressed = gzip.compress(raw, compresslevel=5) if len(raw) >= _GZIP_MIN_BYTES else None
        return raw, compressed

    raw, compressed = await get(key, load_encoded, ttl=ttl, stale_ttl=stale_ttl, pool=pool)
    if compressed is not None and _accepts_gzip.get():
        return Response(
            content=compressed,
            media_type="application/json",
            headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
        )
    return Response(content=raw, media_type="application/json")


def _session_factory():
    """Use the app's session override in tests; otherwise the process pool."""
    from ..main import app
    override = app.dependency_overrides.get(get_session)
    if override is None:
        return SessionLocal
    return override


async def _load(
    key: tuple,
    load: Callable[..., Awaitable[object]],
    ttl: float,
    stale_ttl: float,
    pool: str = "default",
    gen: tuple[int, int] | None = None,
):
    sem = _heavy_slots if pool == "heavy" else _slots
    async with sem:
        factory = _session_factory()
        if factory is SessionLocal:
            async with SessionLocal() as owned:
                value = await load(owned)
        else:
            async for owned in factory():
                value = await load(owned)
                break
    if gen is None or _key_gen(key) == gen:
        return _store(key, value, ttl, stale_ttl)
    return value


def _store(key: tuple, value, ttl: float, stale_ttl: float):
    now = time.monotonic()
    _values[key] = (now + ttl, now + ttl + max(0.0, stale_ttl), value)
    _values.move_to_end(key)
    while len(_values) > _MAX_ENTRIES:
        _values.popitem(last=False)
    return value
