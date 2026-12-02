"""Синхронизация каталога из Кинопоиска. Два шага:
1) discovery: проходим по «срезам» (подборки Кинопоиска + жанр × тип × период лет). Для каждого среза хранится
   курсор страницы в БД (sync_state), поэтому каждый запуск берёт СЛЕДУЮЩИЕ страницы, а не те же самые —
   каталог растёт вглубь день за днём.
2) enrich: детальный запрос по фильму (описание, длительность, возраст) в рамках дневного лимита.
В колоду попадают только фильмы с описанием и постером."""
import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import engine
from ..models import Movie, SyncState, utcnow
from .catalog import invalidate_catalog
from .genres import dedupe_key
from .sources import Draft, KinopoiskClient, KinopoiskError, QuotaExceeded, parse_kp_detail, parse_kp_list_item

log = logging.getLogger("sync")

# одна блокировка на процесс: ручной запуск из админки и ночной по расписанию не пересекаются
sync_lock = asyncio.Lock()

TARGET_GENRES = ["триллер", "детектив", "драма", "фантастика", "приключения",
                 "криминал", "боевик", "комедия", "ужасы", "фэнтези"]
KINDS = ("FILM", "TV_SERIES")
YEAR_BUCKETS = [(1950, 1979), (1980, 1989), (1990, 1999), (2000, 2004), (2005, 2009), (2010, 2012),
                (2013, 2015), (2016, 2018), (2019, 2021), (2022, 2024), (2025, 2027)]
# готовые подборки Кинопоиска (/v2.2/films/collections)
COLLECTIONS = ["TOP_250_MOVIES", "TOP_250_TV_SHOWS", "TOP_POPULAR_MOVIES", "TOP_POPULAR_ALL", "POPULAR_SERIES",
               "OSKAR_WINNERS_2021", "VAMPIRE_THEME", "COMICS_THEME", "ZOMBIE_THEME", "CATASTROPHE_THEME",
               "LOVE_THEME", "KIDS_ANIMATION_THEME", "FAMILY"]
MAX_PAGES_PER_SLICE = 20          # API отдаёт до 20 страниц по 20 фильмов на один фильтр
ENRICH_BACKLOG_LIMIT = 700        # если недообогащённых фильмов больше — почти не ищем новые, а дообогащаем


@dataclass
class SyncReport:
    started: datetime = field(default_factory=utcnow)
    kp_requests: int = 0
    pages_fetched: int = 0
    found: int = 0               # подходящих карточек в ответах Кинопоиска
    added: int = 0               # реально новых фильмов в базе
    duplicates: int = 0          # уже были в базе
    updated: int = 0             # у существующих изменился рейтинг/постер/жанры
    enriched: int = 0            # подгружено описаний
    backlog: int = 0             # сколько фильмов ещё ждут описания
    errors: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        out = [
            f"запросов к Кинопоиску: {self.kp_requests} (страниц списков: {self.pages_fetched})",
            f"найдено карточек: {self.found} | НОВЫХ в базе: {self.added} | уже было: {self.duplicates} | "
            f"обновлено: {self.updated}",
            f"описаний подгружено: {self.enriched} | ещё ждут описания: {self.backlog}",
        ]
        out += [f"ошибка: {e}" for e in self.errors[:10]]
        return out


# ------------------------------------------------------------ служебное состояние

async def load_state(sf: async_sessionmaker) -> dict[str, int]:
    async with sf() as db:
        return {r.key: r.value for r in (await db.execute(select(SyncState))).scalars()}


async def save_state(sf: async_sessionmaker, values: dict[str, int]) -> None:
    if not values:
        return
    async with sf() as db:
        for key, value in values.items():
            row = await db.get(SyncState, key)
            if row:
                row.value = value
            else:
                db.add(SyncState(key=key, value=value))
        await db.commit()


# ------------------------------------------------------------ запись в БД

async def fix_movie_id_sequence(sf: async_sessionmaker) -> None:
    """Postgres: если фильмы когда-то заливали с готовыми id, счётчик movies.id отстаёт от MAX(id)
    и любая вставка падает с «duplicate key movies_pkey». Выравниваем счётчик перед записью."""
    if engine.dialect.name != "postgresql":
        return
    try:
        async with sf() as db:
            await db.execute(text(
                "SELECT setval(pg_get_serial_sequence('movies', 'id'), "
                "COALESCE((SELECT MAX(id) FROM movies), 0) + 1, false)"))
            await db.commit()
    except Exception:  # noqa: BLE001
        log.exception("не удалось выровнять счётчик movies.id")

async def upsert_drafts(db: AsyncSession, drafts: list[Draft], report: SyncReport) -> int:
    rows = (await db.execute(select(Movie.id, Movie.source, Movie.source_id, Movie.dedupe_key,
                                    Movie.original_title, Movie.year))).all()
    by_src = {(r.source, r.source_id): r.id for r in rows}
    keys = {r.dedupe_key for r in rows}
    # альтернативные ключи по оригинальному названию уже сохранённых фильмов
    keys |= {dedupe_key(r.original_title, r.year) for r in rows if r.original_title}
    added = 0
    for d in drafts:
        existing_id = by_src.get((d.source, d.source_id))
        if existing_id:
            m = await db.get(Movie, existing_id)
            new = (d.kp_rating or m.kp_rating, d.imdb_rating or m.imdb_rating,
                   d.poster_url or m.poster_url, d.genres or m.genres)
            if new != (m.kp_rating, m.imdb_rating, m.poster_url, m.genres):
                m.kp_rating, m.imdb_rating, m.poster_url, m.genres = new
                report.updated += 1
            report.duplicates += 1
            continue
        keys_to_check = {d.key}
        if d.original_title:
            keys_to_check.add(dedupe_key(d.original_title, d.year))
        if keys_to_check & keys:
            report.duplicates += 1
            continue
        db.add(Movie(
            source=d.source, source_id=d.source_id, dedupe_key=d.key, title=d.title,
            original_title=d.original_title, type=d.type, year=d.year, duration_min=d.duration_min,
            age=d.age, kp_rating=d.kp_rating, imdb_rating=d.imdb_rating, votes=d.votes, genres=d.genres,
            synopsis=d.synopsis, short_hook=d.short_hook, poster_url=d.poster_url, external_url=d.external_url,
            enriched_at=None,
        ))
        keys |= keys_to_check             # и основной, и альтернативный ключ — чтобы поймать дубли в этом же прогоне
        added += 1
    await db.commit()
    return added


# ------------------------------------------------------------ discovery

def build_slices(genre_ids: dict[str, int]) -> list[tuple[str, str, dict]]:
    """Список срезов: (ключ курсора, 'collection'|'search', параметры). Порядок стабильный."""
    slices: list[tuple[str, str, dict]] = [(f"col:{c}", "collection", {"type": c}) for c in COLLECTIONS]
    for lo, hi in YEAR_BUCKETS:
        for genre in TARGET_GENRES:
            gid = genre_ids.get(genre)
            if not gid:
                continue
            for kind in KINDS:
                slices.append((f"s:{genre}:{kind}:{lo}", "search", dict(
                    order="NUM_VOTE", type=kind, ratingFrom=6, ratingTo=10,
                    yearFrom=lo, yearTo=hi, genres=gid)))
    return slices


async def discover_kp(kp: KinopoiskClient, max_requests: int, state: dict[str, int],
                      report: SyncReport) -> tuple[list[Draft], dict[str, int]]:
    """Берём следующие страницы срезов по кругу. Возвращает черновики и изменения курсоров."""
    found: dict[str, Draft] = {}
    changes: dict[str, int] = {}
    slices = build_slices(await kp.genre_ids())
    if not slices:
        return [], changes
    pos = state.get("rr", 0) % len(slices)
    start = kp.requests
    tried = 0
    while kp.requests - start < max_requests and tried < len(slices):
        key, mode, params = slices[pos]
        page = state.get(f"c:{key}", 1)
        if mode == "collection":
            data = await kp.collection(params["type"], page)
        else:
            data = await kp.search(page=page, **params)
        report.pages_fetched += 1
        items = data.get("items") or data.get("films") or []
        total = min(int(data.get("totalPages") or 1), MAX_PAGES_PER_SLICE)
        for it in items:
            d = parse_kp_list_item(it)
            if d:
                found.setdefault(d.source_id, d)
        # следующий раз берём следующую страницу; дошли до конца — начинаем срез заново
        nxt = page + 1 if (items and page < total) else 1
        state[f"c:{key}"] = changes[f"c:{key}"] = nxt
        pos = (pos + 1) % len(slices)
        state["rr"] = changes["rr"] = pos
        tried += 1
    return list(found.values()), changes


async def count_backlog(sf: async_sessionmaker) -> int:
    async with sf() as db:
        return (await db.execute(select(func.count()).select_from(Movie).where(
            Movie.source == "kp", Movie.enriched_at.is_(None), Movie.is_active.is_(True)))).scalar_one()


async def enrich_kp(sf: async_sessionmaker, kp: KinopoiskClient, max_requests: int, report: SyncReport) -> None:
    async with sf() as db:
        todo = (await db.execute(
            select(Movie.id, Movie.source_id).where(
                Movie.source == "kp", Movie.enriched_at.is_(None), Movie.is_active.is_(True))
            .order_by(Movie.kp_rating.desc().nullslast()).limit(max_requests)
        )).all()
    for movie_id, kp_id in todo:
        try:
            detail = await kp.film(kp_id)
        except QuotaExceeded:
            report.errors.append("kp quota exceeded during enrich")
            return
        except Exception as e:  # noqa: BLE001
            report.errors.append(f"film {kp_id}: {e}")
            continue
        async with sf() as db:
            m = await db.get(Movie, movie_id)
            if detail:
                for k, v in parse_kp_detail(detail).items():
                    if v:
                        setattr(m, k, v)
            m.enriched_at = utcnow()          # даже если описания нет — повторно не запрашиваем
            await db.commit()
        report.enriched += 1


async def run_sync(sf: async_sessionmaker, kp_api_key: str, budget: int = 450) -> SyncReport:
    report = SyncReport()
    if not kp_api_key:
        report.errors.append("KP_API_KEY не задан — синхронизация невозможна")
        return report
    kp = KinopoiskClient(kp_api_key)
    try:
        await fix_movie_id_sequence(sf)
        state = await load_state(sf)
        # если очередь на описания уже длинная — тратим почти всё на неё, иначе делим бюджет ~ 40/60
        backlog = await count_backlog(sf)
        share = 0.1 if backlog >= ENRICH_BACKLOG_LIMIT else 0.4
        drafts, changes = await discover_kp(kp, max_requests=max(5, int(budget * share)), state=state, report=report)
        report.found = len(drafts)
        async with sf() as db:
            report.added += await upsert_drafts(db, drafts, report)
        await save_state(sf, changes)
        await enrich_kp(sf, kp, max_requests=max(0, budget - kp.requests), report=report)
    except (QuotaExceeded, KinopoiskError) as e:
        report.errors.append(str(e))
    except Exception as e:  # noqa: BLE001
        log.exception("sync crashed")
        report.errors.append(f"{type(e).__name__}: {e}")
    finally:
        report.kp_requests = kp.requests
        await kp.close()
    try:
        report.backlog = await count_backlog(sf)
    except Exception:  # noqa: BLE001
        pass
    invalidate_catalog()
    return report


async def run_sync_logged(sf: async_sessionmaker, kp_api_key: str, budget: int, trigger: str) -> SyncReport:
    """Запуск с блокировкой и понятным отчётом в логах сервера."""
    async with sync_lock:
        log.info("===== Синхронизация каталога: старт (%s, бюджет %d запросов) =====", trigger, budget)
        t0 = datetime.now()
        report = await run_sync(sf, kp_api_key, budget)
        for line in report.lines():
            log.info("  %s", line)
        log.info("===== Синхронизация каталога: готово за %.0f сек =====", (datetime.now() - t0).total_seconds())
        return report
