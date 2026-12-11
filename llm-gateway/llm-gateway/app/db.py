import hashlib
import os
import secrets
import sqlite3
import threading
import time
from app.config import settings

os.makedirs(os.path.dirname(os.path.abspath(settings.db_path)), exist_ok=True)

_lock = threading.Lock()
_conn = sqlite3.connect(settings.db_path, check_same_thread=False)
_conn.row_factory = sqlite3.Row
_conn.executescript(
    """
    CREATE TABLE IF NOT EXISTS api_keys (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE NOT NULL,
        key_hash TEXT UNIQUE NOT NULL,
        rate_limit_per_min INTEGER NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        key_name TEXT NOT NULL,
        endpoint TEXT NOT NULL,
        provider TEXT,
        model TEXT,
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        cost_usd REAL NOT NULL DEFAULT 0,
        saved_usd REAL NOT NULL DEFAULT 0,
        latency_ms REAL NOT NULL DEFAULT 0,
        cache_hit INTEGER NOT NULL DEFAULT 0,
        status INTEGER NOT NULL
    );
    """
)
_conn.commit()

if "ttft_ms" not in {row["name"] for row in _conn.execute("PRAGMA table_info(usage)")}:
    _conn.execute("ALTER TABLE usage ADD COLUMN ttft_ms REAL NOT NULL DEFAULT 0")
    _conn.commit()
    
def _hash(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()

def create_key(name: str, rate_limit_per_min: int) -> str:
    """Create a key and return the RAW value. It is shown once and never stored."""
    raw = "gw_" + secrets.token_urlsafe(32)
    with _lock:
        _conn.execute(
            "INSERT INTO api_keys (name, key_hash, rate_limit_per_min, created_at) VALUES (?, ?, ?, ?)",
            (name, _hash(raw), rate_limit_per_min, time.time()),
        )
        _conn.commit()
    return raw

def get_key(raw_key: str):
    with _lock:
        return _conn.execute(
            "SELECT name, rate_limit_per_min, active FROM api_keys WHERE key_hash = ?",
            (_hash(raw_key),),
        ).fetchone()

def log_usage(
    key_name: str,
    endpoint: str,
    status: int,
    provider: str | None = None,
    model: str | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_usd: float = 0.0,
    saved_usd: float = 0.0,
    latency_ms: float = 0.0,
    cache_hit: bool = False,
    ttft_ms: float = 0.0,
) -> None:
    with _lock:
        _conn.execute(
            """INSERT INTO usage (ts, key_name, endpoint, provider, model, input_tokens,
               output_tokens, cost_usd, saved_usd, latency_ms, ttft_ms, cache_hit, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (time.time(), key_name, endpoint, provider, model, input_tokens, output_tokens,
             cost_usd, saved_usd, latency_ms, ttft_ms, int(cache_hit), status),
        )
        _conn.commit()


_AGG = """
    COUNT(*) AS requests,
    COALESCE(SUM(input_tokens), 0) AS input_tokens,
    COALESCE(SUM(output_tokens), 0) AS output_tokens,
    ROUND(COALESCE(SUM(cost_usd), 0), 6) AS cost_usd,
    ROUND(COALESCE(SUM(saved_usd), 0), 6) AS saved_by_cache_usd,
    COALESCE(SUM(cache_hit), 0) AS cache_hits,
    ROUND(COALESCE(AVG(latency_ms), 0), 1) AS avg_latency_ms,
    ROUND(COALESCE(AVG(NULLIF(ttft_ms, 0)), 0), 1) AS avg_ttft_ms
"""

_LLM_ENDPOINTS = "endpoint IN ('/v1/chat', '/v1/chat/stream')"


def _with_hit_rate(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["cache_hit_rate"] = round(d["cache_hits"] / d["requests"], 3) if d["requests"] else 0.0
    return d


def usage_summary() -> dict:
    """LLM usage (/v1/chat and /v1/chat/stream): totals, per key, and per provider/model."""
    where = f"WHERE {_LLM_ENDPOINTS}"
    with _lock:
        total = _conn.execute(f"SELECT {_AGG} FROM usage {where}").fetchone()
        by_key = _conn.execute(
            f"SELECT key_name, {_AGG} FROM usage {where} GROUP BY key_name ORDER BY cost_usd DESC"
        ).fetchall()
        by_model = _conn.execute(
            f"SELECT provider, model, {_AGG} FROM usage {where} AND cache_hit = 0 AND status < 400 "
            "GROUP BY provider, model ORDER BY requests DESC"
        ).fetchall()
        failures = _conn.execute(
            f"SELECT COUNT(*) AS n FROM usage WHERE {_LLM_ENDPOINTS} AND status >= 500"
        ).fetchone()
        cancelled = _conn.execute(
            f"SELECT COUNT(*) AS n FROM usage WHERE {_LLM_ENDPOINTS} AND status = 499"
        ).fetchone()
    return {
        "total": _with_hit_rate(total),
        "failed_requests": failures["n"],
        "client_cancelled_streams": cancelled["n"],
        "by_key": [_with_hit_rate(r) for r in by_key],
        "by_provider_model": [dict(r) for r in by_model],
    }