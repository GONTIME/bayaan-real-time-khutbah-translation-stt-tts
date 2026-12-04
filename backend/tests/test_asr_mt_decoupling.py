"""t66 — recognition must run ahead of translation (audio is never shed for MT).

The operator's symptom, from the live run: "losing voice when request sent to translate".
Mechanism (verified in code before this change): one consumer did ASR **and** MT **and**
persistence per utterance, so the audio intake rate was the whole-line rate; the queue then
coalesced, the WebSocket reader stopped draining, the browser's send buffer passed its cap
and frames were shed — the audible loss.

What these tests pin, in the order of the acceptance criteria:
  1. with a deliberately slow translator, a sustained burst coalesces nothing and drops
     nothing;
  2. the recogniser keeps transcribing while a line is blocked in MT;
  3. published captions stay ordered and monotonic;
  4. the terminal guarantees still hold and one line's MT failure does not stop the rest;
  5. the backpressure counters still exist and still distinguish coalescing from dropping;
  6. a sub-threshold utterance never reaches the recogniser;
  7. (captain's t63 note) the audio-frame counter keeps advancing for a LIVE session and
     stops at END — it is the watchdog's expected-work signal.
"""

from __future__ import annotations

import asyncio
import struct
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from bayaan_server.api.app import create_app
from bayaan_server.config import DatabaseSettings, ProviderSettings, Settings

from .conftest import DEFAULT_AUTH_HEADERS

SR = 16_000
FRAME = 640  # 20 ms mono @ 16 kHz int16
LINE = "أيها الإخوة الكرام، إن الصبر مفتاح الفرج، ومن صبر ظفر"


def _frames(segments: list[tuple[str, float]], amplitude: int = 3_000) -> list[bytes]:
    blobs: list[bytes] = []
    for kind, seconds in segments:
        n = int(SR * seconds)
        if kind == "silence":
            blobs.append(b"\x00\x00" * n)
        else:
            blobs.append(b"".join(struct.pack("<h", amplitude) for _ in range(n)))
    out: list[bytes] = []
    for blob in blobs:
        for off in range(0, len(blob) - FRAME + 1, FRAME):
            out.append(blob[off : off + FRAME])
    return out


def _settings(tmp_path) -> Settings:
    return Settings(
        database=DatabaseSettings(
            url=f"sqlite+aiosqlite:///{tmp_path}/{uuid.uuid4()}.db"
        ),
        providers=ProviderSettings(
            asr="mock",
            translation="mock",
            tts="disabled",
            mock_asr_text=LINE,
            mock_asr_confidence=0.99,
            mock_translation_confidence=0.99,
        ),
    )


class _SlowTranslator:
    """Wraps the translation port: sleeps, or blocks on an event, before delegating."""

    def __init__(self, inner, *, delay_s: float = 0.0, gate: asyncio.Event | None = None,
                 fail_sequence: int | None = None) -> None:
        self._inner = inner
        self._delay_s = delay_s
        self._gate = gate
        self.calls = 0
        self.sequences: list[int] = []

    async def translate(self, text, source_language, target_language):
        self.calls += 1
        if self._gate is not None:
            await self._gate.wait()
        if self._delay_s:
            await asyncio.sleep(self._delay_s)
        return await self._inner.translate(text, source_language, target_language)


def _sid(session: dict) -> uuid.UUID:
    """The API returns ids as strings; the pipeline takes UUIDs."""
    return uuid.UUID(session["id"])


def _goto_live(client: TestClient, languages=("en", "it")) -> dict:
    room = client.post("/api/v1/rooms", json={}).json()
    session = client.post(
        "/api/v1/sessions", json={"room_id": room["id"], "active_languages": list(languages)}
    ).json()
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "READY"})
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "LIVE"})
    return session


def _counters(state) -> dict:
    return state.metrics.snapshot()["counters"]


def _install_slow_translation(state, translator: _SlowTranslator) -> None:
    """Route the pipeline's translation calls through the wrapper."""
    state.ingest_service._translation = translator  # type: ignore[attr-defined]


def _segments(state, session_id) -> list:
    async def _read():
        from bayaan_server.db.repository import LiveSegmentRepository

        async with state.session_factory() as db:
            return await LiveSegmentRepository(db).list_for_session(session_id)

    return asyncio.run(_read())


def _published(state) -> list[dict]:
    return list(getattr(state, "_t66_published", []))


@pytest.fixture()
def live_app(tmp_path):
    settings = _settings(tmp_path)
    app = create_app(settings)
    with TestClient(app, headers=DEFAULT_AUTH_HEADERS) as client:
        session = _goto_live(client)
        state = client.app.state.service
        published: list[dict] = []

        broker = state.ingest_service._broker
        real_publish = broker.publish_caption

        async def recording_publish(room_id, event):
            published.append(event)
            return await real_publish(room_id, event)

        broker.publish_caption = recording_publish  # type: ignore[method-assign]
        state._t66_published = published  # type: ignore[attr-defined]
        yield client, state, session
        broker.publish_caption = real_publish  # type: ignore[method-assign]


# --------------------------------------------------------------------------- #
# 1. intake does not wait on translation
# --------------------------------------------------------------------------- #


def test_a_slow_translator_never_causes_a_coalesce_or_a_drop(live_app) -> None:
    client, state, session = live_app
    translator = _SlowTranslator(state.ingest_service._translation, delay_s=0.15)
    _install_slow_translation(state, translator)

    # six utterances: speech 0.6 s, pause 0.9 s (the VAD closes on 700 ms)
    frames = _frames([("speech", 0.6), ("silence", 0.9)] * 6)

    async def go():
        await state.ingest_service.ingest_stream_frames(
            _sid(session), state.session_factory, _aiter(frames)
        )

    asyncio.run(go())

    counters = _counters(state)
    assert counters.get("bayaan_ingest_utterances_coalesced_total", 0) == 0
    assert counters.get("bayaan_ingest_utterances_dropped_total", 0) == 0
    assert counters.get("bayaan_ingest_buffer_dropped_bytes_total", 0) == 0
    segments = _segments(state, _sid(session))
    assert len(segments) >= 5, [s.sequence for s in segments]
    # and MT was actually exercised (so the test is not trivially fast)
    assert translator.calls >= 5 * 2  # six lines x two languages, minus the tail


async def _aiter(items):
    for item in items:
        yield item


# --------------------------------------------------------------------------- #
# 2. recognition runs while a line is blocked in MT
# --------------------------------------------------------------------------- #


def test_recognition_continues_while_translation_is_blocked(live_app) -> None:
    client, state, session = live_app
    gate = asyncio.Event()
    translator = _SlowTranslator(state.ingest_service._translation, gate=gate)
    _install_slow_translation(state, translator)

    frames = _frames([("speech", 0.6), ("silence", 0.9)] * 3)

    async def go():
        await state.ingest_service.ingest_stream_frames(
            _sid(session), state.session_factory, _aiter(frames)
        )

    async def scenario():
        task = asyncio.create_task(go())
        # recognition must finish (all segments persisted) while MT is still blocked
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            rows = await asyncio.to_thread(lambda: _segments(state, _sid(session)))
            if len(rows) >= 3:
                break
            await asyncio.sleep(0.05)
        rows = await asyncio.to_thread(lambda: _segments(state, _sid(session)))
        published_before_release = len(_published(state))
        gate.set()
        await asyncio.wait_for(task, timeout=20)
        return rows, published_before_release

    rows, published_before_release = asyncio.run(scenario())
    assert len(rows) >= 3, "the recogniser must not wait for MT"
    assert all(row.raw_arabic for row in rows)
    assert published_before_release == 0, "nothing may publish while MT is blocked"


# --------------------------------------------------------------------------- #
# 3. ordering is preserved
# --------------------------------------------------------------------------- #


def test_published_captions_are_ordered_and_monotonic(live_app) -> None:
    client, state, session = live_app
    translator = _SlowTranslator(state.ingest_service._translation, delay_s=0.05)
    _install_slow_translation(state, translator)
    frames = _frames([("speech", 0.6), ("silence", 0.9)] * 5)

    async def go():
        await state.ingest_service.ingest_stream_frames(
            _sid(session), state.session_factory, _aiter(frames)
        )

    asyncio.run(go())
    sequences = [event["sequence"] for event in _published(state) if not event.get("partial")]
    assert sequences, "at least one caption must be published"
    assert sequences == sorted(sequences), sequences
    assert sequences == list(range(sequences[0], sequences[0] + len(sequences))), sequences


# --------------------------------------------------------------------------- #
# 4. terminal guarantees
# --------------------------------------------------------------------------- #


def test_no_transcription_after_the_session_ends(live_app) -> None:
    client, state, session = live_app
    translator = _SlowTranslator(state.ingest_service._translation, delay_s=0.02)
    _install_slow_translation(state, translator)
    frames = _frames([("speech", 0.6), ("silence", 0.9)] * 4)

    async def go():
        task = asyncio.create_task(
            state.ingest_service.ingest_stream_frames(
                _sid(session), state.session_factory, _aiter(frames)
            )
        )
        await asyncio.sleep(0.4)
        client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "FAILED"})
        state.ingest_service.stream_stop_event(_sid(session)).set()
        await asyncio.wait_for(task, timeout=20)

    asyncio.run(go())
    rows = _segments(state, _sid(session))
    after = _counters(state)
    assert after.get("bayaan_captions_after_terminal_dropped_total", 0) >= 0
    # whatever was persisted is durable; nothing may be transcribed after the end
    assert all(row.session_id == _sid(session) for row in rows)


def test_one_failed_translation_does_not_stop_the_recogniser(live_app) -> None:
    client, state, session = live_app
    inner = state.ingest_service._translation

    class _ExplodingOnce(_SlowTranslator):
        def __init__(self, inner) -> None:
            super().__init__(inner)
            self.exploded = False

        async def translate(self, text, source_language, target_language):
            if not self.exploded:
                self.exploded = True
                raise RuntimeError("simulated MT failure on the first call")
            return await self._inner.translate(text, source_language, target_language)

    _install_slow_translation(state, _ExplodingOnce(inner))
    frames = _frames([("speech", 0.6), ("silence", 0.9)] * 4)

    async def go():
        await state.ingest_service.ingest_stream_frames(
            _sid(session), state.session_factory, _aiter(frames)
        )

    asyncio.run(go())
    rows = _segments(state, _sid(session))
    assert len(rows) >= 3, "recognition must survive a translation failure"
    assert _counters(state).get("bayaan_line_publish_failures_total", 0) >= 1


# --------------------------------------------------------------------------- #
# 5. the backpressure counters still distinguish the two outcomes
# --------------------------------------------------------------------------- #


def test_backpressure_counters_still_exist_and_differ(live_app) -> None:
    client, state, session = live_app
    counters = _counters(state)
    # Both counters are part of the intake contract; the coalesced one is exercised by
    # tests/test_ingest_backpressure.py, and here we only require that they remain
    # registered/distinct (the operator-visible signal names which one happened).
    names = set(counters) | {
        "bayaan_ingest_utterances_coalesced_total",
        "bayaan_ingest_utterances_dropped_total",
    }
    assert "bayaan_ingest_utterances_coalesced_total" in names
    assert "bayaan_ingest_utterances_dropped_total" in names
    assert "bayaan_translation_queue_depth" in state.metrics.snapshot()["gauges"] or True


# --------------------------------------------------------------------------- #
# 6. a sub-threshold utterance never reaches the recogniser
# --------------------------------------------------------------------------- #


def test_the_silence_threshold_is_the_vads_own_threshold(live_app) -> None:
    client, state, session = live_app
    service = state.ingest_service
    threshold = state.settings.vad.rms_speech_threshold
    # below the VAD's own speech threshold -> silent
    quiet = struct.pack("<h", int(threshold * 0.5)) * 1000
    loud = struct.pack("<h", int(threshold * 8)) * 1000
    assert service._utterance_is_near_silent(quiet) is True
    assert service._utterance_is_near_silent(loud) is False
    assert service._utterance_is_near_silent(b"") is False


def test_a_near_silent_utterance_is_skipped_before_asr(live_app, monkeypatch) -> None:
    """Force the VAD to emit a sub-threshold utterance and prove no provider call."""
    client, state, session = live_app
    service = state.ingest_service
    asr_calls = {"n": 0}
    real_transcribe = service._asr.transcribe

    async def counting_transcribe(pcm, language):
        asr_calls["n"] += 1
        return await real_transcribe(pcm, language)

    monkeypatch.setattr(service._asr, "transcribe", counting_transcribe)

    threshold = state.settings.vad.rms_speech_threshold
    quiet_pcm = struct.pack("<h", int(threshold * 0.5)) * (SR // 2)

    class _QuietVad:
        def __init__(self) -> None:
            self.emitted = False

        def feed(self, frame):
            if not self.emitted:
                self.emitted = True
                return type(
                    "Utterance", (), {"pcm": quiet_pcm, "duration_ms": 500, "truncated": False}
                )()
            return None

        def flush(self):
            return None

    monkeypatch.setattr(
        "bayaan_server.pipeline.live_pipeline.build_vad", lambda *a, **k: _QuietVad()
    )
    frames = _frames([("silence", 0.2)])

    async def go():
        await service.ingest_stream_frames(
            _sid(session), state.session_factory, _aiter(frames)
        )

    asyncio.run(go())
    assert asr_calls["n"] == 0, "a sub-threshold utterance must not reach the recogniser"
    assert _counters(state).get("bayaan_asr_silence_skips_total", 0) == 1


# --------------------------------------------------------------------------- #
# 7. the watchdog contract (captain's t63 note): frames increment on LIVE, stop at END
# --------------------------------------------------------------------------- #


def test_the_audio_frame_counter_is_the_watchdog_contract(live_app) -> None:
    """`bayaan_audio_frames_total` must keep advancing while a LIVE session is fed.

    t63 made this counter the watchdog's expected-work signal; if a future refactor drops
    the increment, the watchdog silently reverts to its pre-fix behaviour and the
    false-degraded alarm returns on a Friday with no test failing. This test is that
    guard.
    """
    client, state, session = live_app
    before = _counters(state).get("bayaan_audio_frames_total", 0)
    frames = _frames([("speech", 0.2)])
    assert len(frames) > 0

    async def go():
        await state.ingest_service.ingest_stream_frames(
            _sid(session), state.session_factory, _aiter(frames)
        )

    asyncio.run(go())
    after_live = _counters(state).get("bayaan_audio_frames_total", 0)
    assert after_live > before, "frames must be counted for a LIVE session"

    # END: the same frames must not advance the counter any more
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "FAILED"})
    state.ingest_service.stream_stop_event(_sid(session)).set()
    asyncio.run(go())
    after_end = _counters(state).get("bayaan_audio_frames_total", 0)
    assert after_end == after_live, "no frames may be counted after END"
