# Production-Style AI Backend

![tests](https://github.com/aryan01-alt/Production-Style-AI-Backend/actions/workflows/tests.yml/badge.svg)

A two-service document question-answering (RAG) backend built with Python, FastAPI, ChromaDB, and Docker Compose. Upload PDF or TXT files, ask questions in plain English, and receive grounded answers with inline citations, exact source passages, and PDF page numbers.

- **Public LLM Gateway (Port `9000`):** Authenticates clients via API keys (including self-serve `demo` keys and `full` keys), enforces per-key rate limits and quotas, serves the `/demo` web UI, caches responses, logs token usage and estimated costs, fails over automatically between Google Gemini and Groq, and proxies RAG routes internally.
- **Private Hybrid RAG Service (Port `8000`):** Ingests PDFs/TXTs asynchronously via background jobs into ChromaDB with embedding quota pacing and retry/backoff, caches query embeddings, retrieves passages using dense vector search fused with stopword-filtered BM25 via Reciprocal Rank Fusion (RRF), optionally reranks via the gateway, and returns cited answers (standard or streamed).

---

## Key Facts

| Item | Value |
| :--- | :--- |
| **Public entry point** | LLM Gateway (`port 9000`). Uses `env_file:` in Docker Compose and binds to `127.0.0.1:9000` behind Cloudflare Tunnel. |
| **Private service** | RAG Backend (`expose: 8000` internal-only in Docker Compose). Has no authentication of its own—**never expose publicly**. |
| **LLM providers** | Google Gemini (primary) and Groq (fallback). Order set by `PROVIDER_ORDER`. |
| **Embeddings** | Gemini `gemini-embedding-001`, called directly from the RAG backend with quota pacing, retry/backoff, and query-embedding caching. |
| **Vector database** | ChromaDB, local and persistent (`chroma_db/`). |
| **Keyword search** | BM25, held in memory and rebuilt from ChromaDB at startup and after each upload/delete. |
| **Other storage** | SQLite (`gateway.db`): SHA-256 hashed API keys, key roles/quotas, IP-hash limits, and request usage log. |
| **Authentication** | Client header: `X-API-Key`. Admin header: `X-Admin-Token` (or Bearer token in `/demo` usage panel). |
| **Demo UI** | Interactive `/demo` page with one-click demo keys, quota display, progress polling, and side-by-side search comparison. |
| **Stack** | Python 3.11+, FastAPI, Uvicorn, Pydantic, Docker Compose. |
| **Interactive API docs** | Scalar UI at `/docs` on both services. |

### What It Can Do

- Index `.pdf` and `.txt` files page by page via background jobs (`202 Accepted` + `GET /rag/jobs/{job_id}` polling, or `?wait=true`), preserving exact PDF page numbers per passage.
- Answer questions with inline citations (`[1]`, `[2]`), returning filename, page number, and exact source text.
- Support three retrieval modes (`vector`, `hybrid`, `hybrid_rerank`) and compare them side by side in `/demo`.
- Stream answers token-by-token using Server-Sent Events (SSE).
- Issue self-serve `demo` keys (`POST /demo/key`) with expiry, total request caps, `GET /me` quota inspection, and read-only enforcement (`403` on `DELETE /rag/documents/...`, `/v1/chat`, and overwriting existing filenames).
- Track requests, tokens, estimated cost, cache hit rate, TTFT, and per-provider/model breakdowns in the `/demo` Usage and Cost panel.
- Fail over automatically from Gemini to Groq, pace/retry embedding calls, and cache repeated LLM and query-embedding requests.
- Measure retrieval quality (`Hit@k`, `MRR`, `PageRecall`, citation precision) via an evaluation suite.

### What It Is Not

- **Not multi-user isolated:** Visitors share one document index unless `DEMO_ALLOW_UPLOAD=false` or separate collections are added.
- **Not horizontally scalable:** SQLite, local ChromaDB, in-memory job tracking, cache, and rate limiter assume a single instance of each service.
- **No OCR:** Scanned/image-only PDFs yield no extractable text and return `400`.
- **No CAPTCHA by default:** IP/subnet caps (`2` keys/IP/day, `200` keys/day, `30` demo uploads/day) bound abuse, but VPN/IP rotation is still possible without Turnstile.

---

## Architecture

```mermaid
flowchart TD
    Client((Client App / Browser)) -->|requests via gateway| GW_API[Gateway API & /demo<br/>main.py / demo.html]

    subgraph LLM_GATEWAY [LLM GATEWAY - Port 9000]
        GW_API -->|estimates cost via| Pricing[Cost Pricing<br/>pricing.py]
        GW_API -->|calls generate| Router[Provider Failover Router<br/>llm.py]
        GW_API -->|checks and sets| Cache[TTL Response Cache<br/>cache.py]
        GW_API -->|delegates auth & roles| Auth[Auth, Roles & Rate Limiter<br/>security.py]
        GW_API -->|logs usage & demo keys| DB[(SQLite Key & Usage Store<br/>db.py)]
        GW_API -->|reads settings| GW_Cfg[Gateway Config<br/>config.py]
        GW_API -->|validates| GW_Sch[Gateway Schemas<br/>schemas.py]
        Auth -->|verifies keys| DB
        CLI[API Key CLI<br/>create_key.py] -->|creates keys in| DB
        Router -->|invokes calls| Providers[Gemini & Groq Providers<br/>providers.py]
    end

    subgraph HYBRID_RAG [HYBRID RAG SERVICE - Internal Port 8000]
        RAG_API[RAG API<br/>main.py] -->|queues jobs via| Jobs[Background Job Tracker<br/>jobs.py]
        Jobs -->|delegates to| RAG_Svc[Hybrid RAG Service<br/>rag_service.py]
        RAG_API -->|delegates to| RAG_Svc
        RAG_API -->|validates| RAG_Sch[RAG Schemas & Citations<br/>schemas.py]
        RAG_Svc -->|reads settings| RAG_Cfg[RAG Config<br/>config.py]
        RAG_Svc -->|indexes & searches| Chroma[(ChromaDB Vector Store)]
    end

    subgraph EXTERNAL [EXTERNAL PROVIDERS]
        Gemini[Google Gemini]
        Groq[Groq Provider]
    end

    GW_API -->|proxies /rag/* & /jobs/*| RAG_API
    RAG_Svc -.->|calls /v1/chat| GW_API
    RAG_Svc -->|embeds via Gemini| Gemini
    Providers -->|calls Gemini API| Gemini
    Providers -.->|fails over to| Groq
```

---

## How It Works

1. **Document Upload & Background Jobs (`POST /rag/upload` → `GET /rag/jobs/{job_id}`):** Uploads return `202` with a `job_id` (or block synchronously if `?wait=true` is passed). A serialized ingestion worker (`_ingest_lock`) extracts pages with `pypdf`, chunks text into 800-character passages with 150-character overlap (never crossing page boundaries), embeds in batches (`RETRIEVAL_DOCUMENT`) using `EMBED_*` quota pacing and retry/backoff with progress callbacks (`extracting text` → `splitting into passages` → `embedding passages` → `saving`), stores chunks in ChromaDB using cosine distance, and rebuilds the in-memory BM25 index. Job polling is exempt from demo key rate/request limits.
2. **Question Answering (`POST /rag/ask`):** The gateway authenticates the key, checks role permissions and quotas, enforces rate limits, logs usage, and proxies the request to the RAG backend. The RAG backend embeds the query with Gemini (reusing cached query embeddings when available), runs vector search + stopword-filtered BM25, merges results with Reciprocal Rank Fusion (RRF), optionally reranks the top 12 candidates via an LLM call through the gateway, and sends the top `top_k` passages (default `4`) to `/v1/chat`.
3. **Streaming (`POST /rag/ask/stream`):** Runs the same retrieval pipeline, then streams tokens from `/v1/chat/stream` as plain text via SSE, ending with a `Sources:` list.
4. **Self-Serve Demo Keys & Read-Only Guardrails:** `POST /demo/key` (when `DEMO_KEYS_ENABLED=true`) issues a temporary `demo` key (24-hour expiry, 10 RPM, 100 requests max, up to 3 uploads of 2 MB max) bounded by salted IP/subnet (`/64` for IPv6) daily limits. Demo keys can inspect their quota via `GET /me`, and receive `403` on destructive or privileged routes (`DELETE /rag/documents/...`, `/v1/chat`, or overwriting existing filenames in the shared index).

### Retrieval Modes

| Mode | What Happens | Measured Latency | When to Use |
| :--- | :--- | :--- | :--- |
| `vector` | Embedding search only. | ~0.63 s (p50) | Simple baseline or comparison. |
| `hybrid` | Vector + BM25 keyword search merged with RRF. | ~0.63 s (p50) | **Recommended default.** Best speed/accuracy balance, especially for exact terms, codes, and names. |
| `hybrid_rerank` | Hybrid search, then an LLM re-scores the top 12 candidates (0–10). | ~4.2 s (p50), 10.6 s (p95) | Accuracy matters more than speed. Falls back to `hybrid` if reranking fails. |

### Gateway Rules

- **Authentication & Roles:** Client routes require `X-API-Key`. Existing keys migrate to `role=full` with no expiry; auto-provisioned keys use `role=demo`. Keys are stored only as SHA-256 hashes (lost keys cannot be recovered, only replaced).
- **Rate Limiting & Quotas:** Per-key sliding 60-second window (`429` with `Retry-After`; rejected requests are not logged), plus optional `expires_at` and `max_requests` caps on demo keys.
- **Caching:** In-memory LRU cache with TTL (`CACHE_TTL_S=3600`, `CACHE_MAX_ITEMS=1000`), keyed by hash of prompt, system text, JSON mode, and temperature. Cleared on restart.
- **Failover:** Providers are tried in `PROVIDER_ORDER`. Errors or timeouts (`PROVIDER_TIMEOUT_S=30`) skip to the next provider. For streaming, failover only occurs **before the first token**; mid-stream failures emit an `error` event.
- **Disconnects:** Client disconnects during streaming log partial usage with status `499`.

---

## What We Implemented & Achieved

- **Self-serve demo onboarding (`/demo`):** Added one-click `POST /demo/key` provisioning, `GET /me` quota/role inspection, remaining request/upload/expiry indicators, hidden delete controls for demo keys, and clearer error states for expired/exhausted keys.
- **Read-only & shared-index protections:** Enforced `403` on destructive/admin routes for demo keys and added `document_exists` checks so demo users cannot replace showcase PDFs (such as `IEEE.pdf`) by re-uploading the same filename.
- **Async upload jobs, quota pacing & query-embedding cache:** Added `rag-backend/app/jobs.py` (`202` + `GET /rag/jobs/{job_id}` polling, `?wait=true`), `on_batch` / `on_progress` hooks in `rag_service.py`, and `EMBED_*` pacing, retry/backoff, and query-embedding caching to prevent `429 RESOURCE_EXHAUSTED` spikes and reduce repeat query latency.
- **Docker Compose hardening:** Configured `llm-gateway` to load settings via `env_file:` and bind exclusively to `127.0.0.1:9000` behind Cloudflare Tunnel, while keeping `rag-backend` internal-only (`expose: 8000`).
- **Configurable upload limits & schema migrations:** Added `max_upload_bytes` in `rag-backend/app/config.py` and non-destructive SQLite migrations (`role`, `expires_at`, `max_requests`, `requests_used`, `created_ip_hash`, `ttft_ms`).
- **Expanded verification & security audits:** Added frontend browser-simulation tests (`tests/frontend/`, with `node_modules/` ignored in `.gitignore`), CI coverage for the demo page, Bandit static analysis (`-ll`, `0` issues across `1,718–1,720` app/eval lines; scoped inline `# nosec B608` on hardcoded-constant queries in `db.py`), and upgraded `jsdom` to `29.1.1` to resolve [GHSA-wp8c-jm64-5g84](https://github.com/advisories/GHSA-wp8c-jm64-5g84) (`0` `npm audit` vulnerabilities, `38` passing fake-request tests).

---

## Repository Layout

```text
Production-Style-AI-Backend/
├── docker-compose.yml            # Gateway (env_file + 127.0.0.1:9000), internal rag-backend (expose: 8000), optional cloudflared
├── README.md
├── SECURITY.md
├── .gitignore                    # Ignores .env, data/, chroma_db/, node_modules/
├── .env                          # Root Compose env (e.g., TUNNEL_TOKEN; never commit)
├── rag-backend/
│   ├── app/
│   │   ├── main.py               # FastAPI routes & upload job endpoints
│   │   ├── jobs.py               # Background upload job tracker
│   │   ├── rag_service.py        # Ingestion, embedding pacing/cache, hybrid search, rerank, answering, streaming
│   │   ├── schemas.py            # Request/response & citation models
│   │   └── config.py             # Settings read from .env (incl. max_upload_bytes, EMBED_*)
│   ├── eval/                     # run_eval.py, questions.json, saved results
│   ├── tests/                    # pytest suite
│   ├── chroma_db/                # Persistent vector store (created at runtime)
│   └── Dockerfile, requirements.txt, requirements-dev.txt, .env.example, .env
└── llm-gateway/
    └── llm-gateway/              # NOTE: Nested folder with the same name
        ├── app/
        │   ├── main.py, security.py, db.py, cache.py, demo.html
        │   ├── llm.py, providers.py, pricing.py, config.py, schemas.py
        ├── tests/                # pytest gateway & stream suites + tests/frontend
        ├── create_key.py         # CLI tool to create API keys (--role, --expires-hours, --max-requests)
        ├── data/gateway.db       # SQLite database (created at runtime)
        └── Dockerfile, requirements.txt, requirements-dev.txt, .env.example, .env
```

> **Warning:** The gateway lives in a nested folder (`llm-gateway/llm-gateway/`). All local gateway commands (`venv`, `pytest`, `create_key.py`, `uvicorn`) **must** be run from this inner folder.

---

## Prerequisites

- **Git**, **Python 3.11 or 3.12** (avoid pre-release builds like 3.16 alpha), **Node.js / npm** (for `tests/frontend` browser-simulation tests), **Docker Desktop** (with WSL 2 and CPU virtualization enabled on Windows), **PowerShell 5.1+** (commands below use Windows PowerShell; macOS/Linux differences are noted).
- **Gemini API Key** (required — [Google AI Studio](https://aistudio.google.com)).
- **Groq API Key** (optional fallback — [Groq Console](https://console.groq.com); omit `groq` from `PROVIDER_ORDER` if unused).
- **Cloudflare account + domain** (optional, for a permanent public URL with SSE streaming).

---

## Quick Start with Docker (Recommended)

In `docker-compose.yml`, `llm-gateway` loads its environment via `env_file:` and binds to `127.0.0.1:9000`, while `rag-backend` stays internal to the Compose network (`expose: ["8000"]`).

1. **Clone the repository:**

   ```powershell
   git clone [https://github.com/aryan01-alt/Production-Style-AI-Backend.git](https://github.com/aryan01-alt/Production-Style-AI-Backend.git)
   cd Production-Style-AI-Backend
   ```

2. **Create `.env` files:**

   ```powershell
   Copy-Item rag-backend\.env.example rag-backend\.env
   Copy-Item llm-gateway\llm-gateway\.env.example llm-gateway\llm-gateway\.env
   ```

   Fill in `GEMINI_API_KEY` in both files, set `PROVIDER_ORDER=gemini` (or `gemini,groq` if using Groq), enable `DEMO_KEYS_ENABLED=true` and `TRUST_CLOUDFLARE_HEADERS=true` (when behind Cloudflare Tunnel on `127.0.0.1`), and set a strong random `ADMIN_TOKEN`. (Leave `GATEWAY_API_KEY` blank for step 4.)

3. **Build and start the stack** (ensure Docker Desktop is running):

   ```powershell
   docker compose up -d --build
   docker compose ps
   ```

4. **Create API keys** (printed once—copy them immediately):

   ```powershell
   docker compose exec llm-gateway python create_key.py rag-backend --rpm 1000 --role full
   docker compose exec llm-gateway python create_key.py demo --rpm 10 --role demo --expires-hours 24 --max-requests 100
   ```

   Add the `rag-backend` key to `rag-backend/.env` as `GATEWAY_API_KEY=...` and set `GATEWAY_URL=http://llm-gateway:9000`. Then recreate the RAG service:

   ```powershell
   docker compose up -d --force-recreate rag-backend
   ```

5. **Open `/demo` or verify health via CLI:**
   - Visit `http://127.0.0.1:9000/demo`, click **Get free demo key**, upload a small PDF/TXT to observe job progress, ask a question, and verify **Usage and cost** with `ADMIN_TOKEN`.
   - Or check health directly:

   ```powershell
   Invoke-RestMethod [http://127.0.0.1:9000/health](http://127.0.0.1:9000/health)
   # Expected: { "status": "ok" }
   ```

6. **Upload a document (CLI):**

   ```powershell
   # Async (returns 202 + job_id; poll GET /rag/jobs/{job_id})
   curl.exe -X POST [http://127.0.0.1:9000/rag/upload](http://127.0.0.1:9000/rag/upload) `
     -H "X-API-Key: YOUR_DEMO_KEY" `
     -F "file=@mydoc.pdf"

   # Or block until indexing completes:
   curl.exe -X POST "[http://127.0.0.1:9000/rag/upload?wait=true](http://127.0.0.1:9000/rag/upload?wait=true)" `
     -H "X-API-Key: YOUR_DEMO_KEY" `
     -F "file=@mydoc.pdf"
   ```

7. **Ask a question (CLI):**

   ```powershell
   $key = "YOUR_DEMO_KEY"
   $body = '{"question": "What is this document about?", "top_k": 4, "mode": "hybrid"}'
   Invoke-RestMethod -Uri [http://127.0.0.1:9000/rag/ask](http://127.0.0.1:9000/rag/ask) -Method Post `
     -Headers @{"X-API-Key"=$key} -ContentType "application/json" -Body $body | ConvertTo-Json -Depth 6
   ```

8. **Stream an answer (CLI)** (save JSON to a file in PowerShell to avoid quoting issues):

   ```powershell
   Set-Content -Path body.json -Value '{"question": "Summarize the document.", "top_k": 4, "mode": "hybrid"}'
   curl.exe -N -X POST [http://127.0.0.1:9000/rag/ask/stream](http://127.0.0.1:9000/rag/ask/stream) `
     -H "X-API-Key: YOUR_DEMO_KEY" `
     -H "Content-Type: application/json" `
     --data "@body.json"
   ```

9. **Explore interactive docs & usage:**
   - Scalar API Docs: `http://127.0.0.1:9000/docs`
   - Usage Report:

   ```powershell
   Invoke-RestMethod -Uri [http://127.0.0.1:9000/admin/usage](http://127.0.0.1:9000/admin/usage) `
     -Headers @{"X-Admin-Token" = "YOUR_ADMIN_TOKEN"} | ConvertTo-Json -Depth 5
   ```

10. **Stop the stack** (data persists on disk):

    ```powershell
    docker compose down
    ```

---

## Running Locally Without Docker

Open two terminals (one per service). On macOS/Linux, use `python3 -m venv venv`, `source venv/bin/activate`, and `cp .env.example .env`.

**Terminal 1: RAG Backend (Port `8000`)**

```powershell
cd rag-backend
python -m venv venv
.\venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
uvicorn app.main:app --port 8000 --reload
```

**Terminal 2: LLM Gateway (Port `9000`)**

```powershell
cd llm-gateway\llm-gateway
python -m venv venv
.\venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python create_key.py rag-backend --rpm 1000 --role full
python create_key.py demo --rpm 10 --role demo --expires-hours 24 --max-requests 100
uvicorn app.main:app --port 9000 --reload
```

Set `GATEWAY_URL=http://127.0.0.1:9000` and `GATEWAY_API_KEY=<rag-backend-key>` in `rag-backend/.env`, and keep `RAG_BACKEND_URL=http://127.0.0.1:8000` in the gateway `.env`. Restart the RAG backend after editing.

---

## Evaluation & Benchmarks

Measured on a 20-question evaluation set over an IEEE paper (13 exact-term questions with names/metrics/tables; 7 semantic/paraphrased questions):

### Retrieval Performance

| Mode | Hit@1 | Hit@3 | MRR | PageRecall | p50 Latency | p95 Latency |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `vector` | 70.0% | 100% | 0.833 | 97.5% | 629 ms | 946 ms |
| `hybrid` | 90.0% | 100% | 0.933* | 97.5% | 630 ms | 947 ms |
| `hybrid_rerank` | 95.0% | 100% | 0.975 | 100% | 4,204 ms | 10,644 ms |

*\*Removing stopwords from the BM25 tokenizer further improved `hybrid` MRR from `0.933` to `0.950` and semantic MRR from `0.810` to `0.857`.*

### Hit@1 by Question Type & End-to-End Citations

| Metric | `vector` | `hybrid` | `hybrid_rerank` |
| :--- | :---: | :---: | :---: |
| **Exact-term questions (13)** — Hit@1 | 61.5% | 100% | 100% |
| **Semantic questions (7)** — Hit@1 | 85.7% | 71.4% | 85.7% |
| **Citation hit** (cited page is correct) | 100% | 100% | 95% |
| **Citation precision** (share of cited pages correct) | 81.5% | 90.2% | 89.5% |
| **Model self-reported high confidence** | 80% | 85% | 90% |

**Key Takeaways:**

- `hybrid` is the clear default: it jumps exact-term Hit@1 from `61.5%` to `100%` and citation precision from `81.5%` to `90.2%` for ~1 ms of overhead.
- `hybrid_rerank` adds ~3.6 s at p50 for a ~1-question gain, so it is kept opt-in.

---

## Running Tests & Security Checks

Each service includes an isolated `pytest` suite (`conftest.py` uses temporary directories so local `chroma_db` and `gateway.db` files are untouched):

```powershell
# RAG Backend tests
cd rag-backend
python -m pip install -r requirements-dev.txt
python -m pytest tests -q

# LLM Gateway tests
cd ..\llm-gateway\llm-gateway
python -m pip install -r requirements-dev.txt
python -m pytest tests -q

# Demo UI browser-simulation tests & dependency audit
cd tests\frontend
npm install
npm test
npm audit

# Static security analysis with Bandit (run from repo root)
bandit -r rag-backend/app rag-backend/eval llm-gateway/llm-gateway/app -ll
bandit -r rag-backend/tests llm-gateway/llm-gateway/tests -ll --skip B101

# Retrieval evaluation (requires running RAG backend + uploaded PDF)
cd rag-backend
python eval/run_eval.py                      # Retrieval only (~1–3 min)
python eval/run_eval.py --answers --delay 2  # Includes end-to-end citation check
```

---

## Configuration Reference (.env files)

Each service reads its own `.env` file (`NAME=value`, no spaces around `=`, no quotes). In Docker Compose, `llm-gateway` loads its variables via `env_file:`. Never commit `.env` files. After editing, recreate the container with `docker compose up -d --force-recreate <service>`.

### Gateway (`llm-gateway/llm-gateway/.env`)

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `GEMINI_API_KEY` | Yes | *(empty)* | Google Gemini API key. |
| `GEMINI_MODEL` | No | `gemini-3.5-flash-lite` | Model ID without `models/` prefix. |
| `GROQ_API_KEY` | Rec. | *(empty)* | Enables Groq fallback provider. |
| `GROQ_MODEL` | No | `llama-3.3-70b-versatile` | Deployed project uses `openai/gpt-oss-20b`. |
| `GROQ_BASE_URL` | No | `https://api.groq.com/openai/v1` | Any OpenAI-compatible endpoint. |
| `PROVIDER_ORDER` | No | `gemini,groq` | Comma-separated failover priority (`gemini` if Groq unused). |
| `PROVIDER_TIMEOUT_S` | No | `30` | Timeout (seconds) before failing over. |
| `RAG_BACKEND_URL` | Yes | `http://127.0.0.1:8000` | Use `http://rag-backend:8000` in Docker. |
| `ADMIN_TOKEN` | Yes | `change-me` | Secret for `/admin/*`. Generate with `secrets.token_urlsafe(32)`. |
| `DB_PATH` | No | `./data/gateway.db` | In Docker: `/data/gateway.db` on mounted volume. |
| `CACHE_TTL_S` | No | `3600` | Cache lifetime in seconds. |
| `CACHE_MAX_ITEMS` | No | `1000` | Max cached responses. |
| `DEMO_KEYS_ENABLED` | No | `false` | Set `true` to enable one-click `POST /demo/key`. |
| `DEMO_ALLOW_UPLOAD` | No | `true` | Set `false` to disable uploads for `demo` keys (read-only showcase mode). |
| `DEMO_*` | No | *(see `.env.example`)* | Additional demo quota/expiry/upload-cap settings (TTL, RPM, max requests, max uploads, max upload bytes, daily IP/global caps). |
| `TRUST_CLOUDFLARE_HEADERS` | No | `false` | Set `true` only behind Cloudflare Tunnel on `127.0.0.1` so IP-hash rate limits read `CF-Connecting-IP`. |

### RAG Backend (`rag-backend/.env`)

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `GEMINI_API_KEY` | Yes | *(none)* | Always used for embeddings; used for answers if `GATEWAY_URL` is empty. |
| `CHAT_MODEL` | No | `gemini-3.5-flash-lite` | Used only when `GATEWAY_URL` is empty. |
| `EMBEDDING_MODEL` | No | `gemini-embedding-001` | Changing this requires deleting `chroma_db/` and re-uploading all docs. |
| `CHROMA_DIR` | No | `./chroma_db` | Vector database directory. |
| `EMBED_BATCH_SIZE` | No | `100` | Chunks per embedding API request. |
| `EMBED_*` | No | *(see `.env.example`)* | Embedding quota pacing, retry/backoff (for `429 RESOURCE_EXHAUSTED`), and query-embedding cache settings. |
| `MAX_UPLOAD_BYTES` | No | `2000000` | Backend upload ceiling (`max_upload_bytes` in `config.py`). |
| `GATEWAY_URL` | No | *(empty)* | Docker: `http://llm-gateway:9000`. Local: `http://127.0.0.1:9000`. |
| `GATEWAY_API_KEY` | If URL set | *(none)* | API key created for `rag-backend`. |
| `HYBRID_CANDIDATES` | No | `20` | Hits contributed by each retriever (vector & BM25) before RRF. |
| `RERANK_POOL` | No | `12` | Merged candidates scored by LLM reranker. |
| `ANONYMIZED_TELEMETRY` | No | Chroma default | Set `False` to silence harmless ChromaDB telemetry warnings. |

### Root Docker Compose (`.env`)

| Variable | Description |
| :--- | :--- |
| `TUNNEL_TOKEN` | Cloudflare Tunnel token (only needed for public deployment). |

---

## API Reference (Gateway, RAG, SSE & Error Codes)

### Gateway Endpoints (Port `9000`)

| Method & Path | Auth | Description |
| :--- | :--- | :--- |
| `GET /health` | None | Liveness check (`{"status": "ok"}`). |
| `GET /demo` | None | Interactive demo UI. |
| `GET /docs` | None | Scalar interactive documentation. |
| `POST /demo/key` | None | Issues a rate-limited, expiring `demo` key when `DEMO_KEYS_ENABLED=true`. |
| `GET /me` | `X-API-Key` | Returns key role, expiry, and remaining quota (exempt from rate limit). |
| `POST /v1/chat` | `X-API-Key` | Single LLM completion with cache, failover, and cost tracking (`full` keys only). |
| `POST /v1/chat/stream` | `X-API-Key` | Streamed LLM completion as SSE (`full` keys only). |
| `GET/POST/DELETE /rag/{path}` | `X-API-Key` | Proxies to the RAG backend (role/overwrite checks apply; not listed in Scalar docs, but active). |
| `GET /admin/usage` | `X-Admin-Token` / Bearer | Requests, tokens, estimated cost, cache hit rate, TTFT (by key & model). |
| `POST /admin/keys` | `X-Admin-Token` | Create an API key over HTTP (`name`, `rate_limit_per_min`, `role`, `expires_hours`, `max_requests`). |

**`/v1/chat` Body:** `prompt` (string, required), `system` (string, optional), `json_mode` (bool, default `false`), `temperature` (0–2, default `0.2`), `use_cache` (bool, default `true`).

### RAG Endpoints (Access via `/rag/*` on Gateway)

| Path | Description |
| :--- | :--- |
| `GET /health` | Liveness check. |
| `POST /upload` | Multipart form field `file` (`.pdf` or `.txt`). Returns `202` with `job_id` (or sync with `?wait=true`). |
| `GET /jobs/{job_id}` | Polls upload stage and chunk progress. |
| `GET /documents` | Lists indexed files and chunk counts. |
| `DELETE /documents/{filename}` | Removes a file from the index (`full` keys only—`demo` keys get `403`; URL-encode spaces as `%20`, `+` as `%2B`). |
| `POST /ask` | Body: `question` (min 3 chars), `top_k` (1–10, default `4`), `mode` (`vector`, `hybrid`, `hybrid_rerank`). |
| `POST /ask/stream` | Same body; returns plain-text streamed answer ending with `Sources:`. |
| `POST /search/compare` | Runs `vector`, `hybrid`, and `hybrid_rerank` side by side and returns ranked hits + timings. |

### SSE Streaming Format (`/v1/chat/stream`)

```text
event: meta
data: {"provider": "gemini", "model": "gemini-3.5-flash-lite", "fallback_errors": [], "cached": false}

event: token
data: {"text": "Caching stores "}

event: done
data: {"provider": "gemini", "model": "gemini-3.5-flash-lite", "cached": false, "input_tokens": 9, "output_tokens": 41, "tokens_estimated": false, "cost_usd": 0.0000179, "ttft_ms": 981.4, "latency_ms": 1184.9}
```

### Error Codes

- `400`: Bad upload (unsupported file type, missing file, scanned PDF with no text, or size limit exceeded).
- `401`: Missing or invalid `X-API-Key` or `X-Admin-Token`.
- `403`: Forbidden for `demo` role (e.g., `DELETE /rag/documents/...`, `/v1/chat`, or overwriting an existing document).
- `404`: Document or job not found.
- `409`: API key name already exists.
- `422`: Request body validation error.
- `429`: Per-key rate limit, quota, or provider quota (`RESOURCE_EXHAUSTED`) exceeded (check `Retry-After` header).
- `502`: Upstream failure (all LLM providers failed, RAG backend unreachable, or missing provider key).

---

## Public Deployment with Cloudflare Tunnel

Expose the gateway securely with a permanent HTTPS URL without opening router ports. *(Do **not** use `trycloudflare.com` quick tunnels—they do not support SSE streaming.)*

- **Network isolation in `docker-compose.yml`:** `llm-gateway` loads config via `env_file:` and binds to loopback only (`127.0.0.1:9000:9000`), while `rag-backend` uses `expose: ["8000"]` so it is reachable only on the internal Docker network.

1. Add a domain to Cloudflare (`dash.cloudflare.com`) and wait until it shows **Active**.
2. Go to **Networking → Tunnels → Create Tunnel**, name it `rag-stack`, choose **Docker**, and copy the token.
3. Under **Routes → Add route → Published application**, set subdomain `rag`, Type `HTTP`, URL `llm-gateway:9000`. **Never publish `rag-backend`.**
4. Add `TUNNEL_TOKEN=<your_token>` to the root `.env` file and set `TRUST_CLOUDFLARE_HEADERS=true` in the gateway `.env`.
5. Ensure `cloudflared` is configured in `docker-compose.yml`:

   ```yaml
   cloudflared:
     image: cloudflare/cloudflared:latest
     command: tunnel --no-autoupdate run
     environment:
       - TUNNEL_TOKEN=${TUNNEL_TOKEN}
     depends_on:
       - llm-gateway
     restart: unless-stopped
   ```

6. Rotate `ADMIN_TOKEN` in the gateway `.env`, then run:

   ```powershell
   docker compose up -d --build
   docker compose logs cloudflared --tail 20
   ```

---

## Operational Notes & Maintenance

- **Resetting `gateway.db` for a clean demo:** Back up `llm-gateway/llm-gateway/data/gateway.db` to `gateway.db.bak`, delete `gateway.db`, and run `docker compose up -d --force-recreate llm-gateway`. Historical estimated costs in the usage panel are local calculations, not billing invoices.
- **Embedding quota (`429 RESOURCE_EXHAUSTED`):** `gemini-embedding-001` has separate RPM/TPM limits from chat models. Tune the `EMBED_*` pacing, retry/backoff, and query-embedding cache settings in `rag-backend/.env` if you hit per-minute caps during large uploads or comparisons.

<!-- markdownlint-disable MD033 -->
<details>
<summary><strong>Day-to-Day Operations, Backups & Key Management</strong></summary>

### Everyday Docker Commands

- **Start / Rebuild:** `docker compose up -d` / `docker compose up -d --build`
- **Apply `.env` change:** `docker compose up -d --force-recreate <service>`
- **Logs:** `docker compose logs -f llm-gateway` (or `rag-backend`, `cloudflared`)
- **Stop (keeps data):** `docker compose down`

### Managing API Keys (SQLite)

```powershell
# List keys (from inner gateway folder)
python -c "import sqlite3; print(sqlite3.connect('data/gateway.db').execute('select name, role, rate_limit_per_min, active from api_keys').fetchall())"

# Deactivate a key
python -c "import sqlite3; c=sqlite3.connect('data/gateway.db'); c.execute('update api_keys set active=0 where name=?', ('demo',)); c.commit(); print('done')"
```

### Backup & Restore

State lives in `rag-backend/chroma_db` and `llm-gateway/llm-gateway/data/gateway.db` (plus your `.env` files).

```powershell
docker compose down
New-Item -ItemType Directory -Force backup | Out-Null
Copy-Item -Recurse rag-backend\chroma_db backup\chroma_db
Copy-Item llm-gateway\llm-gateway\data\gateway.db backup\gateway.db
docker compose up -d
```

</details>

<details>
<summary><strong>Troubleshooting</strong></summary>

| Symptom / Error | Likely Cause | Fix |
| :--- | :--- | :--- |
| `Could not open requirements file` or gateway tests fail with `module not found` | Wrong working directory. | `cd llm-gateway\llm-gateway` (the inner folder). |
| `Activate.ps1` blocked in PowerShell | Execution policy. | Run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once. |
| `python-dotenv could not parse statement` | Malformed `.env` line. | Ensure `NAME=value` with no quotes or stray text. |
| `502` with `404 NOT_FOUND no longer available` | Google retired the model in `GEMINI_MODEL`. | List available models (see Cheat Sheet), update `.env`, recreate service. |
| `429 RESOURCE_EXHAUSTED` during upload/compare | `gemini-embedding-001` RPM/TPM limit hit. | Adjust `EMBED_*` pacing/retry settings in `rag-backend/.env` or space out large uploads. |
| `/rag/ask` returns `502 Gateway error` | RAG backend cannot reach gateway or wrong key. | Verify `GATEWAY_URL=http://llm-gateway:9000` (Docker) and `GATEWAY_API_KEY`. |
| `RuntimeError: Cannot return the results in a contiguous 2D array` | ChromaDB HNSW index inconsistency after heavy deletes. | `docker compose down`, delete `rag-backend/chroma_db`, restart, re-upload. |
| `curl` in PowerShell fails on inline JSON | PowerShell mangles quotes. | Save JSON to `body.json` and pass `--data "@body.json"`. |
| Streaming buffers until the end | Proxy buffering or Cloudflare quick tunnel. | Use `curl.exe -N` and a named Cloudflare Tunnel. |
| `.env` change has no effect | Container not recreated. | Run `docker compose up -d --force-recreate <service>`. |
| `Failed to send telemetry event` | Harmless ChromaDB/posthog version mismatch. | Set `ANONYMIZED_TELEMETRY=False` or `pip install "posthog<6"`. |

</details>

<details>
<summary><strong>Bottlenecks, Trade-offs & Roadmap</strong></summary>

### Known Limitations

- **Uncached query embedding latency (~0.6 s):** Paid on first-time queries (mitigated on repeats by the query-embedding cache).
- **LLM reranking (~3.6 s p50):** Delays TTFT in streaming mode; kept opt-in.
- **Single-instance architecture:** SQLite, local ChromaDB, in-memory job tracking, cache, and rate-limiter cannot scale horizontally.
- **Fixed-size chunking & no OCR:** 800-char chunks can split tables/sentences; scanned PDFs are unsupported.

### Suggested Next Work

- **High:** Admin endpoints to list/deactivate keys; larger multi-document eval set; Turnstile/CAPTCHA option for `/demo/key`.
- **Medium:** Route rerank calls to a faster provider; OCR & sentence-aware chunking.
- **Lower:** Redis (cache/rate limits/jobs) + Postgres (keys/usage); per-user document collections; always-on cloud hosting (Render/Railway).

</details>

<details>
<summary><strong>Security Checklist, Audit Status & Handover Smoke Test</strong></summary>

### Security Checklist

- Never commit `.env` files, API keys, `ADMIN_TOKEN`, or `TUNNEL_TOKEN` (if leaked in Git history, rotate immediately).
- Keep `rag-backend` internal-only (`expose: 8000`); never publish port `8000`.
- Keep `llm-gateway` bound to `127.0.0.1:9000:9000` when using Cloudflare Tunnel.
- Issue low-RPM, expiring `demo` keys to external users and set spending alerts on Gemini/Groq accounts.

### Security Audit & Dependency Hardening Status

- **Bandit static analysis (`-ll`):** `0` Medium/High issues across `1,718–1,720` lines in `rag-backend/app`, `rag-backend/eval`, and `llm-gateway/llm-gateway/app`. Inline `# nosec B608` annotations are scoped specifically to hardcoded-constant SQL queries (`_AGG`, `where`, `_LLM_ENDPOINTS`) in `usage_summary()` within `llm-gateway/llm-gateway/app/db.py` rather than disabling `B608` globally.
- **Test-suite Bandit scan:** `0` Medium/High issues across `rag-backend/tests` and `llm-gateway/llm-gateway/tests` with `--skip B101` (remaining `B105`/`B404`/`B603` findings verified as test-only fixtures).
- **Frontend test dependencies:** Upgraded `jsdom` to `29.1.1` in `llm-gateway/llm-gateway/tests/frontend` to resolve the `parse5` advisory ([GHSA-wp8c-jm64-5g84](https://github.com/advisories/GHSA-wp8c-jm64-5g84)); `npm audit` reports `0` vulnerabilities and `npm test` passes (`38` fake requests).
- **Pre-commit & runtime verification:** Verified `/demo` end-to-end (one-click demo key issuance, shared-index retrieval across `IEEE.pdf` and `demon.txt`, `Refresh` behavior, `401` upstream-key error handling, and `config.py` vs. `.env` boolean overrides) and confirmed no `.env`, `gateway.db`, backup files, or secrets in the repository diff.

### Handover Smoke Test

1. Both `.env` files configured; `docker compose up -d --build` succeeds.
2. `GET /health` returns `{"status": "ok"}`.
3. `rag-backend` (`full`) and `demo` keys created; `GATEWAY_API_KEY` set in `rag-backend/.env`.
4. Visit `/demo`, request a self-serve demo key, and verify `GET /me` quota display.
5. Upload a PDF via `/rag/upload` (observe `202` + `/rag/jobs/{job_id}` progress) and confirm via `/rag/documents`.
6. Test `/rag/ask` across `vector`, `hybrid`, and `hybrid_rerank` modes with valid page citations.
7. Test `/rag/ask/stream` (tokens stream gradually, ends with `Sources:`).
8. Call `/v1/chat` twice with a `full` key and the same prompt; verify second call returns `cached: true` and `0` cost.
9. Verify `/admin/usage` logs requests, `avg_ttft_ms`, and `rag-backend` under `by_key`.
10. Both `pytest` suites, `tests/frontend`, Bandit (`-ll`), and `npm audit` pass, and `python eval/run_eval.py` generates `report.md`.

</details>

<details>
<summary><strong>Appendices: Cheat Sheet, Dependencies & Glossary</strong></summary>

### Command Cheat Sheet

- **Generate random secret:** `python -c "import secrets; print(secrets.token_urlsafe(32))"`
- **List available Gemini models** (from `rag-backend` venv):

  ```powershell
  python -c "from google import genai; from app.config import settings; c=genai.Client(api_key=settings.gemini_api_key); [print(m.name) for m in c.models.list()]"
  ```

### Core Dependencies

`fastapi==0.115.6`, `uvicorn[standard]==0.34.0`, `pydantic==2.10.4`, `pydantic-settings==2.7.0`, `google-genai==1.5.0`, `httpx==0.28.1`, `scalar-fastapi`, `python-multipart==0.0.20`, `chromadb==0.6.3`, `pypdf==5.1.0`, `rank-bm25==0.2.2`, `pytest`.

### Glossary

- **RRF (Reciprocal Rank Fusion):** Merges ranked lists by adding $1 / (60 + \text{rank})$ for each list an item appears in.
- **Hit@k:** Share of questions where a relevant result appears in the top $k$.
- **MRR (Mean Reciprocal Rank):** Average of $1 / \text{rank}$ of the first relevant result.
- **TTFT:** Time to first token in a streamed response.
- **SSE:** Server-Sent Events for streaming HTTP responses.

</details>
