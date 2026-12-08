import os
from unittest.mock import MagicMock, patch

os.environ.setdefault("GEMINI_API_KEY", "test-key")
os.environ.setdefault("GATEWAY_URL", "")

from fastapi.testclient import TestClient
from app.main import app
from app.rag_service import Hit, _rrf, _tokenize, ask_structured, chunk_text

client = TestClient(app)


def test_chunk_text_overlap_and_non_empty():
    text = "A" * 1000 + "B" * 1000
    chunks = chunk_text(text, chunk_size=800, overlap=150)
    assert len(chunks) == 4
    assert len(chunks[0]) == 800
    # Verify 150-char overlap between chunk 0 and chunk 1
    assert chunks[0][-150:] == chunks[1][:150]


def test_tokenize_removes_stopwords_and_lowercases():
    tokens = _tokenize("What was the Reliability Score in Table II?")
    assert "what" not in tokens
    assert "was" not in tokens
    assert "the" not in tokens
    assert "in" not in tokens
    assert tokens == ["reliability", "score", "table", "ii"]


def test_rrf_fuses_and_ranks_shared_hits_higher():
    h1 = Hit(id="doc_1", text="exact match", source="paper.pdf", page=7)
    h2 = Hit(id="doc_2", text="vector match", source="paper.pdf", page=2)
    h3 = Hit(id="doc_3", text="bm25 only", source="paper.pdf", page=5)

    # doc_1 appears in both rankings -> highest combined RRF score
    fused = _rrf([[h2, h1], [h1, h3]], k=60)
    assert [h.id for h in fused] == ["doc_1", "doc_2", "doc_3"]
    assert fused[0].score > fused[1].score


@patch("app.rag_service._llm_json")
@patch("app.rag_service.retrieve")
def test_ask_structured_filters_only_used_citations(mock_retrieve, mock_llm_json):
    mock_retrieve.return_value = [
        Hit(id="1", text="Page 2 passage", source="paper.pdf", page=2),
        Hit(id="2", text="Reliability Score was 60.54%.", source="paper.pdf", page=7),
    ]
    mock_llm_json.return_value = (
        '{"answer": "The score was 60.54% [2].", "confidence": "high", "used_sources": [2]}'
    )

    res = ask_structured("What was the Reliability Score?", top_k=2, mode="hybrid")
    assert res.confidence == "high"
    assert len(res.citations) == 1
    assert res.citations[0].id == 2
    assert res.citations[0].page == 7


def test_health_endpoint():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}