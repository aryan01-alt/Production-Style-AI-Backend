import uuid

from app import providers
from app.llm import AllProvidersFailed


def fake_generate(calls):
    async def generate(prompt, system, json_mode, temperature):
        calls.append(prompt)
        result = providers.LLMResult("hello", "gemini", "gemini-3.5-flash-lite", 1000, 200)
        return result, []

    return generate


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_chat_requires_a_valid_api_key(client):
    assert client.post("/v1/chat", json={"prompt": "hi"}).status_code == 401
    bad = client.post("/v1/chat", json={"prompt": "hi"}, headers={"X-API-Key": "gw_wrong"})
    assert bad.status_code == 401


def test_second_identical_request_comes_from_the_cache(client, headers, monkeypatch):
    calls = []
    monkeypatch.setattr("app.main.generate", fake_generate(calls))
    body = {"prompt": "cache-" + uuid.uuid4().hex}

    first = client.post("/v1/chat", json=body, headers=headers).json()
    second = client.post("/v1/chat", json=body, headers=headers).json()

    assert first["cached"] is False and first["cost_usd"] > 0
    assert second["cached"] is True and second["cost_usd"] == 0
    assert len(calls) == 1


def test_use_cache_false_always_calls_the_provider(client, headers, monkeypatch):
    calls = []
    monkeypatch.setattr("app.main.generate", fake_generate(calls))
    body = {"prompt": "nocache-" + uuid.uuid4().hex, "use_cache": False}
    client.post("/v1/chat", json=body, headers=headers)
    client.post("/v1/chat", json=body, headers=headers)
    assert len(calls) == 2


def test_rate_limit_blocks_after_the_allowed_requests(client, make_key, monkeypatch):
    monkeypatch.setattr("app.main.generate", fake_generate([]))
    headers = {"X-API-Key": make_key(rpm=3)}
    statuses = [
        client.post("/v1/chat", json={"prompt": f"rl-{i}-{uuid.uuid4().hex}"}, headers=headers).status_code
        for i in range(5)
    ]
    assert statuses == [200, 200, 200, 429, 429]
    blocked = client.post("/v1/chat", json={"prompt": "rl-x"}, headers=headers)
    assert int(blocked.headers["retry-after"]) >= 1


def test_all_providers_failing_returns_502(client, headers, monkeypatch):
    async def failing(*args, **kwargs):
        raise AllProvidersFailed(["gemini: quota", "groq: down"])

    monkeypatch.setattr("app.main.generate", failing)
    r = client.post("/v1/chat", json={"prompt": "fail-" + uuid.uuid4().hex}, headers=headers)
    assert r.status_code == 502


def test_usage_report_needs_the_admin_token_and_counts_requests(client, headers, admin_headers, monkeypatch):
    monkeypatch.setattr("app.main.generate", fake_generate([]))
    client.post("/v1/chat", json={"prompt": "usage-" + uuid.uuid4().hex}, headers=headers)

    assert client.get("/admin/usage").status_code == 401
    assert client.get("/admin/usage", headers={"X-Admin-Token": "wrong"}).status_code == 401

    report = client.get("/admin/usage", headers=admin_headers).json()
    assert report["total"]["requests"] >= 1
    assert "by_key" in report and "by_provider_model" in report


def test_rag_proxy_returns_502_when_the_backend_is_down(client, headers):
    # RAG_BACKEND_URL points at a closed port, and this also proves the app startup ran.
    assert client.get("/rag/health", headers=headers).status_code == 502
