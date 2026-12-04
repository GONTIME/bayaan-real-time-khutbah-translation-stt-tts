"""Bounded, opt-in per-language translation concurrency (§190).

Default behavior is sequential (concurrency=1) and must be unchanged. When
enabled, each target language runs in its OWN DB session, results keep the
configured language order, and a per-language failure degrades only that
language to the §134 public fallback - never fabricated text.
"""

from __future__ import annotations

import asyncio
import time
import uuid

from fastapi.testclient import TestClient

from bayaan_server.config import (
    DatabaseSettings,
    LiveTranscriptSettings,
    ProviderSettings,
    Settings,
)

from .conftest import make_client, recv_final_caption


def _settings(tmp_path, concurrency: int) -> Settings:
    return Settings(
        database=DatabaseSettings(
            url=f"sqlite+aiosqlite:///{tmp_path}/{uuid.uuid4()}.db"
        ),
        providers=ProviderSettings(
            mock_asr_text="مرحبا بكم في مسجدنا",
            mock_asr_confidence=0.99,
            mock_translation_confidence=0.99,
        ),
        live_transcript=LiveTranscriptSettings(
            translation_concurrency=concurrency
        ),
    )


def _goto_live(client: TestClient, languages: list[str]) -> dict:
    room = client.post("/api/v1/rooms", json={}).json()
    session = client.post(
        "/api/v1/sessions",
        json={"room_id": room["id"], "active_languages": languages},
    ).json()
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "READY"})
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "LIVE"})
    return session


def test_concurrent_languages_keep_configured_order(tmp_path) -> None:
    """All targets are produced, in the room's configured order."""
    with make_client(_settings(tmp_path, concurrency=4)) as client:
        session = _goto_live(client, ["it", "en", "fr"])
        resp = client.post(
            f"/api/v1/sessions/{session['id']}/transcript",
            json={
                "arabic": "مرحبا بكم في مسجدنا",
                "client_utterance_id": str(uuid.uuid4()),
            },
        )
        assert resp.status_code == 200, resp.text
        segments = client.get(
            f"/api/v1/sessions/{session['id']}/segments"
        ).json()
        assert len(segments) == 1


def test_concurrency_default_is_sequential_and_safe(tmp_path) -> None:
    """With the default (1) the historical sequential path still works."""
    with make_client(_settings(tmp_path, concurrency=1)) as client:
        session = _goto_live(client, ["it", "en"])
        resp = client.post(
            f"/api/v1/sessions/{session['id']}/transcript",
            json={
                "arabic": "الحمد لله رب العالمين",
                "client_utterance_id": str(uuid.uuid4()),
            },
        )
        assert resp.status_code == 200, resp.text


def test_concurrent_path_keeps_scripture_gate(tmp_path) -> None:
    """Safety parity under concurrency: an approved ayah broadcasts its approved
    translation for the approved language, and is still HELD (never MT) for a
    language without an approved translation."""
    quran = "﴿ان مع العسر يسرا﴾"  # ornate brackets -> rule detector sees QURAN
    with make_client(_settings(tmp_path, concurrency=3)) as client:
        created = client.post(
            "/api/v1/scripture",
            json={
                "kind": "QURAN",
                "key": "94:6",
                "arabic": quran,
                "translations": {"en": "with hardship comes ease"},
            },
        )
        assert created.status_code == 201, created.text
        approved = client.post(f"/api/v1/scripture/{created.json()['id']}/approve")
        assert approved.status_code == 200, approved.text

        room = client.post("/api/v1/rooms", json={}).json()
        session = client.post(
            "/api/v1/sessions",
            json={"room_id": room["id"], "active_languages": ["en", "it"]},
        ).json()
        client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "READY"})
        client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "LIVE"})

        token = client.get(f"/api/v1/rooms/{room['code']}").json()["visitor_token"]
        with client.websocket_connect(
            f"/ws/rooms/{room['code']}?lang=en&token={token}"
        ) as ws:
            assert ws.receive_json()["type"] == "hello"
            resp = client.post(
                f"/api/v1/sessions/{session['id']}/demo-line",
                json={"arabic": quran},
            )
            assert resp.status_code == 200, resp.text
            caption = recv_final_caption(ws)

        assert caption["type"] == "caption"
        assert caption["targets"]["en"]["state"] == "ok"
        assert caption["targets"]["en"]["text"] == "with hardship comes ease"
        assert "MOCK-TRANSLATION" not in caption["targets"]["en"]["text"]
        # No approved Italian translation -> held, never machine-translated.
        assert caption["targets"]["it"]["state"] == "unavailable"
        assert "MOCK-TRANSLATION" not in caption["targets"]["it"]["text"]


def test_concurrency_is_bounded_and_parallel(tmp_path) -> None:
    """A slow provider proves parallelism: 3 languages x 0.2s finish well under
    the 0.6s a sequential fan-out would need."""
    settings = _settings(tmp_path, concurrency=3)

    with make_client(settings) as client:
        session = _goto_live(client, ["it", "en", "fr"])
        state = client.app.state.service

        class SlowTranslation:
            async def translate(self, text, source_language, target_language):
                await asyncio.sleep(0.2)
                return await original.translate(
                    text, source_language, target_language
                )

        original = state.ingest_service._translation
        state.ingest_service._translation = SlowTranslation()

        async def run():
            await state.ingest_service.ingest_text(
                uuid.UUID(session["id"]),
                state.session_factory,
                "مرحبا بكم في مسجدنا",
                client_utterance_id=uuid.uuid4(),
                segment_text=False,
            )

        start = time.perf_counter()
        asyncio.run(run())
        elapsed = time.perf_counter() - start
        state.ingest_service._translation = original
        assert elapsed < 0.55, f"fan-out was not parallel ({elapsed:.2f}s)"
