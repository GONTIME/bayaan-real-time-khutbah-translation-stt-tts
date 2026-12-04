"""Durable server-side SRT export of live post-gate captions (§191).

Covers: gated text is exported (never raw blocked MT), Arabic source export,
cue timing, error handling, operator authentication, and durability across a
full application restart against the same database file.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient

from bayaan_server.config import DatabaseSettings, ProviderSettings, Settings
from bayaan_server.services.live_export import build_live_srt, format_srt_timestamp

from .conftest import make_client


def _settings(tmp_path, name: str = "export.db") -> Settings:
    return Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/{name}"),
        providers=ProviderSettings(
            mock_asr_text="مرحبا بكم في مسجدنا",
            mock_asr_confidence=0.99,
            mock_translation_confidence=0.99,
        ),
    )


def _goto_live(client: TestClient, languages=None) -> dict:
    room = client.post("/api/v1/rooms", json={}).json()
    session = client.post(
        "/api/v1/sessions",
        json={"room_id": room["id"], "active_languages": languages or ["it", "en"]},
    ).json()
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "READY"})
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "LIVE"})
    return session


def _say(client: TestClient, session_id: str, arabic: str) -> None:
    resp = client.post(
        f"/api/v1/sessions/{session_id}/transcript",
        json={"arabic": arabic, "client_utterance_id": str(uuid.uuid4())},
    )
    assert resp.status_code == 200, resp.text


def test_export_contains_post_gate_translation_and_source(tmp_path) -> None:
    with make_client(_settings(tmp_path)) as client:
        session = _goto_live(client)
        _say(client, session["id"], "الحمد لله رب العالمين")
        _say(client, session["id"], "مرحبا بكم في مسجدنا")

        italian = client.get(f"/api/v1/sessions/{session['id']}/export?lang=it")
        assert italian.status_code == 200, italian.text
        assert "subrip" in italian.headers["content-type"]
        assert "attachment" in italian.headers["content-disposition"]
        assert "1\n00:00:00,000 --> " in italian.text
        assert "\n2\n" in italian.text
        assert italian.text.count(" --> ") == 2
        # The mock provider's gated output is what the room received.
        assert italian.text.count("[MOCK-TRANSLATION:it]") == 2
        english = client.get(f"/api/v1/sessions/{session['id']}/export?lang=en")
        assert "[MOCK-TRANSLATION:en]" in english.text
        assert "[MOCK-TRANSLATION:it]" not in english.text

        source = client.get(f"/api/v1/sessions/{session['id']}/export?lang=ar")
        assert source.status_code == 200, source.text
        assert "الحمد لله رب العالمين" in source.text
        assert "MOCK-TRANSLATION" not in source.text


def test_export_survives_application_restart(tmp_path) -> None:
    """The old in-browser export died with the page; this one is in SQLite."""
    settings = _settings(tmp_path, "restart.db")
    with make_client(settings) as client:
        session = _goto_live(client)
        _say(client, session["id"], "مرحبا بكم في مسجدنا")

    # A brand-new app (fresh ServiceState, empty in-memory state), same DB file.
    with make_client(settings) as restarted:
        resp = restarted.get(f"/api/v1/sessions/{session['id']}/export?lang=it")
        assert resp.status_code == 200, resp.text
        assert "[MOCK-TRANSLATION:it]" in resp.text
        assert "مرحبا بكم في مسجدنا" in resp.text


def test_export_error_handling_and_auth(tmp_path) -> None:
    with make_client(_settings(tmp_path)) as client:
        missing = client.get(f"/api/v1/sessions/{uuid.uuid4()}/export?lang=it")
        assert missing.status_code == 404

        session = _goto_live(client)
        empty = client.get(f"/api/v1/sessions/{session['id']}/export?lang=it")
        assert empty.status_code == 409  # nothing broadcast yet

        _say(client, session["id"], "مرحبا بكم في مسجدنا")
        unknown_lang = client.get(
            f"/api/v1/sessions/{session['id']}/export?lang=ur"
        )
        assert unknown_lang.status_code == 409  # never broadcast in Urdu

        bad_format = client.get(
            f"/api/v1/sessions/{session['id']}/export?lang=it&format=docx"
        )
        assert bad_format.status_code == 422

        bare = TestClient(client.app)  # no operator credentials
        assert bare.get(
            f"/api/v1/sessions/{session['id']}/export?lang=it"
        ).status_code in (401, 403)


def _segment(sequence: int, arabic: str, created_at: datetime | None):
    return SimpleNamespace(
        sequence=sequence, raw_arabic=arabic, created_at=created_at
    )


def test_srt_builder_exports_fallback_not_blocked_text() -> None:
    """A gated-out segment exports exactly what the room saw (the fallback)."""
    fallback = "Translation unavailable for this segment."
    segments = [_segment(0, "آية", None), _segment(1, "كلام", None)]
    targets = [
        SimpleNamespace(sequence=0, lang="it", text=fallback),
        SimpleNamespace(sequence=1, lang="it", text="Testo approvato"),
    ]
    srt = build_live_srt(segments, targets, "it")
    assert fallback in srt
    assert "Testo approvato" in srt
    assert srt.count(" --> ") == 2
    # Missing language -> no cues at all, never a fabricated translation.
    assert build_live_srt(segments, targets, "ur") == ""


def test_srt_builder_timing_is_monotonic_and_readable() -> None:
    base = datetime(2026, 1, 1, 12, 0, 0)
    segments = [
        _segment(0, "أ", base),
        _segment(1, "ب", base + timedelta(seconds=4)),
        _segment(2, "ج", base + timedelta(seconds=4)),  # same timestamp burst
    ]
    targets = [SimpleNamespace(sequence=i, lang="it", text=f"t{i}") for i in range(3)]
    srt = build_live_srt(segments, targets, "it")
    lines = [ln for ln in srt.splitlines() if " --> " in ln]
    assert lines[0].startswith("00:00:00,000 --> ")
    assert lines[1].startswith("00:00:04,000 --> ")
    # Zero-length cues are widened to something a video player can display.
    assert lines[1].endswith("00:00:05,000")
    assert format_srt_timestamp(3_723_004) == "01:02:03,004"
