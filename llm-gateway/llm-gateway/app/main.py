import time
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from scalar_fastapi import get_scalar_api_reference
from starlette.background import BackgroundTask

from app import db
from app.cache import TTLCache
from app.config import settings
from app.llm import AllProvidersFailed, generate
from app.pricing import estimate_cost
from app.schemas import ChatRequest, ChatResponse
from app.security import authenticate, require_admin

cache = TTLCache(ttl_s=settings.cache_ttl_s, max_items=settings.cache_max_items)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.http = httpx.AsyncClient(timeout=120)
    yield
    await app.state.http.aclose()


app = FastAPI(
    title="LLM Gateway",
    version="1.0.0",
    description="Auth, rate limiting, caching, multi-provider fallback and cost tracking in front of LLMs and a RAG backend.",
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)


@app.get("/docs", include_in_schema=False)
def scalar_docs():
    return get_scalar_api_reference(openapi_url=app.openapi_url or "/openapi.json", title=app.title)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/v1/chat", response_model=ChatResponse)
async def chat(req: ChatRequest, key: dict = Depends(authenticate)):
    start = time.perf_counter()
    cache_key = cache.make_key(
        prompt=req.prompt, system=req.system, json_mode=req.json_mode, temperature=req.temperature
    )

    if req.use_cache:
        hit = cache.get(cache_key)
        if hit is not None:
            latency = (time.perf_counter() - start) * 1000
            db.log_usage(
                key["name"], "/v1/chat", 200, hit["provider"], hit["model"],
                saved_usd=hit["cost_usd"], latency_ms=latency, cache_hit=True,
            )
            return ChatResponse(**{**hit, "cached": True, "cost_usd": 0.0,
                                   "latency_ms": round(latency, 1), "fallback_errors": []})

    try:
        result, errors = await generate(req.prompt, req.system, req.json_mode, req.temperature)
    except AllProvidersFailed as exc:
        latency = (time.perf_counter() - start) * 1000
        db.log_usage(key["name"], "/v1/chat", 502, latency_ms=latency)
        raise HTTPException(status_code=502, detail={"message": "All providers failed", "errors": exc.errors})

    latency = (time.perf_counter() - start) * 1000
    cost = estimate_cost(result.model, result.input_tokens, result.output_tokens)
    db.log_usage(
        key["name"], "/v1/chat", 200, result.provider, result.model,
        result.input_tokens, result.output_tokens, cost, latency_ms=latency,
    )

    payload = {
        "text": result.text, "provider": result.provider, "model": result.model,
        "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
        "cost_usd": cost,
    }
    if req.use_cache:
        cache.set(cache_key, payload)
    return ChatResponse(**payload, cached=False, latency_ms=round(latency, 1), fallback_errors=errors)


@app.get("/admin/usage", dependencies=[Depends(require_admin)])
def admin_usage():
    """Totals, cache hit rate, money saved by the cache, per key and per provider/model."""
    return db.usage_summary()


_SKIP_REQUEST_HEADERS = {"host", "content-length", "x-api-key", "connection", "accept-encoding"}
_SKIP_RESPONSE_HEADERS = {"content-length", "transfer-encoding", "connection", "content-encoding"}


@app.api_route("/rag/{path:path}", methods=["GET", "POST", "DELETE"], include_in_schema=False)
async def rag_proxy(path: str, request: Request, key: dict = Depends(authenticate)):
    """Forward /rag/<anything> to the RAG backend after auth + rate limiting."""
    start = time.perf_counter()
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _SKIP_REQUEST_HEADERS}
    headers["accept-encoding"] = "identity"
    upstream_req = request.app.state.http.build_request(
        request.method,
        f"{settings.rag_backend_url}/{path}",
        params=request.query_params,
        headers=headers,
        content=request.stream(),
    )
    try:
        upstream = await request.app.state.http.send(upstream_req, stream=True)
    except httpx.HTTPError as exc:
        db.log_usage(key["name"], f"/rag/{path}", 502, latency_ms=(time.perf_counter() - start) * 1000)
        raise HTTPException(status_code=502, detail=f"RAG backend unreachable: {exc}")

    db.log_usage(
        key["name"], f"/rag/{path}", upstream.status_code,
        latency_ms=(time.perf_counter() - start) * 1000,
    )
    return StreamingResponse(
        upstream.aiter_raw(),
        status_code=upstream.status_code,
        headers={k: v for k, v in upstream.headers.items() if k.lower() not in _SKIP_RESPONSE_HEADERS},
        background=BackgroundTask(upstream.aclose),
    )
