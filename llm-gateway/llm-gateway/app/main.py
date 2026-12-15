import json
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field
from scalar_fastapi import get_scalar_api_reference
from starlette.background import BackgroundTask
from app import db
from app.cache import TTLCache
from app.config import settings
from app.llm import AllProvidersFailed, StreamInterrupted, generate, stream_generate
from app.pricing import estimate_cost
from app.schemas import ChatRequest, ChatResponse
from app.security import authenticate, require_admin

cache = TTLCache(ttl_s=settings.cache_ttl_s, max_items=settings.cache_max_items)

_DEMO_FILE = Path(__file__).parent / "static" / "demo.html"
DEMO_HTML = _DEMO_FILE.read_text(encoding="utf-8") if _DEMO_FILE.exists() else None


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


@app.get("/demo", include_in_schema=False)
def demo_page():
    """A single-page demo UI. It needs no key to load; every action in it sends the visitor's own key."""
    if DEMO_HTML is None:
        raise HTTPException(status_code=404, detail="Demo page is not installed.")
    nonce = secrets.token_urlsafe(16)
    policy = (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
        "connect-src 'self'; img-src 'self' data:; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    return HTMLResponse(
        DEMO_HTML.replace("__NONCE__", nonce),
        headers={
            "Content-Security-Policy": policy,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
        },
    )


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


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


@app.post("/v1/chat/stream")
async def chat_stream(req: ChatRequest, key: dict = Depends(authenticate)):
    """Stream a completion as Server-Sent Events: one `meta` event, many `token` events,
    then `done` (with tokens, cost and timings) or `error`. `json_mode` is ignored here."""
    start = time.perf_counter()
    cache_key = cache.make_key(
        prompt=req.prompt, system=req.system, json_mode=False, temperature=req.temperature
    )
    hit = cache.get(cache_key) if req.use_cache else None

    async def events():
        usage = {"input_tokens": 0, "output_tokens": 0}
        parts: list[str] = []
        provider = model = None
        ttft_ms = 0.0
        status = 499  # stays 499 if the client disconnects before we finish
        cached = hit is not None
        saved = 0.0

        def settle():
            """Token counts and cost so far. Estimated (about 4 characters per token) if the provider sent none."""
            if cached:
                return 0, 0, 0.0, False
            reported = bool(usage["input_tokens"] or usage["output_tokens"])
            in_tok = usage["input_tokens"] or len(req.prompt + (req.system or "")) // 4
            out_tok = usage["output_tokens"] or len("".join(parts)) // 4
            cost = estimate_cost(model, in_tok, out_tok) if model else 0.0
            return in_tok, out_tok, cost, not reported

        try:
            if hit is not None:
                provider, model, saved = hit["provider"], hit["model"], hit["cost_usd"]
                yield _sse("meta", {"provider": provider, "model": model, "cached": True, "fallback_errors": []})
                ttft_ms = (time.perf_counter() - start) * 1000
                for i in range(0, len(hit["text"]), 48):
                    yield _sse("token", {"text": hit["text"][i : i + 48]})
                parts.append(hit["text"])
            else:
                async for kind, payload in stream_generate(req.prompt, req.system, req.temperature, usage):
                    if kind == "meta":
                        provider, model = payload["provider"], payload["model"]
                        yield _sse("meta", {**payload, "cached": False})
                    else:
                        if not parts:
                            ttft_ms = (time.perf_counter() - start) * 1000
                        parts.append(payload)
                        yield _sse("token", {"text": payload})
            status = 200
            in_tok, out_tok, cost, estimated = settle()
            latency = (time.perf_counter() - start) * 1000
            full = "".join(parts)
            if not cached and req.use_cache and full:
                cache.set(cache_key, {
                    "text": full, "provider": provider, "model": model,
                    "input_tokens": in_tok, "output_tokens": out_tok, "cost_usd": cost,
                })
            yield _sse("done", {
                "provider": provider, "model": model, "cached": cached,
                "input_tokens": in_tok, "output_tokens": out_tok, "tokens_estimated": estimated,
                "cost_usd": cost, "ttft_ms": round(ttft_ms, 1), "latency_ms": round(latency, 1),
            })
        except AllProvidersFailed as exc:
            status = 502
            yield _sse("error", {"message": "All providers failed", "errors": exc.errors})
        except StreamInterrupted as exc:
            status = 502
            yield _sse("error", {"message": f"Stream interrupted: {exc}"})
        finally:
            in_tok, out_tok, cost, _ = settle()
            db.log_usage(
                key["name"], "/v1/chat/stream", status, provider, model, in_tok, out_tok, cost,
                saved_usd=saved, latency_ms=(time.perf_counter() - start) * 1000,
                ttft_ms=ttft_ms, cache_hit=cached,
            )

    gen = events()
    first = await gen.__anext__()
    if first.startswith("event: error"):
        await gen.aclose()
        raise HTTPException(status_code=502, detail=json.loads(first.split("data: ", 1)[1]))

    async def replay():
        yield first
        async for event in gen:
            yield event

    return StreamingResponse(
        replay(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class NewKey(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    rate_limit_per_min: int = Field(default=30, ge=1, le=100000)


@app.post("/admin/keys", dependencies=[Depends(require_admin)])
def admin_create_key(body: NewKey):
    """Create an API key without shell access (useful on hosting platforms). The key is shown once."""
    try:
        raw = db.create_key(body.name, body.rate_limit_per_min)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="A key with that name already exists.")
    return {"name": body.name, "rate_limit_per_min": body.rate_limit_per_min, "api_key": raw}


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
    