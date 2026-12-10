"""每日日报定时生成：一个 asyncio 后台任务，每天到点生成当天日报。"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from ..config import settings
from . import cron_schedule, runtime_settings

log = logging.getLogger(__name__)
_DEFAULT_TIME = (20, 0)


def _parse_generate_time() -> tuple[int, int]:
    """Parse effective daily_generate_time ("HH:MM"); fall back to 20:00."""
    return cron_schedule.parse_scheduled_hhmm("daily_generate_time", _DEFAULT_TIME)


def _seconds_until_next_run(now: datetime) -> float:
    """`now` 须为业务时区的 aware 当前时刻。"""
    return cron_schedule.seconds_until_hhmm(now, *_parse_generate_time())


def start_daily_scheduler() -> asyncio.Task:
    """Create the background task; cancelled from the app lifespan on shutdown."""
    task = asyncio.create_task(
        cron_schedule.run_daily_job_loop(
            job_name="daily_generate",
            enabled_key="daily_generate_enabled",
            time_key="daily_generate_time",
            default_time=_DEFAULT_TIME,
            logger=log,
        ),
        name="daily-scheduler",
    )
    log.info(
        "daily scheduler started (generate at %s %s)",
        runtime_settings.get("daily_generate_time"), settings.daily_timezone,
    )
    return task
