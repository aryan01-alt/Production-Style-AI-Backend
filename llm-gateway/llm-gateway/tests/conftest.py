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
