"""Ежедневный запуск синхронизации в заданное время (по умолчанию 16:30 МСК).
Если сервер в 16:30 «спал» (бесплатные хостинги усыпляют неактивные сервисы) — при пробуждении
синхронизация догоняется в тот же день, дата последнего запуска хранится в БД."""
import asyncio
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ..config import Settings
from .sync import load_state, run_sync_logged, save_state

log = logging.getLogger("sync")
LAST_RUN_KEY = "last_run_date_v2"


def parse_hhmm(value: str) -> tuple[int, int]:
    h, m = value.strip().split(":")
    return int(h), int(m)


def next_run_after(now: datetime, hh: int, mm: int) -> datetime:
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return target if target > now else target + timedelta(days=1)


async def scheduler_loop(sf, settings: Settings) -> None:
    tz = ZoneInfo(settings.sync_timezone)
    hh, mm = parse_hhmm(settings.sync_time)
    log.info("Планировщик каталога запущен: каждый день в %02d:%02d (%s)", hh, mm, settings.sync_timezone)
    while True:
        try:
            now = datetime.now(tz)
            today = int(now.strftime("%Y%m%d"))
            last = (await load_state(sf)).get(LAST_RUN_KEY, 0)
            due = now >= now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if due and last != today:
                trigger = "по расписанию" if (now - now.replace(hour=hh, minute=mm, second=0)).seconds < 900 \
                    else "догоняющий запуск за сегодня"
                await save_state(sf, {LAST_RUN_KEY: today})      # сначала отметка, чтобы не зациклиться при сбое
                await run_sync_logged(sf, settings.kp_api_key, settings.sync_budget, trigger)
                continue
            wait = (next_run_after(now, hh, mm) - now).total_seconds() if not due else 3600
            await asyncio.sleep(min(max(wait, 5), 300))          # просыпаемся не реже раза в 5 минут
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Сбой планировщика, повтор через минуту")
            await asyncio.sleep(60)
