"""API-key authentication and a per-key sliding-window rate limiter."""
import secrets
import time
from collections import defaultdict, deque
from threading import Lock

from fastapi import Header, HTTPException

from app import db
from app.config import settings

_hits: dict[str, deque] = defaultdict(deque)
_lock = Lock()


def check_rate_limit(key_name: str, limit_per_min: int) -> None:
    now = time.monotonic()
    with _lock:
        window = _hits[key_name]
        while window and now - window[0] >= 60:
            window.popleft()
        if len(window) >= limit_per_min:
            retry_after = int(60 - (now - window[0])) + 1
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded ({limit_per_min} requests/min).",
                headers={"Retry-After": str(retry_after)},
            )
        window.append(now)


def authenticate(x_api_key: str | None = Header(default=None)) -> dict:
    if not x_api_key:
        raise HTTPException(status_code=401, detail="Missing X-API-Key header.")
    row = db.get_key(x_api_key)
    if row is None or not row["active"]:
        raise HTTPException(status_code=401, detail="Invalid API key.")
    check_rate_limit(row["name"], row["rate_limit_per_min"])
    return {"name": row["name"]}


def require_admin(x_admin_token: str | None = Header(default=None)) -> None:
    if not x_admin_token or not secrets.compare_digest(x_admin_token, settings.admin_token):
        raise HTTPException(status_code=401, detail="Invalid admin token.")
