"""Automated regression tests for historical bugs and property/invariant proofs.

Covers:
1. Historical bug regressions (double-encoded URLs, tag blob splitting, business TZ
   day boundaries & DST partition, PDF text sanitization, non-finite Retry-After,
   Zhipu 429 business codes, single-query view/pdf hot paths).
2. Implicit system invariants:
   - Exact equivalence between fast precompiled taxonomy classifier and brute-force oracle.
   - Exact equivalence between 7-band SimHash + stride-4 containment index and linear scan.
   - Dedup algebraic invariants (URL normalization idempotency, tracking-param invariance,
     signed64 bijection, Hamming metric axioms, empty-normalized-title non-collision).
   - read_cache concurrency invariant (invalidation during in-flight load never poisons cache).
   - special_service source-fact hash consistency & Union-Find transitive closure equivalence.
   - search_index_service.chunks_for termination & 2800-byte UTF-8 budget invariant.
   - scoring_service.refresh_day_selection business-timezone & top-N monotonicity invariants.
"""
from __future__ import annotations

import asyncio
import math
import random
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.database import ensure_schema, get_detail_session, get_session
from app.main import app
from app.models import Base, Item, PaperPdf
from app.services import (
    daily_service,
    dedup,
    embedding_service,
    ingest_service,
    read_cache,
    scoring_service,
    search_index_service,
    special_service,
    taxonomy_catalog,
    taxonomy_service,
    topic_service,
)


# ---------------------------------------------------------------------------
# 1. Historical Bug Regressions & Property Tests
# ---------------------------------------------------------------------------


def test_historical_tag_blob_splitting_idempotency_and_bounds():
    """Commit 63ce8bc: split concatenated tag blobs; idempotent & bounded across randomized inputs."""
    rng = random.Random(20261210)
    fragments = [
        "智慧农业", "遥感", "水稻", "2026年8月", "2026-08-31", "2026年", "12345",
        "AI", "IoT", "the", "of", "and", "Journal", "Advanced", "Research",
        "数字乡村", "基因编辑", "无人机", "超长农业科技示范基地建设实施方案及配套细则说明文本",
        "a", "农", "玉米", "NDVI", "CRISPR",
    ]
    seps = [" ", "、", "，", "/", "|", "·", "；", "  "]

    for _ in range(200):
        k = rng.randint(1, 8)
        raw_tags = []
        for _ in range(k):
            parts = [rng.choice(fragments) for _ in range(rng.randint(1, 5))]
            raw_tags.append(rng.choice(seps).join(parts))

        once = ingest_service.normalize_tags(raw_tags)
        twice = ingest_service.normalize_tags(once)
        # Idempotency invariant
        assert twice == once
        # Cardinality & uniqueness invariant
        assert len(once) <= ingest_service.TAG_MAX_COUNT
        assert len({t.casefold() for t in once}) == len(once)
        # Validity invariant
        for tok in once:
            assert len(tok) >= ingest_service.TAG_MIN_LEN
            assert not tok.isdigit()
            assert not ingest_service._DATE_TAG.match(tok)
            assert tok.casefold() not in ingest_service._ASCII_STOPWORDS


def test_historical_multi_encoded_topic_urls_recover_cleanly():
    """Commit 01212e2: 1x..4x percent-encoded crawler URLs decode idempotently."""
    samples = [
        "四川省农科院 花生 大豆",
        "智慧农业 遥感 监测",
        "水稻 产量 估测",
        "precision agriculture UAV",
    ]
    for phrase in samples:
        encoded = phrase
        for depth in range(1, 5):
            encoded = quote(encoded, safe="")
            decoded = topic_service._fully_unquote(encoded)
            assert decoded == phrase, f"failed at depth={depth}"
            assert topic_service._fully_unquote(decoded) == decoded
    # Upper length bound invariant
    long_encoded = quote("农业" * 200, safe="")
    assert len(topic_service._clean_name(long_encoded)) <= topic_service.NAME_MAX


def test_historical_business_timezone_partition_and_dst_exactness(monkeypatch):
    """Commits 6cbc81e & 7c74117 + DST invariant: day_bounds_utc partitions UTC without gaps or overlaps."""
    for tz_name in ("Asia/Shanghai", "UTC", "America/New_York", "Europe/London"):
        monkeypatch.setattr(settings, "daily_timezone", tz_name)
        # Test across spring-forward (Mar), summer, fall-back (Nov), and year boundary (Dec->Jan)
        probe_days = [
            date(2026, 3, 7), date(2026, 3, 8), date(2026, 3, 9),
            date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2),
            date(2026, 12, 31), date(2027, 1, 1),
        ]
        for day in probe_days:
            start, end = daily_service.day_bounds_utc(day)
            next_start, _ = daily_service.day_bounds_utc(day + timedelta(days=1))
            assert start.tzinfo == timezone.utc and end.tzinfo == timezone.utc
            assert start < end
            # Zero gap / zero overlap partition invariant
            assert end == next_start
            # Boundary membership invariant
            assert daily_service.business_day(start) == day
            assert daily_service.business_day(end - timedelta(microseconds=1)) == day
            assert daily_service.business_day(start - timedelta(microseconds=1)) == day - timedelta(days=1)
            assert daily_service.business_day(end) == day + timedelta(days=1)

    # Invalid timezone falls back safely to UTC
    monkeypatch.setattr(settings, "daily_timezone", "Mars/Olympus_Mons")
    assert daily_service.business_tz() == timezone.utc


def test_historical_retry_after_clamping_and_zhipu_429_codes():
    """Docs 2026-10-22 & commit 41f378e: non-finite/huge Retry-After clamped; Zhipu codes safe."""
    for raw, max_s, expected_min, expected_max in [
        ("nan", 86400, 0, 0),
        ("inf", 86400, 0, 0),
        ("-inf", 86400, 0, 0),
        ("-42", 86400, 0, 0),
        ("9999999", 86400, 86400, 86400),
        ("120", 86400, 120, 120),
        ("not-a-date", 86400, 0, 0),
        ("", 86400, 0, 0),
    ]:
        resp = httpx.Response(429, headers={"Retry-After": raw})
        got = embedding_service.parse_retry_after(resp, max_seconds=max_s)
        assert math.isfinite(got)
        assert expected_min <= got <= expected_max

    # Zhipu numeric codes propagate safely without leaking provider message body
    gate = embedding_service._RequestGate()
    secret_body = '{"error":{"code":"1113","message":"SECRET_ACCOUNT_INFO_DO_NOT_LEAK"}}'
    err = gate.throttle(httpx.Response(429, content=secret_body.encode()))
    assert str(err) == "provider_insufficient_balance"
    assert "SECRET_ACCOUNT_INFO" not in str(err)
    assert err.retry_after >= 3600

    err2 = gate.throttle(httpx.Response(429, content=b'{"error":{"code":"1302","message":"secret"}}'))
    assert str(err2) == "provider_http_429_1302"
    assert "secret" not in str(err2)


@pytest.mark.asyncio
async def test_historical_view_and_pdf_endpoints_execute_single_lightweight_query(tmp_path):
    """Performance regression: POST /view and GET /pdf execute 1 SQL statement and never load content."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/hot.db")
    await ensure_schema(engine)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        item = Item(
            title="农业遥感大文档测试",
            url="https://example.org/big",
            url_hash="big-1",
            title_simhash=1,
            summary="摘要",
            content="大体积正文内容。" * 5000,
        )
        item.pdf = PaperPdf(status="pending")
        session.add(item)
        await session.commit()
        item_id = item.id

    async def dep():
        async with factory() as s:
            yield s

    old = dict(app.dependency_overrides)
    app.dependency_overrides[get_session] = dep
    app.dependency_overrides[get_detail_session] = dep
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            view_sql: list[str] = []
            pdf_sql: list[str] = []

            def cap_view(conn, cursor, stmt, *args):
                view_sql.append(stmt.lower())

            event.listen(engine.sync_engine, "before_cursor_execute", cap_view)
            try:
                r = await client.post(f"/api/v1/items/{item_id}/view")
                assert r.status_code == 200 and r.json() == {"view_count": 1}
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", cap_view)

            assert len(view_sql) == 1
            assert "items.content" not in view_sql[0]
            assert "returning" in view_sql[0]

            def cap_pdf(conn, cursor, stmt, *args):
                pdf_sql.append(stmt.lower())

            event.listen(engine.sync_engine, "before_cursor_execute", cap_pdf)
            try:
                r = await client.get(f"/api/v1/items/{item_id}/pdf")
                assert r.status_code == 404
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", cap_pdf)

            assert len(pdf_sql) == 1
            assert "paper_pdfs" in pdf_sql[0] and "items.content" not in pdf_sql[0]
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(old)
        await engine.dispose()


# ---------------------------------------------------------------------------
# 2. Implicit Invariant Proofs & Equivalence Oracles
# ---------------------------------------------------------------------------


def _brute_force_classify(item) -> dict:
    """Reference brute-force oracle matching the original taxonomy_service.classify spec."""
    title = item.title or ""
    abstract = "\n".join(filter(None, [item.summary_zh, item.summary]))
    text = title + "\n" + abstract
    data = taxonomy_catalog.catalog()
    aliases = data.get("aliases", {})
    tags = {aliases.get(t.name, t.name) for t in item.tags}
    nodes = {n["code"]: n for n in data["topics"]}
    candidates = []
    for code, node in nodes.items():
        required = node.get("requires_any", [])
        if required and not any(t.casefold() in text.casefold() for t in required):
            continue
        title_hits = [t for t in node.get("text_terms", []) if taxonomy_catalog.text_matches(t, title)]
        body_hits = [t for t in node.get("text_terms", []) if taxonomy_catalog.text_matches(t, abstract)]
        tag_hits = sorted(tags.intersection(node.get("terms", [])))
        if not title_hits and not body_hits and not tag_hits:
            continue
        score = min(len(title_hits), 3) * 8 + min(len(body_hits), 3) * 3 + min(len(tag_hits), 3)
        supported = bool(title_hits or body_hits)
        candidates.append({"code": code, "score": score, "supported": supported,
                           "title": title_hits, "abstract": body_hits, "tags": tag_hits})
    candidates.sort(key=lambda c: (-c["score"], c["code"]))
    supported = [c for c in candidates if c["supported"] and c["score"] >= 3]
    objects = [c for c in supported if c["code"][0] in "ABCD" and len(c["code"]) > 1]
    agricultural = bool(objects or any(taxonomy_catalog.text_matches(t, text) for t in taxonomy_catalog.AGRICULTURE_TERMS))
    evidence = {"candidates": candidates[:12], "agricultural_evidence": agricultural}
    if not agricultural:
        return {"primary": None, "secondary": [], "status": "needs_review", "evidence": evidence | {"reason": "农业相关性需要复核"}}
    if not supported:
        return {"primary": None, "secondary": [], "status": "unclassified", "evidence": evidence | {"reason": "缺少足够的主题证据"}}
    specific = [c for c in supported if len(c["code"]) > 1]
    pool = [c for c in specific if c["code"] not in {"I1", "I7", "J1", "J2"}] or specific or supported
    object_title = [c for c in pool if c["code"][0] in "ABCD" and c["title"]]
    ranked = object_title or pool
    ranked.sort(key=lambda c: (-c["score"], c["code"]))
    primary = ranked[0]
    tied = len(ranked) > 1 and ranked[0]["score"] == ranked[1]["score"]
    if tied and ranked[0]["code"][0] == ranked[1]["code"][0]:
        return {"primary": primary["code"][0], "secondary": [], "status": "partial",
                "evidence": evidence | {"reason": "一级领域明确，二级方向需要细分"}}
    if tied and ranked[0]["code"][0] != ranked[1]["code"][0]:
        return {"primary": None, "secondary": [], "status": "needs_review", "evidence": evidence | {"reason": "多个产业证据相当，需要确认主归属"}}
    secondary = []
    for c in pool:
        code = c["code"]
        if code == primary["code"] or code in secondary:
            continue
        if c["score"] >= 8 and len(secondary) < 2:
            secondary.append(code)
    return {"primary": primary["code"], "secondary": secondary,
            "status": "classified" if len(primary["code"]) > 1 else "partial", "evidence": evidence}


def test_invariant_fast_classifier_exact_equivalence_with_brute_force_oracle():
    """Property test: precompiled TermMatcher + inverted index == brute-force oracle on 200 inputs."""
    rng = random.Random(42)
    data = taxonomy_catalog.catalog()
    all_text_terms = [t for n in data["topics"] for t in n.get("text_terms", [])]
    all_tags = [t for n in data["topics"] for t in n.get("terms", [])] + list(data.get("aliases", {}).keys())
    tricky_tokens = [
        "葡萄", "葡萄糖", "硫代葡萄糖苷", "rice", "price", "Rice-based",
        "plant phenotyping", "温室", "greenhouse", "池塘", "研究方法",
        "食品", "非农娱乐新闻", "financial market price index", "",
    ]

    # Deterministic edge cases first
    edge_items = [
        SimpleNamespace(title="", summary="", summary_zh=None, tags=[]),
        SimpleNamespace(title="硫代葡萄糖苷合成机理", summary="food price index", summary_zh=None, tags=[]),
        SimpleNamespace(title="葡萄种植与温室管理", summary="Rice phenotyping in greenhouse", summary_zh="葡萄糖代谢与葡萄品质", tags=[SimpleNamespace(name="IoT")]),
        SimpleNamespace(title="水稻与小麦", summary="农业生产", summary_zh=None, tags=[]),
    ]
    for it in edge_items:
        assert taxonomy_service.classify(it) == _brute_force_classify(it)

    for _ in range(200):
        t_parts = [rng.choice(all_text_terms + tricky_tokens) for _ in range(rng.randint(0, 4))]
        s_parts = [rng.choice(all_text_terms + tricky_tokens) for _ in range(rng.randint(0, 6))]
        z_parts = [rng.choice(all_text_terms + tricky_tokens) for _ in range(rng.randint(0, 4))]
        tag_sample = [SimpleNamespace(name=rng.choice(all_tags)) for _ in range(rng.randint(0, 5))]
        it = SimpleNamespace(
            title=" ".join(t_parts),
            summary=" ".join(s_parts),
            summary_zh=" ".join(z_parts) if rng.random() < 0.5 else None,
            tags=tag_sample,
        )
        assert taxonomy_service.classify(it) == _brute_force_classify(it)


def test_invariant_title_dedup_index_exact_equivalence_and_empty_title_guard():
    """Property test: 7-band SimHash + stride-4 containment index == linear scan oracle."""
    rng = random.Random(99)
    alphabet = "农业科技智慧遥感水稻小麦玉米大豆温室设施畜牧水产种业数字乡村政策进展报道"

    def rand_title(min_len=6, max_len=36):
        return "".join(rng.choice(alphabet) for _ in range(rng.randint(min_len, max_len)))

    existing_rows: list[tuple[int, str, int]] = []
    for item_id in range(1, 251):
        t = rand_title()
        h = dedup.title_simhash(t)
        existing_rows.append((item_id, t, dedup.to_signed64(h)))
    # Add punctuation-only row (boundary counterexample!)
    existing_rows.append((999, "！！！？？？---", dedup.to_signed64(dedup.title_simhash("！！！？？？---"))))

    index = dedup.TitleDedupIndex(existing_rows)

    def brute_force(probe_title: str, probe_hash: int) -> int | None:
        norm = dedup.normalize_title(probe_title)
        if not norm:
            return None
        for item_id, existing_title, stored in existing_rows:
            enorm = dedup.normalize_title(existing_title)
            if not enorm:
                continue
            if dedup.hamming(probe_hash, dedup.from_signed64(stored)) <= dedup.SIMHASH_THRESHOLD:
                return item_id
            if dedup.titles_contain_match(norm, enorm):
                return item_id
        return None

    # Build 150 diverse probes: exact, mutated-bit, prefix/middle/suffix containment, random, punctuation-only
    probes: list[tuple[str, int]] = [
        ("...", dedup.title_simhash("...")),
        ("???", dedup.title_simhash("???")),
    ]
    for _ in range(40):
        # Substring containment probes at arbitrary offsets (tests stride-4 alignment proof!)
        _, base_title, _ = rng.choice(existing_rows[:-1])
        norm = dedup.normalize_title(base_title)
        if len(norm) >= 10:
            off = rng.randint(0, len(norm) - 8)
            sub = norm[off : off + rng.randint(8, len(norm) - off)]
            probes.append((sub, dedup.title_simhash(sub)))
            sup = "前缀说明" + norm + "（全文）"
            probes.append((sup, dedup.title_simhash(sup)))
    for _ in range(40):
        # Exact 1..7 bit SimHash perturbations
        _, base_title, stored = rng.choice(existing_rows[:-1])
        h = dedup.from_signed64(stored)
        flips = rng.sample(range(64), rng.randint(1, 7))
        for bit in flips:
            h ^= 1 << bit
        probes.append(("完全无关的新标题" + rand_title(6, 12), h))
    for _ in range(40):
        t = rand_title()
        probes.append((t, dedup.title_simhash(t)))

    for probe_title, probe_hash in probes:
        assert index.find_match_id(probe_title, probe_hash) == brute_force(probe_title, probe_hash)

    # Empty-normalized-title counterexample: unrelated punctuation titles NEVER falsely merge
    assert index.find_match_id("...", 0) is None
    assert index.find_match_id("???", 0) is None


def test_invariant_dedup_algebraic_properties():
    """Verify URL normalization idempotency, tracking-param invariance, signed64 bijection, Hamming axioms."""
    rng = random.Random(7)
    base_urls = [
        "http://Example.COM/news/123/",
        "https://example.com/news/123?a=1&b=2#sec",
        "https://sub.agrihot.com/path/to/paper?id=42&lang=zh",
    ]
    for url in base_urls:
        n1 = dedup.normalize_url(url)
        assert dedup.normalize_url(n1) == n1
        noisy = n1 + ("&" if "?" in n1 else "?") + "utm_source=rss&from=wx&gclid=xyz#frag"
        assert dedup.url_hash(noisy) == dedup.url_hash(url)

    # signed64 bijection on boundaries + random values
    boundaries = [0, 1, 2**63 - 1, 2**63, 2**64 - 1]
    values = boundaries + [rng.getrandbits(64) for _ in range(200)]
    for h in values:
        s = dedup.to_signed64(h)
        assert -(2**63) <= s < 2**63
        assert dedup.from_signed64(s) == h

    # Hamming metric axioms
    for _ in range(100):
        a, b, c = rng.getrandbits(64), rng.getrandbits(64), rng.getrandbits(64)
        assert dedup.hamming(a, a) == 0
        assert dedup.hamming(a, b) == dedup.hamming(b, a)
        assert 0 <= dedup.hamming(a, b) <= 64
        assert dedup.hamming(a, c) <= dedup.hamming(a, b) + dedup.hamming(b, c)


@pytest.mark.asyncio
async def test_invariant_read_cache_invalidation_during_inflight_load_never_poisons_cache(monkeypatch):
    """Concurrency invariant: an in-flight load started before invalidate() must NOT overwrite cache."""
    class DummySession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr(read_cache, "SessionLocal", DummySession)
    monkeypatch.setattr(read_cache, "_session_factory", lambda: DummySession)
    read_cache.reset()

    started_v1 = asyncio.Event()
    release_v1 = asyncio.Event()
    version = {"value": "stale_v1"}

    async def load(session):
        snap = version["value"]
        if snap == "stale_v1":
            started_v1.set()
            await release_v1.wait()
        return snap

    task_a = asyncio.create_task(read_cache.get(("items", "k"), load))
    await started_v1.wait()

    # Mutation + invalidation occurs while Request A is mid-flight
    version["value"] = "fresh_v2"
    read_cache.invalidate("items")

    # Request B arrives after invalidation -> must NOT coalesce onto stale_v1
    res_b = await read_cache.get(("items", "k"), load)
    assert res_b == "fresh_v2"

    # Now Request A completes -> returns its own result but must NOT poison the cache
    release_v1.set()
    res_a = await task_a
    assert res_a == "stale_v1"

    # Request C must still see fresh_v2 from cache!
    res_c = await read_cache.get(("items", "k"), load)
    assert res_c == "fresh_v2"
    read_cache.reset()


@pytest.mark.asyncio
async def test_invariant_special_source_hash_consistency_and_union_find_equivalence(tmp_path):
    """Verify _load_item_hashes == item_source()['hash'] for all content shapes & Union-Find == O(N^3) closure."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/sp_inv.db")
    await ensure_schema(engine)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(timezone.utc)
    cases = [
        ("短标题", "摘要内容", None, None, "报道", None),
        ("仅标题文章", "仅标题文章", None, "仅标题文章", "报道", None),
        ("超长正文文章", "摘要包含 DOI 10.1234/abc.1", "中文摘要", "正文" * 10000, "报道", None),
        # Ambiguous prefix: >16000 chars whose first 16000 chars are whitespace + title!
        ("空白前缀长文", "空白前缀长文", None, (" " * 15994) + "空白前缀长文" + (" " * 200), "报道", None),
        ("空白前缀带正文", "空白前缀带正文", None, (" " * 15994) + "空白前缀带正文" + "真正后续正文", "论文", "10.1234/real.2"),
    ]
    async with factory() as session:
        items = []
        for idx, (title, summary, summary_zh, content, category, doi) in enumerate(cases):
            it = Item(
                title=title,
                url=f"https://example.org/h/{idx}",
                url_hash=f"h-{idx}",
                title_simhash=idx,
                summary=summary,
                summary_zh=summary_zh,
                content=content,
                source_name="来源",
                published_at=now,
                category=category,
                doi=doi,
            )
            session.add(it)
            items.append(it)
        await session.commit()
        loaded_hashes = await special_service._load_item_hashes(session, {it.id for it in items})
        for it in items:
            assert loaded_hashes[it.id] == special_service.item_source(it)["hash"]
    await engine.dispose()

    # Property test: _merge_evidence_groups == O(N^3) transitive closure + label-rename invariance
    rng = random.Random(123)
    for _ in range(50):
        n = rng.randint(3, 25)
        sources_fast = []
        sources_ref = []
        for i in range(n):
            rec = {
                "item_id": i + 10,
                "evidence_group": f"g_{rng.randint(0, n // 2)}",
                "primary_doi": f"10.1000/d.{rng.randint(0, n // 2)}" if rng.random() < 0.6 else None,
            }
            sources_fast.append(dict(rec))
            sources_ref.append(dict(rec))

        # Reference O(N^3) closure
        for s in sources_ref:
            s["dois"] = {s["primary_doi"].casefold().rstrip(".,。")} if s["primary_doi"] else set()
        for idx in range(n):
            comp = {idx}
            changed = True
            while changed:
                changed = False
                for j in range(n):
                    if j not in comp and any(
                        sources_ref[j]["evidence_group"] == sources_ref[k]["evidence_group"]
                        or sources_ref[j]["dois"] & sources_ref[k]["dois"]
                        for k in comp
                    ):
                        comp.add(j)
                        changed = True
            grp = min(sources_ref[k]["evidence_group"] for k in comp)
            for k in comp:
                sources_ref[k]["evidence_group"] = grp
        by_g: dict[str, list[dict]] = {}
        for s in sources_ref:
            by_g.setdefault(s["evidence_group"], []).append(s)
        for grp_list in by_g.values():
            key = f"g{min(s['item_id'] for s in grp_list)}"
            for s in grp_list:
                s["evidence_group"] = key

        special_service._merge_evidence_groups(sources_fast)
        assert [s["evidence_group"] for s in sources_fast] == [s["evidence_group"] for s in sources_ref]

        # Rename invariance: arbitrarily renaming every model group string preserves canonical keys
        sources_renamed = [
            {**s, "evidence_group": "renamed_" + s["evidence_group"]}
            for s in sources_fast
        ]
        special_service._merge_evidence_groups(sources_renamed)
        assert [s["evidence_group"] for s in sources_renamed] == [s["evidence_group"] for s in sources_fast]


def test_invariant_search_chunks_termination_and_utf8_byte_budget():
    """Property test: chunks_for terminates and strictly enforces <= 2800 UTF-8 bytes even on 4-byte emoji & surrogates."""
    cases = [
        SimpleNamespace(title="纯英文", summary="word " * 1000, summary_zh=None, content="abc " * 2000, tags=[], search_phrases=[]),
        SimpleNamespace(title="纯中文", summary="智慧农业" * 300, summary_zh=None, content="遥感监测" * 1500, tags=[], search_phrases=[]),
        # 4-byte SMP emoji characters (800 chars = 3200 bytes > 2800!)
        SimpleNamespace(title="🌾" * 100, summary="🚜" * 900, summary_zh=None, content="🌱" * 2000, tags=[], search_phrases=[]),
        # Lone surrogate character (previously crashed .encode('utf-8')!)
        SimpleNamespace(title="测试\ud800标题", summary="摘要内容\udfff后续", summary_zh=None, content="正文\ud800" * 500, tags=[], search_phrases=[]),
    ]
    for it in cases:
        chunks = search_index_service.chunks_for(it)
        assert len(chunks) > 0
        for ch in chunks:
            assert ch.strip() != ""
            assert len(ch.encode("utf-8", "replace")) <= 2800


@pytest.mark.asyncio
async def test_invariant_refresh_day_selection_business_tz_and_top_n_monotonicity(tmp_path, monkeypatch):
    """Invariant: refresh_day_selection partitions by business_tz and enforces top-N + threshold monotonicity."""
    monkeypatch.setattr(settings, "daily_timezone", "Asia/Shanghai")
    monkeypatch.setattr(settings, "daily_top_n", 3)
    monkeypatch.setattr(settings, "selection_threshold", 75)

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/sel.db")
    await ensure_schema(engine)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    # 2026-08-19 23:30 UTC == 2026-08-20 07:30 Asia/Shanghai
    # 2026-08-20 08:00 UTC == 2026-08-20 16:00 Asia/Shanghai
    # Both belong to the SAME business day (2026-08-20) despite different UTC dates!
    ts_early = datetime(2026, 8, 19, 23, 30, tzinfo=timezone.utc)
    ts_later = datetime(2026, 8, 20, 8, 0, tzinfo=timezone.utc)
    scores = [95, 88, 82, 79, 75, 70, None]

    async with factory() as session:
        for idx, sc in enumerate(scores):
            session.add(Item(
                title=f"候选资讯 {idx}",
                url=f"https://example.org/sel/{idx}",
                url_hash=f"sel-{idx}",
                title_simhash=idx,
                summary="摘要",
                score=sc,
                is_selected=False,
                created_at=ts_early if idx < 3 else ts_later,
            ))
        await session.commit()

        await scoring_service.refresh_day_selection(session, ts_later)
        await session.commit()

        rows = (await session.execute(select(Item).order_by(Item.id))).scalars().all()
        selected = [r for r in rows if r.is_selected]
        unselected_scored = [r for r in rows if not r.is_selected and r.score is not None]

        # Top-N bound
        assert len(selected) == 3
        # Threshold bound
        assert all(r.score >= 75 for r in selected)
        # Monotonicity: no unselected scored item beats any selected item
        min_selected = min(r.score for r in selected)
        assert all(r.score <= min_selected for r in unselected_scored)
        # Unscored items never selected
        assert all(not r.is_selected for r in rows if r.score is None)
        # Specifically the 3 highest scores (95, 88, 82 — all from UTC Aug 19 23:30!) won the Aug 20 Shanghai quota!
        assert sorted(r.score for r in selected) == [82, 88, 95]

    await engine.dispose()
