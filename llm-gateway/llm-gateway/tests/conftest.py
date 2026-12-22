"""Shared test setup.

This file is loaded before any test module is imported, so the app's import-time
settings and database always point at a throwaway location, whatever order pytest
collects the test files in and whatever is in your real .env file.
"""
import os
import tempfile
import uuid

_TMP = tempfile.mkdtemp(prefix="gateway-tests-")
os.environ["DB_PATH"] = os.path.join(_TMP, "gateway_test.db")
os.environ["ADMIN_TOKEN"] = "test-admin-token"
os.environ["PROVIDER_ORDER"] = "gemini,groq"
os.environ["RAG_BACKEND_URL"] = "http://127.0.0.1:9"  # nothing listens here
os.environ["GEMINI_API_KEY"] = ""  # tests must never use real provider keys
os.environ["GROQ_API_KEY"] = ""

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture(autouse=True)
def clean_state():
    """Start every test with an empty cache and empty rate-limit counters."""
    from app import main, security

    main.cache._data.clear()
    security._hits.clear()
    yield


@pytest.fixture()
def client():
    from app.main import app

    with TestClient(app) as c:  # `with` runs the app's startup, which /rag/* needs
        yield c


@pytest.fixture()
def admin_headers():
    return {"X-Admin-Token": os.environ["ADMIN_TOKEN"]}


@pytest.fixture()
def make_key():
    from app import db

    def _make(rpm: int = 1000) -> str:
        return db.create_key("t-" + uuid.uuid4().hex[:10], rpm)

    return _make


@pytest.fixture()
def headers(make_key):
    return {"X-API-Key": make_key()}


# ---------------------------------------------------------------------------
# Helpers for the demo-key and permission tests
# ---------------------------------------------------------------------------
import httpx  # noqa: E402


@pytest.fixture()
def clean_demo_state():
    """Remove demo keys and upload history so per-visitor and per-day limits start from zero."""
    from app import db

    def wipe():
        with db._lock:
            db._conn.execute("DELETE FROM api_keys WHERE role = 'demo'")
            db._conn.execute("DELETE FROM usage WHERE endpoint = '/rag/upload'")
            db._conn.commit()

    wipe()
    yield
    wipe()


@pytest.fixture()
def demo_on(monkeypatch, clean_demo_state):
    """Turn self-serve demo keys on, with the default limits."""
    from app.config import settings

    monkeypatch.setattr(settings, "demo_keys_enabled", True)
    monkeypatch.setattr(settings, "trust_cloudflare_headers", False)
    return settings


class _Body(httpx.AsyncByteStream):
    """A response body that can be streamed, like a real server's."""

    def __init__(self, data: bytes):
        self._data = data

    async def __aiter__(self):
        yield self._data


def _json_response(status: int, payload: dict) -> httpx.Response:
    import json as _json

    return httpx.Response(status, headers={"content-type": "application/json"}, stream=_Body(_json.dumps(payload).encode()))


@pytest.fixture()
def upstream(client):
    """Replace the RAG backend with a recorder, so permission tests can see what would be forwarded."""
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        calls.append({"method": request.method, "path": request.url.path, "headers": dict(request.headers), "body": body})
        if request.url.path == "/upload":
            return _json_response(202, {"job_id": "job1", "status": "queued"})
        return _json_response(200, {"ok": True})

    client.app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return calls


@pytest.fixture()
def demo_headers(demo_on, client):
    key = client.post("/demo/key").json()["api_key"]
    return {"X-API-Key": key}
