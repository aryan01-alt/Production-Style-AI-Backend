import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()
os.environ["DB_PATH"] = _tmp_db.name
os.environ["ADMIN_TOKEN"] = "test-admin-token"
os.environ["GEMINI_API_KEY"] = "test-gemini-key"

from fastapi.testclient import TestClient
from app import db
from app.main import app

client = TestClient(app)


def test_health_endpoint():
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}


def test_chat_rejects_missing_or_invalid_api_key():
    res_missing = client.post("/v1/chat", json={"prompt": "hi"})
    assert res_missing.status_code == 401

    res_invalid = client.post(
        "/v1/chat",
        headers={"X-API-Key": "gw_invalid_key"},
        json={"prompt": "hi"},
    )
    assert res_invalid.status_code == 401


@patch("app.main.generate", new_callable=AsyncMock)
def test_chat_caching_rate_limit_and_admin_usage(mock_generate):
    fake_result = SimpleNamespace(
        text="Hello!",
        provider="gemini",
        model="gemini-3.5-flash-lite",
        input_tokens=10,
        output_tokens=5,
    )
    mock_generate.return_value = (fake_result, [])

    raw_key = db.create_key("pytest-client", rate_limit_per_min=2)

    r1 = client.post("/v1/chat", headers={"X-API-Key": raw_key}, json={"prompt": "ping"})
    assert r1.status_code == 200
    assert r1.json()["cached"] is False
    assert mock_generate.call_count == 1

    r2 = client.post("/v1/chat", headers={"X-API-Key": raw_key}, json={"prompt": "ping"})
    assert r2.status_code == 200
    assert r2.json()["cached"] is True
    assert r2.json()["cost_usd"] == 0.0
    assert mock_generate.call_count == 1

    r3 = client.post("/v1/chat", headers={"X-API-Key": raw_key}, json={"prompt": "ping"})
    assert r3.status_code == 429

    usage = client.get("/admin/usage", headers={"X-Admin-Token": "test-admin-token"})
    assert usage.status_code == 200
    keys = {k["key_name"]: k for k in usage.json()["by_key"]}
    assert "pytest-client" in keys
    assert keys["pytest-client"]["cache_hits"] == 1
