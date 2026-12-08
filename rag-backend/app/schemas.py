from typing import Literal
from pydantic import BaseModel, Field

Mode = Literal["vector", "hybrid", "hybrid_rerank"]


class UploadResponse(BaseModel):
    filename: str
    chunks_indexed: int


class AskRequest(BaseModel):
    question: str = Field(..., min_length=3, description="User question about uploaded docs")
    top_k: int = Field(default=4, ge=1, le=10)
    mode: Mode = "hybrid"

class LLMAnswer(BaseModel):
    answer: str
    confidence: Literal["high", "medium", "low"]
    used_sources: list[int] = []


class Citation(BaseModel):
    id: int          
    source: str     
    page: int | None  
    text: str        


class AskResponse(BaseModel):
    answer: str
    confidence: Literal["high", "medium", "low"]
    citations: list[Citation]


class DocumentInfo(BaseModel):
    filename: str
    chunks: int


class CompareRequest(BaseModel):
    question: str = Field(..., min_length=3)
    top_k: int = Field(default=5, ge=1, le=10)


class RankedHit(BaseModel):
    rank: int
    source: str
    page: int | None
    score: float
    text: str


class ModeResult(BaseModel):
    latency_ms: float  
    hits: list[RankedHit]


class CompareResponse(BaseModel):
    vector: ModeResult
    hybrid: ModeResult
    hybrid_rerank: ModeResult
    rerank_applied: bool  
