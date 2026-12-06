from typing import Literal
from pydantic import BaseModel, Field


class UploadResponse(BaseModel):
    filename: str
    chunks_indexed: int


class AskRequest(BaseModel):
    question: str = Field(..., min_length=3, description="User question about uploaded docs")
    top_k: int = Field(default=4, ge=1, le=10)


class LLMAnswer(BaseModel):
    answer: str
    confidence: Literal["high", "medium", "low"]

class AskResponse(LLMAnswer):
    source_chunks: list[str]


class DocumentInfo(BaseModel):
    filename: str
    chunks: int