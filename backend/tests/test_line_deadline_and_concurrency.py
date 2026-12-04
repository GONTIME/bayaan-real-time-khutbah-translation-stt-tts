"""D-4 (Phase 0): per-line deadline and provider-aware concurrency clamp.

A line used to be able to hold the broadcast for the provider's full timeout
(20 s in the pilot config, 65 s by default), while the ingest queue shed the
lines behind it. And ``translation_concurrency`` was a global constant, so a
"12" was applied to a local single-GPU Ollama (which serializes) and to a
rate-limited cloud endpoint alike.
"""

from __future__ import annotations

import asyncio
import uuid

from bayaan_server.config import (
    DatabaseSettings,
    LanguageSettings,
    LiveTranscriptSettings,
    ProviderSettings,
    Settings,
)
from bayaan_server.db.repository import CaptionTargetRepository
from bayaan_server.pipeline.live_pipeline import _provider_concurrency_cap

from .conftest import make_client

_TWELVE = ["it", "en", "fr", "ur", "id", "bn", "fa", "ps", "tr", "sw", "de", "es"]


def _settings(tmp_path, **live_overrides) -> Settings:
    return Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/d4.db"),
        providers=ProviderSettings(
            mock_asr_confidence=0.99, mock_translation_confidence=0.99
        ),
        languages=LanguageSettings(target_languages=list(_TWELVE)),
        live_transcript=LiveTranscriptSettings(**live_overrides),
    )


def _start_live(client, languages: list[str]) -> dict:
    started = client.post(
        "/api/v1/rooms/start", json={"active_languages": languages}
    ).json()
    client.post(
        f"/api/v1/sessions/{started['session_id']}/status",
        json={"status": "READY"},
    )
    client.post(
        f"/api/v1/sessions/{started['session_id']}/status",
        json={"status": "LIVE"},
    )
    return started


def _ingest_text(state, session_id: str) -> None:
    async def run() -> None:
        await state.ingest_service.ingest_text(
            uuid.UUID(session_id),
            state.session_factory,
            "الحمد لله رب العالمين",
            client_utterance_id=uuid.uuid4(),
            segment_text=False,
        )

    asyncio.run(run())


def _targets(state, session_id: str) -> list:
    async def run():
        async with state.session_factory() as db:
            return await CaptionTargetRepository(db).list_for_session(
                uuid.UUID(session_id)
            )

    return asyncio.run(run())


def test_provider_concurrency_cap_is_provider_aware() -> None:
    assert _provider_concurrency_cap("mock") == 0  # no clamp for tests
    assert _provider_concurrency_cap("") == 0
    assert _provider_concurrency_cap("ollama_cloud") == 8
    assert _provider_concurrency_cap("openai") == 8
    assert _provider_concurrency_cap("ollama") == 3
    assert _provider_concurrency_cap("libre") == 3


def test_configured_concurrency_is_clamped_to_the_local_provider(tmp_path) -> None:
    settings = _settings(tmp_path, translation_concurrency=12)
    settings.providers.translation = "ollama"  # a single-GPU local model
    with make_client(settings) as client:
        started = _start_live(client, list(_TWELVE))
        state = client.app.state.service
        effective = state.ingest_service._effective_translation_concurrency(
            list(_TWELVE)
        )
        assert effective == 3
        assert (
            state.metrics.snapshot()["counters"].get(
                "bayaan_translation_concurrency_clamped_total", 0
            )
            >= 1
        )
        assert started["session_id"]


def test_a_language_that_misses_the_deadline_is_published_as_a_fallback(
    tmp_path,
) -> None:
    """The line is never withheld: finished languages publish, the rest say so."""
    settings = _settings(tmp_path, translation_concurrency=12, line_deadline_ms=300)
    with make_client(settings) as client:
        started = _start_live(client, list(_TWELVE))
        state = client.app.state.service
        original = state.ingest_service._translation

        class SlowForMost:
            """Italian and English are fast; everything else is far too slow."""

            async def translate(self, text, source_language, target_language):
                if target_language in ("it", "en"):
                    await asyncio.sleep(0.02)
                else:
                    await asyncio.sleep(5.0)
                return await original.translate(
                    text, source_language, target_language
                )

        state.ingest_service._translation = SlowForMost()
        try:
            _ingest_text(state, started["session_id"])
        finally:
            state.ingest_service._translation = original

        by_language = {t.lang: t for t in _targets(state, started["session_id"])}
        assert by_language["it"].state == "ok"
        assert by_language["en"].state == "ok"
        # The slow languages are honestly marked unavailable, not fabricated.
        slow = [t for code, t in by_language.items() if code not in ("it", "en")]
        assert slow, "expected the remaining languages to be recorded"
        assert all(t.state == "unavailable" for t in slow)
        assert (
            state.metrics.snapshot()["counters"].get(
                "bayaan_caption_deadline_exceeded_total", 0
            )
            >= 1
        )
