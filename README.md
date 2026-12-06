# Production-Style RAG AI Backend

A document question-answering API. Upload a PDF or TXT file, ask questions about it, and get answers grounded in the document's own text, with the exact source passages returned alongside every answer.

Built with **FastAPI**, **Google Gemini**, **ChromaDB** and **Docker**, with interactive API docs powered by **Scalar**.

---

## Table of contents

1. [What it does](#1-what-it-does)
2. [How it works](#2-how-it-works)
3. [Tech stack](#3-tech-stack)
4. [Project structure](#4-project-structure)
5. [Before you start](#5-before-you-start)
6. [Setup and run (local)](#6-setup-and-run-local)
7. [Setup and run (Docker)](#7-setup-and-run-docker)
8. [Using the API](#8-using-the-api)
9. [Configuration reference](#9-configuration-reference)
10. [Troubleshooting](#10-troubleshooting)
11. [Security notes](#11-security-notes)
12. [Ideas for next steps](#12-ideas-for-next-steps)

---

## 1. What it does

- **Upload** `.pdf` and `.txt` files. Text is extracted, split into chunks, embedded and stored.
- **Ask** questions in plain English. The API finds the most relevant chunks and asks Gemini to answer using only that context.
- **Structured answers:** every `/ask` response contains `answer`, `confidence` (`high`, `medium` or `low`) and `source_chunks`. The sources are the real retrieved passages, not text the model made up.
- **Streaming answers:** `/ask/stream` sends the answer token by token as it is generated.
- **Document management:** list what is indexed and delete a document. Re-uploading a file with the same name replaces the old chunks instead of duplicating them.
- **Persistent storage:** your index survives restarts.
- **Docker ready:** one command starts the whole thing, with a built-in healthcheck.

---

## 2. How it works

 Upload                                   Ask
 ------                                   ---
 PDF / TXT file                           Question
      |                                        |
      v                                        v
 Extract text                            Embed the question
      |                                  (RETRIEVAL_QUERY)
      v                                        |
 Split into chunks                             v
 (800 chars, 150 overlap)               Search ChromaDB for the
      |                                 top_k most similar chunks
      v                                        |
 Embed chunks in batches                       v
 (RETRIEVAL_DOCUMENT)                   Build a prompt:
      |                                 "answer ONLY from this context"
      v                                        |
 Store in ChromaDB  <--- on disk               v
 (./chroma_db)                          Gemini generates the answer
                                               |
                                               v
                                        Return answer + confidence
                                        + the real source chunks

Key design choices:

- The model only returns `answer` and `confidence`. Your code attaches `source_chunks` from retrieval, so sources can never be invented.
- Chunk IDs are deterministic (based on the filename), so re-uploading a file replaces it cleanly.
- Embeddings are sent in batches of 100 to stay within API limits.
- Gemini failures (bad key, quota, wrong model) return a clear `502` message instead of a raw crash.

---

## 3. Tech stack

| Part | Tool |
| Web framework | FastAPI + Uvicorn |
| LLM and embeddings | Google Gemini (`google-genai`) |
| Vector database | ChromaDB (persistent, on disk) |
| PDF parsing | pypdf |
| Validation and settings | Pydantic, pydantic-settings |
| API docs | Scalar (`scalar-fastapi`) |
| Containers | Docker and Docker Compose |

---

## 4. Project structure

rag-backend/
├── app/
│   ├── __init__.py        # empty, marks "app" as a package
│   ├── config.py          # settings loaded from .env
│   ├── schemas.py         # request and response models
│   ├── rag_service.py     # extraction, chunking, embeddings, retrieval, generation
│   └── main.py            # FastAPI routes
├── .env.example           # template for your secrets (safe to commit)
├── .env                   # YOUR real key (never commit, created by you)
├── .gitignore
├── .dockerignore
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── README.md

`chroma_db/` is created automatically the first time you run the app. It holds your indexed documents.

---

## 5. Before you start

You need:

- **Python 3.11 or newer** (3.10 also worked in testing). Do not use alpha or pre-release versions such as 3.16 alpha, because some libraries have no builds for them.
- **Git**
- **A Gemini API key.** Create one for free in [Google AI Studio](https://aistudio.google.com/).
- **Docker Desktop** (only if you want to run with Docker).

Check your versions:

```bash
python --version
git --version
docker --version
```

---

## 6. Setup and run (local)

### Step 1: Get the code

```bash
git clone https://github.com/aryan01-alt/Production-Style-AI-Backend-.git
cd Production-Style-AI-Backend-
```

Make sure you are inside the folder that contains `app/`, `Dockerfile` and `requirements.txt`. If the project sits inside a subfolder, `cd` into it first.

### Step 2: Create a virtual environment

**Windows (PowerShell):**

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
```

If PowerShell blocks the script, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, then try again.

**macOS / Linux:**

```bash
python3 -m venv venv
source venv/bin/activate
```

Your prompt should now start with `(venv)`.

### Step 3: Install dependencies

```bash
python -m pip install -r requirements.txt
```

If `chromadb` fails to install on Windows with a "Microsoft Visual C++ 14.0 required" error, install **Build Tools for Visual Studio** (C++ workload) and run the command again.

### Step 4: Add your API key

Copy the template:

**Windows (PowerShell):** `Copy-Item .env.example .env`

**macOS / Linux:** `cp .env.example .env`

Open `.env` and set your real key, with no spaces and no quotes:

```env
GEMINI_API_KEY=your_real_key_here
CHAT_MODEL=gemini-3.5-flash-lite
ANONYMIZED_TELEMETRY=False
```

The file must be named exactly `.env` and sit next to `requirements.txt`, not inside `app/`.

### Step 5: Start the server

```bash
uvicorn app.main:app --reload
```

You should see `Application startup complete`. Open the interactive docs:

**http://127.0.0.1:8000/docs**

Stop the server with `Ctrl+C`.

---

## 7. Setup and run (Docker)

1. Start **Docker Desktop** and wait until it says the engine is running. Check with `docker version`: you should see both a Client and a Server section.
2. Make sure `.env` exists (Step 4 above).
3. Stop any local `uvicorn` server, because both use port 8000.
4. Build and start:

```bash
docker compose up --build
```

5.When you see `Application startup complete`, open **http://127.0.0.1:8000/docs**.

Handy commands:

```bash
docker compose up -d        # start in the background
docker compose logs -f      # follow the logs (Ctrl+C leaves it running)
docker compose down         # stop and remove the container
```

Your indexed documents are stored in `./chroma_db` on your machine (mounted as a volume), so they survive restarts. The container has a healthcheck that calls `/health` every 30 seconds.

---

## 8. Using the API

### Endpoints

| Method | Path | What it does |
| GET | `/health` | Check that the server is alive |
| POST | `/upload` | Upload and index a `.pdf` or `.txt` file |
| GET | `/documents` | List indexed documents and chunk counts |
| DELETE | `/documents/{filename}` | Remove a document from the index |
| POST | `/ask` | Ask a question, get a structured JSON answer |
| POST | `/ask/stream` | Ask a question, get the answer streamed as plain text |
| GET | `/docs` | Interactive API documentation (Scalar) |

### Easiest way: the Scalar docs page

Open `http://127.0.0.1:8000/docs`, pick an endpoint in the left sidebar and use the **Test Request** button.

Recommended first test, in order:

1. `GET /health` returns `{"status": "ok"}`
2. `POST /upload` with a small `.txt` or `.pdf` file returns `filename` and `chunks_indexed` (above 0)
3. `GET /documents` shows your file
4. `POST /ask` with the body below returns an answer with sources
5. Upload the same file again. `GET /documents` should show the **same** chunk count, not double

```json
{"question": "What is this document about?", "top_k": 4}
```

`top_k` is how many chunks to retrieve (1 to 10, default 4).

### Example `/ask` response

```json
{
  "answer": "The document explains ...",
  "confidence": "high",
  "source_chunks": [
    "First retrieved passage ...",
    "Second retrieved passage ..."
  ]
}
```

If the context does not contain the answer, the model says so and sets `confidence` to `low`. If nothing has been uploaded yet, you get a "No documents have been uploaded yet" answer.

### Using curl

**macOS / Linux:**

```bash
curl -X POST "http://127.0.0.1:8000/upload" -F "file=@mydoc.pdf"

curl -X POST "http://127.0.0.1:8000/ask" \
  -H "Content-Type: application/json" \
  -d '{"question": "Summarize the document.", "top_k": 4}'

curl -N -X POST "http://127.0.0.1:8000/ask/stream" \
  -H "Content-Type: application/json" \
  -d '{"question": "Summarize the document.", "top_k": 4}'
```

**Windows PowerShell** (quoting JSON on the command line is unreliable in PowerShell, so use a file):

```powershell
curl.exe -X POST "http://127.0.0.1:8000/upload" -F "file=@mydoc.pdf"

Set-Content -Path body.json -Value '{"question": "Summarize the document.", "top_k": 4}'

curl.exe -X POST "http://127.0.0.1:8000/ask" -H "Content-Type: application/json" --data "@body.json"

curl.exe -N -X POST "http://127.0.0.1:8000/ask/stream" -H "Content-Type: application/json" --data "@body.json"
```

The `-N` flag turns off buffering so you see the stream arrive live.

### Deleting a document

Use the filename exactly as `GET /documents` shows it. Special characters must be URL-encoded (a space becomes `%20`, a `+` becomes `%2B`). In Scalar, type or paste the plain name into the `filename` field and it will be encoded for you.

---

## 9. Configuration reference

All settings live in `.env` (or real environment variables). Names are not case sensitive.

| Variable | Required | Default | Meaning |
| `GEMINI_API_KEY` | Yes | none | Your Google AI Studio key |
| `CHAT_MODEL` | No | `gemini-3.5-flash-lite` | Model used to generate answers |
| `EMBEDDING_MODEL` | No | `gemini-embedding-001` | Model used to embed text |
| `CHROMA_DIR` | No | `./chroma_db` | Where the vector database is stored |
| `EMBED_BATCH_SIZE` | No | `100` | Texts per embedding request |
| `ANONYMIZED_TELEMETRY` | No | ChromaDB default | Set to `False` to silence ChromaDB's telemetry warnings |

**Model names change over time.** Google retires models, so if you get a `404` or "no longer available" error, list the models your key can use:

```bash
python -c "from google import genai; from app.config import settings; c=genai.Client(api_key=settings.gemini_api_key); [print(m.name) for m in c.models.list()]"
```

Pick a name with `flash` in it, remove the `models/` prefix, and set it as `CHAT_MODEL` in `.env`. Then restart the server.

---

## 10. Troubleshooting

Every problem below was hit while building this project, so the fixes are tested.

**`pip install` says "Could not open requirements file"**
You are in the wrong folder. `cd` into the folder that contains `requirements.txt`.

**The editor underlines imports like `chromadb` or `pydantic_settings` in red**
Your editor is using a different Python than your virtual environment. In VS Code, click the Python version in the bottom-right corner and choose the interpreter ending in `venv\Scripts\python.exe` (or `venv/bin/python`), then run **Developer: Reload Window**.

**`ValidationError ... gemini_api_key Field required`**
The app cannot find your key. Check that `.env` (not `.env.example`, not `.env.txt`) is in the project root, contains `GEMINI_API_KEY=...` on one line with no quotes or spaces, and is saved.

**`AttributeError: module 'chroma_db' has no attribute 'PersistentClient'`**
Typo. The library is `chromadb` (no underscore). `chroma_db` is only the name of the data folder.

**Opening `http://127.0.0.1:8000` shows `{"detail":"Not Found"}`**
Normal. There is no page at `/`. Go to `/docs`.

**`/ask` returns `502 Bad Gateway`**
Gemini rejected the request, and the reason is in the response body (`Upstream Gemini API error: ...`). Common causes:

- Model not found or "no longer available": change `CHAT_MODEL` (see the configuration section).
- Invalid API key: check `GEMINI_API_KEY`.
- Quota or rate limit (`429`): wait a minute and try again.

**`POST /upload` returns `400`**
The file is not a `.pdf` or `.txt`, no file was attached, or no text could be extracted. Scanned PDFs are images and need OCR, which is not included.

**`DELETE` returns `404 Document not found`**
You sent the placeholder `{filename}` or a name that does not match exactly. Copy the name from `GET /documents`.

**PowerShell curl fails with "URL rejected" or `json_invalid`**
PowerShell mangles quotes in inline JSON. Save the JSON to `body.json` and use `--data "@body.json"` as shown above.

**`failed to connect to the docker API ... dockerDesktopLinuxEngine`**
Docker Desktop is not running. Start it, wait for "Engine running", check with `docker version`, then retry. If it will not start, run `wsl --update` in an administrator PowerShell and restart your PC.

**`port is already allocated` or address already in use**
Something else is using port 8000, usually a local `uvicorn` or an earlier container. Stop it with `Ctrl+C` or `docker compose down`.

**`Failed to send telemetry event ... capture() takes 1 positional argument`**
Harmless ChromaDB telemetry noise caused by a library version mismatch. Add `ANONYMIZED_TELEMETRY=False` to `.env`. If it persists, run `python -m pip install "posthog<6"`.

**`ModuleNotFoundError` inside Docker**
A package is missing from `requirements.txt`. Add it and rebuild with `docker compose up --build`.

**Changes to `.env` have no effect**
Restart the server. For Docker, run `docker compose down` and then `docker compose up`.

---

## 11. Security notes

- **Never commit `.env`.** It holds your API key. `.gitignore` and `.dockerignore` already exclude it, but run `git status` before every commit and check.
- If a key is ever pushed to a public repository, deleting the file is not enough because it stays in the Git history. Create a new key in Google AI Studio and delete the old one.
- This API has **no authentication**. Do not expose it to the public internet as is. Add API-key or token auth first.
- Uploaded text is sent to Google's Gemini API for embedding and answering. Do not upload documents you are not allowed to share with that service.

---

## 12. Ideas for next steps

- API-key authentication on all endpoints
- CORS middleware if a web frontend will call the API
- Smarter chunking (split by paragraphs or sentences)
- OCR support for scanned PDFs
- Support for more file types (DOCX, Markdown)
- Automated tests with pytest
- Per-user or per-project collections instead of one shared index
- A simple chat frontend

---

Built step by step with FastAPI, Gemini, ChromaDB and Docker. If something does not work for you, check the troubleshooting section first, since most problems are listed there.
