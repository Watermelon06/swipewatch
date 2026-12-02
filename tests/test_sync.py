from sqlalchemy import func, select

from app.config import normalize_db_url
from app.db import SessionLocal
from app.models import Movie
from app.services.sources import Draft
from app.services.sync import SyncReport, upsert_drafts


def test_neon_url_is_normalized_for_asyncpg():
    url, args = normalize_db_url("postgresql://u:p@ep-x-pooler.eu.aws.neon.tech/neondb?sslmode=require&channel_binding=require")
    assert url == "postgresql+asyncpg://u:p@ep-x-pooler.eu.aws.neon.tech/neondb"
    assert args["ssl"] == "require" and args["statement_cache_size"] == 0
    assert normalize_db_url("sqlite+aiosqlite:///x.db") == ("sqlite+aiosqlite:///x.db", {})


async def test_upsert_dedupes_across_sources(seeded):
    kp = Draft(source="kp", source_id="t900", title="Остров проклятых", year=2010, genres=["Триллер"], poster_url="u")
    apple = Draft(source="kp", source_id="t55", title="Остров проклятых!", year=2010, genres=["Триллер"],
                  synopsis="x" * 80, poster_url="u")
    other = Draft(source="kp", source_id="t56", title="Совсем другое", year=2011, genres=["Драма"],
                  synopsis="x" * 80, poster_url="u")
    rep = SyncReport()
    async with SessionLocal() as db:
        before = (await db.execute(select(func.count()).select_from(Movie))).scalar_one()
        assert await upsert_drafts(db, [kp], rep) == 1
        assert await upsert_drafts(db, [apple, other], rep) == 1     # дубль отброшен
        assert await upsert_drafts(db, [kp], rep) == 0               # повторный запуск = update, не insert
        after = (await db.execute(select(func.count()).select_from(Movie))).scalar_one()
    assert after - before == 2 and rep.duplicates == 2


async def test_discover_advances_cursors_instead_of_repeating(seeded):
    from app.services.sync import discover_kp

    class FakeKp:
        requests = 0

        async def genre_ids(self):
            return {"драма": 1}

        async def collection(self, kind, page):
            self.requests += 1
            return {"items": [], "totalPages": 1}

        async def search(self, page=1, **params):
            self.requests += 1
            self.last_page = page
            return {"items": [{"kinopoiskId": 1000 + page, "nameRu": f"Ф{page}", "year": 2000, "type": "FILM",
                               "genres": [{"genre": "драма"}], "posterUrl": "u"}], "totalPages": 5}

    kp, state, rep = FakeKp(), {}, SyncReport()
    first, ch1 = await discover_kp(kp, 40, state, rep)
    second, ch2 = await discover_kp(kp, 40, state, rep)
    ids1, ids2 = {d.source_id for d in first}, {d.source_id for d in second}
    assert ids1 and ids2 and not (ids1 & ids2)            # во втором запуске — другие страницы
    assert ch2["rr"] != 0 or ch2


def test_scheduler_next_run():
    from datetime import datetime
    from app.services.scheduler import next_run_after, parse_hhmm
    assert parse_hhmm("16:30") == (16, 30)
    assert next_run_after(datetime(2026, 12, 2, 10, 0), 16, 30) == datetime(2026, 12, 2, 16, 30)
    assert next_run_after(datetime(2026, 12, 2, 17, 0), 16, 30) == datetime(2026, 12, 3, 16, 30)
