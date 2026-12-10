"""Reproducible empirical benchmark suite for AgriHot backend hot paths.

Measures latency, throughput, SQL query counts, and peak memory (tracemalloc)
before and after optimization on realistic production-scale workloads.

Usage:
    cd backend && .venv/bin/python -m scripts.benchmark_perf --out /tmp/bench.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import statistics
import sys
import tempfile
import time
import tracemalloc
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
from sqlalchemy import event, insert, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

# Ensure backend/ is importable
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("CONTENT_FETCH_ENABLED", "false")
os.environ.setdefault("LITERATURE_FETCH_ENABLED", "false")
os.environ.setdefault("SEARCH_INDEX_ENABLED", "false")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

from app.database import ensure_schema, get_detail_session, get_session  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    Base,
    Item,
    ItemClassification,
    PaperMeta,
    PaperPdf,
    SearchJob,
    Tag,
)
from app.schemas import IngestItemIn  # noqa: E402
from app.agent_schemas import ItemListIn  # noqa: E402
from app.services import (  # noqa: E402
    agent_service,
    dedup,
    embedding_service,
    ingest_service,
    read_cache,
    scoring_service,
    search_index_service,
    special_service,
    taxonomy_catalog,
    taxonomy_service,
)
from app.special_schemas import Candidate, CandidateItem  # noqa: E402


SAMPLE_ITEMS_SPEC = [
    (
        "农业农村部发布智慧农业与遥感监测指导意见",
        "利用卫星遥感、无人机和多光谱影像开展水稻和小麦长势监测与产量估测，推进数字乡村与高标准农田建设。",
        "Remote sensing and UAV phenotyping improve rice and wheat yield prediction in precision agriculture.",
        ["智慧农业", "遥感", "水稻", "无人机"],
    ),
    (
        "Genome-wide association study of drought tolerance in maize under field conditions",
        "研究基于全基因组关联分析和基因编辑技术解析玉米抗旱性状调控机理，提升种业育种效率。",
        "CRISPR gene editing and genomic selection accelerate maize breeding for climate resilience and drought tolerance.",
        ["玉米", "基因编辑", "育种", "生物育种"],
    ),
    (
        "设施农业温室番茄智能灌溉与水肥一体化调控系统研究",
        "结合物联网传感器、机器学习模型与边缘计算实现温室番茄精准灌溉与温室气候调控。",
        "IoT sensor networks and deep learning enable automated fertigation in greenhouse tomato production.",
        ["设施农业", "物联网", "番茄", "水肥一体化"],
    ),
    (
        "生猪智慧养殖疫病早期预警与机器视觉行为识别技术进展",
        "通过计算机视觉与声学传感监测规模化猪场非洲猪瘟和呼吸道疾病异常行为，降低养殖损失。",
        "Computer vision and acoustic monitoring detect livestock disease and welfare anomalies in precision pig farming.",
        ["畜牧", "人工智能", "计算机视觉", "疫病防控"],
    ),
    (
        "农产品冷链物流区块链溯源与电商供应链优化模式分析",
        "探索区块链溯源与冷链物流协同提升生鲜农产品质量安全与乡村产业数字化水平。",
        "Blockchain traceability and cold chain logistics reduce postharvest loss across rural e-commerce supply chains.",
        ["区块链", "冷链物流", "农产品电商", "质量安全"],
    ),
]


def _make_mock_items(count: int) -> list[SimpleNamespace]:
    out = []
    for i in range(count):
        title, zh, en, tag_names = SAMPLE_ITEMS_SPEC[i % len(SAMPLE_ITEMS_SPEC)]
        out.append(
            SimpleNamespace(
                title=f"{title} #{i}",
                summary=en,
                summary_zh=zh,
                content=None,
                tags=[SimpleNamespace(name=t) for t in tag_names],
            )
        )
    return out


def bench_taxonomy_classify(n: int = 500) -> dict:
    items = _make_mock_items(n)
    # Warm catalog load
    taxonomy_service.classify(items[0])

    tracemalloc.start()
    t0 = time.perf_counter()
    classified = 0
    for it in items:
        res = taxonomy_service.classify(it)
        if res["status"] in ("classified", "partial"):
            classified += 1
    elapsed = time.perf_counter() - t0
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {
        "n": n,
        "classified": classified,
        "elapsed_ms": round(elapsed * 1000, 3),
        "per_item_us": round(elapsed / n * 1e6, 2),
        "throughput_ops_s": round(n / elapsed, 1),
        "peak_mem_kb": round(peak / 1024, 1),
    }


def bench_taxonomy_vocab_lookup(n: int = 20000) -> dict:
    tags = [
        "智慧农业", "遥感", "中国农科院", "中国农业科学院", "未知测试标签",
        "水稻", "区块链", "无人机", "北京市", "人工智能",
    ]
    codes = ["A1", "A2", "B1", "C1", "D1", "E1", "F1", "G1", "H1", "I1"]
    taxonomy_catalog.catalog()

    tracemalloc.start()
    t0 = time.perf_counter()
    for i in range(n):
        t = tags[i % len(tags)]
        c = codes[i % len(codes)]
        taxonomy_catalog.tag_properties(t)
        taxonomy_catalog.equivalent_names(t)
        taxonomy_service.topic_ref(c)
    elapsed = time.perf_counter() - t0
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {
        "n": n,
        "elapsed_ms": round(elapsed * 1000, 3),
        "per_op_us": round(elapsed / n * 1e6, 3),
        "throughput_ops_s": round(n / elapsed, 1),
        "peak_mem_kb": round(peak / 1024, 1),
    }


async def _seed_bulk_items(factory, count: int, *, content_size: int = 0) -> None:
    now = datetime.now(timezone.utc)
    body = ("农业科技前沿进展与试验数据详述。" * (content_size // 16 + 1))[:content_size] if content_size else None
    rows = []
    for i in range(count):
        base_title = f"第{i}期智慧农业遥感监测与高标准农田建设示范项目进展报告"
        rows.append(
            {
                "title": base_title,
                "url": f"https://example.org/seed/{i}",
                "url_hash": dedup.url_hash(f"https://example.org/seed/{i}"),
                "title_simhash": dedup.to_signed64(dedup.title_simhash(base_title)),
                "summary": f"农业遥感与智慧农田试验示范摘要内容编号 {i}，覆盖水稻与小麦主产区。",
                "summary_zh": None,
                "content": body,
                "source_name": f"农业科技源{i % 15}",
                "source_url": None,
                "published_at": now - timedelta(hours=i % 240),
                "category": ("政策", "报道", "论文", "行业")[i % 4],
                "cover_url": None,
                "hotness": 10 + (i % 50),
                "is_selected": (i % 20 == 0),
                "score": 50 + (i % 50),
                "score_detail": {"impact": 20, "substance": 18, "depth": 14, "authority": 10, "freshness": 8, "relevant": 1, "comment": "测试详情" * 30},
                "sources": [{"name": f"农业科技源{i % 15}", "url": f"https://example.org/seed/{i}"}],
                "view_count": i % 100,
                "doi": None,
                "search_phrases": None,
                "created_at": now - timedelta(minutes=i % 600),
            }
        )
    async with factory() as session:
        await taxonomy_service.sync_catalog(session)
        # Bulk insert via Core to keep fixture setup fast
        for chunk_start in range(0, len(rows), 200):
            await session.execute(insert(Item), rows[chunk_start : chunk_start + 200])
        await session.commit()


async def bench_batch_ingest_dedup(existing_n: int = 2000, batch_n: int = 50) -> dict:
    with tempfile.TemporaryDirectory() as td:
        engine = create_async_engine(f"sqlite+aiosqlite:///{td}/ingest.db")
        await ensure_schema(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        await _seed_bulk_items(factory, existing_n)

        payloads: list[IngestItemIn] = []
        for i in range(batch_n):
            if i % 5 == 0:
                # Near-duplicate containment title
                title = f"第{i * 7}期智慧农业遥感监测与高标准农田建设示范项目进展报告（全文）"
            elif i % 5 == 1:
                # Exact URL duplicate with tracking params
                title = f"完全不同的转载标题 {i}"
            else:
                title = f"全新原创农业人工智能育种平台发布与试验示范成果编号{existing_n + i}"
            url = (
                f"https://example.org/seed/{i * 7}?utm_source=feed"
                if i % 5 == 1
                else f"https://example.org/incoming/{i}"
            )
            payloads.append(
                IngestItemIn(
                    title=title,
                    url=url,
                    summary="农业人工智能与生物育种结合推进种业振兴和智慧农田落地应用。",
                    source_name="新信源",
                    category="报道",
                    tags=["智慧农业", "人工智能", "生物育种", "种业振兴"],
                )
            )

        sql_count = 0

        def on_sql(*args):
            nonlocal sql_count
            sql_count += 1

        event.listen(engine.sync_engine, "before_cursor_execute", on_sql)
        tracemalloc.start()
        t0 = time.perf_counter()
        async with factory() as session:
            results = await ingest_service.ingest_batch(session, payloads, pushed_by="bench")
            await session.commit()
        elapsed = time.perf_counter() - t0
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        event.remove(engine.sync_engine, "before_cursor_execute", on_sql)
        await engine.dispose()

        created = sum(1 for r in results if r.status == "created")
        dups = sum(1 for r in results if r.status == "duplicate")
        return {
            "existing_n": existing_n,
            "batch_n": batch_n,
            "created": created,
            "duplicate": dups,
            "sql_queries": sql_count,
            "elapsed_ms": round(elapsed * 1000, 3),
            "per_item_ms": round(elapsed / batch_n * 1000, 3),
            "throughput_items_s": round(batch_n / elapsed, 1),
            "peak_mem_kb": round(peak / 1024, 1),
        }


async def bench_public_hot_paths() -> dict:
    with tempfile.TemporaryDirectory() as td:
        engine = create_async_engine(f"sqlite+aiosqlite:///{td}/public.db")
        await ensure_schema(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        # Seed 80 rich items each with 60KB fulltext + relationships
        now = datetime.now(timezone.utc)
        big_content = "水稻遥感监测与智慧农田管理完整试验正文数据记录。" * 2500  # ~60KB
        async with factory() as session:
            await taxonomy_service.sync_catalog(session)
            tag_objs = [Tag(name=t) for t in ("智慧农业", "遥感", "水稻", "无人机", "人工智能")]
            session.add_all(tag_objs)
            await session.flush()
            for i in range(80):
                item = Item(
                    title=f"智慧农业遥感监测进展报告 {i}",
                    url=f"https://example.org/rich/{i}",
                    url_hash=dedup.url_hash(f"https://example.org/rich/{i}"),
                    title_simhash=dedup.to_signed64(dedup.title_simhash(f"智慧农业遥感监测进展报告 {i}")),
                    summary="利用多光谱遥感与人工智能开展水稻长势监测和精准农田管理。",
                    content=big_content,
                    source_name=f"农业源{i % 10}",
                    category="论文" if i % 2 == 0 else "报道",
                    score=70 + (i % 30),
                    score_detail={"impact": 24, "substance": 20, "depth": 16, "authority": 12, "freshness": 9, "relevant": 1, "comment": "详评" * 100},
                    is_selected=(i % 4 == 0),
                    tags=tag_objs[:3],
                    created_at=now - timedelta(minutes=i),
                )
                item.paper = PaperMeta(
                    openalex_id=f"W{1000 + i}",
                    venue="Computers and Electronics in Agriculture",
                    direction="农业遥感",
                    card={"tldr": "遥感估产提升精度", "method": "多光谱融合", "finding": "精度提升8%", "direction": "农业遥感", "opportunity": "规模应用"},
                )
                item.pdf = PaperPdf(status="pending", error="not_downloaded")
                item.search_job = SearchJob(status="ready", fingerprint=embedding_service.fingerprint())
                session.add(item)
            await session.commit()

        async def dep():
            async with factory() as s:
                yield s

        old_overrides = dict(app.dependency_overrides)
        app.dependency_overrides[get_session] = dep
        app.dependency_overrides[get_detail_session] = dep
        read_cache.reset()

        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                # 1) POST /items/{id}/view (100 calls)
                sql_view = 0

                def count_view_sql(*args):
                    nonlocal sql_view
                    sql_view += 1

                event.listen(engine.sync_engine, "before_cursor_execute", count_view_sql)
                tracemalloc.start()
                latencies_view = []
                for _ in range(100):
                    t0 = time.perf_counter()
                    r = await client.post("/api/v1/items/1/view")
                    assert r.status_code == 200
                    latencies_view.append((time.perf_counter() - t0) * 1000)
                _, peak_view = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                event.remove(engine.sync_engine, "before_cursor_execute", count_view_sql)

                # 2) GET /items/{id}/pdf (100 calls, 404 fast check)
                sql_pdf = 0

                def count_pdf_sql(*args):
                    nonlocal sql_pdf
                    sql_pdf += 1

                event.listen(engine.sync_engine, "before_cursor_execute", count_pdf_sql)
                tracemalloc.start()
                t0 = time.perf_counter()
                for _ in range(100):
                    r = await client.get("/api/v1/items/1/pdf")
                    assert r.status_code == 404
                elapsed_pdf = time.perf_counter() - t0
                _, peak_pdf = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                event.remove(engine.sync_engine, "before_cursor_execute", count_pdf_sql)

                # 3) Cached GET /api/v1/items?page_size=50&compact=true (200 cache hits)
                warm = await client.get("/api/v1/items", params={"page_size": 50, "compact": True})
                assert warm.status_code == 200 and len(warm.json()["items"]) == 50
                tracemalloc.start()
                latencies_list = []
                t0 = time.perf_counter()
                for _ in range(200):
                    s0 = time.perf_counter()
                    r = await client.get("/api/v1/items", params={"page_size": 50, "compact": True})
                    assert r.status_code == 200
                    latencies_list.append((time.perf_counter() - s0) * 1000)
                elapsed_list = time.perf_counter() - t0
                _, peak_list = tracemalloc.get_traced_memory()
                tracemalloc.stop()

                # 4) refresh_day_selection over 80 rich items (60KB content each)
                tracemalloc.start()
                t0 = time.perf_counter()
                async with factory() as session:
                    await scoring_service.refresh_day_selection(session, now)
                    await session.commit()
                elapsed_sel = time.perf_counter() - t0
                _, peak_sel = tracemalloc.get_traced_memory()
                tracemalloc.stop()

                # 5) agent_service.list_items over 50 rich items (60KB content each)
                tracemalloc.start()
                t0 = time.perf_counter()
                async with factory() as session:
                    res = await agent_service.list_items(session, ItemListIn(limit=50))
                    assert len(res["items"]) == 50 and all(it["has_fulltext"] for it in res["items"])
                elapsed_agent = time.perf_counter() - t0
                _, peak_agent = tracemalloc.get_traced_memory()
                tracemalloc.stop()

        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(old_overrides)
            read_cache.reset()
            await engine.dispose()

        return {
            "post_view_100": {
                "total_ms": round(sum(latencies_view), 2),
                "p50_ms": round(statistics.median(latencies_view), 3),
                "sql_per_req": round(sql_view / 100, 2),
                "peak_mem_kb": round(peak_view / 1024, 1),
            },
            "get_pdf_100": {
                "total_ms": round(elapsed_pdf * 1000, 2),
                "per_req_ms": round(elapsed_pdf / 100 * 1000, 3),
                "sql_per_req": round(sql_pdf / 100, 2),
                "peak_mem_kb": round(peak_pdf / 1024, 1),
            },
            "cached_items_list_200": {
                "total_ms": round(elapsed_list * 1000, 2),
                "p50_ms": round(statistics.median(latencies_list), 3),
                "throughput_rps": round(200 / elapsed_list, 1),
                "peak_mem_kb": round(peak_list / 1024, 1),
            },
            "refresh_day_selection_80_rich": {
                "elapsed_ms": round(elapsed_sel * 1000, 2),
                "peak_mem_kb": round(peak_sel / 1024, 1),
            },
            "agent_list_items_50_rich": {
                "elapsed_ms": round(elapsed_agent * 1000, 2),
                "peak_mem_kb": round(peak_agent / 1024, 1),
            },
        }


async def bench_search_enqueue_backfill(n: int = 2000) -> dict:
    with tempfile.TemporaryDirectory() as td:
        engine = create_async_engine(f"sqlite+aiosqlite:///{td}/backfill.db")
        await ensure_schema(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        await _seed_bulk_items(factory, n)

        sql_count = 0

        def on_sql(*args):
            nonlocal sql_count
            sql_count += 1

        event.listen(engine.sync_engine, "before_cursor_execute", on_sql)
        tracemalloc.start()
        t0 = time.perf_counter()
        async with factory() as session:
            queued = await search_index_service.enqueue_backfill(session)
        elapsed = time.perf_counter() - t0
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        event.remove(engine.sync_engine, "before_cursor_execute", on_sql)
        await engine.dispose()
        return {
            "n": n,
            "queued": queued,
            "sql_queries": sql_count,
            "elapsed_ms": round(elapsed * 1000, 2),
            "throughput_items_s": round(n / elapsed, 1),
            "peak_mem_kb": round(peak / 1024, 1),
        }


async def bench_special_evidence_grouping(n: int = 160) -> dict:
    """Measure O(N^3) vs Union-Find evidence group merging in prepare_sources."""
    with tempfile.TemporaryDirectory() as td:
        engine = create_async_engine(f"sqlite+aiosqlite:///{td}/specials.db")
        await ensure_schema(engine)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        now = datetime.now(timezone.utc)
        rows = [
            {
                "title": f"专题候选研究报道 {i}",
                "url": f"https://example.org/sp/{i}",
                "url_hash": dedup.url_hash(f"https://example.org/sp/{i}"),
                "title_simhash": i,
                "summary": (
                    f"农业实验研究摘要 {i}，原始论文 DOI 为 10.1000/test.{i // 2}，对比不同施氮量。"
                    if i % 2 == 1
                    else f"农业实验研究论文摘要 {i}，对比不同施氮量与遥感监测模型。"
                ),
                "source_name": "期刊",
                "published_at": now - timedelta(days=i % 10),
                "category": "报道" if i % 2 == 1 else "论文",
                "doi": None if i % 2 == 1 else f"10.1000/test.{i // 2}",
                "sources": [],
                "created_at": now,
            }
            for i in range(n)
        ]
        async with factory() as session:
            await session.execute(insert(Item), rows)
            await session.commit()

        # Build candidate directly without Pydantic 40-item cap to stress the algorithm
        cand = SimpleNamespace(
            items=[
                SimpleNamespace(
                    item_id=i + 1,
                    role="core",
                    reason="相关",
                    evidence_group=f"grp{i // 3}",
                )
                for i in range(n)
            ]
        )
        t0 = time.perf_counter()
        sources = await special_service.prepare_sources(cand, factory)
        elapsed = time.perf_counter() - t0
        await engine.dispose()
        return {
            "n": len(sources),
            "groups": len({s["evidence_group"] for s in sources}),
            "elapsed_ms": round(elapsed * 1000, 3),
        }


async def run_all() -> dict:
    results = {}
    results["taxonomy_classify"] = bench_taxonomy_classify()
    results["taxonomy_vocab_lookup"] = bench_taxonomy_vocab_lookup()
    results["batch_ingest_dedup"] = await bench_batch_ingest_dedup()
    results["public_hot_paths"] = await bench_public_hot_paths()
    results["search_enqueue_backfill"] = await bench_search_enqueue_backfill()
    results["special_evidence_grouping"] = await bench_special_evidence_grouping()
    return results


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=str, default="")
    args = parser.parse_args()
    data = asyncio.run(run_all())
    text_out = json.dumps(data, indent=2, ensure_ascii=False)
    print(text_out)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text_out + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
