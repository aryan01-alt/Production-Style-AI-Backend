# Production-Style AI Backend (Hybrid RAG + Multi-Provider LLM Gateway)

A two-service, production-oriented AI backend built with **FastAPI**, **Google Gemini**, **ChromaDB**, **BM25 (`rank-bm25`)**, **SQLite**, and **Docker**, with interactive API documentation powered by **Scalar**.

It combines two decoupled microservices:

1. **`rag-backend` (Port `8000`):** Ingests PDF/TXT documents, performs hybrid retrieval (**dense vector search + stopword-filtered BM25 with Reciprocal Rank Fusion**), applies **optional LLM reranking**, and returns grounded answers with **page-numbered `[n]` citations**.
2. **`llm-gateway` (Port `9000`):** Sits in front of downstream services and upstream LLM providers (Gemini, Groq) to provide **per-client API key authentication**, **sliding-window RPM rate limiting**, **multi-provider failover**, **SQLite response caching**, **per-key token/cost analytics**, and a **unified `/rag/ask` proxy**.

## Table of Contents

1. [System Architecture](#1-system-architecture)
2. [Core Capabilities](#2-core-capabilities)
3. [Evaluation Benchmarks (Phase 3)](#3-evaluation-benchmarks-phase-3)
4. [Tech Stack](#4-tech-stack)
5. [Repository Structure](#5-repository-structure)
6. [Prerequisites](#6-prerequisites)
7. [Local Setup & Running Both Services](#7-local-setup--running-both-services)
8. [API Key Provisioning & Wiring the Gateway](#8-api-key-provisioning--wiring-the-gateway)
9. [Running the Evaluation Harness](#9-running-the-evaluation-harness)
10. [Docker Setup](#10-docker-setup)
11. [API Reference](#11-api-reference)
12. [Configuration Reference](#12-configuration-reference)
13. [Troubleshooting (Real Issues & Fixes)](#13-troubleshooting-real-issues--fixes)
14. [Security Notes](#14-security-notes)
15. [Roadmap](#15-roadmap)

## 1. System Architecture

```text
 External Client                                         Upstream LLM Providers
 (X-API-Key: gw_client)                                  (Gemini / Groq)
        |                                                          ^
        v                                                          |
 +-----------------------------------------------------------------+----+
 |                        LLM Gateway (Port 9000)                       |
 |                                                                      |
 |  1. SHA-256 Auth & RPM Limiter  (SQLite: api_keys)                   |
 |  2. Exact-Prompt Cache Lookup   (SQLite: response_cache)             |
 |  3. Provider Router & Failover  (PROVIDER_ORDER: gemini,groq) -------+
 |  4. Token, Cost & Latency Log   (SQLite: usage_logs -> /admin/usage) |
 +------+---------------------------------------------------------------+
        | POST /rag/ask                    ^ POST /v1/chat (rerank & answer)
        v                                  |
 +-----------------------------------------+----------------------------+
 |                        RAG Backend (Port 8000)                       |
 |                                                                      |
 |  PDF/TXT -> Page Chunks (800/150) -> ChromaDB Vector + BM25Okapi     |
 |  Query   -> Vector + Stopword-Filtered BM25 -> RRF Fusion            |
 |          -> Optional LLM Reranker (0-10) -> Grounded [n] Citations   |
 +----------------------------------------------------------------------+
```

## 2. Core Capabilities

### RAG Backend (`rag-backend/`)

* **Page-Aware Ingestion (`POST /upload`):** Extracts text page-by-page from `.pdf` (`pypdf`) and `.txt` files, chunks text (`800` chars, `150` overlap) with deterministic SHA-1 IDs (`{sha1[:10]}_{i}`) so re-uploading replaces old chunks cleanly, embeds in batches, and rebuilds an in-memory `BM25Okapi` index.
* **Three Retrieval Modes (`POST /ask`):**
* **`hybrid` (Default):** Fuses dense ChromaDB cosine similarity with stopword-filtered BM25 keyword search via **Reciprocal Rank Fusion (RRF)**—hitting **100% Hit@1** on exact-term queries at `~0.62 s` p50 latency.
* **`vector`:** Pure semantic search via `gemini-embedding-001`.
* **`hybrid_rerank` (Opt-in):** Uses an LLM judge (`0–10` relevance scoring) over the top RRF candidate pool before selecting `top_k`.

* **Zero-Hallucination Page Citations:** Returns `answer` (with inline `[1][2]` markers), `confidence` (`high`, `medium`, `low`), and `citations` (`id`, `source`, `page`, and exact `text` snippet) mapped directly from retrieved passages.
* **Streaming (`POST /ask/stream`):** Streams generated tokens in real time followed by numbered page sources.

### LLM Gateway (`llm-gateway/`)

* **API Key Auth & Rate Limiting:** Validates hashed `gw_...` keys in SQLite (`gateway.db`) and enforces per-key requests-per-minute (`RPM`) quotas (`429 Too Many Requests` when exceeded).
* **Multi-Provider Routing & Failover:** Routes requests across `PROVIDER_ORDER` (e.g., `gemini,groq`), automatically falling back if an upstream provider fails or rate-limits.
* **Response Caching:** Caches identical `(prompt, model, temperature, json_mode)` calls in SQLite, serving repeat requests with zero upstream token cost and tracking `saved_by_cache_usd`.
* **Observability (`GET /admin/usage`):** Aggregates total, per-key, and per-provider/model `requests`, `input_tokens`, `output_tokens`, `cost_usd`, `saved_by_cache_usd`, `cache_hit_rate`, and `avg_latency_ms`.

## 3. Evaluation Benchmarks (Phase 3)

Evaluated on a **20-question labeled benchmark** (`rag-backend/eval/questions.json`) built from an IEEE research paper (`ieee paper.pdf`), split into **13 exact-term questions** (table metrics, model names, algorithms, filenames) and **7 semantic/conceptual questions** (paraphrased workflow and limitation queries).

| Mode | Overall Hit@1 | Hit@3 | MRR | Exact-Term Hit@1 (n=13) | Semantic Hit@1 (n=7) | Citation Precision | p50 Retrieval Latency* |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **`vector`** | 70.0% | 100.0% | 0.833 | 61.5% | 85.7% | 81.5% | `0.63 s` (`629 ms`) |
| **`hybrid` (with stopwords)** | **90.0%** | **100.0%** | **0.950** | **100.0%** | 71.4% | **90.2%** | **`0.62 s` (`630 ms`)** |
| **`hybrid_rerank`** | **95.0%** | **100.0%** | **0.975** | 92.3–100.0% | **100.0%** | 89.5% | `4.20 s` (`4204 ms`) |

**Latency measured on uncached runs (`eval/results/`). Query embedding takes ~625 ms; RRF fusion adds ~1 ms; LLM reranking adds ~3.6 s p50 (`10.6 s` p95).*

**Engineering Decisions Driven by Benchmarks:**

* **`hybrid` is the default mode:** Raises exact-term Hit@1 from `61.5%` to `100%` and end-to-end Citation Precision from `81.5%` to `90.2%` with virtually zero added latency (`+1 ms`).
* **Stopword filtering retained:** Stripping common English stopwords in `_tokenize()` lifted `hybrid` overall MRR from `0.933` to `0.950` and semantic MRR from `0.810` to `0.857`.
* **`hybrid_rerank` is opt-in:** Reaches `95.0%` Hit@1 (`0.975` MRR, `100%` PageRecall), but adds `~3.6 s` p50 latency for the extra LLM scoring pass.

## 4. Tech Stack

| Component | Technology |
| --- | --- |
| **Web Framework** | FastAPI + Uvicorn |
| **LLM & Embeddings** | Google Gemini (`google-genai`), Groq (OpenAI-compatible REST) |
| **Vector Database** | ChromaDB (persistent HNSW cosine index) |
| **Keyword Search** | `rank-bm25` (`BM25Okapi` + Reciprocal Rank Fusion) |
| **Gateway Storage** | SQLite (`gateway.db` for API keys, response cache, usage logs) |
| **PDF Parsing & HTTP** | `pypdf`, `httpx` |
| **Validation & Config** | Pydantic v2 + `pydantic-settings` |
| **Interactive Docs** | Scalar (`scalar-fastapi`) on `/docs` |
| **Containers** | Docker + Docker Compose |

## 5. Repository Structure

```text
Production-Style-AI-Backend-/
├── llm-gateway/
│   ├── llm-gateway/
│   │   ├── app/
│   │   │   ├── config.py          # Provider keys, PROVIDER_ORDER, pricing, ADMIN_TOKEN, DB_PATH
│   │   │   ├── db.py              # SQLite schema & helpers (api_keys, response_cache, usage_logs)
│   │   │   ├── auth.py            # SHA-256 API key validation & sliding-window RPM limiter
│   │   │   ├── providers.py       # Multi-provider routing & failover (Gemini, Groq)
│   │   │   ├── schemas.py         # ChatRequest, RagAskRequest, UsageReport models
│   │   │   └── main.py            # /v1/chat, /rag/ask, /admin/usage, /health, /docs
│   │   ├── data/gateway.db        # Auto-created SQLite DB (gitignored)
│   │   ├── create_key.py          # CLI tool to generate hashed gw_... keys
│   │   ├── .env.example
│   │   ├── Dockerfile
│   │   └── requirements.txt
├── rag-backend/
│   ├── app/
│   │   ├── config.py          # GEMINI_API_KEY, GATEWAY_URL, HYBRID_CANDIDATES, RERANK_POOL
│   │   ├── schemas.py         # AskRequest, Citation, AskResponse, CompareResponse
│   │   ├── rag_service.py     # Extraction, chunking, embeddings, BM25, RRF, rerank, generation
│   │   └── main.py            # /upload, /ask, /ask/stream, /eval/compare, /documents, /health
│   ├── eval/
│   │   ├── questions.json         # 20 labeled benchmark questions (13 exact + 7 semantic)
│   │   ├── run_eval.py            # CLI evaluation harness (--answers, --delay, --out)
│   │   ├── results/               # Baseline evaluation report
│   │   ├── results_stopwords/     # Stopword filter experiment report
│   │   └── results_answers/       # End-to-end answer & citation precision report
│   ├── chroma_db/                 # Persistent vector store (gitignored)
│   ├── .env.example
│   ├── Dockerfile
│   ├── docker-compose.yml
│   └── requirements.txt
└── README.md
```

## 6. Prerequisites

* **Python 3.10 or 3.11+** (avoid pre-release alpha builds like 3.16 alpha, which lack `chromadb` wheels).
* **Git**
* **Google AI Studio API Key:** [Google AI Studio](https://aistudio.google.com/)
* **Groq API Key (optional, for fast inference / failover):** [Groq Console](https://console.groq.com/)
* **Docker Desktop** (optional, for containerized runs)

## 7. Local Setup & Running Both Services

> **Windows Path Tip:** If your workspace folder contains spaces (e.g., `RAG backend`), always wrap full paths in quotes in PowerShell.

### Terminal 1: Start `llm-gateway` (Port `9000`)

```powershell
cd "C:\Users\HP\Documents\RAG backend\llm-gateway\llm-gateway"
python -m venv ..\venv
..\venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env

```

Edit `llm-gateway\llm-gateway\.env`:

```env
GEMINI_API_KEY=your_real_gemini_api_key_here
GROQ_API_KEY=your_optional_groq_key_here
PROVIDER_ORDER=gemini,groq
GEMINI_MODEL=gemini-3.5-flash-lite
GROQ_MODEL=llama-3.1-8b-instant
ADMIN_TOKEN=your_secret_admin_token
DB_PATH=./data/gateway.db
CACHE_TTL_SECONDS=3600
RAG_URL=[http://127.0.0.1:8000](http://127.0.0.1:8000)

```

Start the gateway:

```powershell
..\venv\Scripts\python.exe -m uvicorn app.main:app --port 9000 --reload

```

Scalar docs: **<http://127.0.0.1:9000/docs>**

### Terminal 2: Start `rag-backend` (Port `8000`)

```powershell
cd "C:\Users\HP\Documents\RAG backend\rag-backend"
python -m venv venv
.\venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env

```

Edit `rag-backend\.env`:

```env
GEMINI_API_KEY=your_real_gemini_api_key_here
CHAT_MODEL=gemini-3.5-flash-lite
EMBEDDING_MODEL=gemini-embedding-001
CHROMA_DIR=./chroma_db
EMBED_BATCH_SIZE=100
HYBRID_CANDIDATES=20
RERANK_POOL=10
ANONYMIZED_TELEMETRY=False

# Connect to llm-gateway (see Section 8)
GATEWAY_URL=[http://127.0.0.1:9000](http://127.0.0.1:9000)
GATEWAY_API_KEY=

```

Start the RAG server:

```powershell
.\venv\Scripts\python.exe -m uvicorn app.main:app --port 8000 --reload

```

Scalar docs: "<http://127.0.0.1:8000/docs>"

## 8. API Key Provisioning & Wiring the Gateway

Because `gateway.db` stores only **SHA-256 hashes**, raw `gw_...` keys are shown once at creation time.

> **Important Working-Directory Rule:** `DB_PATH=./data/gateway.db` is relative to your current directory. Always `cd` into `llm-gateway\llm-gateway` before running `create_key.py`.

1. **Mint an internal key for `rag-backend` and a client key for callers:**

```powershell
cd "C:\Users\HP\Documents\RAG backend\llm-gateway\llm-gateway"

# Service key used by rag-backend -> llm-gateway
..\venv\Scripts\python.exe create_key.py rag-backend --rpm 1000

# Client key used by external callers -> /rag/ask
..\venv\Scripts\python.exe create_key.py demo-client --rpm 30

2. **Paste the `rag-backend` key into `rag-backend\.env**` as `GATEWAY_API_KEY=gw_...` and restart Terminal 2.
3. **Verify end-to-end proxy & usage logging** in Terminal 3:
```powershell
$key = "gw_paste_demo_client_key_here"
$body = '{"question": "What was the Reliability Score and Tampering Probability obtained in Table II?", "top_k": 4, "mode": "hybrid_rerank"}'
Invoke-RestMethod -Uri [http://127.0.0.1:9000/rag/ask](http://127.0.0.1:9000/rag/ask) -Method Post -Headers @{"X-API-Key" = $key} -ContentType "application/json" -Body $body | ConvertTo-Json -Depth 6

# Check token, cost, cache hit, and latency analytics
Invoke-RestMethod -Uri [http://127.0.0.1:9000/admin/usage](http://127.0.0.1:9000/admin/usage) -Headers @{"X-Admin-Token" = "your_secret_admin_token"} | ConvertTo-Json -Depth 5

## 9. Running the Evaluation Harness

With `rag-backend` running on port `8000` and `ieee paper.pdf` uploaded:

```powershell
cd "C:\Users\HP\Documents\RAG backend\rag-backend"
.\venv\Scripts\Activate.ps1

# 1. Retrieval-only benchmark (Hit@1, Hit@3, Hit@5, MRR, PageRecall, latency)
python eval/run_eval.py --out eval/results

# 2. End-to-end answer & citation precision benchmark
python eval/run_eval.py --answers --delay 2 --out eval/results_answers

```

Outputs are saved as `results.json` and `report.md` inside the target output folder.

---

## 10. Docker Setup

Start **Docker Desktop**, ensure `.env` is configured, stop any local Uvicorn instance on port `8000`, and run:

```powershell
cd "C:\Users\HP\Documents\RAG backend\rag-backend"
docker compose up --build

```

Useful commands:

```powershell
docker compose up -d        # Start in background
docker compose logs -f      # Follow logs
docker compose down         # Stop and remove container

```

`./chroma_db` is mounted as a persistent volume so indexed documents survive container restarts.

---

## 11. API Reference

### RAG Backend Endpoints (`http://127.0.0.1:8000`)

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Health check (`{"status": "ok"}`) |
| `POST` | `/upload` | Upload and index a `.pdf` or `.txt` file |
| `GET` | `/documents` | List indexed documents and chunk counts |
| `DELETE` | `/documents/{filename}` | Delete a document from ChromaDB and rebuild BM25 |
| `POST` | `/ask` | Ask a question (`mode`: `"hybrid"`, `"vector"`, `"hybrid_rerank"`) |
| `POST` | `/ask/stream` | Stream answer tokens in real time followed by page sources |
| `POST` | `/eval/compare` | Benchmark all 3 retrieval modes on one question |
| `GET` | `/docs` | Interactive Scalar API docs |

### LLM Gateway Endpoints (`http://127.0.0.1:9000`)

| Method | Path | Auth Header | Description |
| --- | --- | --- | --- |
| `GET` | `/health` | None | Health check (`{"status": "ok"}`) |
| `POST` | `/v1/chat` | `X-API-Key` | Direct LLM completion with caching, RPM limits, and provider failover |
| `POST` | `/rag/ask` | `X-API-Key` | Authenticated proxy forwarding requests to `rag-backend` (`/ask`) |
| `GET` | `/admin/usage` | `X-Admin-Token` | Total, per-key, and per-provider token, cost, cache, and latency metrics |
| `GET` | `/docs` | None | Interactive Scalar API docs |

---

## 12. Configuration Reference

### `rag-backend/.env`

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `GEMINI_API_KEY` | Yes | — | Google AI Studio API key |
| `CHAT_MODEL` | No | `gemini-3.5-flash-lite` | Model used for answer generation and reranking |
| `EMBEDDING_MODEL` | No | `gemini-embedding-001` | Model used for chunk and query embeddings |
| `CHROMA_DIR` | No | `./chroma_db` | Persistent ChromaDB directory |
| `EMBED_BATCH_SIZE` | No | `100` | Texts per embedding batch request |
| `HYBRID_CANDIDATES` | No | `20` | Candidate pool size from vector & BM25 before RRF |
| `RERANK_POOL` | No | `10` | Top RRF candidates scored by LLM when `mode="hybrid_rerank"` |
| `GATEWAY_URL` | No | `""` | Gateway base URL (`http://127.0.0.1:9000`); blank calls Gemini directly |
| `GATEWAY_API_KEY` | No | `""` | `gw_...` service key registered in `llm-gateway` |

### `llm-gateway/llm-gateway/.env`

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `GEMINI_API_KEY` | Yes* | `""` | Google AI Studio key (*at least one provider key required) |
| `GROQ_API_KEY` | No | `""` | Groq API key for fast inference / failover |
| `PROVIDER_ORDER` | No | `gemini,groq` | Comma-separated provider failover priority |
| `ADMIN_TOKEN` | Yes | — | Secret token for `GET /admin/usage` |
| `DB_PATH` | No | `./data/gateway.db` | SQLite database path |
| `CACHE_TTL_SECONDS` | No | `3600` | Cache TTL in seconds (`0` disables caching) |
| `RAG_URL` | No | `http://127.0.0.1:8000` | Downstream `rag-backend` URL for `/rag/ask` |

---

## 13. Troubleshooting (Real Issues & Fixes)

* **`Set-Location : A positional parameter cannot be found that accepts argument 'backend\rag-backend'`**
* **Fix:** Wrap paths with spaces in double quotes: `cd "C:\Users\HP\Documents\RAG backend\rag-backend"`.

* **`ModuleNotFoundError: No module named 'scalar_fastapi'` or `'rank_bm25'**`
* **Fix:** Activate the service's virtual environment first (`.\venv\Scripts\Activate.ps1`) or invoke the venv's Python directly (`.\venv\Scripts\python.exe -m uvicorn ...`).

* **`{"detail":"Invalid API key."}` right after running `create_key.py**`
* **Cause:** `create_key.py` was executed from a parent directory, writing to a separate `data/gateway.db`.
* **Fix:** `cd` into `llm-gateway\llm-gateway` first, create a new key, and retry.

* **`sqlite3.IntegrityError: UNIQUE constraint failed: api_keys.name`**
* **Cause:** Key names in `api_keys` must be unique, and raw keys cannot be retrieved once SHA-256 hashed.
* **Fix:** Mint a key with a new unique name (e.g., `demo-client-2`, `rag-backend-2`).

* **Citations show `"page": null` after upgrading from Phase 1**
* **Fix:** Delete `rag-backend\chroma_db`, restart `rag-backend`, and re-upload your PDFs.

* **Repeated `hybrid_rerank` benchmark runs show `~670 ms` instead of `~4,200 ms**`
* **Cause:** `llm-gateway` served cached rerank responses from SQLite.
* **Fix:** Set `CACHE_TTL_SECONDS=0` in `llm-gateway` when measuring cold-cache latency.

* **PowerShell `curl` fails with `URL rejected` or `json_invalid**`
* **Fix:** Use `Invoke-RestMethod` or save JSON to `body.json` and pass `--data "@body.json"` to `curl.exe`.

## 14. Security Notes

* **Never commit `.env`, `chroma_db/`, or `data/gateway.db`.** Verify with `git status` before every commit.
* **API keys are hashed at rest:** `gateway.db` stores only SHA-256 hashes of `gw_...` keys.
* **Network exposure:** In production, expose only `llm-gateway` (port `9000`, protected by `X-API-Key` and RPM rate limits) behind HTTPS and keep `rag-backend` (port `8000`) on a private internal network.

---

## 15. Roadmap

* [x] **Phase 1:** Core FastAPI RAG pipeline with ChromaDB, Gemini embeddings, structured JSON answers, and Docker support.
* [x] **Phase 2:** Page-aware PDF ingestion, hybrid retrieval (`BM25Okapi` + vector via RRF), opt-in LLM reranking, and `llm-gateway` integration (auth, RPM rate limiting, caching, multi-provider routing, usage analytics).
* [x] **Phase 3:** 20-question labeled evaluation harness (`eval/run_eval.py`), stopword filtering experiment, and end-to-end citation precision benchmarks.
* [ ] **Phase 4:**
* Automated `pytest` unit and API test suites for both `rag-backend` and `llm-gateway`.
* SSE streaming routed through `llm-gateway` (`/v1/chat/stream` and `/rag/ask/stream`) with token/cost tracking.
* Unified multi-service `docker-compose.yml` and cloud deployment with a live public endpoint.
