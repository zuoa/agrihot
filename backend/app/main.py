"""AgriHot backend entrypoint."""
import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from .api.v1.admin import router as admin_router
from .api.v1.ingest import limiter, router as ingest_router
from .api.v1.public import router as public_router
from .api.v1.seo import router as seo_router
from .api.v1.agent import router as agent_router
from .api.v1.agent_admin import router as agent_admin_router
from .api.v1.specials import router as specials_router
from .mcp_server import mcp, mcp_app
from .config import settings
from .database import SessionLocal, ensure_schema

log = logging.getLogger(__name__)
# Production sets AGRIHOT_PROCESS=api. Local and tests keep the worker loops.
SERVE_CONTENT_WORKER = os.environ.get("AGRIHOT_PROCESS", "all") != "api"


@asynccontextmanager
async def lifespan(app: FastAPI):
    await ensure_schema()
    # one-shot: split concatenated tag blobs left by earlier agents
    async with SessionLocal() as session:
        from .services.ingest_service import maybe_backfill_doi, maybe_retag_existing
        from .services import runtime_settings, watchlist_service

        await maybe_retag_existing(session)
        await maybe_backfill_doi(session)
        await runtime_settings.load(session)
        await watchlist_service.load_from_db(session)
        from .services.taxonomy_service import sync_catalog
        await sync_catalog(session)
        await session.commit()

    # The production API does not start schedulers. Scheduled jobs belong to
    # the worker so their outbound requests cannot stall the HTTP event loop.
    scheduler = None
    literature = None
    content = None
    indexer = None
    specials = None
    sources = None
    if SERVE_CONTENT_WORKER:
        from .services.daily_scheduler import start_daily_scheduler
        from .services.literature_scheduler import start_literature_scheduler
        from .services.special_scheduler import start_special_scheduler
        from .services.content_scheduler import start_content_scheduler
        from .services.search_index_service import run_worker

        scheduler = start_daily_scheduler()
        literature = start_literature_scheduler()
        content = start_content_scheduler()
        indexer = asyncio.create_task(run_worker())
        specials = start_special_scheduler()
        from .services.source_scheduler import start_source_scheduler
        sources = start_source_scheduler()
    else:
        log.info("scheduled jobs and background indexing run in the worker process")
    try:
        async with mcp.session_manager.run():
            yield
    finally:
        tasks = [task for task in (scheduler, literature, content, indexer, specials, sources) if task is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task


app = FastAPI(
    title="AgriHot API",
    description="农业信息化资讯 · Agent Skill 与 MCP 读取接入",
    version="2.0.0",
    lifespan=lifespan,
)

app.state.limiter = limiter

app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in settings.cors_origins.split(",")],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _problem(status: int, title: str, detail) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"title": title, "status": status, "detail": detail},
        media_type="application/problem+json",
    )


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    return _problem(429, "Too Many Requests", "请求过于频繁，请稍后重试")


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    return _problem(
        422,
        "Unprocessable Entity",
        jsonable_encoder(exc.errors(), custom_encoder={Exception: str}),
    )


@app.exception_handler(PoolTimeoutError)
async def pool_timeout_handler(request: Request, exc: PoolTimeoutError):
    log.warning("database pool busy for %s %s", request.method, request.url.path)
    return _problem(503, "Service Unavailable", "服务繁忙，请稍后重试")


@app.exception_handler(Exception)
async def unhandled_handler(request: Request, exc: Exception):
    from fastapi import HTTPException

    if isinstance(exc, HTTPException) and isinstance(exc.detail, dict):
        return _problem(exc.status_code, exc.detail.get("title", "Error"), exc.detail.get("detail", ""))
    return _problem(500, "Internal Server Error", exc.__class__.__name__)


app.include_router(ingest_router)
app.include_router(admin_router)
app.include_router(public_router)
app.include_router(seo_router)
app.include_router(agent_router)
app.include_router(agent_admin_router)
app.include_router(specials_router)
app.add_route("/api/v1/mcp", mcp_app, methods=["GET", "POST", "DELETE"])


# Shared public reads. The edge keeps a warm copy; origin revalidates after max-age.
_PUBLIC_CACHE = {
    "/api/v1/taxonomy": "public, max-age=300, stale-while-revalidate=3600",
    "/api/v1/tags": "public, max-age=300, stale-while-revalidate=3600",
    "/api/v1/stats": "public, max-age=60, stale-while-revalidate=600",
    "/api/v1/paper-directions": "public, max-age=300, stale-while-revalidate=3600",
    "/sitemap.xml": "public, max-age=300, stale-while-revalidate=3600",
    "/robots.txt": "public, max-age=3600, stale-while-revalidate=86400",
}


def _public_cache_control(path: str) -> str | None:
    exact = _PUBLIC_CACHE.get(path)
    if exact:
        return exact
    # Lists and directories only. Item detail stays fresh because it shows view_count.
    if path in {"/api/v1/items", "/api/v1/topics"} or path.startswith((
        "/api/v1/dailies", "/api/v1/taxonomy/",
    )):
        return "public, max-age=60, stale-while-revalidate=600"
    if path.startswith("/api/v1/items/") and path.endswith("/related"):
        return "public, max-age=120, stale-while-revalidate=600"
    return None


@app.middleware("http")
async def private_cache_headers(request: Request, call_next):
    from .services import read_cache

    started = time.monotonic()
    gzip_token = read_cache._accepts_gzip.set(
        "gzip" in request.headers.get("accept-encoding", "").lower()
    )
    try:
        response = await call_next(request)
    except Exception:
        log.exception("HTTP request failed %s %s duration_ms=%.1f",
                      request.method, request.url.path, (time.monotonic() - started) * 1000)
        raise
    finally:
        read_cache._accepts_gzip.reset(gzip_token)
    duration_ms = (time.monotonic() - started) * 1000
    response.headers["Server-Timing"] = f"api;dur={duration_ms:.1f}"
    if duration_ms >= 1000:
        log.warning("slow HTTP %s %s status=%s duration_ms=%.1f",
                    request.method, request.url.path, response.status_code, duration_ms)
    path = request.url.path
    if path.startswith("/api/v1/specials"):
        # Evidence changes and withdrawals must be visible on the next public read.
        response.headers["Cache-Control"] = "no-store"
        return response
    if request.method == "GET":
        cache = _public_cache_control(path)
        if cache and response.status_code == 200:
            response.headers["Cache-Control"] = cache
            return response
    if path.startswith(("/api/v1/agent/", "/api/v1/mcp", "/api/v1/admin/")):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/health")
async def health() -> dict:
    return {"status": "ok", "service": "agrihot"}
