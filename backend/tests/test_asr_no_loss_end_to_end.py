"""Phase 1 (D-6): the "it works in mock, it loses voice in Whisper" bug.

The mock provider fabricates a confidence (0.90) and answers instantly; the real
Whisper adapter reports no confidence at all and takes 1-4 s. Both differences
used to hurt:

* no confidence -> fewer *scored* signals -> the safety gate held the line
  (silent fallback for every line);
* slow calls -> the ingest queue overflowed and shed speech.

These tests drive the real ingest path with a recognizer that behaves like
Whisper (real Arabic text, ``confidence=None``) and assert the line still
broadcasts - and that a hallucinated transcript never does.
"""

from __future__ import annotations

import struct

from bayaan_server.config import (
    DatabaseSettings,
    ProviderSettings,
    SafetySettings,
    Settings,
)
from bayaan_server.providers.interfaces import AsrResult

from .conftest import make_client, recv_final_caption

_RATE = 16000
_ARABIC = "الحمد لله رب العالمين والصلاة والسلام على نبينا محمد"


def _wav(seconds: float = 1.2, amplitude: int = 6000) -> bytes:
    """A minimal 16 kHz mono WAV of steady tone (enough to pass the VAD)."""
    frames = int(_RATE * seconds)
    data = b"".join(struct.pack("<h", amplitude) for _ in range(frames))
    header = (
        b"RIFF"
        + struct.pack("<I", 36 + len(data))
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, _RATE, _RATE * 2, 2, 16)
        + b"data"
        + struct.pack("<I", len(data))
    )
    return header + data


def _settings(tmp_path) -> Settings:
    return Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/stt.db"),
        providers=ProviderSettings(mock_translation_confidence=0.99),
        safety=SafetySettings(),
    )


class _WhisperLikeASR:
    """Real text, no confidence, like the OpenAI-compatible transcription API."""

    def __init__(self, text: str) -> None:
        self._text = text
        self.calls = 0

    async def transcribe(self, audio: bytes, source_language: str = "ar") -> AsrResult:
        self.calls += 1
        return AsrResult(text=self._text, language="ar", confidence=None)


def _start_live(client) -> dict:
    started = client.post("/api/v1/rooms/start", json={}).json()
    client.post(
        f"/api/v1/sessions/{started['session_id']}/status",
        json={"status": "READY"},
    )
    client.post(
        f"/api/v1/sessions/{started['session_id']}/status",
        json={"status": "LIVE"},
    )
    return started


def _ingest_and_read(client, session_id: str, code: str) -> dict:
    token = client.get(f"/api/v1/rooms/{code}").json()["visitor_token"]
    with client.websocket_connect(
        f"/ws/rooms/{code}?lang=en",
        subprotocols=["bayaan.v1", f"bayaan.token.{token}"],
    ) as ws:
        assert ws.receive_json()["type"] == "hello"
        client.post(
            f"/api/v1/sessions/{session_id}/ingest",
            files={"file": ("clip.wav", _wav(), "audio/wav")},
        )
        return recv_final_caption(ws)


def test_unscored_asr_still_broadcasts(tmp_path) -> None:
    """Whisper reports no confidence; the line must not silently fall back."""
    with make_client(_settings(tmp_path)) as client:
        started = _start_live(client)
        state = client.app.state.service
        fake = _WhisperLikeASR(_ARABIC)
        state.ingest_service._asr = fake

        caption = _ingest_and_read(client, started["session_id"], started["code"])

    assert fake.calls >= 1
    target = caption["targets"]["en"]
    assert target["state"] == "ok", target
    assert target["text"].strip(), "the translation must be broadcast, not a fallback"


def test_hallucinated_transcript_is_never_broadcast(tmp_path) -> None:
    """The provider answered - with boilerplate. The room gets the fallback."""
    with make_client(_settings(tmp_path)) as client:
        started = _start_live(client)
        state = client.app.state.service
        state.ingest_service._asr = _WhisperLikeASR("اشترك في القناة")

        caption = _ingest_and_read(client, started["session_id"], started["code"])
        counters = state.metrics.snapshot()["counters"]

    target = caption["targets"]["en"]
    assert target["state"] == "unavailable"
    assert "اشترك" not in caption["arabic"]
    assert counters.get("bayaan_asr_rejected_hallucination_boilerplate_total", 0) >= 1
    # A hallucination is not an outage: the session must NOT be marked degraded.
    assert counters.get("bayaan_asr_unavailable_total", 0) == 0
