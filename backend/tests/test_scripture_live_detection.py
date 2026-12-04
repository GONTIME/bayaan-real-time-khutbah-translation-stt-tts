"""Live scripture detection (ADR-0019; §76, §78, §134, §206).

End-to-end over the real WebSocket + pipeline: a plainly recited ayah (no §65
ornate brackets - which speech never produces) must broadcast its APPROVED store
translation instead of being machine-translated, and a *partial* recitation must
be held back (§134) rather than translated or cited. Ordinary speech must still
translate, so the containment tier cannot over-block.
"""

from __future__ import annotations

from bayaan_server.config import DatabaseSettings, ProviderSettings, Settings
from bayaan_server.domain.safety import get_public_fallback_message
from fastapi.testclient import TestClient

from .conftest import make_client, recv_final_caption

AYAH = "ان مع العسر يسرا فان مع العسر يسرا واعلموا ان الله مع الصابرين"
FRAGMENT = "ان مع العسر يسرا فان مع العسر يسرا"
ORDINARY = "اليوم نتحدث عن الصبر واثره العظيم في حياة المسلم"
EN_TRANSLATION = "with hardship comes ease, indeed with hardship comes ease"
IT_TRANSLATION = "con la difficolta viene la facilita, davvero con la difficolta"


def _settings(tmp_path, name: str) -> Settings:
    return Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/{name}.db"),
        providers=ProviderSettings(mock_translation_confidence=0.99),
    )


def _setup_live(client: TestClient) -> tuple[dict, dict]:
    room = client.post("/api/v1/rooms", json={}).json()
    session = client.post(
        "/api/v1/sessions",
        json={"room_id": room["id"], "active_languages": ["it", "en"]},
    ).json()
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "READY"})
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "LIVE"})
    return session, room


def _seed_approved(client: TestClient, arabic: str) -> None:
    """Seed one verse and approve it (§180 governance, the operator's act)."""
    verse = client.post(
        "/api/v1/scripture",
        json={
            "kind": "QURAN",
            "key": "94:5",
            "arabic": arabic,
            "translations": {"en": EN_TRANSLATION, "it": IT_TRANSLATION},
        },
    ).json()
    assert client.post(f"/api/v1/scripture/{verse['id']}/approve").status_code == 200


def _caption_for_line(
    client: TestClient, session: dict, room: dict, arabic: str
) -> dict:
    """Drive one line through the real pipeline and return the caption event."""
    code = room["code"]
    token = client.get(f"/api/v1/rooms/{code}").json()["visitor_token"]
    with client.websocket_connect(f"/ws/rooms/{code}?lang=en&token={token}") as ws:
        assert ws.receive_json()["type"] == "hello"
        response = client.post(
            f"/api/v1/sessions/{session['id']}/demo-line", json={"arabic": arabic}
        )
        assert response.status_code == 200, response.text
        # Progressive captions: the final event carries every language.
        return recv_final_caption(ws)


def test_unmarked_ayah_broadcasts_the_approved_translation(tmp_path) -> None:
    """ADR-0019: no brackets, no machine translation - the store wins."""
    with make_client(_settings(tmp_path, "s1")) as client:
        session, room = _setup_live(client)
        _seed_approved(client, AYAH)
        caption = _caption_for_line(client, session, room, AYAH)
        # The §65 rule detector cannot see this line as Quran...
        assert caption["content_type"] == "GENERAL"
        # ...yet every language shows the APPROVED translation from the store.
        assert caption["targets"]["en"]["state"] == "ok"
        assert caption["targets"]["en"]["text"] == EN_TRANSLATION
        assert caption["targets"]["it"]["text"] == IT_TRANSLATION


def test_partial_recitation_is_held_back_not_translated(tmp_path) -> None:
    """ADR-0019: a fragment is never machine-translated and never cited."""
    with make_client(_settings(tmp_path, "s2")) as client:
        session, room = _setup_live(client)
        _seed_approved(client, AYAH)
        caption = _caption_for_line(client, session, room, FRAGMENT)
        for lang in ("en", "it"):
            target = caption["targets"][lang]
            assert target["state"] == "unavailable"
            assert target["text"] == get_public_fallback_message(lang)
            assert target["speak"] is False
            # The containing ayah's approved text is NEVER shown for a fragment.
            assert EN_TRANSLATION not in target["text"]


def test_ordinary_speech_still_translates(tmp_path) -> None:
    """Guard against over-blocking: containment must not swallow normal speech."""
    with make_client(_settings(tmp_path, "s3")) as client:
        session, room = _setup_live(client)
        _seed_approved(client, AYAH)
        caption = _caption_for_line(client, session, room, ORDINARY)
        assert caption["targets"]["en"]["state"] == "ok"
        assert caption["targets"]["en"]["text"] != EN_TRANSLATION
        assert caption["targets"]["en"]["text"].strip() != ""
