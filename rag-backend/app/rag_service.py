import hashlib
import io
import json
import logging
import random
import re
import threading
import time
from collections import Counter, OrderedDict, deque
from dataclasses import dataclass, replace
from typing import Any, Generator, cast
import chromadb
import httpx
from chromadb.api.types import IncludeEnum
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import ValidationError
from pypdf import PdfReader
from rank_bm25 import BM25Okapi
from app.config import settings
from app.schemas import (
    AskResponse,
    Citation,
    CompareResponse,
    LLMAnswer,
    Mode,
    ModeResult,
    RankedHit,
)

log = logging.getLogger("rag")

client = genai.Client(api_key=settings.gemini_api_key)
chroma_client = chromadb.PersistentClient(path=settings.chroma_dir)
collection = chroma_client.get_or_create_collection(
    name="documents",
    metadata={
        "hnsw:space": "cosine",
        "hnsw:search_ef": 100,
        "hnsw:construction_ef": 200,
        "hnsw:M": 32,
    },
)


@dataclass
class Hit:
    id: str
    text: str
    source: str
    page: int  # 0 = no page (txt files)
    score: float = 0.0

def extract_pages(file_bytes: bytes, filename: str) -> list[tuple[int, str]]:
    """Return [(page_number, text)]. Page numbers start at 1; .txt files use page 0."""
    if filename.lower().endswith(".pdf"):
        reader = PdfReader(io.BytesIO(file_bytes))
        return [(i + 1, page.extract_text() or "") for i, page in enumerate(reader.pages)]
    return [(0, file_bytes.decode("utf-8", errors="ignore"))]


def chunk_text(text: str, chunk_size: int = 800, overlap: int = 150) -> list[str]:
    chunks = []
    start = 0
    while start < len(text):
        chunk = text[start : start + chunk_size].strip()
        if chunk:
            chunks.append(chunk)
        start += chunk_size - overlap
    return chunks


_sleep = time.sleep      # these two are replaced in the tests, so they do not really wait
_now = time.monotonic
_RETRYABLE = {429, 500, 502, 503, 504}


class EmbeddingQuotaError(Exception):
    """The embedding service refused the request because a quota is used up."""

    def __init__(self, message: str, retry_after_s: float | None = None):
        super().__init__(message)
        self.retry_after_s = retry_after_s


class _Pacer:
    """A sliding window shared by every caller: at most `limit` texts in any 60 seconds."""

    def __init__(self) -> None:
        self._events: deque[tuple[float, int]] = deque()
        self._lock = threading.Lock()

    def acquire(self, n: int, limit: int) -> float:
        """Reserve room for n texts. Returns 0 if reserved, otherwise the seconds to wait before trying again."""
        with self._lock:
            now = _now()
            while self._events and now - self._events[0][0] >= 60:
                self._events.popleft()
            used = sum(count for _, count in self._events)
            if used + n <= limit:
                self._events.append((now, n))
                return 0.0
            needed, freed = used + n - limit, 0
            for stamp, count in self._events:
                freed += count
                if freed >= needed:
                    return max(0.05, stamp + 60 - now)
            return 60.0


_pacer = _Pacer()


def _server_retry_delay(exc: Exception) -> float | None:
    """The wait Google asks for ("retryDelay": "34s"), if the error says."""

    def walk(obj):
        if isinstance(obj, dict):
            for key, value in obj.items():
                if key == "retryDelay" and isinstance(value, str):
                    yield value
                else:
                    yield from walk(value)
        elif isinstance(obj, list):
            for value in obj:
                yield from walk(value)

    for raw in walk(getattr(exc, "details", None)):
        match = re.match(r"\s*([\d.]+)s", raw)
        if match:
            return float(match.group(1))
    match = re.search(r"retry in ([\d.]+)\s*s", str(exc), re.IGNORECASE)
    return float(match.group(1)) if match else None


def _is_daily_quota(exc: Exception) -> bool:
    text = str(exc)
    return "PerDay" in text or "per day" in text.lower()


def _embed_batch(batch: list[str], task_type: str, max_retries: int, max_total_wait_s: float, on_wait) -> list[list[float]]:
    attempt, waited = 0, 0.0
    while True:
        try:
            response = client.models.embed_content(
                model=settings.embedding_model,
                contents=cast(Any, batch),
                config=types.EmbedContentConfig(task_type=task_type),
            )
            return [list(e.values or []) for e in (response.embeddings or [])]
        except genai_errors.APIError as exc:
            code = getattr(exc, "code", None)
            if code not in _RETRYABLE:
                raise
            if code == 429 and _is_daily_quota(exc):  # waiting a minute cannot fix a daily limit
                raise EmbeddingQuotaError(
                    "The Gemini embedding quota for today is used up. It resets daily; try again tomorrow "
                    "or enable billing for the Gemini API.", retry_after_s=3600,
                ) from exc
            attempt += 1
            hinted = _server_retry_delay(exc) or 0.0
            backoff = min(settings.embed_backoff_max_s, settings.embed_backoff_base_s * 2 ** (attempt - 1))
            delay = max(hinted, backoff) * random.uniform(1.0, 1.2)  # a little jitter
            if attempt > max_retries or waited + delay > max_total_wait_s:
                if code == 429:
                    raise EmbeddingQuotaError(
                        f"The Gemini embedding service is rate limiting this project (tried {attempt} times). "
                        "Wait a minute and try again.", retry_after_s=max(hinted, 30.0),
                    ) from exc
                raise  # a server error that did not clear up: report the original error
            if on_wait:
                on_wait(delay, f"retry {attempt} of {max_retries}")
            _sleep(delay)
            waited += delay


def get_embeddings(texts: list[str], task_type: str, on_batch=None, on_wait=None, interactive: bool = False) -> list[list[float]]:
    """Embed texts in paced batches, retrying quota errors with backoff.

    on_batch(done)           reports how many texts are finished
    on_wait(seconds, why)    reports each wait, so a background job can show it
    interactive=True is for a user's question: it may use the whole quota and gives up after a short wait."""
    limit = settings.embed_max_per_minute
    if limit and not interactive:
        limit = max(1, limit - settings.embed_query_reserve)  # leave room for questions during an upload
    size = min(settings.embed_batch_size, limit) if limit else settings.embed_batch_size
    max_retries = 2 if interactive else settings.embed_max_retries
    max_total_wait = settings.embed_query_max_wait_s if interactive else float("inf")

    all_embeddings: list[list[float]] = []
    for i in range(0, len(texts), size):
        batch = texts[i : i + size]
        while limit:
            wait = _pacer.acquire(len(batch), limit)
            if wait <= 0:
                break
            if interactive and wait > settings.embed_query_max_wait_s:
                raise EmbeddingQuotaError(
                    f"Search is busy right now. Try again in about {wait:.0f} seconds.", retry_after_s=wait,
                )
            if on_wait:
                on_wait(wait, "pacing")
            _sleep(wait)
        all_embeddings.extend(_embed_batch(batch, task_type, max_retries, max_total_wait, on_wait))
        if on_batch:
            on_batch(len(all_embeddings))
    return all_embeddings


_QUERY_CACHE_SIZE = 256
_query_cache: OrderedDict[tuple[str, str], list[float]] = OrderedDict()
_query_cache_lock = threading.Lock()


def embed_query(question: str) -> list[float]:
    """Embed a question, remembering recent ones (asking, then comparing modes, needs one API call, not two)."""
    key = (settings.embedding_model, question.strip())
    with _query_cache_lock:
        if key in _query_cache:
            _query_cache.move_to_end(key)
            return _query_cache[key]
    vector = get_embeddings([question], task_type="RETRIEVAL_QUERY", interactive=True)[0]
    with _query_cache_lock:
        _query_cache[key] = vector
        while len(_query_cache) > _QUERY_CACHE_SIZE:
            _query_cache.popitem(last=False)
    return vector


_ingest_lock = threading.Lock()  # one document is indexed at a time, which keeps API use and memory predictable


def ingest_document(file_bytes: bytes, filename: str, on_progress=None) -> int:
    """Index a document and return how many passages were stored (0 = no text found).
    `on_progress(**fields)` receives stage, pages, chunks_total and chunks_done as work proceeds."""

    def report(**fields):
        if on_progress:
            on_progress(**fields)

    with _ingest_lock:
        report(stage="extracting text")
        pages = extract_pages(file_bytes, filename)
        report(pages=len(pages), stage="splitting into passages")
        pieces: list[tuple[int, str]] = []  # (page, chunk). Chunks never cross a page boundary.
        for page, text in pages:
            for chunk in chunk_text(text):
                pieces.append((page, chunk))
        if not pieces:
            return 0

        texts = [chunk for _, chunk in pieces]
        report(chunks_total=len(texts), chunks_done=0, stage="embedding passages")
        embeddings = get_embeddings(
            texts,
            task_type="RETRIEVAL_DOCUMENT",
            on_batch=lambda done: report(chunks_done=done, stage="embedding passages"),
            on_wait=lambda seconds, why: report(stage=f"waiting for the embedding quota ({why}, about {seconds:.0f} s)"),
        )

        report(stage="saving")
        # Re-uploading the same filename replaces the old chunks
        collection.delete(where={"source": filename})
        prefix = hashlib.sha1(filename.encode(), usedforsecurity=False).hexdigest()[:10]
        collection.add(
            ids=[f"{prefix}_{i}" for i in range(len(pieces))],
            documents=texts,
            embeddings=cast(Any, embeddings),
            metadatas=[{"source": filename, "page": page} for page, _ in pieces],
        )
        rebuild_bm25()
        return len(pieces)


def document_exists(filename: str) -> bool:
    return bool(collection.get(where={"source": filename}, limit=1)["ids"])


def list_documents() -> list[dict]:
    data = collection.get(include=[IncludeEnum.metadatas])
    counts = Counter(m["source"] for m in (data["metadatas"] or []))
    return [{"filename": name, "chunks": n} for name, n in counts.items()]


def delete_document(filename: str) -> int:
    existing = collection.get(where={"source": filename})
    n = len(existing["ids"])
    if n:
        collection.delete(where={"source": filename})
        rebuild_bm25()
    return n


_bm25_lock = threading.Lock()
_bm25: BM25Okapi | None = None
_bm25_items: list[Hit] = []


_STOPWORDS = frozenset(
    "a an and are as at be by for from has have how in is it its of on or that the this to was what when which who why with does do did into than then".split()
)


def _tokenize(text: str) -> list[str]:
    return [t for t in re.findall(r"\w+", text.lower()) if t not in _STOPWORDS]


def rebuild_bm25() -> None:
    global _bm25, _bm25_items
    data = collection.get(include=[IncludeEnum.documents, IncludeEnum.metadatas])
    ids = data["ids"]
    docs = data["documents"] or []
    metas = data["metadatas"] or []
    items = [
        Hit(id=i, text=d, source=str(m.get("source", "")), page=int(cast(Any, m.get("page", 0))))
        for i, d, m in zip(ids, docs, metas)
    ]
    index = None
    if items:
        try:
            index = BM25Okapi([_tokenize(h.text) for h in items])
        except ZeroDivisionError:  # every chunk was empty after tokenizing
            index = None
    with _bm25_lock:
        _bm25, _bm25_items = index, items


rebuild_bm25()


def _vector_search(question: str, n: int) -> list[Hit]:
    total = collection.count()
    if total == 0:
        return []
    query_embedding = embed_query(question)

    k = min(n, total)
    while k >= 1:
        try:
            res = collection.query(
                query_embeddings=cast(Any, [query_embedding]),
                n_results=k,
                include=[IncludeEnum.documents, IncludeEnum.metadatas, IncludeEnum.distances],
            )
            break
        except RuntimeError:
            k -= 1  # the index could not return k neighbours; try fewer
    else:
        raise RuntimeError(
            "The vector index is inconsistent. Delete the chroma_db folder and re-upload your documents."
        )

    ids = (res["ids"] or [[]])[0]
    docs = (res["documents"] or [[]])[0]
    metas = (res["metadatas"] or [[]])[0]
    dists = (res["distances"] or [[]])[0]
    return [
        Hit(id=i, text=d, source=str(m.get("source", "")),
            page=int(cast(Any, m.get("page", 0))), score=1.0 - float(dist))
        for i, d, m, dist in zip(ids, docs, metas, dists)
    ]


def _bm25_search(question: str, n: int) -> list[Hit]:
    with _bm25_lock:
        index, items = _bm25, _bm25_items
    if index is None:
        return []
    scores = index.get_scores(_tokenize(question))
    order = scores.argsort()[::-1][:n]
    return [replace(items[i], score=float(scores[i])) for i in order if scores[i] > 0]


def _rrf(rankings: list[list[Hit]], k: int = 60) -> list[Hit]:
    """Reciprocal Rank Fusion: score = sum of 1 / (k + rank) over every ranking."""
    fused: dict[str, float] = {}
    by_id: dict[str, Hit] = {}
    for ranking in rankings:
        for rank, hit in enumerate(ranking, start=1):
            fused[hit.id] = fused.get(hit.id, 0.0) + 1.0 / (k + rank)
            by_id[hit.id] = hit
    ordered = sorted(fused.items(), key=lambda kv: -kv[1])
    return [replace(by_id[i], score=s) for i, s in ordered]


def _clean_json(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`").strip()
        if t.lower().startswith("json"):
            t = t[4:]
    return t.strip()


def _llm_json(prompt: str, temperature: float = 0.1) -> str:
    """Ask the LLM for JSON, through the gateway when configured."""
    if settings.gateway_url:
        r = httpx.post(
            f"{settings.gateway_url}/v1/chat",
            headers={"X-API-Key": settings.gateway_api_key},
            json={"prompt": prompt, "json_mode": True, "temperature": temperature},
            timeout=90,
        )
        r.raise_for_status()
        return r.json()["text"]
    response = client.models.generate_content(
        model=settings.chat_model,
        contents=prompt,
        config=cast(
            Any,
            {
                "response_mime_type": "application/json",
                "temperature": temperature,
            },
        ),
    )
    return response.text or ""


def _rerank(question: str, hits: list[Hit]) -> list[Hit]:
    """Let an LLM score each candidate 0-10 for the question. Falls back to the fused order."""
    if len(hits) < 2:
        return hits
    listing = "\n\n".join(f"[{i}] {h.text}" for i, h in enumerate(hits, start=1))
    prompt = (
        "Score each passage from 0 to 10 for how useful it is for answering the question "
        "(10 = directly answers it, 0 = irrelevant).\n"
        'Respond with ONLY JSON: {"scores": [<one number per passage, in the same order>]}\n\n'
        f"Question: {question}\n\nPassages:\n{listing}"
    )
    try:
        scores = [float(s) for s in json.loads(_clean_json(_llm_json(prompt)))["scores"]]
        if len(scores) != len(hits):
            raise ValueError(f"expected {len(hits)} scores, got {len(scores)}")
    except Exception as exc:  # a failed rerank must never break the answer
        log.warning("rerank failed, keeping fused order: %s", exc)
        return hits
    order = sorted(range(len(hits)), key=lambda i: (-scores[i], i))
    return [replace(hits[i], score=scores[i]) for i in order]


def retrieve(question: str, top_k: int = 4, mode: Mode = "hybrid_rerank") -> list[Hit]:
    if collection.count() == 0:
        return []
    candidates = max(settings.hybrid_candidates, top_k)
    vector_hits = _vector_search(question, candidates)
    if mode == "vector":
        return vector_hits[:top_k]

    fused = _rrf([vector_hits, _bm25_search(question, candidates)])
    if mode == "hybrid":
        return fused[:top_k]

    pool = fused[: max(settings.rerank_pool, top_k)]
    return _rerank(question, pool)[:top_k]


def _ranked(hits: list[Hit]) -> list[RankedHit]:
    return [
        RankedHit(rank=i, source=h.source, page=h.page or None, score=round(h.score, 4), text=h.text[:300])
        for i, h in enumerate(hits, start=1)
    ]


def compare_modes(question: str, top_k: int = 5) -> CompareResponse:
    """Run every retrieval mode on one question, sharing the embedding and candidate pool,
    and time each mode as a caller would experience it. Used by eval/run_eval.py."""
    empty = ModeResult(latency_ms=0.0, hits=[])
    if collection.count() == 0:
        return CompareResponse(vector=empty, hybrid=empty, hybrid_rerank=empty, rerank_applied=False)

    candidates = max(settings.hybrid_candidates, top_k)

    t0 = time.perf_counter()
    vector_hits = _vector_search(question, candidates)
    vector_ms = (time.perf_counter() - t0) * 1000

    t1 = time.perf_counter()
    fused = _rrf([vector_hits, _bm25_search(question, candidates)])
    hybrid_ms = vector_ms + (time.perf_counter() - t1) * 1000

    pool = fused[: max(settings.rerank_pool, top_k)]
    t2 = time.perf_counter()
    reranked = _rerank(question, pool)
    rerank_ms = hybrid_ms + (time.perf_counter() - t2) * 1000
    rerank_applied = reranked is not pool or len(pool) < 2  # _rerank returns the same list on failure

    return CompareResponse(
        vector=ModeResult(latency_ms=round(vector_ms, 1), hits=_ranked(vector_hits[:top_k])),
        hybrid=ModeResult(latency_ms=round(hybrid_ms, 1), hits=_ranked(fused[:top_k])),
        hybrid_rerank=ModeResult(latency_ms=round(rerank_ms, 1), hits=_ranked(reranked[:top_k])),
        rerank_applied=rerank_applied,
    )

def _label(hit: Hit) -> str:
    return f"{hit.source}, page {hit.page}" if hit.page else hit.source


def build_prompt(question: str, hits: list[Hit]) -> str:
    context = "\n\n".join(f"[{i}] ({_label(h)})\n{h.text}" for i, h in enumerate(hits, start=1))
    return (
        "Answer the user's question using ONLY the numbered sources below. "
        "If the sources do not contain the answer, say so and set confidence to 'low'. "
        "Cite sources inline like [1] or [2][3].\n\n"
        f"Sources:\n{context}\n\n"
        f"Question: {question}"
    )


JSON_INSTRUCTIONS = (
    "\n\nRespond with ONLY a JSON object of the form "
    '{"answer": "<string with inline [n] citations>", '
    '"confidence": "high" | "medium" | "low", '
    '"used_sources": [<numbers of the sources you actually used>]}. No markdown.'
)


class LLMOutputError(Exception):
    """The model answered, but not in the JSON shape we asked for."""


def ask_structured(question: str, top_k: int = 4, mode: Mode = "hybrid_rerank") -> AskResponse:
    hits = retrieve(question, top_k, mode)
    if not hits:
        return AskResponse(
            answer="No documents have been uploaded yet.", confidence="low", citations=[]
        )

    raw = _llm_json(build_prompt(question, hits) + JSON_INSTRUCTIONS)
    try:
        llm = LLMAnswer.model_validate_json(_clean_json(raw))
    except ValidationError as exc:
        log.warning("model returned an unusable answer: %s", exc)
        raise LLMOutputError("The language model returned an answer in an unexpected format.") from exc

    used = list(dict.fromkeys(i for i in llm.used_sources if 1 <= i <= len(hits)))
    if not used:  # the model named no valid source: show everything that was retrieved
        used = list(range(1, len(hits) + 1))
    citations = [
        Citation(id=i, source=hits[i - 1].source, page=hits[i - 1].page or None, text=hits[i - 1].text)
        for i in used
    ]
    return AskResponse(answer=llm.answer, confidence=llm.confidence, citations=citations)


def _stream_via_gateway(prompt: str) -> Generator[str, None, None]:
    """Stream the answer through the gateway (Server-Sent Events), so it is cached,
    cost-tracked and can fall back to another provider before the first token."""
    try:
        with httpx.stream(
            "POST",
            f"{settings.gateway_url}/v1/chat/stream",
            headers={"X-API-Key": settings.gateway_api_key},
            json={"prompt": prompt, "temperature": 0.2},
            timeout=httpx.Timeout(90.0, connect=10.0),
        ) as response:
            if response.status_code >= 400:
                response.read()
                yield f"\n[LLM gateway error {response.status_code}: {response.text[:200]}]"
                return
            event = "message"
            for line in response.iter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data = json.loads(line[5:].strip())
                    if event == "token":
                        yield data["text"]
                    elif event == "error":
                        yield f"\n[LLM error: {data.get('message', 'unknown')}]"
                        return
                elif not line:
                    event = "message"
    except httpx.HTTPError as exc:  # headers are already sent, so report the problem in the stream
        yield f"\n[Gateway unreachable: {exc}]"


def ask_stream(question: str, top_k: int = 4, mode: Mode = "hybrid_rerank") -> Generator[str, None, None]:
    hits = retrieve(question, top_k, mode)
    if not hits:
        yield "No documents have been uploaded yet."
        return

    prompt = build_prompt(question, hits)
    if settings.gateway_url:
        yield from _stream_via_gateway(prompt)
    else:
        stream = client.models.generate_content_stream(model=settings.chat_model, contents=prompt)
        for part in stream:
            if part.text:
                yield part.text
    yield "\n\nSources:\n" + "\n".join(f"[{i}] {_label(h)}" for i, h in enumerate(hits, start=1))
