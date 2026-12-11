import json
import os
import tempfile
import uuid
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "gateway_test.db"))
import pytest
from fastapi.testclient import TestClient
from app import db, providers
from app.config import settings
from app.main import app


def parse_sse(body: str):
    events = []
    for block in body.strip().split("\n\n"):
        name = data = None
        for line in block.split("\n"):
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        events.append((name, data))
    return events


def make_streamer(pieces, fail_after=None, fail_at_start=False, tokens=(10, 5)):
    async def streamer(prompt, system, temperature, usage):
        if fail_at_start:
            raise providers.ProviderError("HTTP 429 quota")
        for i, piece in enumerate(pieces):
            if fail_after is not None and i == fail_after:
                raise providers.ProviderError("connection reset")
            yield piece
        usage["input_tokens"], usage["output_tokens"] = tokens

    return streamer


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(settings, "provider_order", "gemini,groq")
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def headers():
    return {"X-API-Key": db.create_key("stream-" + uuid.uuid4().hex[:8], 1000)}


def test_stream_requires_key(client):
    assert client.post("/v1/chat/stream", json={"prompt": "hi"}).status_code == 401


def test_stream_tokens_then_done(client, headers, monkeypatch):
    monkeypatch.setitem(providers.STREAMERS, "gemini", make_streamer(["Hel", "lo ", "world"]))
    r = client.post("/v1/chat/stream", json={"prompt": "p-" + uuid.uuid4().hex}, headers=headers)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(r.text)
    assert events[0][0] == "meta" and events[0][1]["provider"] == "gemini"
    assert "".join(d["text"] for n, d in events if n == "token") == "Hello world"
    name, done = events[-1]
    assert name == "done" and done["input_tokens"] == 10 and done["output_tokens"] == 5
    assert done["cached"] is False and done["ttft_ms"] > 0 and done["tokens_estimated"] is False


def test_fallback_before_first_token(client, headers, monkeypatch):
    monkeypatch.setitem(providers.STREAMERS, "gemini", make_streamer([], fail_at_start=True))
    monkeypatch.setitem(providers.STREAMERS, "groq", make_streamer(["from groq"]))
    r = client.post("/v1/chat/stream", json={"prompt": "p-" + uuid.uuid4().hex}, headers=headers)
    events = parse_sse(r.text)
    assert events[0][1]["provider"] == "groq" and events[0][1]["fallback_errors"]
    assert events[-1][0] == "done"


def test_failure_mid_stream_sends_error_event(client, headers, monkeypatch):
    monkeypatch.setitem(providers.STREAMERS, "gemini", make_streamer(["a", "b", "c"], fail_after=2))
    r = client.post("/v1/chat/stream", json={"prompt": "p-" + uuid.uuid4().hex}, headers=headers)
    names = [n for n, _ in parse_sse(r.text)]
    assert names[-1] == "error" and "done" not in names and "token" in names


def test_all_providers_failing_returns_502(client, headers, monkeypatch):
    monkeypatch.setitem(providers.STREAMERS, "gemini", make_streamer([], fail_at_start=True))
    monkeypatch.setitem(providers.STREAMERS, "groq", make_streamer([], fail_at_start=True))
    r = client.post("/v1/chat/stream", json={"prompt": "p-" + uuid.uuid4().hex}, headers=headers)
    assert r.status_code == 502


def test_second_identical_request_is_served_from_cache(client, headers, monkeypatch):
    calls = {"n": 0}
    base = make_streamer(["cached ", "text"])
    async def counting(*a, **k):
        calls["n"] += 1
        async for piece in base(*a, **k):
            yield piece
    monkeypatch.setitem(providers.STREAMERS, "gemini", counting)
    body = {"prompt": "p-" + uuid.uuid4().hex}
    client.post("/v1/chat/stream", json=body, headers=headers)
    r = client.post("/v1/chat/stream", json=body, headers=headers)
    events = parse_sse(r.text)
    assert calls["n"] == 1
    assert events[0][1]["cached"] is True and events[-1][1]["cost_usd"] == 0.0
    assert "".join(d["text"] for n, d in events if n == "token") == "cached text"


def test_usage_report_counts_streams(client, headers, monkeypatch):
    monkeypatch.setitem(providers.STREAMERS, "gemini", make_streamer(["x"]))
    client.post("/v1/chat/stream", json={"prompt": "p-" + uuid.uuid4().hex}, headers=headers)
    report = client.get("/admin/usage", headers={"X-Admin-Token": settings.admin_token}).json()
    assert report["total"]["requests"] >= 1 and report["total"]["avg_ttft_ms"] > 0


def test_admin_can_create_a_key_that_works(client):
    admin = {"X-Admin-Token": settings.admin_token}
    name = "made-" + uuid.uuid4().hex[:8]
    r = client.post("/admin/keys", json={"name": name, "rate_limit_per_min": 5}, headers=admin)
    assert r.status_code == 200 and r.json()["api_key"].startswith("gw_")
    assert client.post("/admin/keys", json={"name": name}, headers=admin).status_code == 409
    assert client.post("/admin/keys", json={"name": "x"}).status_code == 401
    assert client.post("/v1/chat", json={"prompt": "hi"}, headers={"X-API-Key": r.json()["api_key"]}).status_code != 401