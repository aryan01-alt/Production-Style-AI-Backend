"""Embedding quota handling: pacing, retries, daily limits and the question cache.
A fake clock replaces time, so these tests do not really wait and the timings are exact."""
from types import SimpleNamespace
import httpx
import pytest
from fastapi.testclient import TestClient
from google.genai import errors as genai_errors
from app import jobs, rag_service as rs
from app.main import app
DAILY = "EmbedContentRequestsPerDayPerProjectPerModel-FreeTier"
MINUTE = "EmbedContentRequestsPerMinutePerProjectPerModel-FreeTier"
def api_error(code, retry_delay=None, quota_id=MINUTE):
    details = [{"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{"quotaId": quota_id}]}]
    if retry_delay:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry_delay})
    body = {"error": {"code": code, "message": "You exceeded your current quota", "status": "RESOURCE_EXHAUSTED", "details": details}}
    cls = genai_errors.ServerError if code >= 500 else genai_errors.ClientError
    return cls(code, httpx.Response(code, json=body))
class FakeClient:
    """Stands in for the Gemini client. `script` lists what each call does: an exception to raise, or None to succeed."""
    def __init__(self, script=(), repeat=None):
        self.script, self.repeat, self.calls = list(script), repeat, []
        self.models = self
    def embed_content(self, model, contents, config):
        self.calls.append((rs._now(), len(contents)))
        step = self.script.pop(0) if self.script else self.repeat
        if isinstance(step, Exception):
            raise step
        return SimpleNamespace(embeddings=[SimpleNamespace(values=[1.0, 1.0, 0.5]) for _ in contents])
@pytest.fixture()
def clock(monkeypatch):
    c = SimpleNamespace(t=1000.0, sleeps=[])
    monkeypatch.setattr(rs, "_now", lambda: c.t)
    monkeypatch.setattr(rs, "_sleep", lambda seconds: (c.sleeps.append(seconds), setattr(c, "t", c.t + seconds)))
    monkeypatch.setattr(rs, "_pacer", rs._Pacer())
    monkeypatch.setattr(rs.random, "uniform", lambda a, b: 1.0)  # no jitter, so delays are exact
    monkeypatch.setattr(rs, "_query_cache", rs.OrderedDict())
    for name, value in dict(embed_max_per_minute=0, embed_query_reserve=0, embed_max_retries=6, embed_batch_size=100,
                            embed_backoff_base_s=2.0, embed_backoff_max_s=60.0, embed_query_max_wait_s=20.0).items():
        monkeypatch.setattr(rs.settings, name, value)
    return c
def use(monkeypatch, fake):
    monkeypatch.setattr(rs, "client", fake)
    return fake
def embed(n=3, **kw):
    return rs.get_embeddings([f"text {i}" for i in range(n)], "RETRIEVAL_DOCUMENT", **kw)
def test_a_rate_limit_error_is_retried_after_the_wait_google_asks_for(clock, monkeypatch):
    fake = use(monkeypatch, FakeClient([api_error(429, "7s")]))
    assert len(embed(3)) == 3
    assert clock.sleeps == [7.0] and len(fake.calls) == 2
def test_the_wait_doubles_when_the_server_gives_no_hint(clock, monkeypatch):
    use(monkeypatch, FakeClient([api_error(429)] * 3))
    embed(2)
    assert clock.sleeps == [2.0, 4.0, 8.0]
def test_it_gives_up_after_the_allowed_retries_with_a_clear_error(clock, monkeypatch):
    monkeypatch.setattr(rs.settings, "embed_max_retries", 2)
    fake = use(monkeypatch, FakeClient(repeat=api_error(429)))
    with pytest.raises(rs.EmbeddingQuotaError) as info:
        embed(2)
    assert len(clock.sleeps) == 2 and len(fake.calls) == 3
    assert info.value.retry_after_s is not None
    assert "rate limiting this project" in str(info.value) and info.value.retry_after_s >= 30
def test_a_daily_quota_fails_at_once_instead_of_waiting(clock, monkeypatch):
    fake = use(monkeypatch, FakeClient(repeat=api_error(429, quota_id=DAILY)))
    with pytest.raises(rs.EmbeddingQuotaError) as info:
        embed(2)
    assert clock.sleeps == [] and len(fake.calls) == 1
    assert "today" in str(info.value) and "billing" in str(info.value)
@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_errors_that_waiting_cannot_fix_are_not_retried(clock, monkeypatch, code):
    fake = use(monkeypatch, FakeClient(repeat=api_error(code)))
    with pytest.raises(genai_errors.ClientError):
        embed(2)
    assert clock.sleeps == [] and len(fake.calls) == 1
def test_server_errors_are_retried_and_the_original_error_is_kept_if_they_persist(clock, monkeypatch):
    use(monkeypatch, FakeClient([api_error(503)]))
    assert len(embed(2)) == 2  # one 503, then success
    monkeypatch.setattr(rs.settings, "embed_max_retries", 2)
    clock.sleeps.clear()
    use(monkeypatch, FakeClient(repeat=api_error(503)))
    with pytest.raises(genai_errors.ServerError):
        embed(2)
    assert len(clock.sleeps) == 2
def test_the_server_hint_can_also_be_read_from_the_message_text():
    exc = genai_errors.ClientError(429, httpx.Response(429, json={"error": {"message": "Please retry in 12.5s.", "status": "RESOURCE_EXHAUSTED"}}))
    assert rs._server_retry_delay(exc) == 12.5
def test_pacing_never_sends_more_than_the_limit_in_any_minute(clock, monkeypatch):
    monkeypatch.setattr(rs.settings, "embed_max_per_minute", 10)
    fake = use(monkeypatch, FakeClient())
    start = clock.t
    assert len(embed(25)) == 25
    sizes = [n for _, n in fake.calls]
    assert sizes == [10, 10, 5]  # batches are cut down to fit the limit
    for when, _ in fake.calls:
        in_window = sum(n for t, n in fake.calls if when - 60 < t <= when)
        assert in_window <= 10, fake.calls
    assert clock.t - start >= 119  # three batches at 10 a minute cannot finish sooner
def test_pacing_can_be_switched_off(clock, monkeypatch):
    monkeypatch.setattr(rs.settings, "embed_batch_size", 4)
    fake = use(monkeypatch, FakeClient())
    embed(10)
    assert [n for _, n in fake.calls] == [4, 4, 2] and clock.sleeps == []
def test_the_window_frees_up_as_time_passes(clock):
    pacer = rs._Pacer()
    assert pacer.acquire(10, 10) == 0.0
    wait = pacer.acquire(5, 10)
    assert 59 < wait <= 60
    clock.t += 61
    assert pacer.acquire(5, 10) == 0.0
def test_questions_keep_their_own_headroom_while_a_document_is_indexing(clock, monkeypatch):
    monkeypatch.setattr(rs.settings, "embed_max_per_minute", 20)
    monkeypatch.setattr(rs.settings, "embed_query_reserve", 10)
    use(monkeypatch, FakeClient())
    embed(10)                       # indexing may use 10 of the 20 a minute
    clock.sleeps.clear()
    assert len(rs.embed_query("what is this?")) == 3
    assert clock.sleeps == []       # the question did not wait behind the upload
def test_waits_are_reported_to_the_caller(clock, monkeypatch):
    monkeypatch.setattr(rs.settings, "embed_max_per_minute", 5)
    use(monkeypatch, FakeClient([api_error(429, "3s")]))
    waits = []
    embed(8, on_wait=lambda seconds, why: waits.append((seconds, why)))
    reasons = [why for _, why in waits]
    assert "pacing" in reasons and any(r.startswith("retry 1 of") for r in reasons)
def test_a_repeated_question_is_embedded_only_once(clock, monkeypatch):
    fake = use(monkeypatch, FakeClient())
    first = rs.embed_query("What does the paper conclude?")
    again = rs.embed_query("  What does the paper conclude?  ")
    rs.embed_query("Something else entirely")
    assert first == again and len(fake.calls) == 2
def test_a_throttled_question_gives_up_quickly_and_the_api_answers_503(clock, monkeypatch):
    use(monkeypatch, FakeClient(repeat=api_error(429, "30s")))
    rs.collection.add(ids=["q-test"], documents=["some text"], embeddings=[[1.0, 1.0, 0.5]], metadatas=[{"source": "q.txt", "page": 0}])
    try:
        r = TestClient(app).post("/ask", json={"question": "anything at all", "top_k": 2, "mode": "vector"})
    finally:
        rs.collection.delete(where={"source": "q.txt"})
    assert r.status_code == 503 and int(r.headers["retry-after"]) >= 30
    assert "rate limiting" in r.json()["detail"]
    assert sum(clock.sleeps) <= rs.settings.embed_query_max_wait_s
def test_a_busy_window_makes_a_question_fail_fast_instead_of_hanging(clock, monkeypatch):
    monkeypatch.setattr(rs.settings, "embed_max_per_minute", 5)
    monkeypatch.setattr(rs.settings, "embed_query_max_wait_s", 10)
    use(monkeypatch, FakeClient())
    rs._pacer.acquire(5, 5)  # something else has used the whole minute
    with pytest.raises(rs.EmbeddingQuotaError) as info:
        rs.embed_query("will not fit")
    assert "busy" in str(info.value) and clock.sleeps == []
def test_a_background_upload_shows_that_it_is_waiting_and_then_finishes(clock, monkeypatch):
    use(monkeypatch, FakeClient([api_error(429, "7s")]))
    seen = []
    real = jobs.store.update
    monkeypatch.setattr(jobs.store, "update", lambda job_id, **f: (seen.append(f), real(job_id, **f))[1])
    text = ("A reasonably long sentence about foxes and dogs. " * 40).encode()
    try:
        r = TestClient(app).post("/upload", files={"file": ("waits.txt", text, "text/plain")})
        job = TestClient(app).get(r.json()["status_url"]).json()
    finally:
        rs.delete_document("waits.txt")
    assert job["status"] == "done" and job["chunks_indexed"] > 0
    waiting = [f["stage"] for f in seen if f.get("stage", "").startswith("waiting for the embedding quota")]
    assert waiting and "retry 1 of 6" in waiting[0]
def test_a_background_upload_with_no_daily_quota_fails_with_a_clear_message(clock, monkeypatch):
    use(monkeypatch, FakeClient(repeat=api_error(429, quota_id=DAILY)))
    r = TestClient(app).post("/upload", files={"file": ("daily.txt", b"words " * 300, "text/plain")})
    job = TestClient(app).get(r.json()["status_url"]).json()
    assert job["status"] == "failed" and "quota for today" in job["error"]
def test_wait_true_uploads_answer_503_when_the_quota_is_gone(clock, monkeypatch):
    use(monkeypatch, FakeClient(repeat=api_error(429, quota_id=DAILY)))
    r = TestClient(app).post("/upload", params={"wait": "true"}, files={"file": ("sync.txt", b"words " * 300, "text/plain")})
    assert r.status_code == 503 and int(r.headers["retry-after"]) == 3600