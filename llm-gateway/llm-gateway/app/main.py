import hashlib
import ipaddress
import json
import re
import secrets
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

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
from app.security import check_rate_limit, full_access, identify, meter, require_admin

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
async def chat(req: ChatRequest, key: dict = Depends(full_access)):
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
async def chat_stream(req: ChatRequest, key: dict = Depends(full_access)):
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

    # Wait for the first event so a total provider failure can still return a real 502.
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
    role: Literal["full", "demo"] = "full"
    expires_in_hours: float | None = Field(default=None, gt=0, le=24 * 365)
    max_requests: int | None = Field(default=None, ge=1)


@app.post("/admin/keys", dependencies=[Depends(require_admin)])
def admin_create_key(body: NewKey):
    """Create an API key without shell access (useful on hosting platforms). The key is shown once.
    role `demo` makes it read-only (no deleting, no /v1/chat)."""
    expires = time.time() + body.expires_in_hours * 3600 if body.expires_in_hours else None
    try:
        raw = db.create_key(body.name, body.rate_limit_per_min, role=body.role,
                            expires_at=expires, max_requests=body.max_requests)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="A key with that name already exists.")
    return {"name": body.name, "role": body.role, "rate_limit_per_min": body.rate_limit_per_min,
            "expires_at": expires, "max_requests": body.max_requests, "api_key": raw}


@app.get("/admin/usage", dependencies=[Depends(require_admin)])
def admin_usage():
    """Totals, cache hit rate, money saved by the cache, per key and per provider/model."""
    return db.usage_summary()


# --------------------------------------------------------------------------- #
# Self-serve demo keys
# --------------------------------------------------------------------------- #
_issue_lock = threading.Lock()


def _visitor_hash(request: Request) -> str:
    """A salted hash of the visitor's address. IPv6 visitors are grouped by /64, because one
    household can otherwise rotate through billions of addresses."""
    ip = request.client.host if request.client else "unknown"
    if settings.trust_cloudflare_headers:
        ip = request.headers.get("cf-connecting-ip", ip).strip()
    try:
        addr = ipaddress.ip_address(ip)
        bucket = str(ipaddress.ip_network(f"{ip}/64", strict=False)) if addr.version == 6 else str(addr)
    except ValueError:
        bucket = ip
    return hashlib.sha256(f"{settings.admin_token}:{bucket}".encode()).hexdigest()[:32]


def _demo_capabilities() -> dict:
    can = ["list documents", "ask questions", "stream answers", "compare search modes"]
    cannot = ["delete documents", "use the raw /v1/chat endpoints"]
    if settings.demo_allow_upload:
        mb = settings.demo_max_upload_bytes / 1_000_000
        can.append(f"upload up to {settings.demo_uploads_per_key} small files (max {mb:g} MB each)")
    else:
        cannot.append("upload documents")
    return {"can": can, "cannot": cannot}


@app.post("/demo/key")
def issue_demo_key(request: Request):
    """Issue a temporary, low-limit, read-only demo key. No sign-in needed.
    Limited per visitor and per day. Disabled unless DEMO_KEYS_ENABLED=true."""
    if not settings.demo_keys_enabled:
        raise HTTPException(status_code=404, detail="Demo keys are not enabled on this server.")
    visitor = _visitor_hash(request)
    check_rate_limit(f"demo-issue:{visitor}", 10)  # stop hammering of this endpoint

    now = time.time()
    day_ago = now - 86400
    with _issue_lock:
        db.purge_expired_demo_keys(now - 7 * 86400)
        issued_today, _ = db.count_demo_keys_since(day_ago)
        if issued_today >= settings.demo_keys_daily_cap:
            raise HTTPException(status_code=503, detail="The demo is very busy right now. Please try again later.",
                                headers={"Retry-After": "3600"})
        mine, oldest = db.count_demo_keys_since(day_ago, visitor)
        if mine >= settings.demo_keys_per_ip_per_day:
            retry = max(1, int((oldest or now) + 86400 - now) + 1)
            raise HTTPException(
                status_code=429,
                detail=f"You have already created {mine} demo keys in the last 24 hours. "
                       "Use one of them, try again later, or ask the owner for a key.",
                headers={"Retry-After": str(retry)},
            )
        expires = now + settings.demo_key_ttl_hours * 3600
        raw = db.create_key("demo-" + secrets.token_hex(4), settings.demo_key_rpm, role="demo",
                            expires_at=expires, max_requests=settings.demo_key_max_requests, ip_hash=visitor)
    return {"api_key": raw, "role": "demo", "expires_at": expires, "expires_in_hours": settings.demo_key_ttl_hours,
            "rate_limit_per_min": settings.demo_key_rpm, "max_requests": settings.demo_key_max_requests,
            **_demo_capabilities()}


@app.get("/me")
def whoami(key: dict = Depends(identify)):
    """Describe the calling key (role, limits, what is left). Not counted against the key's limits."""
    check_rate_limit(f"me:{key['name']}", 60)
    info = {"name": key["name"], "role": key["role"], "rate_limit_per_min": key["rpm"],
            "expires_at": key["expires_at"], "max_requests": key["max_requests"],
            "requests_used": key["requests_used"]}
    if key["role"] == "demo":
        info["upload"] = {
            "allowed": settings.demo_allow_upload,
            "max_bytes": settings.demo_max_upload_bytes,
            "remaining": max(0, settings.demo_uploads_per_key - db.count_key_uploads(key["name"])),
        }
    return info


# --------------------------------------------------------------------------- #
# Proxy to the RAG backend, with role-based permissions
# --------------------------------------------------------------------------- #
_SKIP_REQUEST_HEADERS = {"host", "content-length", "x-api-key", "connection", "accept-encoding", "x-key-role"}
_SKIP_RESPONSE_HEADERS = {"content-length", "transfer-encoding", "connection", "content-encoding"}

# Demo keys may only call these RAG routes. Everything else is refused (default deny).
_JOB_POLL = re.compile(r"^jobs/[A-Za-z0-9_-]{1,64}$")
_DEMO_ALLOWED = [
    ("GET", re.compile(r"^(health|documents)$")),
    ("GET", _JOB_POLL),
    ("POST", re.compile(r"^(ask|ask/stream|search/compare)$")),
]


def _demo_may_call(method: str, path: str) -> bool:
    if method == "POST" and path == "upload":
        return settings.demo_allow_upload
    return any(method == m and rx.match(path) for m, rx in _DEMO_ALLOWED)


def _demo_denied_message(method: str, path: str) -> str:
    if method == "DELETE":
        return "Demo keys are read-only: they cannot delete documents."
    if method == "POST" and path == "upload":
        return "Uploads are turned off for demo keys on this server."
    return "Demo keys cannot use this endpoint."


class _TooLarge(Exception):
    pass


async def _limited(stream, limit: int):
    """Pass an upload through, but stop it if it grows past `limit` bytes (whatever the headers claim)."""
    total = 0
    async for chunk in stream:
        total += len(chunk)
        if total > limit:
            raise _TooLarge()
        yield chunk


def _check_demo_upload(request: Request, key: dict) -> int:
    """Refuse demo uploads that are too big or too many. Returns the byte limit to enforce."""
    limit = settings.demo_max_upload_bytes + 8192  # the multipart envelope adds a little
    length = request.headers.get("content-length")
    mb = settings.demo_max_upload_bytes / 1_000_000
    if length is None:
        raise HTTPException(status_code=411, detail="Demo uploads must declare their size (Content-Length).")
    if not length.isdigit() or int(length) > limit:
        raise HTTPException(status_code=413, detail=f"Demo uploads are limited to {mb:g} MB per file.")
    if db.count_key_uploads(key["name"]) >= settings.demo_uploads_per_key:
        raise HTTPException(status_code=403, detail=f"This demo key has used its {settings.demo_uploads_per_key} uploads.")
    if db.count_demo_uploads_since(time.time() - 86400) >= settings.demo_upload_daily_cap:
        raise HTTPException(status_code=429, headers={"Retry-After": "3600"},
                            detail="The demo has reached today's upload limit. You can still ask questions about the existing documents.")
    return limit


@app.api_route("/rag/{path:path}", methods=["GET", "POST", "DELETE"], include_in_schema=False)
async def rag_proxy(path: str, request: Request, key: dict = Depends(identify)):
    """Forward /rag/<anything> to the RAG backend after auth, role check and rate limiting."""
    start = time.perf_counter()
    method = request.method
    demo = key["role"] == "demo"
    if demo and not _demo_may_call(method, path):
        raise HTTPException(status_code=403, detail=_demo_denied_message(method, path))

    poll = method == "GET" and bool(_JOB_POLL.match(path))
    if poll:  # polling a job is cheap and frequent, so it has its own, more generous, limit
        check_rate_limit(f"poll:{key['name']}", 120)
    else:
        meter(key)

    upload_limit = None
    if demo and method == "POST" and path == "upload":
        upload_limit = _check_demo_upload(request, key)

    headers = {k: v for k, v in request.headers.items() if k.lower() not in _SKIP_REQUEST_HEADERS}
    headers["accept-encoding"] = "identity"
    if demo:  # tells the RAG backend not to let this caller overwrite an existing document
        headers["x-key-role"] = "demo"
    body = request.stream() if upload_limit is None else _limited(request.stream(), upload_limit)
    upstream_req = request.app.state.http.build_request(
        method, f"{settings.rag_backend_url}/{path}", params=request.query_params, headers=headers, content=body,
    )
    try:
        upstream = await request.app.state.http.send(upstream_req, stream=True)
    except _TooLarge:
        raise HTTPException(status_code=413, detail="Demo uploads are limited in size.")
    except httpx.HTTPError as exc:
        if not poll:
            db.log_usage(key["name"], f"/rag/{path}", 502, latency_ms=(time.perf_counter() - start) * 1000)
        raise HTTPException(status_code=502, detail=f"RAG backend unreachable: {exc}")

    if not poll:
        db.log_usage(key["name"], f"/rag/{path}", upstream.status_code, latency_ms=(time.perf_counter() - start) * 1000)
    return StreamingResponse(
        upstream.aiter_raw(),
        status_code=upstream.status_code,
        headers={k: v for k, v in upstream.headers.items() if k.lower() not in _SKIP_RESPONSE_HEADERS},
        background=BackgroundTask(upstream.aclose),
    )
