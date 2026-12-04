"""Caption latency budget (BUG-LAT-006).

A 12-language room used to translate every language one after another, so the
first caption only appeared once the LAST language finished (measured 9-12 s on
the dev deployment). The fan-out must run in parallel, and the resulting
transcript -> broadcast lag must be measured so the cockpit can show it.
"""

from __future__ import annotations

import asyncio
import time
import uuid

from bayaan_server.config import (
    DatabaseSettings,
    LanguageSettings,
    LiveTranscriptSettings,
    ProviderSettings,
    Settings,
)
from bayaan_server.db.repository import CaptionTargetRepository

from .conftest import make_client

#: Per-call delay of the fake provider. 12 sequential calls would need 2.4 s.
_PROVIDER_DELAY = 0.2

#: The 12 targets the dev deployment broadcasts (backend/.env).
_TWELVE = ["it", "en", "fr", "ur", "id", "bn", "fa", "ps", "tr", "sw", "de", "es"]


def _settings(tmp_path, concurrency: int) -> Settings:
    return Settings(
        database=DatabaseSettings(
            url=f"sqlite+aiosqlite:///{tmp_path}/latency.db"
        ),
        providers=ProviderSettings(
            mock_asr_confidence=0.99, mock_translation_confidence=0.99
        ),
        languages=LanguageSettings(target_languages=list(_TWELVE)),
        live_transcript=LiveTranscriptSettings(
            translation_concurrency=concurrency
        ),
    )


def test_twelve_languages_translate_in_parallel_and_are_measured(tmp_path) -> None:
    settings = _settings(tmp_path, concurrency=12)
    languages = list(settings.languages.target_languages)
    assert len(languages) == 12

    with make_client(settings) as client:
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
        state = client.app.state.service

        original = state.ingest_service._translation

        class SlowTranslation:
            async def translate(self, text, source_language, target_language):
                await asyncio.sleep(_PROVIDER_DELAY)
                return await original.translate(
                    text, source_language, target_language
                )

        state.ingest_service._translation = SlowTranslation()
        try:
            async def run():
                await state.ingest_service.ingest_text(
                    uuid.UUID(started["session_id"]),
                    state.session_factory,
                    "الحمد لله رب العالمين",
                    client_utterance_id=uuid.uuid4(),
                    segment_text=False,
                )

            begin = time.perf_counter()
            asyncio.run(run())
            elapsed = time.perf_counter() - begin
        finally:
            state.ingest_service._translation = original

        # Sequential fan-out would need ~2.4 s; parallel is one provider round.
        assert elapsed < 1.5, f"fan-out took {elapsed:.2f}s (not parallel?)"

        async def count_targets():
            async with state.session_factory() as db:
                return len(
                    await CaptionTargetRepository(db).list_for_session(
                        uuid.UUID(started["session_id"])
                    )
                )

        assert asyncio.run(count_targets()) == 12

        # The cockpit reads this: transcript -> broadcast lag is measured.
        stats = state.metrics.quantiles("bayaan_caption_latency_ms")
        assert stats["samples"] >= 1
        assert stats["p95"] is not None and stats["p95"] >= 0
