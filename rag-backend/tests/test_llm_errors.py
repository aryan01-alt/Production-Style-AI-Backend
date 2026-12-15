from fastapi.testclient import TestClient

from app import rag_service as rs
from app.main import app


def _one_hit(question, top_k, mode):
    return [rs.Hit(id="x1", text="Some passage.", source="doc.pdf", page=2)]


def test_malformed_model_output_returns_a_clean_502(monkeypatch):
    monkeypatch.setattr(rs, "retrieve", _one_hit)
    monkeypatch.setattr(rs, "_llm_json", lambda prompt, temperature=0.1: "this is not json at all")
    r = TestClient(app).post("/ask", json={"question": "What is this?", "top_k": 2})
    assert r.status_code == 502
    assert "unexpected format" in r.json()["detail"]


def test_missing_field_in_model_output_returns_502(monkeypatch):
    monkeypatch.setattr(rs, "retrieve", _one_hit)
    monkeypatch.setattr(rs, "_llm_json", lambda prompt, temperature=0.1: '{"confidence": "high"}')
    r = TestClient(app).post("/ask", json={"question": "What is this?", "top_k": 2})
    assert r.status_code == 502


def test_valid_model_output_still_works(monkeypatch):
    monkeypatch.setattr(rs, "retrieve", _one_hit)
    monkeypatch.setattr(
        rs, "_llm_json",
        lambda prompt, temperature=0.1: '{"answer": "It is a passage [1].", "confidence": "high", "used_sources": [1]}',
    )
    r = TestClient(app).post("/ask", json={"question": "What is this?", "top_k": 2})
    assert r.status_code == 200
    body = r.json()
    assert body["confidence"] == "high" and body["citations"][0]["page"] == 2
