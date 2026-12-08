import hashlib
import sqlite3
import pytest
from fastapi.testclient import TestClient
from app.main import app
from app import config


@pytest.fixture()
def isolated_gateway(tmp_path, monkeypatch):
    """Creates a fresh SQLite DB and seeds an active test API key with rpm=2."""
    db_file = tmp_path / "test_gateway.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    if hasattr(config, "settings"):
        monkeypatch.setattr(config.settings, "db_path", str(db_file), raising=False)

    raw_key = "gw_test_key_12345"
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()

    with TestClient(app) as client:
        conn = sqlite3.connect(db_file)
        conn.execute(
            """
            INSERT INTO api_keys (name, key_hash, rpm_limit, is_active)
            VALUES (?, ?, ?, 1)
            """,
            ("pytest-client", key_hash, 2),
        )
        conn.commit()
        conn.close()
        yield client, raw_key, db_file


# --- 1. API Key Authentication Tests ---

def test_missing_or_invalid_api_key_rejected(isolated_gateway):
    client, _, _ = isolated_gateway

    r_missing = client.post("/v1/chat", json={"prompt": "Hello"})
    assert r_missing.status_code in (401, 403)

    r_invalid = client.post(
        "/v1/chat",
        headers={"X-API-Key": "gw_wrong_key"},
        json={"prompt": "Hello"},
    )
    assert r_invalid.status_code in (401, 403)


# --- 2. Semantic/Exact Caching & Usage Logging Tests ---

def test_chat_caches_repeated_prompt_and_logs_usage(isolated_gateway, monkeypatch):
    client, raw_key, db_file = isolated_gateway
    provider_calls = {"count": 0}

    async def fake_primary_provider(*args, **kwargs):
        provider_calls["count"] += 1
        return {
            "text": "Cached gateway response",
            "provider": "gemini",
            "model": "gemini-2.5-flash",
            "input_tokens": 12,
            "output_tokens": 8,
        }

    # Patch provider router/caller in app.main or app.providers
    from app import main as gateway_main
    for attr in ("call_with_fallback", "generate_chat_response", "route_chat"):
        if hasattr(gateway_main, attr):
            monkeypatch.setattr(gateway_main, attr, fake_primary_provider)

    headers = {"X-API-Key": raw_key}
    payload = {"prompt": "What is hybrid RAG?"}

    r1 = client.post("/v1/chat", headers=headers, json=payload)
    assert r1.status_code == 200
    assert provider_calls["count"] == 1

    # Second identical request hits cache without calling upstream provider again
    r2 = client.post("/v1/chat", headers=headers, json=payload)
    assert r2.status_code == 200
    assert provider_calls["count"] == 1

    # Verify usage rows recorded in SQLite
    conn = sqlite3.connect(db_file)
    row_count = conn.execute("SELECT COUNT(*) FROM usage_logs").fetchone()[0]
    conn.close()
    assert row_count >= 2


# --- 3. RPM Rate Limiting Tests ---

def test_rpm_rate_limiter_blocks_exceeding_requests(isolated_gateway, monkeypatch):
    client, raw_key, _ = isolated_gateway

    async def fake_ok(*args, **kwargs):
        return {
            "text": "ok",
            "provider": "gemini",
            "model": "gemini-2.5-flash",
            "input_tokens": 5,
            "output_tokens": 5,
        }

    from app import main as gateway_main
    for attr in ("call_with_fallback", "generate_chat_response", "route_chat"):
        if hasattr(gateway_main, attr):
            monkeypatch.setattr(gateway_main, attr, fake_ok)

    headers = {"X-API-Key": raw_key}

    # Key seeded with rpm_limit = 2 -> 1st and 2nd succeed, 3rd returns 429
    assert client.post("/v1/chat", headers=headers, json={"prompt": "q1"}).status_code == 200
    assert client.post("/v1/chat", headers=headers, json={"prompt": "q2"}).status_code == 200
    r3 = client.post("/v1/chat", headers=headers, json={"prompt": "q3"})
    assert r3.status_code == 429


# --- 4. Multi-Provider Fallback Test (Gemini -> Groq) ---

def test_provider_fallback_switches_to_groq_when_gemini_fails(monkeypatch):
    from app import providers

    async def failing_gemini(*args, **kwargs):
        raise RuntimeError("Gemini 503 Service Unavailable")

    async def working_groq(*args, **kwargs):
        return {
            "text": "Fallback response from Groq",
            "provider": "groq",
            "model": "llama-3.3-70b-versatile",
            "input_tokens": 10,
            "output_tokens": 6,
        }

    if hasattr(providers, "call_gemini"):
        monkeypatch.setattr(providers, "call_gemini", failing_gemini)
    if hasattr(providers, "call_groq"):
        monkeypatch.setattr(providers, "call_groq", working_groq)

    import asyncio
    if hasattr(providers, "call_with_fallback"):
        res = asyncio.run(providers.call_with_fallback("Test fallback"))
        assert res["provider"] == "groq"
        assert "Fallback response" in res["text"]