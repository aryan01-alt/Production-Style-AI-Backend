from pathlib import PurePosixPath

import httpx
from fastapi import BackgroundTasks, FastAPI, File, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from google.genai import errors as genai_errors
from scalar_fastapi import get_scalar_api_reference

from app.config import settings
from app.jobs import JobAccepted, JobStatus, run_ingest_job, store
from app.rag_service import (
    ask_stream,
    ask_structured,
    compare_modes,
    document_exists,
    delete_document,
    EmbeddingQuotaError,
    LLMOutputError,
    ingest_document,
    list_documents,
)
from app.schemas import (
    AskRequest,
    AskResponse,
    CompareRequest,
    CompareResponse,
    DocumentInfo,
    UploadResponse,
)

app = FastAPI(
    title="Production RAG AI Backend",
    version="1.0.0",
    docs_url=None,
    redoc_url=None,
)


@app.get("/docs", include_in_schema=False)
def scalar_docs():
    return get_scalar_api_reference(
        openapi_url=app.openapi_url or "/openapi.json",
        title=app.title,
    )


@app.exception_handler(genai_errors.APIError)
def gemini_error_handler(request, exc: genai_errors.APIError):
    return JSONResponse(
        status_code=502,
        content={"detail": f"Upstream Gemini API error: {exc.message}"},
    )


@app.exception_handler(httpx.HTTPError)
def gateway_error_handler(request, exc: httpx.HTTPError):
    return JSONResponse(status_code=502, content={"detail": f"Gateway error: {exc}"})


@app.exception_handler(EmbeddingQuotaError)
def embedding_quota_handler(request, exc: EmbeddingQuotaError):
    headers = {"Retry-After": str(int(exc.retry_after_s))} if exc.retry_after_s else {}
    return JSONResponse(status_code=503, content={"detail": str(exc)}, headers=headers)


@app.exception_handler(LLMOutputError)
def llm_output_error_handler(request, exc: LLMOutputError):
    return JSONResponse(status_code=502, content={"detail": f"{exc} Please try again."})


@app.get("/health")
def health_check():
    return {"status": "ok"}


# Plain `def` so FastAPI runs it in a threadpool (the work inside is blocking)
@app.post(
    "/upload",
    status_code=202,
    response_model=None,
    responses={200: {"model": UploadResponse}, 202: {"model": JobAccepted}},
)
def upload_file(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    wait: bool = False,
    x_key_role: str | None = Header(default=None),
):
    """Upload a .pdf or .txt file.

    By default the file is indexed in the background: this returns 202 with a `job_id`, and you poll
    `GET /jobs/{job_id}` until it says `done` or `failed`. Add `?wait=true` to index first and answer
    afterwards (the original behaviour, handy for scripts and small files)."""
    name = PurePosixPath((file.filename or "").replace("\\", "/")).name
    if not name.lower().endswith((".pdf", ".txt")):
        raise HTTPException(status_code=400, detail="Only .pdf and .txt files are supported.")
    data = file.file.read()
    if not data:
        raise HTTPException(status_code=400, detail="The file is empty.")
    if len(data) > settings.max_upload_bytes:
        raise HTTPException(status_code=413, detail=f"File is larger than {settings.max_upload_bytes // 1_000_000} MB.")
    # The gateway sets this header for read-only demo keys, which must not replace an existing document.
    if x_key_role == "demo" and document_exists(name):
        raise HTTPException(status_code=409, detail="A document with this name already exists. Rename your file and try again.")

    if wait:
        chunks_indexed = ingest_document(data, name)
        if chunks_indexed == 0:
            raise HTTPException(status_code=400, detail="Could not extract text from file (scanned PDFs need OCR).")
        return JSONResponse(status_code=200, content=UploadResponse(filename=name, chunks_indexed=chunks_indexed).model_dump())

    job_id = store.create(name, len(data))
    background_tasks.add_task(run_ingest_job, job_id, data, name)
    accepted = JobAccepted(job_id=job_id, filename=name, status_url=f"/jobs/{job_id}")
    return JSONResponse(status_code=202, content=accepted.model_dump())


@app.get("/jobs/{job_id}", response_model=JobStatus)
def get_job(job_id: str):
    """Progress of a background upload: queued, running (with a stage and counts), done or failed."""
    job = store.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found. It may have expired, or the server restarted while it was running.")
    return job


@app.get("/documents", response_model=list[DocumentInfo])
def get_documents():
    return list_documents()


@app.delete("/documents/{filename}")
def remove_document(filename: str):
    deleted = delete_document(filename)
    if deleted == 0:
        raise HTTPException(status_code=404, detail="Document not found.")
    return {"filename": filename, "chunks_deleted": deleted}


@app.post("/ask", response_model=AskResponse)
def ask_question(payload: AskRequest):
    return ask_structured(payload.question, payload.top_k, payload.mode)


@app.post("/ask/stream")
def ask_question_stream(payload: AskRequest):
    return StreamingResponse(
        ask_stream(payload.question, payload.top_k, payload.mode),
        media_type="text/plain",
    )


@app.post("/search/compare", response_model=CompareResponse)
def search_compare(payload: CompareRequest):
    """Run all retrieval modes on one question and return ranked hits plus timings.
    Used by eval/run_eval.py to compare vector, hybrid and hybrid_rerank."""
    return compare_modes(payload.question, payload.top_k)
