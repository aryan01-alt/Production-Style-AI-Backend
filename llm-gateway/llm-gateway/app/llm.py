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

class StreamInterrupted(Exception):
    """A provider failed after it had already sent text, so we cannot switch to another one."""
async def stream_generate(prompt: str, system: str | None, temperature: float, usage: dict):
    """Yield ("meta", {...}) once, then ("token", text) pieces.

    Fallback works only BEFORE the first token: if a provider fails or times out without
    sending anything, the next one is tried. After text has started, a failure raises
    StreamInterrupted, because half an answer from one model cannot be continued by another."""
    errors: list[str] = []
    names = [n.strip() for n in settings.provider_order.split(",") if n.strip()]
    for name in names:
        streamer = providers.STREAMERS.get(name)
        if streamer is None:
            errors.append(f"{name}: unknown provider")
            continue
        agen = streamer(prompt, system, temperature, usage)
        started = False
        try:
            try:
                first = await asyncio.wait_for(agen.__anext__(), timeout=settings.provider_timeout_s)
            except StopAsyncIteration:
                raise providers.ProviderError("stream ended without any text")
            started = True
            yield "meta", {"provider": name, "model": providers.model_name(name), "fallback_errors": errors}
            yield "token", first
            async for piece in agen:
                yield "token", piece
            return
        except Exception as exc:
            if started:
                raise StreamInterrupted(f"{name}: {type(exc).__name__}: {str(exc)[:200]}") from exc
            errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:200]}")
        finally:
            await agen.aclose()
    raise AllProvidersFailed(errors)
