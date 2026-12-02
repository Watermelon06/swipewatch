"""Гостевая авторизация."""
import time
from collections import defaultdict, deque
from fastapi import APIRouter, HTTPException, Request

from ..config import get_settings
from ..deps import CurrentUser, Db
from ..models import User
from ..security import make_token

router = APIRouter(prefix="/auth", tags=["auth"])


_anon_hits: dict[str, deque] = defaultdict(deque)   # in-memory, на процесс


def _client_ip(request: Request) -> str:
    """IP клиента. За N доверенными прокси реальный адрес — N-й с конца в X-Forwarded-For
    (всё левее может подделать клиент). N = TRUSTED_PROXY_COUNT; 0 = заголовок игнорируем."""
    n = get_settings().trusted_proxy_count
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded and n > 0:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            return parts[-n] if len(parts) >= n else parts[0]
    return request.client.host if request.client else "unknown"


def check_anon_rate(ip: str, limit: int, window: int = 3600) -> None:
    if limit <= 0:
        return
    now = time.monotonic()
    hits = _anon_hits[ip]
    while hits and now - hits[0] > window:
        hits.popleft()
    if len(hits) >= limit:
        raise HTTPException(429, "Слишком много новых гостевых аккаунтов. Попробуйте позже.")
    hits.append(now)
    if len(_anon_hits) > 10_000:        # не даём словарю расти бесконечно
        for key in [k for k, v in _anon_hits.items() if not v or now - v[-1] > window]:
            _anon_hits.pop(key, None)


@router.post("/anon")
async def anon(request: Request, db: Db):
    check_anon_rate(_client_ip(request), get_settings().anon_rate_limit_per_hour)
    user = User()
    db.add(user)
    await db.commit()
    return {"token": make_token(user.id), "user_id": str(user.id), "is_guest": True}
