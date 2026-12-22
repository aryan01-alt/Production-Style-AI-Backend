import asyncio
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

from app import db
from app.main import _demo_may_call, _limited, _TooLarge


def _multipart(name="notes.txt", size=200):
    return {"file": (name, b"x" * size, "text/plain")}


# ----------------------------------------------------------------- issuing keys
def test_demo_keys_are_off_by_default(client, clean_demo_state):
    assert client.post("/demo/key").status_code == 404


def test_issuing_a_demo_key(client, demo_on):
    r = client.post("/demo/key")
    assert r.status_code == 200
    body = r.json()
    assert body["api_key"].startswith("gw_") and body["role"] == "demo"
    assert body["rate_limit_per_min"] == 10 and body["max_requests"] == 100
    assert 23.9 * 3600 < body["expires_at"] - time.time() <= 24 * 3600
    assert "delete documents" in body["cannot"] and "ask questions" in body["can"]

    me = client.get("/me", headers={"X-API-Key": body["api_key"]}).json()
    assert me["role"] == "demo" and me["requests_used"] == 0
    assert me["upload"] == {"allowed": True, "max_bytes": 2_000_000, "remaining": 3}


def test_only_a_hash_of_the_key_and_of_the_visitor_is_stored(client, demo_on):
    raw = client.post("/demo/key").json()["api_key"]
    with db._lock:
        dump = " ".join(str(tuple(r)) for r in db._conn.execute("SELECT * FROM api_keys WHERE role = 'demo'"))
    assert raw not in dump and "testclient" not in dump


def test_two_keys_per_visitor_per_day_then_429(client, demo_on):
    assert client.post("/demo/key").status_code == 200
    assert client.post("/demo/key").status_code == 200
    third = client.post("/demo/key")
    assert third.status_code == 429
    assert int(third.headers["retry-after"]) > 3600  # about a day
    assert "already created 2" in third.json()["detail"]


def test_visitors_are_told_apart_by_cloudflare_header_only_when_trusted(client, demo_on, monkeypatch):
    # Not trusted: the header is ignored, so everyone looks like the same visitor.
    for _ in range(2):
        client.post("/demo/key", headers={"cf-connecting-ip": "203.0.113.7"})
    assert client.post("/demo/key", headers={"cf-connecting-ip": "203.0.113.8"}).status_code == 429

    # Trusted (gateway reachable only through Cloudflare): each address has its own allowance.
    monkeypatch.setattr(demo_on, "trust_cloudflare_headers", True)
    assert client.post("/demo/key", headers={"cf-connecting-ip": "203.0.113.9"}).status_code == 200
    assert client.post("/demo/key", headers={"cf-connecting-ip": "203.0.113.10"}).status_code == 200


def test_ipv6_addresses_in_the_same_64_share_one_allowance(client, demo_on, monkeypatch):
    monkeypatch.setattr(demo_on, "trust_cloudflare_headers", True)
    post = lambda ip: client.post("/demo/key", headers={"cf-connecting-ip": ip}).status_code
    assert post("2001:db8:1:1::1") == 200
    assert post("2001:db8:1:1::2") == 200
    assert post("2001:db8:1:1:ffff::9") == 429       # same /64
    assert post("2001:db8:1:2::1") == 200            # a different /64


def test_server_wide_daily_cap(client, demo_on, monkeypatch):
    monkeypatch.setattr(demo_on, "demo_keys_daily_cap", 1)
    assert client.post("/demo/key").status_code == 200
    busy = client.post("/demo/key")
    assert busy.status_code == 503 and busy.headers["retry-after"] == "3600"


def test_long_expired_demo_keys_are_cleaned_up(client, demo_on):
    old = db.create_key("old-" + uuid.uuid4().hex[:6], 10, role="demo", expires_at=time.time() - 8 * 86400)
    client.post("/demo/key")
    assert client.get("/me", headers={"X-API-Key": old}).status_code == 401


# ----------------------------------------------------------------- key lifetime and caps
def test_an_expired_key_is_refused_with_a_clear_message(client, make_key):
    raw = db.create_key("exp-" + uuid.uuid4().hex[:6], 10, role="demo", expires_at=time.time() - 5)
    r = client.get("/rag/documents", headers={"X-API-Key": raw})
    assert r.status_code == 401 and "expired" in r.json()["detail"]


def test_total_request_cap(client, upstream):
    raw = db.create_key("cap-" + uuid.uuid4().hex[:6], 1000, role="demo", max_requests=3)
    h = {"X-API-Key": raw}
    assert [client.get("/rag/documents", headers=h).status_code for _ in range(3)] == [200, 200, 200]
    over = client.get("/rag/documents", headers=h)
    assert over.status_code == 403 and "used all of its requests" in over.json()["detail"]


def test_demo_rate_limit_per_minute(client, upstream):
    raw = db.create_key("rpm-" + uuid.uuid4().hex[:6], 2, role="demo")
    h = {"X-API-Key": raw}
    assert [client.get("/rag/documents", headers=h).status_code for _ in range(3)] == [200, 200, 429]


def test_polling_a_job_uses_neither_the_rate_limit_nor_the_request_cap(client, upstream):
    raw = db.create_key("poll-" + uuid.uuid4().hex[:6], 2, role="demo", max_requests=3)
    h = {"X-API-Key": raw}
    assert all(client.get("/rag/jobs/job1", headers=h).status_code == 200 for _ in range(15))
    assert [client.post("/rag/ask", json={"question": "hello there"}, headers=h).status_code for _ in range(2)] == [200, 200]
    assert client.get("/me", headers=h).json()["requests_used"] == 2


# ----------------------------------------------------------------- what a demo key may do
def test_demo_key_permissions(client, demo_headers, upstream):
    ok = [
        ("GET", "/rag/health", None), ("GET", "/rag/documents", None), ("GET", "/rag/jobs/abc_123", None),
        ("POST", "/rag/ask", {"question": "what is this"}), ("POST", "/rag/ask/stream", {"question": "what is this"}),
        ("POST", "/rag/search/compare", {"question": "what is this"}),
    ]
    for method, path, body in ok:
        assert client.request(method, path, json=body, headers=demo_headers).status_code == 200, (method, path)

    refused = [
        ("DELETE", "/rag/documents/ieee%20paper.pdf"), ("GET", "/rag/documents/ieee"), ("POST", "/rag/documents"),
        ("GET", "/rag/openapi.json"), ("GET", "/rag/jobs/a/b"),
    ]
    for method, path in refused:
        r = client.request(method, path, headers=demo_headers)
        assert r.status_code == 403, (method, path, r.status_code)
    assert "cannot delete" in client.delete("/rag/documents/x", headers=demo_headers).json()["detail"]


def test_demo_key_cannot_use_the_raw_llm_endpoints(client, demo_headers):
    assert client.post("/v1/chat", json={"prompt": "free tokens please"}, headers=demo_headers).status_code == 403
    assert client.post("/v1/chat/stream", json={"prompt": "free tokens please"}, headers=demo_headers).status_code == 403
    assert client.get("/me", headers=demo_headers).json()["requests_used"] == 0  # refused calls are not counted


def test_a_full_key_can_still_delete_and_call_everything(client, headers, upstream):
    assert client.delete("/rag/documents/some.pdf", headers=headers).status_code == 200
    assert upstream[-1]["method"] == "DELETE"


def test_the_role_header_is_set_for_demo_keys_and_cannot_be_forged(client, demo_headers, headers, upstream):
    client.get("/rag/documents", headers={**demo_headers, "x-key-role": "full"})
    assert upstream[-1]["headers"]["x-key-role"] == "demo"
    client.get("/rag/documents", headers={**headers, "x-key-role": "demo"})
    assert "x-key-role" not in upstream[-1]["headers"]  # stripped for full keys too


def test_api_key_is_not_forwarded_to_the_rag_backend(client, demo_headers, upstream):
    client.get("/rag/documents", headers=demo_headers)
    assert "x-api-key" not in upstream[-1]["headers"]


# ----------------------------------------------------------------- demo uploads
def test_small_demo_upload_is_forwarded(client, demo_headers, upstream):
    r = client.post("/rag/upload", files=_multipart(), headers=demo_headers)
    assert r.status_code == 202 and r.json()["job_id"] == "job1"
    assert upstream[-1]["path"] == "/upload" and upstream[-1]["headers"]["x-key-role"] == "demo"


def test_oversized_demo_upload_is_rejected_before_forwarding(client, demo_headers, upstream, demo_on, monkeypatch):
    monkeypatch.setattr(demo_on, "demo_max_upload_bytes", 1000)
    before = len(upstream)
    r = client.post("/rag/upload", files=_multipart(size=20_000), headers=demo_headers)
    assert r.status_code == 413 and len(upstream) == before


def test_demo_upload_without_a_declared_size_is_refused(client, demo_headers, upstream):
    r = client.post("/rag/upload", content=iter([b"abc", b"def"]), headers={**demo_headers, "content-type": "text/plain"})
    assert r.status_code == 411


def test_the_byte_limiter_stops_an_upload_that_outgrows_its_header():
    async def chunks():
        for _ in range(5):
            yield b"x" * 400

    async def drain(limit):
        return [c async for c in _limited(chunks(), limit)]

    assert len(asyncio.run(drain(2000))) == 5
    try:
        asyncio.run(drain(1000))
        raise AssertionError("expected the limiter to stop the upload")
    except _TooLarge:
        pass


def test_upload_count_per_key(client, demo_headers, upstream, demo_on, monkeypatch):
    monkeypatch.setattr(demo_on, "demo_uploads_per_key", 2)
    codes = [client.post("/rag/upload", files=_multipart(f"f{i}.txt"), headers=demo_headers).status_code for i in range(3)]
    assert codes == [202, 202, 403]


def test_server_wide_daily_upload_cap(client, demo_on, upstream, monkeypatch):
    monkeypatch.setattr(demo_on, "demo_upload_daily_cap", 1)
    keys = [{"X-API-Key": client.post("/demo/key", headers={"cf-connecting-ip": f"198.51.100.{i}"}).json()["api_key"]} for i in (1, 1)]
    assert client.post("/rag/upload", files=_multipart("a.txt"), headers=keys[0]).status_code == 202
    second = client.post("/rag/upload", files=_multipart("b.txt"), headers=keys[1])
    assert second.status_code == 429 and "today's upload limit" in second.json()["detail"]


def test_uploads_can_be_switched_off_for_demo_keys(client, demo_on, monkeypatch, upstream):
    monkeypatch.setattr(demo_on, "demo_allow_upload", False)
    issued = client.post("/demo/key").json()
    h = {"X-API-Key": issued["api_key"]}
    assert "upload documents" in issued["cannot"]
    assert client.post("/rag/upload", files=_multipart(), headers=h).status_code == 403
    assert client.get("/me", headers=h).json()["upload"]["allowed"] is False


# ----------------------------------------------------------------- admin and migration
def test_admin_can_create_a_demo_key_with_expiry_and_cap(client, admin_headers):
    name = "adm-" + uuid.uuid4().hex[:6]
    r = client.post("/admin/keys", json={"name": name, "role": "demo", "expires_in_hours": 1, "max_requests": 5}, headers=admin_headers)
    assert r.status_code == 200 and r.json()["role"] == "demo"
    me = client.get("/me", headers={"X-API-Key": r.json()["api_key"]}).json()
    assert me["role"] == "demo" and me["max_requests"] == 5 and me["expires_at"] > time.time()
    assert client.post("/admin/keys", json={"name": name, "role": "boss"}, headers=admin_headers).status_code == 422


def test_whoami_needs_a_key_and_is_not_counted(client, make_key):
    assert client.get("/me").status_code == 401
    raw = db.create_key("who-" + uuid.uuid4().hex[:6], 5, role="demo", max_requests=2)
    for _ in range(5):
        assert client.get("/me", headers={"X-API-Key": raw}).status_code == 200


def test_existing_database_is_migrated_and_old_keys_stay_full_access(tmp_path):
    old = tmp_path / "old.db"
    con = sqlite3.connect(old)
    con.executescript("""
        CREATE TABLE api_keys (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL, key_hash TEXT UNIQUE NOT NULL,
            rate_limit_per_min INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL);
        CREATE TABLE usage (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, key_name TEXT NOT NULL, endpoint TEXT NOT NULL,
            provider TEXT, model TEXT, input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
            cost_usd REAL NOT NULL DEFAULT 0, saved_usd REAL NOT NULL DEFAULT 0, latency_ms REAL NOT NULL DEFAULT 0,
            cache_hit INTEGER NOT NULL DEFAULT 0, status INTEGER NOT NULL);
        INSERT INTO api_keys (name, key_hash, rate_limit_per_min, created_at)
            VALUES ('legacy', '%s', 30, 1.0);
    """ % __import__("hashlib").sha256(b"gw_legacy").hexdigest())
    con.commit()
    con.close()

    root = Path(__file__).resolve().parent.parent
    code = ("from app import db; r = db.get_key('gw_legacy'); "
            "print(r['role'], r['expires_at'], r['max_requests'], r['requests_used']); "
            "print(sorted(c for c in db._columns('api_keys')))")
    env = {**os.environ, "DB_PATH": str(old), "ADMIN_TOKEN": "x"}
    out = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True, check=True).stdout.splitlines()
    assert out[0] == "full None None 0"
    assert {"role", "expires_at", "max_requests", "requests_used", "created_ip_hash"} <= set(eval(out[1]))


def test_path_tricks_are_never_allowed_for_demo_keys():
    # The HTTP client tidies "../" away before sending, so check the matcher itself as well.
    for tricky in ["jobs/../documents", "jobs/..%2Fdocuments", "jobs/a/../../documents/x", "documents/../x",
                   "ask/../documents", "ask/", "ask ", "//ask", "jobs/", "jobs/abc def"]:
        assert not _demo_may_call("GET", tricky), tricky
        assert not _demo_may_call("POST", tricky), tricky
    assert _demo_may_call("GET", "jobs/abc-123_X")
