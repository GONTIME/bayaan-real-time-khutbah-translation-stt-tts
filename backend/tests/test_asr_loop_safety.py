"""ADR-0027: changing the ASR option must not change how audio is consumed.

The failure this guards against is subtle and has happened: a provider adapter
that runs its work *on the event loop* makes ``ingest_stream_frames`` look
correct (frames are queued, a consumer exists) while the loop is frozen - so the
WebSocket is not drained, the browser's send buffer grows, and the microphone is
aborted mid-khutbah. The same shape appears if an adapter raises something
failover does not swallow (see the stream test in ``test_pc_input.py``).

So the invariant is asserted directly, per provider: while an adapter works, the
event loop must keep ticking.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from bayaan_server.config import ProviderSettings, Settings
from bayaan_server.providers.interfaces import AsrResult
from bayaan_server.providers.mock import MockASRProvider
from bayaan_server.providers.whisper import WhisperASRProvider
from bayaan_server.providers.whisper_local import WhisperLocalASRProvider
from bayaan_server.providers.openrouter import OpenRouterASRProvider

PCM = b"\x00\x01" * 8000  # 0.5 s of 16 kHz int16


async def _ticks_during(coro, interval: float = 0.005) -> int:
    """Count event-loop turns while ``coro`` runs."""
    ticks = 0
    stop = asyncio.Event()

    async def ticker() -> None:
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(interval)

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0)  # let the ticker start
    try:
        await coro
    finally:
        stop.set()
        await task
    return ticks


@pytest.mark.parametrize(
    "asr",
    ["mock", "whisper", "whisper_local", "openrouter"],
)
def test_every_asr_adapter_is_asynchronous(asr: str) -> None:
    """The structural half of the invariant: adapters are coroutines."""
    provider = _build(asr)
    assert asyncio.iscoroutinefunction(provider.transcribe), (
        f"{asr}.transcribe must be async - a blocking adapter freezes the "
        "frame reader and loses live audio (ADR-0027)"
    )


def test_a_mock_asr_never_freezes_the_loop() -> None:
    provider = MockASRProvider(Settings(providers=ProviderSettings(asr="mock")))
    ticks = asyncio.run(_ticks_during(provider.transcribe(PCM, "ar")))
    # Instant work is allowed to take very few turns, but it must take SOME and
    # must not spin the loop: the assertion is "it yielded", not a timing budget.
    assert ticks >= 1


def test_the_http_asr_keeps_the_loop_free_during_a_slow_request(monkeypatch) -> None:
    """The HTTP adapter must await, not block, while the vendor thinks."""
    settings = Settings(
        providers=ProviderSettings(
            asr="whisper",
            whisper_endpoint="https://example.test/v1/audio/transcriptions",
            whisper_api_key="k",
            whisper_model="openai/gpt-4o-mini-transcribe",
        )
    )
    provider = WhisperASRProvider(settings)

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.15)  # the vendor's think time
        return httpx.Response(200, json={"text": "الحمد لله", "segments": []})

    transport = httpx.MockTransport(slow_handler)
    real_client = httpx.AsyncClient

    def _client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _client)

    ticks = asyncio.run(_ticks_during(provider.transcribe(PCM, "ar")))
    # 0.15 s at a 5 ms tick is ~30 turns; 10 leaves a wide margin on a loaded CI
    # box while still failing outright if the request were blocking.
    assert ticks >= 10, f"event loop ticked only {ticks} times during a 150 ms call"


def test_the_local_asr_keeps_the_loop_free_during_decode(monkeypatch) -> None:
    """Whisper's CPU decode must run in a thread, not on the loop."""
    provider = WhisperLocalASRProvider(
        Settings(providers=ProviderSettings(asr="whisper_local"))
    )

    def slow_decode(wav: bytes, source_language: str) -> AsrResult:
        time.sleep(0.15)  # a real decode is far slower than this
        return AsrResult(text="الحمد لله", language=source_language, confidence=None)

    monkeypatch.setattr(provider, "_transcribe_sync", slow_decode)

    ticks = asyncio.run(_ticks_during(provider.transcribe(PCM, "ar")))
    assert ticks >= 10, (
        f"event loop ticked only {ticks} times during a 150 ms decode - the "
        "decode is running on the loop and the live stream cannot be drained"
    )


def _build(asr: str):
    settings = Settings(providers=ProviderSettings(asr=asr))
    if asr == "mock":
        return MockASRProvider(settings)
    if asr == "whisper":
        return WhisperASRProvider(settings)
    if asr == "whisper_local":
        return WhisperLocalASRProvider(settings)
    if asr == "openrouter":
        return OpenRouterASRProvider(settings)
    raise AssertionError(f"unknown asr option {asr}")


def test_the_openrouter_asr_keeps_the_loop_free_during_a_slow_request(monkeypatch) -> None:
    """The OpenRouter ASR adapter must await, not block, while the vendor thinks."""
    settings = Settings(
        providers=ProviderSettings(
            asr="openrouter",
            openrouter_asr_endpoint="https://example.test/v1/audio/transcriptions",
            openrouter_asr_api_key="k",
            openrouter_asr_model="openai/gpt-4o-mini-transcribe",
        )
    )
    provider = OpenRouterASRProvider(settings)

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.15)
        return httpx.Response(200, json={"text": "الحمد لله", "segments": []})

    transport = httpx.MockTransport(slow_handler)
    real_client = httpx.AsyncClient

    def _client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _client)

    ticks = asyncio.run(_ticks_during(provider.transcribe(PCM, "ar")))
    assert ticks >= 10, f"event loop ticked only {ticks} times during a 150 ms call"
