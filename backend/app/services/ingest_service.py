"""Ingest business logic: validate -> dedup -> create or merge."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import bindparam, delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, noload

from ..models import Item, PaperMeta, Tag, item_tags
from ..schemas import IngestItemIn, IngestResultOut
from . import dedup
from .doi import normalize_doi

log = logging.getLogger(__name__)

# canonical categories; unknown values fall back to 报道
CATEGORIES = {"政策", "报道", "论文", "行业"}

# near-duplicate title search window
SIMHASH_WINDOW_DAYS = 30

# Agents often dump a title-like keyword string as one tag. Split on these
# separators, keep short topical tokens, drop dates / stopwords / leftovers.
_TAG_SEPARATORS = re.compile(
    r"[\s·•・‧、,，;；|/\\#`\"'“”‘’「」『』（）()\[\]【】<>《》~～]+"
)
_ASCII_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+\-]*$")
_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")
_DATE_TAG = re.compile(
    r"^(\d{4}年\d{1,2}月(\d{1,2}日)?|\d{4}[-/.]\d{1,2}([-. /]\d{1,2})?|\d{4}年)$"
)
_ASCII_STOPWORDS = {
    "a", "an", "and", "as", "at", "by", "et", "al", "for", "from", "in",
    "of", "on", "or", "the", "to", "vs", "with",
}
TAG_MIN_LEN = 2
TAG_MAX_CJK = 16
TAG_MAX_ASCII = 40
TAG_MAX_COUNT = 20


@dataclass
class PaperDraft:
    """Optional scholarly metadata attached at ingest (OpenAlex / DOAJ / 论文)."""
    openalex_id: str | None = None
    authors: list = field(default_factory=list)
    venue: str | None = None
    cited_by_count: int = 0
    oa_url: str | None = None
    direction: str | None = None
    ingested_from: str = "agent"


def normalize_tags(names: list[str] | None) -> list[str]:
    """Split concatenated tag blobs into short, unique topic names.

    Each incoming element is split on its own (so ``["IoT", "AI"]`` stays two
    tags). Consecutive Latin tokens inside one element are kept as a phrase
    (``Journal of Advanced Research``). Over-long blobs, dates, and English
    stopwords are dropped.
    """
    if not names:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for raw in names:
        for token in _split_tag_blob(str(raw)):
            if not _is_usable_tag(token):
                continue
            key = token.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(token)
            if len(out) >= TAG_MAX_COUNT:
                return out
    return out


def _split_tag_blob(raw: str) -> list[str]:
    pieces = [p.strip() for p in _TAG_SEPARATORS.split(raw) if p.strip()]
    merged: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if not buf:
            return
        words = [w for w in buf if w.casefold() not in _ASCII_STOPWORDS]
        phrase = " ".join(buf)
        buf.clear()
        if not words:
            return
        merged.append(phrase)

    for piece in pieces:
        if _ASCII_TOKEN.match(piece):
            buf.append(piece)
        else:
            flush()
            merged.append(piece)
    flush()
    return merged


def _is_usable_tag(token: str) -> bool:
    if len(token) < TAG_MIN_LEN:
        return False
    if _DATE_TAG.match(token) or token.isdigit():
        return False
    if token.casefold() in _ASCII_STOPWORDS:
        return False
    cjk = len(_CJK_CHAR.findall(token))
    if cjk:
        return cjk <= TAG_MAX_CJK and len(token) <= TAG_MAX_CJK + 8
    return len(token) <= TAG_MAX_ASCII


def _normalize_category(cat: str | None) -> str:
    if cat and cat.strip() in CATEGORIES:
        return cat.strip()
    return "报道"


async def _get_or_create_tags(
    session: AsyncSession,
    names: list[str],
    *,
    tag_cache: dict[str, Tag] | None = None,
) -> list[Tag]:
    from .taxonomy_catalog import canonical_name, tag_properties

    canonical_names = list(dict.fromkeys(canonical_name(n) for n in normalize_tags(names)))
    if not canonical_names:
        return []

    found: dict[str, Tag] = {}
    missing: list[str] = []
    for name in canonical_names:
        if tag_cache is not None and name in tag_cache:
            found[name] = tag_cache[name]
        else:
            missing.append(name)

    if missing:
        existing = (
            await session.execute(select(Tag).where(Tag.name.in_(missing)))
        ).scalars().all()
        for tag in existing:
            found[tag.name] = tag
            if tag_cache is not None:
                tag_cache[tag.name] = tag

    created = False
    for name in missing:
        if name not in found:
            kind, status = tag_properties(name)
            tag = Tag(name=name, kind=kind, status=status)
            session.add(tag)
            found[name] = tag
            created = True
    if created:
        await session.flush()
        if tag_cache is not None:
            for name in missing:
                tag_cache[name] = found[name]

    return [found[name] for name in canonical_names]


async def retag_all_items(session: AsyncSession, *, dry_run: bool = False) -> dict:
    """Re-split every item's tags. Idempotent. Caller commits unless dry_run.

    Returns counts plus ``diffs`` of ``(item_id, old_names, new_names)``.
    """
    from .taxonomy_catalog import canonical_name
    items = (await session.execute(select(Item).order_by(Item.id))).scalars().all()
    changed = 0
    before: set[str] = set()
    after: set[str] = set()
    diffs: list[tuple[int, list[str], list[str]]] = []
    for item in items:
        old = [t.name for t in item.tags]
        new = list(dict.fromkeys(canonical_name(n) for n in normalize_tags(old)))
        before.update(old)
        after.update(new)
        if old == new:
            continue
        changed += 1
        diffs.append((item.id, old, new))
        if not dry_run:
            item.tags = await _get_or_create_tags(session, old)

    orphans = 0
    if not dry_run:
        await session.flush()
        orphan_ids = list(
            (
                await session.execute(
                    select(Tag.id).where(
                        ~Tag.id.in_(select(item_tags.c.tag_id).distinct())
                    )
                )
            ).scalars().all()
        )
        if orphan_ids:
            await session.execute(delete(Tag).where(Tag.id.in_(orphan_ids)))
        orphans = len(orphan_ids)

    return {
        "items": len(items),
        "changed": changed,
        "tags_before": len(before),
        "tags_after": len(after),
        "orphans": orphans,
        "diffs": diffs,
    }


async def maybe_backfill_doi(session: AsyncSession) -> int:
    """Startup helper: fill Item.doi from url / source_url when missing."""
    # Startup runs on every API restart. Loading full ORM items also loads their
    # large content and eager relationships, even when there is no work to do.
    items = (await session.execute(
        select(Item.id, Item.url, Item.source_url).where(Item.doi.is_(None))
    )).all()
    seen: set[str] = set()
    existing = (
        await session.execute(select(Item.doi).where(Item.doi.is_not(None)))
    ).scalars().all()
    seen.update(d for d in existing if d)
    changes = []
    for item_id, url, source_url in items:
        doi = normalize_doi(url) or normalize_doi(source_url)
        if not doi or doi in seen:
            continue
        changes.append({"item_id": item_id, "new_doi": doi})
        seen.add(doi)
    if changes:
        statement = Item.__table__.update().where(
            Item.__table__.c.id == bindparam("item_id")
        ).values(doi=bindparam("new_doi"))
        await session.execute(statement, changes)
        log.info("backfilled doi on %s existing items", len(changes))
    return len(changes)


async def maybe_retag_existing(session: AsyncSession) -> dict | None:
    """Startup helper: retag only if some stored names still look like blobs."""
    names = (await session.execute(select(Tag.name))).scalars().all()
    if not any(normalize_tags([n]) != [n] for n in names):
        return None
    stats = await retag_all_items(session)
    log.info(
        "retag existing tags: %s items, %s changed, %s -> %s tags, %s orphans",
        stats["items"], stats["changed"], stats["tags_before"],
        stats["tags_after"], stats["orphans"],
    )
    return stats


def _merge_source(item: Item, payload: IngestItemIn) -> bool:
    """Fold the duplicate's source into the existing item. Returns True if new."""
    # Crawlers may send metadata first and the fetched body on a later push.
    if payload.content and payload.content.strip() and not (item.content or "").strip():
        item.content = payload.content
    # Crossref may register a DOI before OpenAlex has its abstract. A later
    # duplicate can fill that placeholder without replacing a real abstract.
    if item.category == "论文":
        from .paper_card_service import has_usable_abstract
        incoming = payload.summary.strip()
        venue = item.paper.venue if item.paper else ""
        placeholder = f"{payload.title}。{venue}"
        if (not has_usable_abstract(item) and len(incoming) >= 40
                and incoming != placeholder
                and not (incoming.startswith(payload.title) and len(incoming) - len(payload.title) < 40)):
            item.summary = incoming
            item.summary_zh = None
    sources = list(item.sources or [])
    incoming_url = payload.source_url or payload.url
    if not any(s.get("url") == incoming_url for s in sources):
        sources.append({"name": payload.source_name or item.source_name, "url": incoming_url})
        item.sources = sources
        # more independent sources -> hotter story
        item.hotness += 15
        return True
    return False


def _apply_paper_meta(item: Item, draft: PaperDraft | None, doi: str | None) -> None:
    """Create or fill-empty paper_meta. Never overwrite a non-empty field."""
    if draft is None and item.category != "论文":
        return
    meta = item.paper
    if meta is None:
        meta = PaperMeta(
            ingested_from=(draft.ingested_from if draft else "agent"),
        )
        item.paper = meta
    if draft is None:
        return
    if draft.openalex_id and not meta.openalex_id:
        meta.openalex_id = draft.openalex_id
    if draft.authors and not meta.authors:
        meta.authors = draft.authors
    if draft.venue and not meta.venue:
        meta.venue = draft.venue
    if draft.cited_by_count and (meta.cited_by_count or 0) < draft.cited_by_count:
        meta.cited_by_count = draft.cited_by_count
    if draft.oa_url and not meta.oa_url:
        meta.oa_url = draft.oa_url
    if draft.direction and not meta.direction:
        meta.direction = draft.direction
    if draft.ingested_from and meta.ingested_from == "agent" and draft.ingested_from != "agent":
        meta.ingested_from = draft.ingested_from


def _resolved_doi(payload: IngestItemIn) -> str | None:
    return normalize_doi(payload.doi) or normalize_doi(payload.url) or normalize_doi(
        payload.source_url
    )


_DUP_LOAD_OPTIONS = (
    defer(Item.score_detail),
    noload(Item.tags),
    noload(Item.pdf),
    noload(Item.topic_links),
    noload(Item.classification),
    noload(Item.search_job),
)


async def _find_similar_title(
    session: AsyncSession,
    title: str,
    simhash: int,
    *,
    dedup_index: dedup.TitleDedupIndex | None = None,
) -> Item | None:
    norm = dedup.normalize_title(title)
    if not norm:
        return None
    if dedup_index is not None:
        match_id = dedup_index.find_match_id(title, simhash)
        return await session.get(Item, match_id, options=_DUP_LOAD_OPTIONS) if match_id is not None else None

    since = datetime.now(timezone.utc) - timedelta(days=SIMHASH_WINDOW_DAYS)
    rows = (
        await session.execute(
            select(Item.id, Item.title, Item.title_simhash).where(Item.created_at >= since)
        )
    ).all()
    for item_id, existing_title, stored in rows:
        existing_norm = dedup.normalize_title(existing_title)
        if not existing_norm:
            continue
        if dedup.hamming(simhash, dedup.from_signed64(stored)) <= dedup.SIMHASH_THRESHOLD:
            return await session.get(Item, item_id, options=_DUP_LOAD_OPTIONS)
        if dedup.titles_contain_match(norm, existing_norm):
            return await session.get(Item, item_id, options=_DUP_LOAD_OPTIONS)
    return None


async def _find_by_openalex_id(session: AsyncSession, openalex_id: str) -> Item | None:
    meta = (
        await session.execute(
            select(PaperMeta).where(PaperMeta.openalex_id == openalex_id)
        )
    ).scalar_one_or_none()
    if meta is None:
        return None
    return await session.get(Item, meta.item_id, options=_DUP_LOAD_OPTIONS)


async def _merge_duplicate(
    session: AsyncSession,
    existing: Item,
    payload: IngestItemIn,
    paper_draft: PaperDraft | None,
    doi: str | None,
    *,
    dup_reason: str,
    message_merged: str,
    message_plain: str | None = None,
) -> IngestResultOut:
    merged = _merge_source(existing, payload)
    if doi and not existing.doi:
        existing.doi = doi
    _apply_paper_meta(existing, paper_draft, doi)
    await session.flush()
    return IngestResultOut(
        status="duplicate",
        item_id=existing.id,
        duplicate_of=existing.id,
        dup_reason=dup_reason,
        message=message_merged if (merged or message_plain is None) else message_plain,
    )


async def ingest_item(
    session: AsyncSession,
    payload: IngestItemIn,
    pushed_by: str = "",
    paper_draft: PaperDraft | None = None,
    *,
    dedup_index: dedup.TitleDedupIndex | None = None,
    tag_cache: dict[str, Tag] | None = None,
    url_hash_map: dict[str, int] | None = None,
    doi_map: dict[str, int] | None = None,
) -> IngestResultOut:
    """Push one item through dedup; create or merge. Caller commits."""
    doi = _resolved_doi(payload)
    uhash = dedup.url_hash(payload.url)

    # Level 0a: DOI
    if doi:
        if doi_map is not None:
            existing_id = doi_map.get(doi)
            existing = await session.get(Item, existing_id, options=_DUP_LOAD_OPTIONS) if existing_id is not None else None
        else:
            existing = (
                await session.execute(select(Item).options(*_DUP_LOAD_OPTIONS).where(Item.doi == doi))
            ).scalar_one_or_none()
        if existing is not None:
            return await _merge_duplicate(
                session, existing, payload, paper_draft, doi,
                dup_reason="exact_doi",
                message_merged="DOI 已存在，信源已合并",
                message_plain="DOI 已存在",
            )

    # Level 0b: OpenAlex work ID
    if paper_draft and paper_draft.openalex_id:
        existing = await _find_by_openalex_id(session, paper_draft.openalex_id)
        if existing is not None:
            return await _merge_duplicate(
                session, existing, payload, paper_draft, doi,
                dup_reason="openalex_id",
                message_merged="OpenAlex 记录已存在，信源已合并",
                message_plain="OpenAlex 记录已存在",
            )

    # Level 1: exact URL
    if url_hash_map is not None:
        existing_id = url_hash_map.get(uhash)
        existing = await session.get(Item, existing_id, options=_DUP_LOAD_OPTIONS) if existing_id is not None else None
    else:
        existing = (
            await session.execute(select(Item).options(*_DUP_LOAD_OPTIONS).where(Item.url_hash == uhash))
        ).scalar_one_or_none()
    if existing is not None:
        return await _merge_duplicate(
            session, existing, payload, paper_draft, doi,
            dup_reason="exact_url",
            message_merged="URL 已存在，信源已合并",
            message_plain="URL 已存在",
        )

    # Level 2: similar title
    shash = dedup.title_simhash(payload.title)
    similar = await _find_similar_title(session, payload.title, shash, dedup_index=dedup_index)
    if similar is not None:
        return await _merge_duplicate(
            session, similar, payload, paper_draft, doi,
            dup_reason="similar_title",
            message_merged=f"与已有条目「{similar.title[:30]}…」标题相似，信源已合并",
        )

    # New item
    item = Item(
        title=payload.title.strip(),
        url=payload.url.strip(),
        url_hash=uhash,
        title_simhash=dedup.to_signed64(shash),
        summary=payload.summary.strip(),
        content=payload.content,
        source_name=payload.source_name.strip(),
        source_url=payload.source_url,
        published_at=payload.published_at,
        category=_normalize_category(payload.category),
        cover_url=payload.cover_url,
        hotness=10,
        doi=doi,
        sources=[{"name": payload.source_name.strip(), "url": payload.source_url or payload.url}],
        paper=None,
    )
    item.tags = await _get_or_create_tags(session, payload.tags, tag_cache=tag_cache)
    _apply_paper_meta(item, paper_draft, doi)
    session.add(item)
    await session.flush()
    return IngestResultOut(status="created", item_id=item.id, message="已收录并直接上线")


async def ingest_batch(
    session: AsyncSession, items: list[IngestItemIn], pushed_by: str = ""
) -> list[IngestResultOut]:
    if not items:
        return []
    # Build the 30-day title dedup index and preload known url_hashes, DOIs, and tags
    # once per batch instead of scanning per item.
    since = datetime.now(timezone.utc) - timedelta(days=SIMHASH_WINDOW_DAYS)
    rows = (
        await session.execute(
            select(Item.id, Item.title, Item.title_simhash).where(Item.created_at >= since)
        )
    ).all()
    dedup_index = dedup.TitleDedupIndex(rows)

    batch_url_hashes = list({dedup.url_hash(p.url) for p in items})
    url_hash_map: dict[str, int] = dict(
        (await session.execute(
            select(Item.url_hash, Item.id).where(Item.url_hash.in_(batch_url_hashes))
        )).all()
    )
    batch_dois = list({d for p in items if (d := _resolved_doi(p))})
    doi_map: dict[str, int] = (
        dict(
            (await session.execute(
                select(Item.doi, Item.id).where(Item.doi.in_(batch_dois))
            )).all()
        )
        if batch_dois
        else {}
    )

    from .taxonomy_catalog import canonical_name
    all_tag_names = list(dict.fromkeys(
        canonical_name(n)
        for payload in items
        for n in normalize_tags(payload.tags)
    ))
    tag_cache: dict[str, Tag] = {}
    if all_tag_names:
        existing_tags = (
            await session.execute(select(Tag).where(Tag.name.in_(all_tag_names)))
        ).scalars().all()
        tag_cache = {t.name: t for t in existing_tags}

    results: list[IngestResultOut] = []
    for payload in items:
        try:
            async with session.begin_nested():  # savepoint per item
                res = await ingest_item(
                    session,
                    payload,
                    pushed_by,
                    dedup_index=dedup_index,
                    tag_cache=tag_cache,
                    url_hash_map=url_hash_map,
                    doi_map=doi_map,
                )
            if res.status == "created" and res.item_id is not None:
                dedup_index.add(res.item_id, payload.title.strip(), dedup.title_simhash(payload.title))
                url_hash_map[dedup.url_hash(payload.url)] = res.item_id
                if (doi := _resolved_doi(payload)):
                    doi_map[doi] = res.item_id
            elif res.status == "duplicate" and res.item_id is not None:
                if (doi := _resolved_doi(payload)) and doi not in doi_map:
                    doi_map[doi] = res.item_id
            results.append(res)
        except Exception as exc:  # keep batch going
            tag_cache = {k: v for k, v in tag_cache.items() if v.id is not None}
            results.append(
                IngestResultOut(status="invalid", message=f"入库失败: {exc.__class__.__name__}")
            )
    return results


async def delete_item(session: AsyncSession, item_id: int) -> bool:
    """Delete an item and scrub it from Daily.item_ids. False if not found. Caller commits."""
    from ..models import Daily

    item = await session.get(Item, item_id)
    if item is None:
        return False
    dailies = (await session.execute(select(Daily))).scalars().all()
    for d in dailies:
        if item_id in (d.item_ids or []):
            d.item_ids = [i for i in d.item_ids if i != item_id]
    await session.delete(item)
    return True
