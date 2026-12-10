"""OpenAlex 文献定时拉取：每天业务时区 literature_fetch_time 跑一轮。"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from ..config import settings
from ..database import SessionLocal
from . import content_service, cron_schedule, openalex_service, runtime_settings

log = logging.getLogger(__name__)
_DEFAULT_TIME = (7, 30)


def _parse_fetch_time() -> tuple[int, int]:
    return cron_schedule.parse_scheduled_hhmm("literature_fetch_time", _DEFAULT_TIME)


def _seconds_until_next_run(now: datetime) -> float:
    return cron_schedule.seconds_until_hhmm(now, *_parse_fetch_time())


async def run_once() -> dict:
    """Fetch + ingest + score/card newly created papers. Safe to call from admin/script."""
    stats: dict = {
        "fetched": 0, "screened_out": 0, "created": 0,
        "duplicate": 0, "errors": 0, "from_date": None, "truncated": False,
    }
    created_ids: list[int] = []
    try:
        async with SessionLocal() as session:
            raw = await openalex_service.poll_and_ingest(session)
            created_ids = list(raw.pop("created_ids", []))
            stats.update(raw)
            await session.commit()
    except Exception:
        log.exception("OpenAlex literature fetch failed")
        stats["errors"] = stats.get("errors", 0) + 1
        return stats

    for item_id in created_ids:
        try:
            await content_service.enrich_and_score(item_id)
        except Exception:
            log.exception("enrich/score failed for OpenAlex item %s", item_id)
    return stats


def start_literature_scheduler() -> asyncio.Task:
    task = asyncio.create_task(
        cron_schedule.run_daily_job_loop(
            job_name="literature_fetch",
            enabled_key="literature_fetch_enabled",
            time_key="literature_fetch_time",
            default_time=_DEFAULT_TIME,
            logger=log,
        ),
        name="literature-scheduler",
    )
    log.info(
        "literature scheduler started (fetch at %s %s)",
        runtime_settings.get("literature_fetch_time"), settings.daily_timezone,
    )
    return task
