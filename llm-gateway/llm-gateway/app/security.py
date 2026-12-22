"""API-key authentication, roles, request caps and a per-key sliding-window rate limiter."""
import secrets
import time
from collections import defaultdict, deque
from threading import Lock

from fastapi import Depends, Header, HTTPException

from app import db
from app.config import settings

_hits: dict[str, deque] = defaultdict(deque)
_lock = Lock()


def check_rate_limit(bucket: str, limit_per_min: int) -> None:
    now = time.monotonic()
    with _lock:
        window = _hits[bucket]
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


def identify(x_api_key: str | None = Header(default=None)) -> dict:
    """Who is calling? Checks the key exists, is active and has not expired. Does not count the request."""
    if not x_api_key:
        raise HTTPException(status_code=401, detail="Missing X-API-Key header.")
    row = db.get_key(x_api_key)
    if row is None or not row["active"]:
        raise HTTPException(status_code=401, detail="Invalid API key.")
    if row["expires_at"] is not None and row["expires_at"] < time.time():
        raise HTTPException(status_code=401, detail="This demo key has expired. Get a new one.")
    return {
        "id": row["id"],
        "name": row["name"],
        "role": row["role"],
        "rpm": row["rate_limit_per_min"],
        "expires_at": row["expires_at"],
        "max_requests": row["max_requests"],
        "requests_used": row["requests_used"],
    }


def meter(key: dict) -> None:
    """Apply the key's per-minute rate limit and its total request cap."""
    check_rate_limit(key["name"], key["rpm"])
    if key["max_requests"] is not None and not db.consume_request(key["id"]):
        raise HTTPException(status_code=403, detail="This demo key has used all of its requests. Get a new one.")


def authenticate(key: dict = Depends(identify)) -> dict:
    meter(key)
    return key


def full_access(key: dict = Depends(identify)) -> dict:
    """Like authenticate, but only for full keys. Demo keys are refused before they are counted."""
    if key["role"] != "full":
        raise HTTPException(status_code=403, detail="Demo keys are read-only and cannot use this endpoint.")
    meter(key)
    return key


def require_admin(x_admin_token: str | None = Header(default=None)) -> None:
    if not x_admin_token or not secrets.compare_digest(x_admin_token, settings.admin_token):
        raise HTTPException(status_code=401, detail="Invalid admin token.")
