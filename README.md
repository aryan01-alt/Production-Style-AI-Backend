# Production-Style RAG AI Backend

A document question-answering API built with **FastAPI**, **Google Gemini**, **ChromaDB**, **BM25 (`rank-bm25`)**, and **Docker**, with interactive API docs powered by **Scalar**.

Upload a PDF or TXT file, ask questions in plain English, and get structured answers grounded in the document's own text—complete with **page-numbered inline `[n]` citations**, **hybrid retrieval (vector + keyword BM25 with Reciprocal Rank Fusion)**, **optional LLM reranking**, **LLM Gateway routing** (for multi-provider fallback, caching, rate limiting, and token/cost tracking), and a **labeled evaluation harness**.

---

## Table of Contents

1. [What It Does](#1-what-it-does)
2. [How It Works (Architecture & Retrieval Pipeline)](#2-how-it-works-architecture--retrieval-pipeline)
3. [Evaluation Benchmarks (Phase 3)](#3-evaluation-benchmarks-phase-3)
4. [Tech Stack](#4-tech-stack)
5. [Project Structure](#5-project-structure)
6. [Before You Start](#6-before-you-start)
7. [Setup and Run (Local)](#7-setup-and-run-local)
8. [Connecting `rag-backend` to `llm-gateway`](#8-connecting-rag-backend-to-llm-gateway)
9. [Running the Evaluation Harness (`eval/run_eval.py`)](#9-running-the-evaluation-harness-evalrun_evalpy)
10. [Setup and Run (Docker)](#10-setup-and-run-docker)
11. [Using the API](#11-using-the-api)
12. [Configuration Reference](#12-configuration-reference)
13. [Troubleshooting (Real Issues & Fixes)](#13-troubleshooting-real-issues--fixes)
14. [Security Notes](#14-security-notes)
15. [Roadmap / Next Steps](#15-roadmap--next-steps)

---

## 1. What It Does

- **Document Ingestion (`POST /upload`):** Extracts text page-by-page from `.pdf` (`pypdf`) and `.txt` files, splits text into overlapping chunks (`800` chars, `150` overlap) tagged with source filename and page number, embeds them in batches via Gemini, and stores them in ChromaDB while rebuilding an in-memory BM25 keyword index.
- **Hybrid Retrieval + Optional Reranking (`POST /ask`):**
  - **`vector`:** Pure dense semantic search using `gemini-embedding-001` and ChromaDB cosine similarity.
  - **`hybrid` (Default):** Combines dense vector rankings and stopword-filtered `BM25Okapi` keyword rankings via **Reciprocal Rank Fusion (RRF)**—achieving 100% Hit@1 on exact-term queries at virtually zero added latency (`~1 ms` over vector search).
  - **`hybrid_rerank` (Opt-in):** Passes the top RRF candidate pool to an LLM judge that scores each passage `0–10` for relevance before selecting `top_k`.
- **Grounded Answers with Page-Level Citations:** Returns `answer` (with inline `[1]`, `[2]` markers), `confidence` (`high`, `medium`, `low`), and `citations` (`id`, `source`, `page`, and exact `text` snippet). Only passages actually cited by the model are returned.
- **Streaming Answers (`POST /ask/stream`):** Streams the response token-by-token as plain text followed by numbered page sources.
- **Gateway Integration:** Routes chat and reranking LLM calls through `llm-gateway` (`GATEWAY_URL`) when configured, unlocking automatic prompt caching, rate limiting (`RPM`), multi-provider failover, and per-key cost/latency analytics (`/admin/usage`).
- **Labeled Evaluation Harness (`eval/run_eval.py`):** Benchmarks `vector`, `hybrid`, and `hybrid_rerank` side-by-side on Hit@1, Hit@3, Hit@5, MRR, PageRecall, latency (mean, p50, p95), and end-to-end citation precision.

---

## 2. How It Works (Architecture & Retrieval Pipeline)

```text
 INGESTION (POST /upload)                  RETRIEVAL & GENERATION (POST /ask)
 ========================                  ==================================
 PDF / TXT file                            Question + mode ("vector" | "hybrid" | "hybrid_rerank")
      |                                         |
      v                                         +-------------------------+
 Extract text per page                          |                         |
 (page 1..N for PDF, 0 for TXT)                 v                         v
      |                                    Embed Query              BM25 Tokenize
      v                                 (RETRIEVAL_QUERY)         (lowercase + stopword filter)
 Split into chunks                              |                         |
 (800 chars, 150 overlap)                       v                         v
      |                                  ChromaDB Cosine           BM25Okapi Top-N
      v                                   Search Top-N             Keyword Hits
 Embed chunks in batches                        |                         |
 (RETRIEVAL_DOCUMENT)                           +------------+------------+
      |                                                      |
      v                                                      v
 Upsert to ChromaDB (./chroma_db)                  Reciprocal Rank Fusion (RRF)
 + Rebuild in-memory BM25Okapi index                         |
                                            +----------------+----------------+
                                            | (mode="hybrid")                 | (mode="hybrid_rerank")
                                            v                                 v
                                       Top-K Chunks                     LLM Reranker (0-10)
                                            |                           via LLM Gateway -> Top-K
                                            +----------------+----------------+
                                                             |
                                                             v
                                              Grounded Prompt + JSON Schema
                                                via LLM Gateway (/v1/chat)
                                                             |
                                                             v
                                            Answer with [n] + Confidence + Citations

```

### Key Design Choices

* **Deterministic Chunk IDs:** IDs are derived from a SHA-1 prefix of the filename (`{sha1[:10]}_{index}`), so re-uploading an updated file cleanly replaces old chunks without duplicates.
* **Stopword-Filtered BM25:** Common English function words (`a`, `the`, `what`, `how`, `is`, etc.) are stripped before `BM25Okapi` scoring so generic question phrasing does not pull irrelevant pages up the keyword ranking.
* **Graceful Rerank Fallback:** If the reranker LLM returns malformed JSON or times out, `_rerank()` logs a warning and falls back to the RRF-fused ranking without breaking the user's request.
* **Zero-Hallucination Citations:** The model outputs `used_sources` indices (`[1, 2]`), and the backend maps those indices directly back to the retrieved `Hit` objects (`source`, `page`, `text`).

---

## 3. Evaluation Benchmarks (Phase 3)

Evaluated on a **20-question labeled benchmark** (`eval/questions.json`) built from an IEEE research paper (`ieee paper.pdf`), split into **13 exact-term questions** (specific table metrics, model names, algorithms, filenames) and **7 semantic/conceptual questions** (paraphrased workflow and limitation queries).

### Retrieval & End-to-End Citation Results

| Mode | Overall Hit@1 | Hit@3 | MRR | Exact-Term Hit@1 (n=13) | Semantic Hit@1 (n=7) | Citation Precision | p50 Retrieval Latency* |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **`vector`** | 70.0% | 100.0% | 0.833 | 61.5% | 85.7% | 81.5% | `0.63 s` (`629 ms`) |
| **`hybrid` (with stopwords)** | **90.0%** | **100.0%** | **0.950** | **100.0%** | 71.4% | **90.2%** | **`0.62 s` (`630 ms`)** |
| **`hybrid_rerank`** | **95.0%** | **100.0%** | **0.975** | 92.3–100.0% | **100.0%** | 89.5% | `4.20 s` (`4204 ms`) |

**Latency measured on uncached runs (`eval/results/`). Query embedding takes ~625 ms; RRF fusion adds ~1 ms; LLM reranking adds ~3.6 s p50 (`10.6 s` p95).*

### Key Takeaways from Evaluation

1. **Hybrid search is the default:** Moving from `vector` to `hybrid` raised exact-term Hit@1 from **61.5% to 100%** (moving 6 exact-term questions from rank 2–3 to rank 1) and improved end-to-end **Citation Precision from 81.5% to 90.2%** at virtually zero latency cost (`+1 ms`).
2. **Stopword filtering improved semantic ranking:** Adding `_STOPWORDS` to `_tokenize()` raised `hybrid` overall MRR from `0.933` to `0.950` and semantic MRR from `0.810` to `0.857`.
3. **LLM reranking is opt-in:** `hybrid_rerank` achieves the highest ceiling (**95% Hit@1**, **0.975 MRR**, **100% PageRecall**), but adds `~3.6 s` p50 latency for the extra LLM scoring pass—making it ideal as an opt-in mode (`"mode": "hybrid_rerank"`) for high-stakes queries.

---

## 4. Tech Stack

| Layer | Technology |
| --- | --- |
| **API Framework** | FastAPI + Uvicorn |
| **LLM & Embeddings** | Google Gemini (`google-genai`, `gemini-embedding-001`, `gemini-3.5-flash-lite`) |
| **Vector Store** | ChromaDB (persistent HNSW cosine index on disk) |
| **Keyword Retrieval** | `rank-bm25` (`BM25Okapi` + Reciprocal Rank Fusion) |
| **PDF Extraction** | `pypdf` (page-by-page extraction) |
| **HTTP Client (Gateway)** | `httpx` |
| **Validation & Config** | Pydantic v2 + `pydantic-settings` |
| **Interactive API Docs** | Scalar (`scalar-fastapi`) |
| **Containerization** | Docker + Docker Compose |

---

## 5. Project Structure

```text
RAG backend/
├── llm-gateway/                     # Multi-provider LLM gateway service (port 9000)
└── rag-backend/                     # RAG service (port 8000)
    ├── app/
    │   ├── __init__.py
    │   ├── config.py                # Pydantic settings loaded from .env
    │   ├── schemas.py               # Request/response models (AskRequest, Citation, CompareResponse)
    │   ├── rag_service.py           # PDF/TXT extraction, chunking, embeddings, BM25, RRF, rerank, generation
    │   └── main.py                  # FastAPI endpoints (/upload, /ask, /ask/stream, /eval/compare, /documents)
    ├── eval/
    │   ├── questions.json           # 20 labeled benchmark questions (exact + semantic)
    │   ├── run_eval.py              # CLI evaluation harness (--answers, --delay, --out)
    │   ├── results/                 # Baseline evaluation report (results.json, report.md)
    │   ├── results_stopwords/       # Stopword filter experiment results
    │   └── results_answers/         # End-to-end answer & citation precision results
    ├── chroma_db/                   # Persistent vector index (auto-created on first run)
    ├── .env.example                 # Environment variable template
    ├── .env                         # Local secrets (gitignored)
    ├── Dockerfile
    ├── docker-compose.yml
    ├── requirements.txt
    └── README.md

```

---

## 6. Before You Start

Ensure the following are installed:

* **Python 3.10 or 3.11+** (avoid pre-release alpha builds such as 3.16 alpha, which lack wheels for `chromadb`).
* **Git**
* **Google AI Studio API Key:** Create one in [Google AI Studio](https://aistudio.google.com/).
* **Docker Desktop** (optional, for containerized deployment).

Verify your tools:

```powershell
python --version
git --version
docker --version

```

---

## 7. Setup and Run (Local)

### Step 1: Clone and Navigate to `rag-backend`

> **Windows Path Tip:** Because the parent folder `RAG backend` contains a space, always wrap full paths in quotes in PowerShell (`cd "C:\Users\HP\Documents\RAG backend\rag-backend"`).

```powershell
git clone [https://github.com/aryan01-alt/Production-Style-AI-Backend-.git](https://github.com/aryan01-alt/Production-Style-AI-Backend-.git)
cd "Production-Style-AI-Backend-\rag-backend"

```

### Step 2: Create and Activate a Virtual Environment

**Windows (PowerShell):**

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1

```

*(If PowerShell blocks script execution, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` and re-activate.)*

**macOS / Linux:**

```bash
python3 -m venv venv
source venv/bin/activate

```

### Step 3: Install Dependencies

```powershell
python -m pip install -r requirements.txt

```

Key dependencies installed include `fastapi`, `uvicorn`, `google-genai`, `chromadb`, `pypdf`, `rank-bm25==0.2.2`, `httpx`, `pydantic-settings`, and `scalar-fastapi`.

### Step 4: Configure `.env`

Copy `.env.example` to `.env` in the `rag-backend` root folder:

```powershell
Copy-Item .env.example .env

```

Edit `.env` (no quotes or spaces around `=`):

```env
GEMINI_API_KEY=your_real_gemini_api_key_here
CHAT_MODEL=gemini-3.5-flash-lite
EMBEDDING_MODEL=gemini-embedding-001
CHROMA_DIR=./chroma_db
EMBED_BATCH_SIZE=100
HYBRID_CANDIDATES=20
RERANK_POOL=10
ANONYMIZED_TELEMETRY=False

# Optional: Route LLM chat & rerank calls through llm-gateway
GATEWAY_URL=
GATEWAY_API_KEY=

```

### Step 5: Start the RAG Server

```powershell
uvicorn app.main:app --port 8000 --reload

```

Open **http://127.0.0.1:8000/docs** to view the Scalar API UI.

---

## 8. Connecting `rag-backend` to `llm-gateway`

When `GATEWAY_URL` is configured, `rag-backend` sends both its reranking calls and structured answer generation calls through `llm-gateway` (`POST /v1/chat`), giving you response caching, rate limiting, provider failover, and per-service cost tracking.

### Step 1: Start `llm-gateway` on Port 9000

Open a **separate terminal**, navigate to the inner `llm-gateway` directory (where `app/` and `create_key.py` live), and start Uvicorn using the gateway's virtual environment:

```powershell
cd "C:\Users\HP\Documents\RAG backend\llm-gateway\llm-gateway"
..\venv\Scripts\python.exe -m uvicorn app.main:app --port 9000 --reload

```

### Step 2: Mint API Keys in the Gateway's Directory

> **Important SQLite Path Note:** `create_key.py` writes to `./data/gateway.db` relative to your current working directory. Always run `create_key.py` from inside `llm-gateway\llm-gateway` so keys are saved to the exact database the server reads.

```powershell
cd "C:\Users\HP\Documents\RAG backend\llm-gateway\llm-gateway"

# 1. Service key for rag-backend -> gateway calls
..\venv\Scripts\python.exe create_key.py rag-backend --rpm 1000

# 2. Client key for external callers hitting /rag/ask on port 9000
..\venv\Scripts\python.exe create_key.py demo-client --rpm 30

```

### Step 3: Add the Gateway Key to `rag-backend/.env` and Restart

Copy the `gw_...` key printed for `rag-backend` into `rag-backend/.env`:

```env
GATEWAY_URL=[http://127.0.0.1:9000](http://127.0.0.1:9000)
GATEWAY_API_KEY=gw_paste_rag_backend_key_here

```

Restart `rag-backend` on port `8000`.

### Step 4: Verify End-to-End Proxy & Usage Tracking

Test calling `/rag/ask` through the gateway on port `9000`:

```powershell
$key = "gw_paste_demo_client_key_here"
$body = '{"question": "What was the Reliability Score and Tampering Probability obtained in Table II?", "top_k": 4, "mode": "hybrid_rerank"}'
Invoke-RestMethod -Uri [http://127.0.0.1:9000/rag/ask](http://127.0.0.1:9000/rag/ask) -Method Post -Headers @{"X-API-Key" = $key} -ContentType "application/json" -Body $body | ConvertTo-Json -Depth 6

```

Inspect gateway usage and cache savings (confirming `rag-backend` logs both rerank and generation requests):

```powershell
Invoke-RestMethod -Uri [http://127.0.0.1:9000/admin/usage](http://127.0.0.1:9000/admin/usage) -Headers @{"X-Admin-Token" = "your_admin_token"} | ConvertTo-Json -Depth 5

```

---

## 9. Running the Evaluation Harness (`eval/run_eval.py`)

With `rag-backend` running on port `8000` and your target PDF indexed:

1. **Retrieval-only benchmark** (compares `vector`, `hybrid`, and `hybrid_rerank` rankings and latency without generating full answers):
```powershell
python eval/run_eval.py --out eval/results

```

2. **End-to-end answer & citation precision benchmark** (calls `/ask` for every question in every mode and checks whether the cited pages match `expected_pages`): powershell
python eval/run_eval.py --answers --delay 2 --out eval/results_answers

Each run writes `results.json` (per-question ranks, latencies, and cited pages) and `report.md` (summary tables broken down by `exact` vs. `semantic` questions).

---

## 10. Setup and Run (Docker)

1. Start **Docker Desktop** and wait until the engine is running (`docker version`).
2. Ensure `rag-backend/.env` exists with your `GEMINI_API_KEY`.
3. Stop any local Uvicorn instance using port `8000`.
4. Build and start the container:

```powershell
docker compose up --build

```

Useful Docker commands:

```powershell
docker compose up -d        # Run in detached mode
docker compose logs -f      # Stream container logs
docker compose down         # Stop and remove container

```

`./chroma_db` is mounted as a persistent volume so indexed documents survive container restarts.

---

## 11. Using the API

### Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Health check (`{"status": "ok"}`) |
| `POST` | `/upload` | Upload and index a `.pdf` or `.txt` file |
| `GET` | `/documents` | List indexed documents and chunk counts |
| `DELETE` | `/documents/{filename}` | Delete a document from ChromaDB and rebuild BM25 |
| `POST` | `/ask` | Ask a question; returns `answer`, `confidence`, and `citations` |
| `POST` | `/ask/stream` | Stream answer tokens in real time followed by page sources |
| `POST` | `/eval/compare` | Run `vector`, `hybrid`, and `hybrid_rerank` on one question for benchmarking |
| `GET` | `/docs` | Interactive Scalar API documentation |

### Example `/ask` Request & Response

**Request (`POST /ask`):**

```json
{
  "question": "What was the Reliability Score and Tampering Probability obtained in Table II?",
  "top_k": 4,
  "mode": "hybrid"
}

```

* `top_k`: Number of chunks to retrieve (`1` to `10`, default `4`).
* `mode`: `"hybrid"` (default), `"vector"`, or `"hybrid_rerank"`.

**Response:**

```json
{
  "answer": "For the tested evidence sample in Table II, the Reliability Score was 60.54% and the Tampering Probability was 33.7% [1][2].",
  "confidence": "high",
  "citations": [
    {
      "id": 1,
      "source": "ieee paper.pdf",
      "page": 7,
      "text": "C. Performance Results ... For the tested evidence sample, the system produced a Reliability Score of 60.54%, with an AI Generation Probability of 39.46%, Tampering Probability of 33.7%..."
    }
  ]
}

```

### PowerShell Quick Commands

```powershell
# Upload a PDF
curl.exe -X POST "[http://127.0.0.1:8000/upload](http://127.0.0.1:8000/upload)" -F "file=@ieee paper.pdf"

# Ask a question using Invoke-RestMethod
$body = '{"question": "Which three vision models are used for AI analysis in Section IV?", "top_k": 4, "mode": "hybrid"}'
Invoke-RestMethod -Uri [http://127.0.0.1:8000/ask](http://127.0.0.1:8000/ask) -Method Post -ContentType "application/json" -Body $body | ConvertTo-Json -Depth 6

# Stream an answer
Set-Content -Path body.json -Value '{"question": "Summarize the system workflow.", "top_k": 4, "mode": "hybrid"}'
curl.exe -N -X POST "[http://127.0.0.1:8000/ask/stream](http://127.0.0.1:8000/ask/stream)" -H "Content-Type: application/json" --data "@body.json"

```

---

## 12. Configuration Reference

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `GEMINI_API_KEY` | Yes | — | Google AI Studio API key |
| `CHAT_MODEL` | No | `gemini-3.5-flash-lite` | Model used for answer generation and LLM reranking |
| `EMBEDDING_MODEL` | No | `gemini-embedding-001` | Model used for document and query embeddings |
| `CHROMA_DIR` | No | `./chroma_db` | Directory for persistent ChromaDB storage |
| `EMBED_BATCH_SIZE` | No | `100` | Maximum texts embedded per API call |
| `HYBRID_CANDIDATES` | No | `20` | Candidate pool size retrieved from both vector and BM25 before RRF fusion |
| `RERANK_POOL` | No | `10` | Number of top RRF chunks scored by the LLM when `mode="hybrid_rerank"` |
| `GATEWAY_URL` | No | `""` | Base URL of `llm-gateway` (e.g., `http://127.0.0.1:9000`); if empty, calls Gemini directly |
| `GATEWAY_API_KEY` | No | `""` | `gw_...` API key registered in `llm-gateway` for `rag-backend` |
| `ANONYMIZED_TELEMETRY` | No | Chroma default | Set to `False` to suppress ChromaDB telemetry logs |

---

## 13. Troubleshooting (Real Issues & Fixes)

Every error below was encountered and resolved while building Phases 1–3:

* **`Set-Location : A positional parameter cannot be found that accepts argument 'backend\rag-backend'`**
* **Cause:** PowerShell splits unquoted paths containing spaces (`RAG backend`).
* **Fix:** Always quote the path: `cd "C:\Users\HP\Documents\RAG backend\rag-backend"`.

* **`ModuleNotFoundError: No module named 'scalar_fastapi'` (or `'rank_bm25'`) when running `uvicorn**`
* **Cause:** Running global `uvicorn` without activating the virtual environment (`(venv)` missing from prompt).
* **Fix:** Activate the venv first (`.\venv\Scripts\Activate.ps1`) or invoke the venv interpreter directly (`.\venv\Scripts\python.exe -m uvicorn app.main:app --port 8000 --reload`).

* **`sqlite3.IntegrityError: UNIQUE constraint failed: api_keys.name` in `create_key.py**`
* **Cause:** A key with that client name already exists in `gateway.db` (which stores only SHA-256 hashes, so raw keys cannot be retrieved).
* **Fix:** Create a key with a new unique name (e.g., `python create_key.py demo-client-3 --rpm 30`).

* **`{"detail":"Invalid API key."}` when calling `http://127.0.0.1:9000/rag/ask**`
* **Cause:** `create_key.py` was executed from a parent directory, creating a separate `data/gateway.db` instead of writing to `llm-gateway\llm-gateway\data\gateway.db`.
* **Fix:** `cd` into `llm-gateway\llm-gateway` before running `create_key.py`.

* **Citations show `"page": null` or old schema after upgrading from Phase 1 to Phase 2**
* **Cause:** Chunks indexed in Phase 1 did not store `page` metadata in ChromaDB.
* **Fix:** Delete `./chroma_db` (`Remove-Item -Recurse -Force .\chroma_db`), restart the server, and re-upload your PDFs.

* **Artificially fast `hybrid_rerank` latency (`~670 ms` instead of `~4,200 ms`) on repeated evaluation runs**
* **Cause:** `llm-gateway` cached identical reranking prompts from earlier evaluation runs.
* **Fix:** Measure uncached retrieval latency on a cold cache or clear/disable gateway cache when benchmarking raw model latency.

* **`ValidationError: gemini_api_key Field required`**
* **Cause:** `.env` is missing, named `.env.txt`, or placed inside `app/` instead of the `rag-backend/` root.
* **Fix:** Ensure `.env` sits next to `requirements.txt` with `GEMINI_API_KEY=...` on one line.

* **`502 Bad Gateway` from `/ask` or `/upload**`
* **Cause:** Upstream Gemini API rejected the request (invalid key, `429` rate limit, or retired `CHAT_MODEL` name).
* **Fix:** Check the error message in the response body or list valid models via `python -c "from google import genai; from app.config import settings; c=genai.Client(api_key=settings.gemini_api_key); [print(m.name) for m in c.models.list()]"`.

* **PowerShell `curl` fails with `URL rejected` or `json_invalid**`
* **Cause:** PowerShell strips quotes from inline JSON strings.
* **Fix:** Use `Invoke-RestMethod` or save JSON to `body.json` and pass `--data "@body.json"` to `curl.exe`.

---

## 14. Security Notes

* **Never commit `.env` or `data/gateway.db`.** Both are excluded in `.gitignore` and `.dockerignore`. Verify with `git status` before pushing.
* **Direct port `8000` has no auth:** In production, expose only `llm-gateway` (port `9000`, which enforces `X-API-Key` auth and RPM rate limits) and keep `rag-backend` (port `8000`) on a private Docker network.
* **External API data:** Uploaded document chunks and queries are transmitted to Google's Gemini API (and any fallback provider configured in `llm-gateway`).

---

## 15. Roadmap / Next Steps

* [x] **Phase 1:** Core FastAPI RAG pipeline with ChromaDB, Gemini embeddings, structured JSON answers, and Docker support.
* [x] **Phase 2:** Page-level PDF extraction, hybrid retrieval (`BM25Okapi` + vector via RRF), LLM reranking, and `llm-gateway` integration.
* [x] **Phase 3:** 20-question labeled evaluation harness (`eval/run_eval.py`), stopword filtering experiment, and end-to-end citation precision benchmarks.
* [ ] **Phase 4:**
* Automated `pytest` unit and integration test suite (chunking, stopword tokenization, RRF fusion, mocked citation filtering).
* Streaming support routed through `llm-gateway` (`/v1/chat/stream` and `/rag/ask/stream`) with token/cost accounting.
* Expanding the evaluation set to 30+ questions across multiple documents and comparing Gemini vs. Groq p95 latency via `/admin/usage`.
* Cloud deployment with Docker Compose and a live public endpoint.
