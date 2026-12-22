"""A small in-memory tracker for background upload jobs.

State lives in this process only. Restarting the service forgets every job, and a job that was
running at that moment is lost, so the client sees "job not found" and uploads again. That is fine
for short indexing jobs. If you ever run more than one copy of this service, move to a shared queue
(Redis, Celery) instead.
"""
import logging
import threading
import time
import uuid
from typing import Literal

from pydantic import BaseModel

log = logging.getLogger("rag.jobs")

MAX_JOBS = 500            # remembered jobs; the oldest finished ones are dropped first
KEEP_FINISHED_S = 24 * 3600


class JobAccepted(BaseModel):
    job_id: str
    status: Literal["queued"] = "queued"
    filename: str
    status_url: str


class JobStatus(BaseModel):
    job_id: str
    status: Literal["queued", "running", "done", "failed"]
    stage: str
    filename: str
    size_bytes: int
    pages: int | None = None
    chunks_total: int | None = None
    chunks_done: int = 0
    chunks_indexed: int | None = None
    error: str | None = None
    created_at: float
    finished_at: float | None = None
    elapsed_s: float


class JobStore:
    def __init__(self) -> None:
        self._jobs: dict[str, dict] = {}
        self._lock = threading.Lock()

    def create(self, filename: str, size_bytes: int) -> str:
        job_id = uuid.uuid4().hex[:16]
        with self._lock:
            self._prune()
            self._jobs[job_id] = {
                "job_id": job_id, "status": "queued", "stage": "waiting to start", "filename": filename,
                "size_bytes": size_bytes, "pages": None, "chunks_total": None, "chunks_done": 0,
                "chunks_indexed": None, "error": None, "created_at": time.time(), "finished_at": None,
            }
        return job_id

    def update(self, job_id: str, **fields) -> None:
        with self._lock:
            if job_id in self._jobs:
                self._jobs[job_id].update(fields)

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            end = job["finished_at"] or time.time()
            return {**job, "elapsed_s": round(end - job["created_at"], 1)}

    def _prune(self) -> None:  # call with the lock held
        now = time.time()
        for jid in [j for j, v in self._jobs.items() if v["finished_at"] and now - v["finished_at"] > KEEP_FINISHED_S]:
            del self._jobs[jid]
        if len(self._jobs) >= MAX_JOBS:
            finished = sorted((v["finished_at"], j) for j, v in self._jobs.items() if v["finished_at"])
            for _, jid in finished[: len(self._jobs) - MAX_JOBS + 1]:
                del self._jobs[jid]


store = JobStore()


def run_ingest_job(job_id: str, file_bytes: bytes, filename: str) -> None:
    """Runs after the upload response has been sent. Never raises: failures are recorded on the job."""
    from app import rag_service  # imported here so this module has no import-time side effects

    store.update(job_id, status="running", stage="reading the file")
    try:
        indexed = rag_service.ingest_document(file_bytes, filename, on_progress=lambda **kw: store.update(job_id, **kw))
        if indexed == 0:
            raise ValueError("Could not extract any text from the file (scanned PDFs need OCR).")
        store.update(job_id, status="done", stage="done", chunks_indexed=indexed, finished_at=time.time())
    except Exception as exc:  # noqa: BLE001 - the error is reported to the client through the job
        log.exception("indexing %s failed", filename)
        store.update(job_id, status="failed", stage="failed", error=str(exc)[:300] or type(exc).__name__,
                     finished_at=time.time())
