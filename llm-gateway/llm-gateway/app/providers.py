"""One async function per LLM provider. Each returns an LLMResult or raises ProviderError."""
from dataclasses import dataclass

import httpx
from google import genai
from google.genai import types

from app.config import settings


class ProviderError(Exception):
    pass


@dataclass
class LLMResult:
    text: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int


_gemini_client: genai.Client | None = None


async def call_gemini(prompt: str, system: str | None, json_mode: bool, temperature: float) -> LLMResult:
    global _gemini_client
    if not settings.gemini_api_key:
        raise ProviderError("GEMINI_API_KEY is not set")
    if _gemini_client is None:
        _gemini_client = genai.Client(api_key=settings.gemini_api_key)

    config = types.GenerateContentConfig(
        system_instruction=system,
        temperature=temperature,
        response_mime_type="application/json" if json_mode else None,
    )
    response = await _gemini_client.aio.models.generate_content(
        model=settings.gemini_model, contents=prompt, config=config
    )
    if not response.text:
        raise ProviderError("Gemini returned an empty response")
    usage = response.usage_metadata
    return LLMResult(
        text=response.text,
        provider="gemini",
        model=settings.gemini_model,
        input_tokens=(usage.prompt_token_count or 0) if usage else 0,
        output_tokens=(usage.candidates_token_count or 0) if usage else 0,
    )


async def call_groq(prompt: str, system: str | None, json_mode: bool, temperature: float) -> LLMResult:
    """Groq uses the OpenAI-compatible API, so this also works for OpenAI/OpenRouter/etc.
    by changing GROQ_BASE_URL and the key."""
    if not settings.groq_api_key:
        raise ProviderError("GROQ_API_KEY is not set")

    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    payload: dict = {"model": settings.groq_model, "messages": messages, "temperature": temperature}
    if json_mode:
        payload["response_format"] = {"type": "json_object"}  # prompt must mention "JSON"

    async with httpx.AsyncClient(timeout=settings.provider_timeout_s) as client:
        response = await client.post(
            f"{settings.groq_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.groq_api_key}"},
            json=payload,
        )
    if response.status_code >= 400:
        raise ProviderError(f"HTTP {response.status_code}: {response.text[:200]}")
    data = response.json()
    usage = data.get("usage") or {}
    return LLMResult(
        text=data["choices"][0]["message"]["content"] or "",
        provider="groq",
        model=settings.groq_model,
        input_tokens=usage.get("prompt_tokens", 0),
        output_tokens=usage.get("completion_tokens", 0),
    )


PROVIDERS = {"gemini": call_gemini, "groq": call_groq}
