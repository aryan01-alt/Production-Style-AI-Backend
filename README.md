# Production-Style AI Backend (`llm-gateway` + `rag-backend`)

A multi-service, containerized AI backend combining a centralized **LLM Gateway** (API key authentication, sliding-window RPM rate limiting, SQLite response caching, multi-provider Gemini → Groq failover, and token/cost telemetry) with a **Hybrid RAG Service** (ChromaDB dense vector search + stopword-filtered BM25 lexical search with Reciprocal Rank Fusion, optional LLM reranking, and page-level inline citations).

---

## System Architecture

`llm-gateway` acts as the single public ingress on **port `9000`**, authenticating all external traffic (`X-API-Key`), enforcing per-key rate limits, and proxying `/rag/*` routes over an internal Docker bridge network to `rag-backend` (**port `8000`**, unexposed to the host). All RAG generation and reranking calls route back through `llm-gateway`'s `/v1/chat` endpoint for unified caching, failover, and cost accounting.

```mermaid
flowchart LR
    Client([Client App]) -->|X-API-Key :9000| GW[LLM Gateway]
    GW -->|Auth, RPM, Cache, Telemetry| SQLite[(SQLite: gateway.db)]
    GW -->|Primary| Gemini[Google Gemini]
    GW -.->|Auto-Failover| Groq[Groq Llama / GPT-OSS]
    GW -->|/rag/* Reverse Proxy| RAG[RAG Backend :8000]
    RAG -->|Dense + BM25 + RRF| Chroma[(ChromaDB Persistent Volume)]
    RAG -->|Internal /v1/chat| GW

```

### Repository Structure

```text
├── docker-compose.yml              # Unified multi-service orchestration + persistent volumes
├── README.md                       # Unified system documentation & benchmarks
├── llm-gateway/
│   └── llm-gateway/
│       ├── app/                    # FastAPI gateway, auth, rate limiter, cache, provider router
│       ├── tests/                  # Pytest suite (auth, caching, rate limits, usage logs)
│       ├── create_key.py           # CLI utility for provisioning SHA-256 hashed API keys
│       ├── Dockerfile
│       └── requirements.txt
└── rag-backend/
    ├── app/                        # FastAPI RAG pipeline, PDF chunker, BM25/RRF hybrid search
    ├── eval/                       # 20-question evaluation harness & benchmark reports
    ├── tests/                      # Pytest suite (chunking, stopword filter, RRF, citations)
    ├── Dockerfile
    └── requirements.txt

```

---

## Key Features

### 1. LLM Gateway (`llm-gateway` on `:9000`)

* **API Key Authentication:** Issues `gw_...` client and internal service keys stored as SHA-256 hashes in SQLite with configurable per-key `rpm_limit` quotas.
* **Sliding-Window Rate Limiting:** Enforces per-key requests-per-minute limits, returning HTTP `429 Too Many Requests` when quotas are exceeded.
* **Deterministic Response Caching:** Caches prompt responses in SQLite (`cost_usd: 0` on hits) to cut latency and upstream token spend.
* **Multi-Provider Failover:** Routes primary traffic to **Google Gemini** (`gemini-3.5-flash-lite`) with automatic fallback to **Groq** (`openai/gpt-oss-20b` / `llama-3.3-70b-versatile`) on provider errors or timeouts.
* **Usage & Cost Telemetry:** Tracks requests, input/output tokens, cache hit rates, latency, and estimated USD cost per key and model via `GET /admin/usage`.

### 2. Hybrid RAG Service (`rag-backend` on `:8000`, proxied at `/rag/*`)

* **Page-Preserving PDF Chunking:** Extracts text per page via `pypdf` and splits with configurable overlap while maintaining source filename and physical page metadata.
* **Hybrid Retrieval (`vector` + `bm25` + `RRF`):** Fuses dense embeddings (`gemini-embedding-001` in ChromaDB) with stopword-filtered `BM25Okapi` lexical scores via Reciprocal Rank Fusion (`k=60`).
* **Optional LLM Reranking:** Scores candidate passages (`hybrid_rerank` mode) through `llm-gateway` when maximum top-1 precision is needed, keeping low-latency `hybrid` mode as the default.
* **Grounded Inline Citations:** Prompts the model to cite exact passage numbers (`[1]`, `[2]`) and filters returned metadata so only referenced sources and page numbers are returned.

---

## Phase 3 Retrieval Evaluation Benchmarks

Evaluated on a **20-question labelled benchmark dataset** (`13` exact-term queries and `7` semantic queries) against `ieee paper.pdf`:

| Retrieval Mode | Hit@1 | MRR | Exact-Term Hit@1 | Citation Precision | p50 Retrieval Latency* |
| --- | --- | --- | --- | --- | --- |
| **`vector` (Dense Only)** | 70.0% | 0.833 | 61.5% | 81.5% | 0.63 s |
| **`hybrid` (Vector + BM25 + RRF, Stopword Filter)** | **90.0%** | **0.950** | **100.0%** | **90.2%** | **0.62 s** |
| **`hybrid_rerank` (RRF + LLM Rerank)** | 95.0% | 0.975 | 92.3–100.0% | 89.5% | 4.20 s |

**Latency measured on uncached first-run queries; `Hit@3` and `Hit@5` reached `100.0%` across all three modes.*

* **Why `hybrid` is the default:** Combining BM25 with dense vector retrieval raised exact-term `Hit@1` from `61.5%` to `100.0%` and end-to-end citation precision from `81.5%` to `90.2%` with virtually zero latency overhead (`0.62 s` vs. `0.63 s` p50).
* **Stopword Filtering Impact:** Stripping English stopwords before BM25 tokenization improved overall `hybrid` MRR from `0.933` to `0.950` and semantic MRR from `0.810` to `0.857`.

---

## Quickstart (Docker Compose)

### 1. Configure Environment Files

Create `.env` files in both service directories (never commit `.env` files to Git):

**`llm-gateway/llm-gateway/.env`**

```env
GEMINI_API_KEY=your_gemini_api_key
GEMINI_MODEL=gemini-3.5-flash-lite
GROQ_API_KEY=your_groq_api_key
GROQ_MODEL=openai/gpt-oss-20b
PROVIDER_ORDER=gemini,groq
RAG_BACKEND_URL=http://rag-backend:8000
ADMIN_TOKEN=your_strong_admin_token
DB_PATH=/app/data/gateway.db
CACHE_TTL_S=3600

```

**`rag-backend/.env`**

```env
GEMINI_API_KEY=your_gemini_api_key
GATEWAY_URL=http://llm-gateway:9000
GATEWAY_API_KEY=gw_your_rag_service_key
CHROMA_PERSIST_DIR=/app/chroma_db

```

### 2. Build and Start Both Containers

From the root directory (`C:\Users\HP\Documents\RAG backend`):

```powershell
docker compose up -d --build
docker compose ps

```

### 3. Provision API Keys

Mint keys inside the running `llm-gateway` container:

```powershell
# Internal key for rag-backend -> llm-gateway calls (put in rag-backend/.env)
docker compose exec llm-gateway python create_key.py rag-backend --rpm 1000

# External client key for querying the API
docker compose exec llm-gateway python create_key.py demo-client --rpm 60

```

### 4. Verify End-to-End Requests (`:9000`)

```powershell
$headers = @{ "X-API-Key" = "gw_your_demo_client_key" }

# 1. Gateway & proxied RAG health checks
Invoke-RestMethod -Uri [http://127.0.0.1:9000/health](http://127.0.0.1:9000/health)
Invoke-RestMethod -Uri [http://127.0.0.1:9000/rag/health](http://127.0.0.1:9000/rag/health) -Headers $headers

# 2. List indexed documents in persistent ChromaDB volume
Invoke-RestMethod -Uri [http://127.0.0.1:9000/rag/documents](http://127.0.0.1:9000/rag/documents) -Headers $headers

# 3. Query documents using hybrid retrieval with page citations
$body = @{
    question = "Summarize the key findings from the uploaded document."
    top_k    = 4
    mode     = "hybrid"
} | ConvertTo-Json

Invoke-RestMethod -Method Post `
    -Uri [http://127.0.0.1:9000/rag/ask](http://127.0.0.1:9000/rag/ask) `
    -Headers $headers `
    -ContentType "application/json" `
    -Body $body | ConvertTo-Json -Depth 5

```

---

## API Reference

| Method | Endpoint | Auth Header | Description |
| --- | --- | --- | --- |
| `GET` | `/health` | Public | Gateway liveness & readiness check |
| `POST` | `/v1/chat` | `X-API-Key` | Cached, rate-limited chat completion with Gemini → Groq failover |
| `GET` | `/admin/usage` | `X-Admin-Token` | Aggregated requests, tokens, cache hit rate, latency, and USD cost |
| `GET` | `/rag/health` | `X-API-Key` | Proxied health check to `rag-backend:8000` |
| `POST` | `/rag/upload` | `X-API-Key` | Upload and index a PDF into ChromaDB with page metadata |
| `GET` | `/rag/documents` | `X-API-Key` | List indexed documents and chunk counts |
| `POST` | `/rag/ask` | `X-API-Key` | Hybrid RAG query (`vector`, `hybrid`, `hybrid_rerank`) with citations |
| `GET` | `/health` | Public | Gateway liveness & readiness check |
| `POST` | `/v1/chat` | `X-API-Key` | Cached, rate-limited chat completion with Gemini → Groq failover |
| `POST` | `/v1/chat/stream` | `X-API-Key` | Server-Sent Events (SSE) streaming chat with TTFT & cost tracking |
| `GET` | `/admin/usage` | `X-Admin-Token` | Aggregated requests, tokens, cache hit rate, latency, TTFT, and USD cost |
| `GET` | `/rag/health` | `X-API-Key` | Proxied health check to `rag-backend:8000` |
| `POST` | `/rag/upload` | `X-API-Key` | Upload and index a PDF into ChromaDB with page metadata |
| `GET` | `/rag/documents` | `X-API-Key` | List indexed documents and chunk counts |
| `POST` | `/rag/ask` | `X-API-Key` | Hybrid RAG query (`vector`, `hybrid`, `hybrid_rerank`) with citations |
| `POST` | `/rag/ask/stream` | `X-API-Key` | Streaming hybrid RAG response routed through `/v1/chat/stream` |

---

## Running Tests (`pytest`)

Both services include isolated unit and integration test suites that run offline without external API calls:

```powershell
# Run rag-backend tests (chunking, stopword tokenization, RRF fusion, citation filtering)
cd "C:\Users\HP\Documents\RAG backend\rag-backend"
.\venv\Scripts\python.exe -m pytest -v

# Run llm-gateway tests (API key auth, response caching, RPM rate limiting, /admin/usage)
cd "C:\Users\HP\Documents\RAG backend\llm-gateway\llm-gateway"
.\venv\Scripts\python.exe -m pytest -v

```

---

## Tech Stack

* **Backend & API:** Python 3.11, FastAPI, Uvicorn, Pydantic v2, HTTPX
* **Retrieval & Embeddings:** ChromaDB, `rank-bm25`, Google GenAI (`gemini-embedding-001`), `pypdf`
* **LLM Providers:** Google Gemini (`gemini-3.5-flash-lite`), Groq (`openai/gpt-oss-20b`)
* **Persistence & Ops:** SQLite (`gateway.db`), Docker, Docker Compose, Pytest
