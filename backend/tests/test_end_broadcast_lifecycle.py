"""End-of-broadcast lifecycle: END closes rooms, and abandoned rooms are reaped.

Regression guards for the "End Broadcast does nothing / the dashboard rejoins a
dead room" incident (BUG-END-1..7):

* END is idempotent (a second click is a 200 no-op, never a 409);
* END closes every worshipper socket with 4405 and deactivates the room, so a
  reload cannot rejoin it;
* a room that was never taken LIVE can be closed (no more uncloseable rooms);
* the hygiene sweep closes sessions left behind by a previous process;
* an END issued while a line is still translating returns promptly (the segment
  transaction no longer holds SQLite's writer for the whole MT round).
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDisconnect

from bayaan_server.config import (
    DatabaseSettings,
    ProviderSettings,
    RealtimeSettings,
    Settings,
)
from bayaan_server.db.repository import LiveSessionRepository, RoomRepository
from bayaan_server.domain.enums import SessionStatus

from .conftest import make_client

pytestmark = pytest.mark.integration


def _settings(tmp_path, name: str, **realtime) -> Settings:
    return Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/{name}.db"),
        providers=ProviderSettings(
            mock_asr_text="مرحبا بكم في مسجدنا",
            mock_asr_confidence=0.99,
            mock_translation_confidence=0.99,
        ),
        realtime=RealtimeSettings(**realtime),
    )


def _start_room(client: TestClient, languages: list[str] | None = None) -> dict:
    """One operator gesture: room + session (CREATED), like the cockpit does."""
    return client.post(
        "/api/v1/rooms/start",
        json={"active_languages": languages or ["it", "en"]},
    )


def _go_live(client: TestClient, session_id: str) -> None:
    client.post(f"/api/v1/sessions/{session_id}/status", json={"status": "READY"})
    client.post(f"/api/v1/sessions/{session_id}/status", json={"status": "LIVE"})


def _non_terminal(state) -> list:
    async def run():
        async with state.session_factory() as db:
            return await LiveSessionRepository(db).list_non_terminal()

    return asyncio.run(run())


def _room_active(state, room_id: str) -> bool:
    async def run():
        async with state.session_factory() as db:
            row = await RoomRepository(db).get(uuid.UUID(room_id))
            return bool(row and row.active)

    return asyncio.run(run())


def test_end_closes_every_client_and_is_idempotent(tmp_path) -> None:
    with make_client(_settings(tmp_path, "end1")) as client:
        started = _start_room(client).json()
        _go_live(client, started["session_id"])
        token = client.get(f"/api/v1/rooms/{started['code']}").json()["visitor_token"]

        with client.websocket_connect(
            f"/ws/rooms/{started['code']}?lang=en&token={token}"
        ) as ws:
            assert ws.receive_json()["type"] == "hello"
            ended = client.post(
                f"/api/v1/sessions/{started['session_id']}/status",
                json={"status": "ENDED"},
            )
            assert ended.status_code == 200, ended.text
            # The room is told WHY, then the socket is closed as "ended" (4405)
            # so a phone shows the ended screen instead of reconnecting forever.
            assert ws.receive_json() == {"type": "session", "status": "ENDED"}
            try:
                ws.receive_json()
                raise AssertionError("END must close the room socket")
            except WebSocketDisconnect as exc:
                assert exc.code == 4405

        # A second click (or a retried request) is a successful no-op.
        again = client.post(
            f"/api/v1/sessions/{started['session_id']}/status",
            json={"status": "ENDED"},
        )
        assert again.status_code == 200, again.text
        assert again.json()["status"] == "ENDED"

        # The room is closed for new phones.
        assert client.get(f"/api/v1/rooms/{started['code']}").status_code == 404
        state = client.app.state.service
        assert _room_active(state, started["room_id"]) is False
        assert _non_terminal(state) == []


def test_a_room_that_was_never_live_can_be_closed(tmp_path) -> None:
    """BUG-END-4: CREATED -> ENDED used to be a 409, leaving an orphan room."""
    with make_client(_settings(tmp_path, "end2")) as client:
        started = _start_room(client).json()
        closed = client.post(
            f"/api/v1/sessions/{started['session_id']}/status",
            json={"status": "ENDED"},
        )
        assert closed.status_code == 200, closed.text
        assert closed.json()["status"] == "ENDED"
        assert client.get(f"/api/v1/rooms/{started['code']}").status_code == 404


def test_list_active_is_newest_first(tmp_path) -> None:
    """BUG-END-1: the dashboard adopts active[0]; it must be the newest row."""
    with make_client(_settings(tmp_path, "end3")) as client:
        first = _start_room(client).json()
        _go_live(client, first["session_id"])
        second = _start_room(client).json()
        _go_live(client, second["session_id"])

        active = client.get("/api/v1/sessions/active").json()
        assert [s["id"] for s in active][0] == second["session_id"]



def test_startup_sweep_closes_sessions_from_a_previous_process(tmp_path) -> None:
    with make_client(_settings(tmp_path, "hyg1")) as client:
        started = _start_room(client).json()
        _go_live(client, started["session_id"])
        state = client.app.state.service

        closed = asyncio.run(state.session_hygiene.sweep_on_startup())
        assert closed == 1
        assert _non_terminal(state) == []
        assert _room_active(state, started["room_id"]) is False
        # The stale room cannot be joined any more.
        assert client.get(f"/api/v1/rooms/{started['code']}").status_code == 404


def test_idle_sweep_closes_an_unwatched_room_only(tmp_path) -> None:
    """A LIVE room with no operator/phone connected is abandoned; one WITH a
    client is left alone."""
    settings = _settings(tmp_path, "hyg2", session_idle_timeout_ms=1000)
    with make_client(settings) as client:
        watched = _start_room(client).json()
        _go_live(client, watched["session_id"])
        abandoned = _start_room(client).json()
        _go_live(client, abandoned["session_id"])
        state = client.app.state.service

        from bayaan_server.ws.broker import Connection

        class _FakeSocket:
            """Stands in for a phone/operator socket (no real transport)."""

            async def send_json(self, event) -> None:  # noqa: ANN001
                return None

            async def close(self, code: int = 1000) -> None:  # noqa: ANN001
                return None

        conn = Connection(
            websocket=_FakeSocket(), language="en", address="test"
        )
        state.broker.subscribe(uuid.UUID(watched["room_id"]), conn)

        payload = client.post(
            f"/api/v1/sessions/{watched['session_id']}/demo-line",
            json={"arabic": "مرحبا بكم"},
        )
        assert payload.status_code == 200

        # First pass records when each empty room was first seen; the second pass
        # (far enough in the future) closes only the room nobody is attached to.
        asyncio.run(state.session_hygiene.sweep_abandoned(now_ms=0.0))
        closed = asyncio.run(state.session_hygiene.sweep_abandoned(now_ms=5000.0))
        assert closed == 1

        statuses = {str(row.id): row.status for row in _non_terminal(state)}
        assert statuses == {watched["session_id"]: SessionStatus.LIVE}
        assert _room_active(state, watched["room_id"]) is True
        assert _room_active(state, abandoned["room_id"]) is False
        state.broker.unsubscribe(uuid.UUID(watched["room_id"]), conn)


def test_end_during_a_slow_translation_returns_promptly(tmp_path) -> None:
    """BUG-LAT-1: the segment transaction is committed BEFORE translating, so
    END no longer waits for (or collides with) the SQLite writer."""
    with make_client(_settings(tmp_path, "end4")) as client:
        started = _start_room(client).json()
        _go_live(client, started["session_id"])
        state = client.app.state.service
        original = state.ingest_service._translation

        class SlowTranslation:
            async def translate(self, text, source_language, target_language):
                await asyncio.sleep(2.0)
                return await original.translate(
                    text, source_language, target_language
                )

        state.ingest_service._translation = SlowTranslation()
        result: dict = {}

        def post_line() -> None:
            resp = client.post(
                f"/api/v1/sessions/{started['session_id']}/demo-line",
                json={"arabic": "مرحبا بكم في مسجدنا"},
            )
            result["status"] = resp.status_code

        try:
            worker = threading.Thread(target=post_line)
            worker.start()
            time.sleep(0.3)  # the line is now inside its (slow) translation
            start = time.perf_counter()
            ended = client.post(
                f"/api/v1/sessions/{started['session_id']}/status",
                json={"status": "ENDED"},
            )
            elapsed = time.perf_counter() - start
            assert ended.status_code == 200, ended.text
            # Sequential translation would hold the writer for ~4s; the fix
            # releases it right after the segment insert.
            assert elapsed < 1.5, f"END took {elapsed:.2f}s (write lock held?)"
            worker.join(timeout=30)
        finally:
            state.ingest_service._translation = original

        # The line itself was accepted and stored (only its caption was dropped).
        assert result["status"] == 200
        assert _non_terminal(state) == []

