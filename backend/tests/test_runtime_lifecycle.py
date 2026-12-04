"""Runtime lifecycle regressions (§110 terminal-state guarantee).

These pin the fixes that make a live session end safely:

1. A stream that is mid-flight when the session ends must not persist or
   broadcast another caption.
2. A completed/failed server-device capture task must leave the registry, so
   ``is_capturing`` stops lying and a restart is not a silent no-op.
3. Active sessions expose the room code an operator needs to recover a
   reloaded dashboard.
4. The operator ingest WebSocket is closed when its session ends.
"""

from __future__ import annotations

import asyncio
import struct
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from bayaan_server.audio.capture import CaptureService
from bayaan_server.config import (
    AudioSettings,
    DatabaseSettings,
    ProviderSettings,
    Settings,
)
from bayaan_server.domain.enums import SessionStatus

from .conftest import make_client

pytestmark = pytest.mark.integration

SR = 16000
FRAME = 640  # 20 ms mono @ 16 kHz int16


def _pcm_frames(segments: list[tuple[str, float]]) -> list[bytes]:
    blobs: list[bytes] = []
    for kind, seconds in segments:
        n = int(SR * seconds)
        if kind == "silence":
            blobs.append(b"\x00\x00" * n)
        else:
            blobs.append(b"".join(struct.pack("<h", 3000) for _ in range(n)))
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
            mock_asr_text="مرحبا بكم في مسجدنا",
            mock_asr_confidence=0.99,
            mock_translation_confidence=0.99,
        ),
        audio=AudioSettings(
            capture_enabled=True, capture_mode="browser", ingest_ws_enabled=True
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


def _run(coro):
    return asyncio.run(coro)


def _ws_url(client: TestClient, session_id: str) -> str:
    res = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "admin"}
    )
    assert res.status_code == 200, res.text
    tok = res.json()["access_token"]
    return f"/ws/sessions/{session_id}/ingest?token={tok}"


async def _end_session(state, session_id: uuid.UUID) -> None:
    from bayaan_server.db.repository import LiveSessionRepository

    async with state.session_factory() as db:
        await LiveSessionRepository(db).update_status(
            session_id, SessionStatus.ENDED
        )
        await db.commit()


async def _segment_count(state, session_id: uuid.UUID) -> int:
    from bayaan_server.db.repository import LiveSegmentRepository

    async with state.session_factory() as db:
        return len(await LiveSegmentRepository(db).list_for_session(session_id))


def test_stream_stop_event_halts_further_utterances(tmp_path) -> None:
    """Setting the stream stop event ends the stream before the next utterance."""
    with make_client(_settings(tmp_path)) as client:
        session = _goto_live(client)
        state = client.app.state.service
        sid = uuid.UUID(session["id"])
        first = _pcm_frames([("silence", 0.4), ("speech", 0.5), ("silence", 1.0)])
        second = _pcm_frames([("silence", 0.2), ("speech", 0.5), ("silence", 1.0)])

        async def frames():
            for frame in first:
                yield frame
            # Wait until the first utterance is fully persisted, then end the
            # session and continue feeding - the stop event must halt the stream.
            for _ in range(100):
                if await _segment_count(state, sid) >= 1:
                    break
                await asyncio.sleep(0.05)
            await _end_session(state, sid)
            state.ingest_service.stream_stop_event(sid).set()
            for frame in second:
                yield frame

        _run(
            state.ingest_service.ingest_stream_frames(
                sid, state.session_factory, frames()
            )
        )
        listed = client.get(f"/api/v1/sessions/{session['id']}/segments").json()
        assert len(listed) == 1, "no caption may be persisted after the stop event"


def test_drain_refuses_frames_after_terminal_status(tmp_path) -> None:
    """Even without the stop event, ``_drain`` re-checks the LIVE status."""
    with make_client(_settings(tmp_path)) as client:
        session = _goto_live(client)
        state = client.app.state.service
        sid = uuid.UUID(session["id"])
        first = _pcm_frames([("silence", 0.4), ("speech", 0.5), ("silence", 1.0)])
        second = _pcm_frames([("silence", 0.2), ("speech", 0.5), ("silence", 1.0)])

        async def frames():
            for frame in first:
                yield frame
            for _ in range(100):
                if await _segment_count(state, sid) >= 1:
                    break
                await asyncio.sleep(0.05)
            # End in the DB only; the stop event is deliberately NOT set, so the
            # producer keeps feeding and _drain must refuse each utterance.
            await _end_session(state, sid)
            for frame in second:
                yield frame

        _run(
            state.ingest_service.ingest_stream_frames(
                sid, state.session_factory, frames()
            )
        )
        listed = client.get(f"/api/v1/sessions/{session['id']}/segments").json()
        assert len(listed) == 1, "no caption may be persisted after ENDED"


def test_capture_service_removes_finished_task(tmp_path) -> None:
    """A failed capture leaves the registry and records a sanitized reason."""
    settings = Settings(
        database=DatabaseSettings(
            url=f"sqlite+aiosqlite:///{tmp_path}/{uuid.uuid4()}.db"
        ),
        audio=AudioSettings(capture_enabled=True, capture_mode="server_device"),
    )
    service = CaptureService(settings)
    sid = uuid.uuid4()

    async def boom(*args, **kwargs):
        raise RuntimeError("device exploded")

    service._capture = boom  # type: ignore[method-assign]

    async def run():
        service.start(sid, ingest_service=None, session_factory=None)
        assert service.is_capturing(sid)
        await asyncio.sleep(0.05)
        assert not service.is_capturing(sid)
        assert service.active_sessions == set()
        assert service.failure_reason(sid) == "device exploded"

    _run(run())


def test_active_session_exposes_room_code(tmp_path) -> None:
    """The operator recovery path needs the room code on active sessions."""
    with make_client(_settings(tmp_path)) as client:
        started = client.post("/api/v1/rooms/start", json={}).json()
        client.post(
            f"/api/v1/sessions/{started['session_id']}/status",
            json={"status": "READY"},
        )
        active = client.get("/api/v1/sessions/active").json()
        row = next(s for s in active if s["id"] == started["session_id"])
        assert row["room_code"] == started["code"]


def test_ingest_ws_closes_when_session_ends(tmp_path) -> None:
    """Ending a session closes its browser ingest socket (4409, §110)."""
    with make_client(_settings(tmp_path)) as client:
        session = _goto_live(client)
        with client.websocket_connect(_ws_url(client, session["id"])) as ws:
            # Feed a little audio so the route reaches its receive loop and
            # registers the session closer.
            ws.send_bytes(b"\x00\x00" * 320)
            time.sleep(0.3)
            resp = client.post(
                f"/api/v1/sessions/{session['id']}/status",
                json={"status": "ENDED"},
            )
            assert resp.status_code == 200, resp.text
            # The terminal close frame arrives directly; no further ingest is
            # possible on this channel (§110).
            message = ws.receive()
            assert message["type"] == "websocket.close", message
            assert message["code"] == 4409, message


def test_session_end_releases_room_replay_state(tmp_path) -> None:
    """§188: ending a session clears the room's retained caption history."""
    from bayaan_server.ws.broker import Connection

    with make_client(_settings(tmp_path)) as client:
        session = _goto_live(client)
        state = client.app.state.service
        room_id = uuid.UUID(session["room_id"])
        conn = Connection(websocket=None, language="en", address="test")
        state.broker.subscribe(room_id, conn)
        state.broker._history[room_id].append({"type": "caption", "sequence": 0})
        state.broker._history_seen[room_id] = 1.0
        assert state.broker.history(room_id)

        resp = client.post(
            f"/api/v1/sessions/{session['id']}/status",
            json={"status": "ENDED"},
        )
        assert resp.status_code == 200, resp.text
        assert state.broker.history(room_id) == []
        assert room_id not in state.broker._history_seen
