"""SQLite storage: hashed API keys (with roles and limits) and a usage log (one row per request)."""
import hashlib
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from app.config import BASE_DIR, settings
DB_FILE = Path(settings.db_path)
if not DB_FILE.is_absolute():
    DB_FILE = BASE_DIR / DB_FILE
DB_FILE.parent.mkdir(parents=True, exist_ok=True)
_lock = threading.Lock()
_conn = sqlite3.connect(DB_FILE, check_same_thread=False)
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
_MIGRATIONS = [
    ("usage", "ttft_ms", "REAL NOT NULL DEFAULT 0"),
    ("api_keys", "role", "TEXT NOT NULL DEFAULT 'full'"),        
    ("api_keys", "expires_at", "REAL"),                         
    ("api_keys", "max_requests", "INTEGER"),                     
    ("api_keys", "requests_used", "INTEGER NOT NULL DEFAULT 0"),
    ("api_keys", "created_ip_hash", "TEXT"),                    
]
def _columns(table: str) -> set[str]:
    return {row["name"] for row in _conn.execute(f"PRAGMA table_info({table})")}
for _table, _column, _ddl in _MIGRATIONS:
    if _column not in _columns(_table):
        _conn.execute(f"ALTER TABLE {_table} ADD COLUMN {_column} {_ddl}")
_conn.execute("CREATE INDEX IF NOT EXISTS idx_keys_ip ON api_keys (created_ip_hash, created_at)")
_conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_key ON usage (key_name, endpoint)")
_conn.commit()
def _hash(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode()).hexdigest()
def create_key(
    name: str,
    rate_limit_per_min: int,
    role: str = "full",
    expires_at: float | None = None,
    max_requests: int | None = None,
    ip_hash: str | None = None,
) -> str:
    """Create a key and return the RAW value. It is shown once and never stored."""
    raw = "gw_" + secrets.token_urlsafe(32)
    with _lock:
        _conn.execute(
            """INSERT INTO api_keys (name, key_hash, rate_limit_per_min, created_at, role, expires_at,
               max_requests, created_ip_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (name, _hash(raw), rate_limit_per_min, time.time(), role, expires_at, max_requests, ip_hash),
        )
        _conn.commit()
    return raw
def get_key(raw_key: str):
    with _lock:
        return _conn.execute(
            """SELECT id, name, rate_limit_per_min, active, role, expires_at, max_requests, requests_used
               FROM api_keys WHERE key_hash = ?""",
            (_hash(raw_key),),
        ).fetchone()
def consume_request(key_id: int) -> bool:
    """Count one request against a key's total cap. False means the cap is used up."""
    with _lock:
        cur = _conn.execute(
            "UPDATE api_keys SET requests_used = requests_used + 1 "
            "WHERE id = ? AND (max_requests IS NULL OR requests_used < max_requests)",
            (key_id,),
        )
        _conn.commit()
        return cur.rowcount == 1
def count_demo_keys_since(since: float, ip_hash: str | None = None) -> tuple[int, float | None]:
    """How many demo keys were created after `since` (optionally by one visitor), and the oldest one's time."""
    sql = "SELECT COUNT(*) AS n, MIN(created_at) AS oldest FROM api_keys WHERE role = 'demo' AND created_at > ?"
    args: list = [since]
    if ip_hash is not None:
        sql += " AND created_ip_hash = ?"
        args.append(ip_hash)
    with _lock:
        row = _conn.execute(sql, args).fetchone()
    return row["n"], row["oldest"]
def purge_expired_demo_keys(expired_before: float) -> None:
    with _lock:
        _conn.execute("DELETE FROM api_keys WHERE role = 'demo' AND expires_at IS NOT NULL AND expires_at < ?", (expired_before,))
        _conn.commit()
def count_key_uploads(key_name: str) -> int:
    with _lock:
        row = _conn.execute(
            "SELECT COUNT(*) AS n FROM usage WHERE key_name = ? AND endpoint = '/rag/upload' AND status < 400",
            (key_name,),
        ).fetchone()
    return row["n"]
def count_demo_uploads_since(since: float) -> int:
    with _lock:
        row = _conn.execute(
            """SELECT COUNT(*) AS n FROM usage u JOIN api_keys k ON k.name = u.key_name
               WHERE k.role = 'demo' AND u.endpoint = '/rag/upload' AND u.status < 400 AND u.ts > ?""",
            (since,),
        ).fetchone()
    return row["n"]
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
        total = _conn.execute(f"SELECT {_AGG} FROM usage {where}").fetchone()  # nosec B608
        by_key = _conn.execute(
            f"SELECT key_name, {_AGG} FROM usage {where} GROUP BY key_name ORDER BY cost_usd DESC"  # nosec B608
        ).fetchall()
        by_model = _conn.execute(
            f"SELECT provider, model, {_AGG} FROM usage {where} AND cache_hit = 0 AND status < 400 "  # nosec B608
            "GROUP BY provider, model ORDER BY requests DESC"
        ).fetchall()
        failures = _conn.execute(
            f"SELECT COUNT(*) AS n FROM usage WHERE {_LLM_ENDPOINTS} AND status >= 500"  # nosec B608
        ).fetchone()
        cancelled = _conn.execute(
            f"SELECT COUNT(*) AS n FROM usage WHERE {_LLM_ENDPOINTS} AND status = 499"  # nosec B608
        ).fetchone()
    return {
        "total": _with_hit_rate(total),
        "failed_requests": failures["n"],
        "client_cancelled_streams": cancelled["n"],
        "by_key": [_with_hit_rate(r) for r in by_key],
        "by_provider_model": [dict(r) for r in by_model],
    }