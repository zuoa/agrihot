"""Five-field cron parsing and daily HH:MM scheduling shared by settings, previews and workers."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from croniter import CroniterBadCronError, CroniterBadDateError, croniter

log = logging.getLogger(__name__)


def parse_scheduled_hhmm(setting_key: str, default: tuple[int, int]) -> tuple[int, int]:
    """Read an HH:MM runtime setting with warning-logged fallback."""
    from . import runtime_settings

    value = str(runtime_settings.get(setting_key))
    parsed = runtime_settings.parse_hhmm(value, default)
    if parsed == default and runtime_settings.parse_hhmm(value, (99, 99)) == (99, 99):
        log.warning("invalid %s %r, falling back to %02d:%02d", setting_key, value, *default)
    return parsed


def seconds_until_hhmm(now: datetime, hour: int, minute: int) -> float:
    """Seconds from aware `now` to the next wall-clock occurrence of hour:minute."""
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


async def run_daily_job_loop(
    *,
    job_name: str,
    enabled_key: str,
    time_key: str,
    default_time: tuple[int, int],
    logger: logging.Logger,
) -> None:
    """Shared daily HH:MM loop used by daily_scheduler and literature_scheduler."""
    from . import daily_service, job_runner, runtime_settings

    while True:
        hour, minute = parse_scheduled_hhmm(time_key, default_time)
        delay = seconds_until_hhmm(datetime.now(daily_service.business_tz()), hour, minute)
        await asyncio.sleep(min(delay, 60))
        if delay > 60 or not runtime_settings.get(enabled_key):
            continue
        try:
            await job_runner.run(job_name)
        except job_runner.JobBusy:
            logger.info("%s already running, skip this tick", job_name)
        except Exception:
            logger.exception("%s tick failed", job_name)

def validate_cron(value: str) -> str:
    expression = " ".join(value.split())
    if len(expression) > 100 or len(expression.split()) != 5:
        raise ValueError("Cron 表达式应为五段：分 时 日 月 周，不包含秒或年份")
    try:
        if not croniter.is_valid(expression):
            raise ValueError("Cron 表达式无效，请检查各字段的范围和写法")
        croniter(expression, datetime.now(timezone.utc), max_years_between_matches=8).get_next(datetime)
    except (CroniterBadCronError, CroniterBadDateError) as exc:
        raise ValueError("Cron 表达式无效，或没有可执行的日期") from exc
    return expression


def daily_cron(value: str) -> str:
    hour, minute = (int(part) for part in value.split(":"))
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError("每日时刻应为 HH:MM")
    return f"{minute} {hour} * * *"


def cron_preview(expression: str, timezone_name: str, *, now=None, count=3) -> dict:
    expression = validate_cron(expression)
    zone = ZoneInfo(timezone_name)
    current = (now or datetime.now(timezone.utc)).astimezone(zone)
    iterator = croniter(expression, current, max_years_between_matches=8)
    return {"expression": expression, "timezone": timezone_name,
            "next_runs": [iterator.get_next(datetime).astimezone(timezone.utc) for _ in range(count)]}


def matches(expression: str, moment: datetime) -> bool:
    return croniter.match(expression, moment, day_or=True)
