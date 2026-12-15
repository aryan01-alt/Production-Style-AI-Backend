import httpx
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from google.genai import errors as genai_errors
from scalar_fastapi import get_scalar_api_reference

from app.rag_service import (
    LLMOutputError,
    ask_stream,
    ask_structured,
    compare_modes,
    delete_document,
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


@app.exception_handler(LLMOutputError)
def llm_output_error_handler(request, exc: LLMOutputError):
    return JSONResponse(status_code=502, content={"detail": f"{exc} Please try again."})


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.post("/upload", response_model=UploadResponse)
def upload_file(file: UploadFile = File(...)):
    if not file.filename or not file.filename.lower().endswith((".pdf", ".txt")):
        raise HTTPException(status_code=400, detail="Only .pdf and .txt files are supported.")

    file_bytes = file.file.read()
    chunks_indexed = ingest_document(file_bytes, file.filename)

    if chunks_indexed == 0:
        raise HTTPException(
            status_code=400,
            detail="Could not extract text from file (scanned PDFs need OCR).",
        )
    return UploadResponse(filename=file.filename, chunks_indexed=chunks_indexed)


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
