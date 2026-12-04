"""Browser-ASR transcript ingestion: idempotency and identical-line handling.

A retried POST must not double-caption, while two genuinely repeated phrases
(different client ids) must both be kept - the old client-side text de-duplication
silently dropped legitimate repetitions.
"""

from __future__ import annotations

import asyncio
import uuid

from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from bayaan_server.config import (
    DatabaseSettings,
    ProviderSettings,
    Settings,
)
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.pipeline.live_pipeline import LiveIngestService

from .conftest import make_client


def _settings(tmp_path) -> Settings:
    return Settings(
        database=DatabaseSettings(
            url=f"sqlite+aiosqlite:///{tmp_path}/{uuid.uuid4()}.db"
        ),
        providers=ProviderSettings(
            mock_asr_text="مرحبا بكم في مسجدنا",
            mock_asr_confidence=0.99,
            mock_translation_confidence=0.99,
        ),
    )


def _goto_live(client: TestClient) -> dict:
    room = client.post("/api/v1/rooms", json={}).json()
    session = client.post(
        "/api/v1/sessions",
        json={"room_id": room["id"], "active_languages": ["it", "en"]},
    ).json()
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "READY"})
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "LIVE"})
    return session


def test_transcript_retry_is_idempotent(tmp_path) -> None:
    """The same client_utterance_id returns the original segment (no duplicate)."""
    with make_client(_settings(tmp_path)) as client:
        session = _goto_live(client)
        cid = str(uuid.uuid4())
        body = {"arabic": "الحمد لله رب العالمين", "client_utterance_id": cid}
        first = client.post(
            f"/api/v1/sessions/{session['id']}/transcript", json=body
        )
        second = client.post(
            f"/api/v1/sessions/{session['id']}/transcript", json=body
        )
        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
        assert first.json()["id"] == second.json()["id"]
        assert second.json()["client_utterance_id"] == cid
        listed = client.get(f"/api/v1/sessions/{session['id']}/segments").json()
        assert len(listed) == 1


def test_identical_consecutive_lines_are_both_kept(tmp_path) -> None:
    """Distinct client ids with identical text must both be delivered."""
    with make_client(_settings(tmp_path)) as client:
        session = _goto_live(client)
        for _ in range(2):
            resp = client.post(
                f"/api/v1/sessions/{session['id']}/transcript",
                json={
                    "arabic": "الحمد لله",
                    "client_utterance_id": str(uuid.uuid4()),
                },
            )
            assert resp.status_code == 200, resp.text
        listed = client.get(f"/api/v1/sessions/{session['id']}/segments").json()
        assert len(listed) == 2
        assert [s["sequence"] for s in listed] == [0, 1]


def test_transcript_requires_live_session(tmp_path) -> None:
    with make_client(_settings(tmp_path)) as client:
        room = client.post("/api/v1/rooms", json={}).json()
        session = client.post(
            "/api/v1/sessions",
            json={"room_id": room["id"], "active_languages": ["it"]},
        ).json()
        resp = client.post(
            f"/api/v1/sessions/{session['id']}/transcript",
            json={"arabic": "مرحبا", "client_utterance_id": str(uuid.uuid4())},
        )
        assert resp.status_code == 409


def test_transcript_rejects_oversized_line(tmp_path) -> None:
    with make_client(_settings(tmp_path)) as client:
        session = _goto_live(client)
        resp = client.post(
            f"/api/v1/sessions/{session['id']}/transcript",
            json={
                "arabic": "ا" * 5000,
                "client_utterance_id": str(uuid.uuid4()),
            },
        )
        assert resp.status_code == 422


def test_transcript_database_lock_is_retryable_503(tmp_path) -> None:
    """A locked SQLite writer is transient, not an opaque 500 (§149)."""
    with make_client(_settings(tmp_path)) as client:
        session = _goto_live(client)
        state = client.app.state.service

        async def locked(*args, **kwargs):
            raise OperationalError(
                "INSERT INTO live_segments", {}, Exception("database is locked")
            )

        state.ingest_service.ingest_text = locked
        resp = client.post(
            f"/api/v1/sessions/{session['id']}/transcript",
            json={
                "arabic": "الحمد لله",
                "client_utterance_id": str(uuid.uuid4()),
            },
        )
        assert resp.status_code == 503
        assert resp.headers["retry-after"] == "2"
        assert "retry" in resp.json()["detail"].lower()


def test_operator_text_ingest_is_serialized_per_session() -> None:
    """A retry must never enter the sequence/translation section concurrently."""

    class FakeASR:
        async def transcribe(self, audio, source_language="ar"):
            raise NotImplementedError

    class FakeTranslation:
        async def translate(self, text, source_language, target_language):
            raise NotImplementedError

    service = LiveIngestService(
        Settings(),
        FakeASR(),  # type: ignore[arg-type]
        FakeTranslation(),  # type: ignore[arg-type]
        MetricsRegistry(),
    )
    session_id = uuid.uuid4()
    active = 0
    peak = 0

    async def fake_locked(*args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.05)
        active -= 1
        return None

    service._ingest_text_locked = fake_locked  # type: ignore[method-assign]

    async def run() -> None:
        await asyncio.gather(
            service.ingest_text(session_id, None, "one"),
            service.ingest_text(session_id, None, "two"),
        )

    asyncio.run(run())

    assert peak == 1


