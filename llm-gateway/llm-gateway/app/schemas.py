from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    prompt: str = Field(..., min_length=1)
    system: str | None = None
    json_mode: bool = False
    temperature: float = Field(default=0.2, ge=0, le=2)
    use_cache: bool = True


class ChatResponse(BaseModel):
    text: str
    provider: str
    model: str
    cached: bool
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: float
    fallback_errors: list[str] = []
