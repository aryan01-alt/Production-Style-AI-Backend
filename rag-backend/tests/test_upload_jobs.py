import time
import pytest
from fastapi.testclient import TestClient
from app import jobs, rag_service as rs
from app.main import app


def fake_embeddings(texts, task_type, on_batch=None, on_wait=None, interactive=False):
    out = []
    for i in range(0, len(texts), 3):  # small batches so progress is reported more than once
        out.extend([[float((len(t) + k) % 7) + 1.0, 1.0, 0.5] for k, t in enumerate(texts[i : i + 3])])
        if on_batch:
            on_batch(len(out))
    return out


@pytest.fixture(autouse=True)
def fake_backend(monkeypatch):
    monkeypatch.setattr(rs, "get_embeddings", fake_embeddings)
    # the chroma collection created at import is shared, so start each test from an empty one
    for doc in rs.list_documents():
        rs.delete_document(doc["filename"])
    yield
    for doc in rs.list_documents():
        rs.delete_document(doc["filename"])


@pytest.fixture()
def client():
    return TestClient(app)


TEXT = ("The quick brown fox jumps over the lazy dog. " * 60).encode()


def upload(client, name="notes.txt", data=TEXT, **kw):
    return client.post("/upload", files={"file": (name, data, "text/plain")}, **kw)


def test_upload_returns_202_and_a_job_that_finishes(client):
    r = upload(client)
    assert r.status_code == 202
    accepted = r.json()
    assert accepted["status"] == "queued" and accepted["status_url"] == f"/jobs/{accepted['job_id']}"

    job = client.get(accepted["status_url"]).json()
    assert job["status"] == "done" and job["stage"] == "done"
    assert job["chunks_indexed"] and job["chunks_indexed"] == job["chunks_total"] == job["chunks_done"]
    assert job["pages"] == 1 and job["error"] is None and job["elapsed_s"] >= 0
    assert [d["filename"] for d in client.get("/documents").json()] == ["notes.txt"]


def test_the_job_is_queued_until_the_background_work_runs(client, monkeypatch):
    monkeypatch.setattr("app.main.run_ingest_job", lambda *a, **k: None)
    accepted = upload(client).json()
    job = client.get(f"/jobs/{accepted['job_id']}").json()
    assert job["status"] == "queued" and job["chunks_indexed"] is None
    assert client.get("/documents").json() == []  # nothing is indexed yet


def test_progress_is_reported_in_stages(client, monkeypatch):
    seen = []
    real = jobs.store.update
    monkeypatch.setattr(jobs.store, "update", lambda job_id, **f: (seen.append(f), real(job_id, **f))[1])
    upload(client)
    stages = [f["stage"] for f in seen if "stage" in f]
    stages = [s for i, s in enumerate(stages) if i == 0 or s != stages[i - 1]]  # the stage is repeated on every batch
    assert stages == ["reading the file", "extracting text", "splitting into passages",
                      "embedding passages", "saving", "done"]
    done_counts = [f["chunks_done"] for f in seen if "chunks_done" in f]
    assert done_counts[0] == 0 and done_counts == sorted(done_counts) and done_counts[-1] > 3


def test_wait_true_keeps_the_original_synchronous_behaviour(client):
    r = upload(client, params={"wait": "true"})
    assert r.status_code == 200
    assert r.json()["filename"] == "notes.txt" and r.json()["chunks_indexed"] > 0


def test_a_file_without_text_makes_the_job_fail_with_a_reason(client, monkeypatch):
    monkeypatch.setattr(rs, "extract_pages", lambda data, name: [(1, "   "), (2, "")])
    job = client.get(upload(client, "scan.pdf", b"%PDF-1.4 fake").json()["status_url"]).json()
    assert job["status"] == "failed" and "OCR" in job["error"] and job["finished_at"] is not None


def test_an_exception_while_indexing_is_recorded_not_raised(client, monkeypatch):
    def boom(texts, task_type, on_batch=None, on_wait=None, interactive=False):
        raise RuntimeError("embedding service is down")

    monkeypatch.setattr(rs, "get_embeddings", boom)
    r = upload(client)
    assert r.status_code == 202  # the upload itself was accepted
    job = client.get(r.json()["status_url"]).json()
    assert job["status"] == "failed" and "embedding service is down" in job["error"]


def test_unknown_job_is_404(client):
    r = client.get("/jobs/doesnotexist")
    assert r.status_code == 404 and "not found" in r.json()["detail"].lower()


def test_bad_uploads_are_refused_immediately(client, monkeypatch):
    assert upload(client, "notes.docx").status_code == 400
    assert upload(client, "empty.txt", b"").status_code == 400
    monkeypatch.setattr("app.main.settings.max_upload_bytes", 100)
    assert upload(client, "big.txt", b"x" * 500).status_code == 413


def test_path_parts_are_removed_from_the_file_name(client):
    job = client.get(upload(client, "..\\..\\evil/notes.txt").json()["status_url"]).json()
    assert job["filename"] == "notes.txt"


def test_demo_role_cannot_overwrite_an_existing_document(client):
    assert upload(client, "showcase.txt", params={"wait": "true"}).status_code == 200
    clash = upload(client, "showcase.txt", headers={"x-key-role": "demo"})
    assert clash.status_code == 409 and "already exists" in clash.json()["detail"]
    assert upload(client, "showcase.txt", params={"wait": "true"}).status_code == 200  # a full key may replace it
    assert upload(client, "mine.txt", headers={"x-key-role": "demo"}).status_code == 202  # new names are fine


def test_old_jobs_are_dropped_when_the_store_is_full(monkeypatch):
    store = jobs.JobStore()
    monkeypatch.setattr(jobs, "MAX_JOBS", 3)
    ids = [store.create(f"{i}.txt", 1) for i in range(3)]
    now = time.time()
    for n, jid in enumerate(ids):  # recently finished, oldest first
        store.update(jid, status="done", finished_at=now - 30 + n)
    store.create("new.txt", 1)
    assert store.get(ids[0]) is None and store.get(ids[2]) is not None
