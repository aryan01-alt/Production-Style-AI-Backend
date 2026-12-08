import hashlib
import io
from collections import Counter
from typing import Any, Generator, cast

import chromadb
import httpx
from google import genai
from google.genai import types
from pypdf import PdfReader

from app.config import settings
from app.schemas import AskResponse, LLMAnswer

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

JSON_INSTRUCTIONS = (
    '\n\nRespond with ONLY a JSON object of the form '
    '{"answer": "<string>", "confidence": "high" | "medium" | "low"}. No markdown.'
)


def extract_text(file_bytes: bytes, filename: str) -> str:
    if filename.lower().endswith(".pdf"):
        reader = PdfReader(io.BytesIO(file_bytes))
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    return file_bytes.decode("utf-8", errors="ignore")


def chunk_text(text: str, chunk_size: int = 800, overlap: int = 150) -> list[str]:
    chunks = []
    start = 0
    while start < len(text):
        chunk = text[start : start + chunk_size].strip()
        if chunk:
            chunks.append(chunk)
        start += chunk_size - overlap
    return chunks


def get_embeddings(texts: list[str], task_type: str) -> list[list[float]]:
    """Embed in batches to respect the API's per-request limit."""
    all_embeddings: list[list[float]] = []
    size = settings.embed_batch_size
    for i in range(0, len(texts), size):
        batch = texts[i : i + size]
        response = client.models.embed_content(
            model=settings.embedding_model,
            contents=cast(Any, batch),
            config=types.EmbedContentConfig(task_type=task_type),
        )
        for emb in response.embeddings or []:
            all_embeddings.append(list(emb.values or []))
    return all_embeddings


def ingest_document(file_bytes: bytes, filename: str) -> int:
    text = extract_text(file_bytes, filename)
    chunks = chunk_text(text)
    if not chunks:
        return 0

    embeddings = get_embeddings(chunks, task_type="RETRIEVAL_DOCUMENT")

    collection.delete(where={"source": filename})

    prefix = hashlib.sha1(filename.encode()).hexdigest()[:10]
    collection.add(
        ids=[f"{prefix}_{i}" for i in range(len(chunks))],
        documents=chunks,
        embeddings=embeddings,
        metadatas=[{"source": filename} for _ in chunks],
    )
    return len(chunks)


def list_documents() -> list[dict]:
    data = collection.get(include=["metadatas"])
    counts = Counter(m["source"] for m in data["metadatas"])
    return [{"filename": name, "chunks": n} for name, n in counts.items()]


def delete_document(filename: str) -> int:
    existing = collection.get(where={"source": filename})
    n = len(existing["ids"])
    if n:
        collection.delete(where={"source": filename})
    return n


def retrieve_context(question: str, top_k: int = 4) -> list[str]:
    total = collection.count()
    if total == 0:
        return []
    query_embedding = get_embeddings([question], task_type="RETRIEVAL_QUERY")[0]
    n = min(top_k, total)
    while n >= 1:
        try:
            results = collection.query(query_embeddings=[query_embedding], n_results=n)
            return results["documents"][0] if results["documents"] else []
        except RuntimeError:
            n -= 1  # the index could not return n neighbours, try fewer
    raise RuntimeError("Vector index is inconsistent. Delete chroma_db and re-upload your documents.")


def build_prompt(question: str, chunks: list[str]) -> str:
    context = "\n\n---\n\n".join(chunks)
    return (
        "Answer the user's question using ONLY the context below. "
        "If the context does not contain the answer, say so and set confidence to 'low'.\n\n"
        f"Context:\n{context}\n\n"
        f"Question: {question}"
    )


def _clean_json(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`").strip()
        if t.lower().startswith("json"):
            t = t[4:]
    return t.strip()


def _generate_via_gateway(prompt: str) -> LLMAnswer:
    r = httpx.post(
        f"{settings.gateway_url}/v1/chat",
        headers={"X-API-Key": settings.gateway_api_key},
        json={"prompt": prompt + JSON_INSTRUCTIONS, "json_mode": True, "temperature": 0.1},
        timeout=90,
    )
    r.raise_for_status()
    return LLMAnswer.model_validate_json(_clean_json(r.json()["text"]))


def ask_structured(question: str, top_k: int = 4) -> AskResponse:
    chunks = retrieve_context(question, top_k)
    if not chunks:
        return AskResponse(
            answer="No documents have been uploaded yet.",
            confidence="low",
            source_chunks=[],
        )

    prompt = build_prompt(question, chunks)
    if settings.gateway_url:
        llm = _generate_via_gateway(prompt)
    else:
        response = client.models.generate_content(
            model=settings.chat_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=LLMAnswer,
            ),
        )
        if not response.text:
            raise ValueError("Gemini returned an empty response.")
        llm = LLMAnswer.model_validate_json(response.text)

    return AskResponse(
        answer=llm.answer,
        confidence=llm.confidence,
        source_chunks=chunks,
    )


def ask_stream(question: str, top_k: int = 4) -> Generator[str, None, None]:
    chunks = retrieve_context(question, top_k)
    if not chunks:
        yield "No documents have been uploaded yet."
        return

    stream = client.models.generate_content_stream(
        model=settings.chat_model,
        contents=build_prompt(question, chunks),
    )
    for part in stream:
        if part.text:
            yield part.text