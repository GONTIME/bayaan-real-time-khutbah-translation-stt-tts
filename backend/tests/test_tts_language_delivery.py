"""D-3 (Phase 0): language-filtered audio delivery and TTS coverage interlock.

Audio is language-specific. It used to be published to every connection in the
room (the client filtered at playback), so every phone downloaded every
language's raw PCM. These tests pin the server-side filter and the preflight
warning for languages the TTS provider cannot speak.
"""

from __future__ import annotations

import asyncio
import uuid

from bayaan_server.audio.preflight import check_providers
from bayaan_server.config import (
    DatabaseSettings,
    LanguageSettings,
    ProviderSettings,
    SafetySettings,
    Settings,
)
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.providers.piper import SUPPORTED_LANGUAGES
from bayaan_server.ws.broker import Connection, RoomBroker

#: The pilot's target list (``backend/.env``); only three have a piper voice.
PILOT_LANGUAGES = ["it", "en", "fr", "ur", "id", "bn", "fa", "ps", "tr", "sw", "de", "es"]


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, event: dict) -> None:
        self.sent.append(event)

    async def close(self, code: int = 1000) -> None:  # pragma: no cover - unused
        pass


def _broker() -> RoomBroker:
    return RoomBroker(Settings(), MetricsRegistry())


def test_audio_publish_reaches_only_listeners_of_that_language() -> None:
    broker = _broker()
    rid = uuid.uuid4()
    italian = Connection(websocket=FakeSocket(), language="it", address="it")
    english = Connection(websocket=FakeSocket(), language="en", address="en")
    broker.subscribe(rid, italian)
    broker.subscribe(rid, english)

    asyncio.run(
        broker.publish(rid, {"type": "audio", "language": "it"}, language="it")
    )

    assert len(italian.websocket.sent) == 1
    assert english.websocket.sent == []


def test_captions_still_reach_everyone() -> None:
    broker = _broker()
    rid = uuid.uuid4()
    italian = Connection(websocket=FakeSocket(), language="it", address="it")
    english = Connection(websocket=FakeSocket(), language="en", address="en")
    broker.subscribe(rid, italian)
    broker.subscribe(rid, english)

    asyncio.run(broker.publish(rid, {"type": "caption", "sequence": 1}))

    assert len(italian.websocket.sent) == 1
    assert len(english.websocket.sent) == 1


def test_audio_replay_is_language_filtered() -> None:
    broker = _broker()
    rid = uuid.uuid4()
    broker.publish_audio(rid, {"type": "audio", "language": "it", "sequence": 1})
    broker.publish_audio(rid, {"type": "audio", "language": "en", "sequence": 1})

    assert [e["language"] for e in broker.recent_audio(rid, language="it")] == ["it"]
    assert len(broker.recent_audio(rid)) == 2


def test_preflight_warns_when_tts_has_no_voice_for_a_target_language() -> None:
    settings = Settings(
        database=DatabaseSettings(url="sqlite+aiosqlite:///:memory:"),
        providers=ProviderSettings(asr="whisper", translation="ollama", tts="piper"),
        languages=LanguageSettings(target_languages=PILOT_LANGUAGES),
        safety=SafetySettings(tts_enabled=True),
    )
    component = check_providers(settings)
    assert component.status == "WARN"
    assert "no voice for" in component.detail
    # Every configured target the piper adapter cannot speak is named.
    missing = set(settings.languages.target_languages) - SUPPORTED_LANGUAGES
    assert missing, "the pilot list must include languages with no piper voice"
    for code in missing:
        assert code in component.detail


def test_preflight_does_not_warn_when_tts_is_off() -> None:
    settings = Settings(
        database=DatabaseSettings(url="sqlite+aiosqlite:///:memory:"),
        providers=ProviderSettings(asr="whisper", translation="ollama", tts="piper"),
        languages=LanguageSettings(target_languages=PILOT_LANGUAGES),
        safety=SafetySettings(tts_enabled=False),
    )
    component = check_providers(settings)
    assert "no voice for" not in component.detail
