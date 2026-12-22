import inspect
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, cast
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
        payload["response_format"] = {"type": "json_object"}  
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
async def stream_gemini(
    prompt: str, system: str | None, temperature: float, usage: dict
) -> AsyncIterator[str]:
    global _gemini_client
    if not settings.gemini_api_key:
        raise ProviderError("GEMINI_API_KEY is not set")
    if _gemini_client is None:
        _gemini_client = genai.Client(api_key=settings.gemini_api_key)
    config = types.GenerateContentConfig(system_instruction=system, temperature=temperature)
    raw_stream: Any = _gemini_client.aio.models.generate_content_stream(
        model=settings.gemini_model, contents=prompt, config=config
    )
    stream = await raw_stream if inspect.isawaitable(raw_stream) else raw_stream
    async for chunk in cast(AsyncIterator[Any], stream):
        meta = chunk.usage_metadata
        if meta:
            usage["input_tokens"] = meta.prompt_token_count or usage["input_tokens"]
            usage["output_tokens"] = meta.candidates_token_count or usage["output_tokens"]
        if chunk.text:
            yield chunk.text
async def stream_groq(prompt: str, system: str | None, temperature: float, usage: dict) -> AsyncIterator[str]:
    if not settings.groq_api_key:
        raise ProviderError("GROQ_API_KEY is not set")
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    payload = {
        "model": settings.groq_model,
        "messages": messages,
        "temperature": temperature,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    async with httpx.AsyncClient(timeout=settings.provider_timeout_s) as client:
        async with client.stream(
            "POST",
            f"{settings.groq_base_url}/chat/completions",
            headers={"Authorization": f"Bearer {settings.groq_api_key}"},
            json=payload,
        ) as response:
            if response.status_code >= 400:
                body = (await response.aread()).decode(errors="ignore")[:200]
                raise ProviderError(f"HTTP {response.status_code}: {body}")
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                obj = json.loads(data)
                u = obj.get("usage") or (obj.get("x_groq") or {}).get("usage")
                if u:
                    usage["input_tokens"] = u.get("prompt_tokens", usage["input_tokens"])
                    usage["output_tokens"] = u.get("completion_tokens", usage["output_tokens"])
                choices = obj.get("choices") or []
                if choices:
                    text = (choices[0].get("delta") or {}).get("content")
                    if text:
                        yield text
STREAMERS = {"gemini": stream_gemini, "groq": stream_groq}
def model_name(provider: str) -> str:
    return {"gemini": settings.gemini_model, "groq": settings.groq_model}.get(provider, provider)