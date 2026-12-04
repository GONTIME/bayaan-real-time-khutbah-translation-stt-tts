"""Stage 2 regression tests: live audio concurrency, zero-DB fan-out, true
progressive partial delivery, chronological coalescing queue, HALF_OPEN breaker
probe release on deadline timeout, and OpenRouter ASR preflight/multipart."""

from __future__ import annotations

import asyncio
import struct
import time
import uuid

import httpx
import pytest

from bayaan_server.audio.preflight import probe_asr_route
from bayaan_server.audio.vad import Utterance
from bayaan_server.config import (
    DatabaseSettings,
    LanguageSettings,
    LiveTranscriptSettings,
    ProviderSettings,
    Settings,
)
from bayaan_server.domain.health import CircuitBreaker, CircuitState
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.ops.alerts import AlertBus
from bayaan_server.pipeline.live_pipeline import (
    _CoalescingUtteranceQueue,
    _provider_concurrency_cap,
)
from bayaan_server.providers import _prompt
from bayaan_server.providers.failover import FailoverRunner, ProviderRoute, call_budget
from bayaan_server.providers.openrouter import OpenRouterASRProvider

from .conftest import make_client


def _audio_frames(seconds_speech: float = 0.6, seconds_silence: float = 0.9) -> list[bytes]:
    sr = 16_000
    frame_bytes = 640
    speech = b"".join(struct.pack("<h", 3000) for _ in range(int(sr * seconds_speech)))
    silence = b"\x00\x00" * int(sr * seconds_silence)
    blob = speech + silence
    return [blob[i : i + frame_bytes] for i in range(0, len(blob) - frame_bytes + 1, frame_bytes)]


async def _aiter(items):
    for item in items:
        yield item


def test_live_audio_fanout_is_parallel_zero_extra_db_sessions_and_progressive(tmp_path) -> None:
    """C1 + C3 + Zero-DB fan-out: live audio stream translates in parallel,
    opens ZERO per-language DB sessions during fan-out, and emits progressive
    partials BEFORE the slowest language finishes."""
    langs = ["it", "en", "fr", "de", "es", "tr"]
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/s2.db"),
        providers=ProviderSettings(
            asr="mock",
            translation="mock",
            tts="disabled",
            mock_asr_text="مرحبا بكم في مسجدنا",
            mock_asr_confidence=0.99,
            mock_translation_confidence=0.99,
        ),
        languages=LanguageSettings(target_languages=langs),
        live_transcript=LiveTranscriptSettings(translation_concurrency=6),
    )

    with make_client(settings) as client:
        started = client.post("/api/v1/rooms/start", json={"active_languages": langs}).json()
        sid = uuid.UUID(started["session_id"])
        client.post(f"/api/v1/sessions/{sid}/status", json={"status": "READY"})
        client.post(f"/api/v1/sessions/{sid}/status", json={"status": "LIVE"})

        state = client.app.state.service
        original_mt = state.ingest_service._translation

        # Wrap session_factory to count DB sessions opened during _broadcast_line.
        session_opens_during_mt = {"count": 0, "in_mt": False}
        real_sf = state.session_factory

        def counting_sf():
            if session_opens_during_mt["in_mt"]:
                session_opens_during_mt["count"] += 1
            return real_sf()

        partial_timestamps: list[tuple[float, list[str]]] = []
        final_timestamp: list[float] = []
        real_publish = state.broker.publish
        real_publish_caption = state.broker.publish_caption

        async def spy_publish(room_id, event):
            if event.get("type") == "caption" and event.get("partial"):
                partial_timestamps.append((time.perf_counter(), list(event["targets"].keys())))
            return await real_publish(room_id, event)

        async def spy_publish_caption(room_id, event):
            final_timestamp.append(time.perf_counter())
            return await real_publish_caption(room_id, event)

        state.broker.publish = spy_publish  # type: ignore[method-assign]
        state.broker.publish_caption = spy_publish_caption  # type: ignore[method-assign]

        class StaggeredTranslation:
            async def translate(self, text, source_language, target_language):
                session_opens_during_mt["in_mt"] = True
                try:
                    # 'en' finishes fast (0.04s), 'tr' is slow (0.50s), others 0.12s.
                    # Sequential would take 0.04 + 4*0.12 + 0.50 = 1.02s.
                    # Parallel takes ~0.50s, and 'en' partial arrives well before 'tr'!
                    delay = 0.04 if target_language == "en" else (0.50 if target_language == "tr" else 0.12)
                    await asyncio.sleep(delay)
                    return await original_mt.translate(text, source_language, target_language)
                finally:
                    session_opens_during_mt["in_mt"] = False

        state.ingest_service._translation = StaggeredTranslation()
        frames = _audio_frames()
        t0 = time.perf_counter()
        asyncio.run(state.ingest_service.ingest_stream_frames(sid, counting_sf, _aiter(frames)))
        elapsed = time.perf_counter() - t0

        assert elapsed < 0.90, f"Live audio fan-out ran sequentially ({elapsed:.2f}s)"
        assert session_opens_during_mt["count"] == 0, (
            f"Opened {session_opens_during_mt['count']} extra DB sessions during MT fan-out"
        )
        assert partial_timestamps, "Expected progressive partial captions"
        assert final_timestamp, "Expected final caption"
        first_partial_t, first_langs = partial_timestamps[0]
        assert "en" in first_langs
        assert first_partial_t < final_timestamp[0] - 0.15, (
            "Fast language partial did not arrive before slowest language completed"
        )
        # Trailing-edge flush must have delivered intermediate languages before final
        assert any(len(keys) > 1 and len(keys) < len(langs) for _, keys in partial_timestamps), (
            f"Trailing-edge flush did not deliver intermediate batch: {partial_timestamps}"
        )


def test_coalescing_queue_preserves_chronological_order_and_closes_when_full() -> None:
    """C5: overflow with maxsize=4 merges oldest two at the HEAD (never moves
    oldest behind newer items) and close() unblocks consumer even when full."""
    q = _CoalescingUtteranceQueue(maxsize=4)
    for tag in (1, 2, 3, 4):
        coalesced, _ = q.put_or_coalesce(Utterance(pcm=bytes([tag]) * 4, duration_ms=100))
        assert coalesced is False
    assert q.full()

    # 5th item overflows: merges (1 + 2) at head -> [1+2, 3, 4, 5]
    coalesced, merged = q.put_or_coalesce(Utterance(pcm=bytes([5]) * 4, duration_ms=100))
    assert coalesced is True
    assert merged is not None and merged.pcm == bytes([1]) * 4 + bytes([2]) * 4

    # Close while FULL — must never drop the close signal or hang!
    q.close()

    async def drain():
        out = []
        while True:
            item = await q.get()
            if item is None:
                break
            out.append(item.pcm)
        return out

    drained = asyncio.run(asyncio.wait_for(drain(), timeout=1.0))
    assert drained == [
        bytes([1]) * 4 + bytes([2]) * 4,
        bytes([3]) * 4,
        bytes([4]) * 4,
        bytes([5]) * 4,
    ]


def test_half_open_probe_timeout_under_line_budget_does_not_wedge_breaker() -> None:
    """N4: a HALF_OPEN probe cancelled by line deadline MUST release _probe_in_use
    so the route is not permanently stuck rejecting every future call."""

    class HungProvider:
        async def translate(self, text, source, target):
            await asyncio.sleep(5.0)

    settings = Settings()
    metrics = MetricsRegistry()
    alerts = AlertBus(settings.alerts, metrics)
    breaker = CircuitBreaker(failure_threshold=1, cooldown_ms=1)
    runner = FailoverRunner(
        "translation",
        [ProviderRoute(name="hung", provider=HungProvider(), breaker=breaker)],
        settings,
        alerts,
        metrics,
    )

    # Trip breaker to OPEN, wait past 1 ms cooldown -> enters HALF_OPEN on next attempt.
    breaker.record_failure()
    assert breaker.state is CircuitState.OPEN
    time.sleep(0.01)

    async def probe_then_check():
        with call_budget(40):
            with pytest.raises(Exception):
                await runner.call(lambda p: p.translate("x", "ar", "en"))
        # Probe slot MUST be released, not wedged!
        assert breaker.begin_attempt() is True

    asyncio.run(probe_then_check())


def test_openrouter_asr_preflight_cap_pashto_and_multipart_cache(monkeypatch) -> None:
    """Preflight recognises openrouter ASR, _provider_concurrency_cap covers
    openrouter, Pashto is in _prompt.LANGUAGE_NAMES, and multipart fallback caches."""
    assert _provider_concurrency_cap("openrouter") == 8
    assert _prompt.language_name("ps") == "Pashto"

    settings = Settings(
        providers=ProviderSettings(
            asr="openrouter",
            openrouter_asr_endpoint="https://openrouter.ai/api/v1/audio/transcriptions",
        )
    )
    probe = probe_asr_route(settings, "openrouter", "primary")
    assert probe.runnable is True, probe.missing

    bad_settings = Settings(
        providers=ProviderSettings(
            asr="openrouter",
            openrouter_asr_endpoint="",
            openrouter_endpoint="",
        )
    )
    bad_probe = probe_asr_route(bad_settings, "openrouter", "primary")
    assert bad_probe.runnable is False
    assert "openrouter_asr_endpoint" in bad_probe.missing

    # Multipart fallback: first call sends JSON -> 400 mentioning input_audio
    # -> must NOT be shadowed by verbose_json retry -> falls back to multipart
    # and caches _use_multipart=True so second call goes straight to multipart.
    content_types: list[str] = []
    real_cls = httpx.AsyncClient

    def _handler(request: httpx.Request) -> httpx.Response:
        ct = request.headers.get("content-type", "")
        content_types.append(ct)
        if ct.startswith("application/json"):
            return httpx.Response(400, text="input_audio is not supported")
        return httpx.Response(200, json={"text": "السلام عليكم"})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *a, **k: real_cls(
            transport=httpx.MockTransport(_handler),
            **{key: val for key, val in k.items() if key != "limits"},
        ),
    )
    asr = OpenRouterASRProvider(
        Settings(
            providers=ProviderSettings(
                openrouter_endpoint="https://openrouter.ai/api/v1",
                openrouter_asr_endpoint="https://openrouter.ai/api/v1/audio/transcriptions",
                openrouter_api_key="test-key",
            )
        )
    )
    assert asr.min_timeout_ms == 30_000
    pcm = b"\x00\x00" * 3200
    r1 = asyncio.run(asr.transcribe(pcm, "ar"))
    r2 = asyncio.run(asr.transcribe(pcm, "ar"))
    assert r1.text == "السلام عليكم"
    assert r2.text == "السلام عليكم"
    # Call 1: JSON -> 400(input_audio) -> multipart; Call 2: straight to multipart!
    assert len(content_types) == 3
    assert content_types[0].startswith("application/json")
    assert content_types[1].startswith("multipart/form-data")
    assert content_types[2].startswith("multipart/form-data")
