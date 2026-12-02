"""Ручной запуск синхронизации каталога с Кинопоиска (по расписанию она и так идёт сама в 16:30).

  python -m scripts.sync_catalog                  # лимит 450 запросов к KP
  python -m scripts.sync_catalog --budget 300     # меньше запросов

Бесплатный тариф kinopoiskapiunofficial.tech — ~500 запросов в сутки (проверь свой тариф),
поэтому запускай раз в сутки: каталог накапливается (на каждом запуске дозагружаются описания)."""
import argparse
import asyncio

from app.config import get_settings
from app.db import SessionLocal, engine
from app.models import Base
from app.services.sync import run_sync


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--budget", type=int, default=450, help="максимум запросов к Кинопоиску за запуск")
    args = p.parse_args()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    report = await run_sync(SessionLocal, get_settings().kp_api_key, args.budget)
    for line in report.lines():
        print(line)
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
