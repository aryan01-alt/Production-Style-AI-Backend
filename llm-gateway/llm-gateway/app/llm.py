"""Fallback orchestration: try providers in order until one succeeds."""
import asyncio

from app import providers
from app.config import settings


class AllProvidersFailed(Exception):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


async def generate(prompt: str, system: str | None, json_mode: bool, temperature: float):
    errors: list[str] = []
    names = [n.strip() for n in settings.provider_order.split(",") if n.strip()]
    for name in names:
        call = providers.PROVIDERS.get(name)
        if call is None:
            errors.append(f"{name}: unknown provider")
            continue
        try:
            result = await asyncio.wait_for(
                call(prompt, system, json_mode, temperature),
                timeout=settings.provider_timeout_s,
            )
            return result, errors
        except Exception as exc:  # rate limit, 5xx, timeout, bad key... try the next provider
            errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:200]}")
    raise AllProvidersFailed(errors)
