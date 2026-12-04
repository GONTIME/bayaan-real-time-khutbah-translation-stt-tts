"""Operator PC-camera WebSocket (ADR-0015).

The operator's browser captures its webcam with ``getUserMedia`` and streams
complete JPEG frames (binary WebSocket messages) to this channel. The server
stores only the latest frame per session in ``CameraRelay`` and distributes it
as an MJPEG stream to the projector / room page (see ``camera.py``).

Mirrors the ingest WebSocket trust model (BUG-001/020): operator token in the
Authorization header or (browser fallback) the query string, same admin rate
limit bucket, LIVE-session gate, explicit close codes.

Protocol (client -> server), one accepted WebSocket:
  binary frame : one complete JPEG image (FFD8 .. FFD9)
  {"type":"stop"} : end the stream gracefully (server releases the relay slot)

Close codes:
  4401 invalid token | 4404 session not found | 4409 session not LIVE
  4429 operator rate limit | 4431 too many consecutive invalid frames
  4432 camera relay disabled (camera.capture_enabled is false)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from bayaan_server.config import Settings
from bayaan_server.api.client_ip import client_ip
from bayaan_server.api.ws_auth import (
    accept_ws,
    query_token_allowed,
    reject_ws,
    ws_token,
)
from bayaan_server.db.repository import LiveSessionRepository, RoomRepository
from bayaan_server.domain.enums import SessionStatus
from bayaan_server.security import operator_tokens, visitor_tokens

router = APIRouter(tags=["camera-ws"])


def _ws_operator_token(websocket: WebSocket) -> str:
    """Header or ``bayaan.token.*`` subprotocol (BUG-TOKEN-003)."""
    return ws_token(websocket)


def _is_complete_jpeg(data: bytes) -> bool:
    """Heuristic: a complete JPEG frame starts with FFD8 and ends with FFD9."""
    return len(data) >= 4 and data[:2] == b"\xff\xd8" and data[-2:] == b"\xff\xd9"


@router.websocket("/ws/sessions/{session_id}/camera")
async def session_camera_ws(websocket: WebSocket, session_id: uuid.UUID) -> None:
    state = websocket.app.state.service
    settings: Settings = state.settings
    tok = _ws_operator_token(websocket)
    if not tok or not operator_tokens.verify(settings.auth, tok):
        await reject_ws(websocket, 4401)
        return

    # Same operator bucket as ingest/auth (§115).
    address = client_ip(websocket, settings.network.trusted_proxies)
    if not state.rate_limiter.check("admin", address):
        await reject_ws(websocket, 4429)
        return

    if not settings.camera.capture_enabled:
        await reject_ws(websocket, 4432)
        return

    async with state.session_factory() as db:
        session = await LiveSessionRepository(db).get(session_id)
    if session is None:
        await reject_ws(websocket, 4404)
        return
    if session.status is not SessionStatus.LIVE:
        await reject_ws(websocket, 4409)
        return

    await accept_ws(websocket)
    await state.camera_relay.start_stream(session_id)

    invalid = 0
    try:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
            if message["type"] != "websocket.receive":
                continue
            if text := message.get("text"):
                # BUG-WS-008: parse the control frame - a substring match ended
                # the relay whenever any payload merely CONTAINED "stop" (the
                # ingest socket already avoids exactly this).
                try:
                    control = json.loads(text)
                except ValueError:
                    continue
                if isinstance(control, dict) and control.get("type") == "stop":
                    break
                continue
            if data := message.get("bytes"):
                if _is_complete_jpeg(data):
                    # Oversized frames are silently dropped (bounded, §149); the
                    # client downsizes via canvas before sending.
                    await state.camera_relay.write_frame(session_id, data)
                    invalid = 0
                else:
                    invalid += 1
                    if invalid >= settings.camera.max_invalid_frames:
                        await websocket.close(code=4431)
                        return
    except WebSocketDisconnect:
        pass
    finally:
        try:
            await state.camera_relay.stop_stream(session_id)
        except Exception:  # noqa: BLE001 - cleanup must never raise
            pass
        try:
            from starlette.websockets import WebSocketState as _WSS

            if (
                websocket.client_state == _WSS.CONNECTED
                and websocket.application_state == _WSS.CONNECTED
            ):
                await websocket.close()
        except Exception:  # noqa: BLE001 - disconnect race (BUG-012 pattern)
            pass


_INITIAL_VIEWER_CREDITS = 2
_MAX_VIEWER_CREDITS = 2


@router.websocket("/ws/rooms/{code}/camera")
async def room_camera_ws(websocket: WebSocket, code: str, token: str = "") -> None:
    """Low-latency binary WebSocket camera stream for room/projector viewers.

    Uses 2-frame credit/ack pacing so a slow Wi-Fi viewer skips stale intermediate
    frames in ``CameraRelay`` and always draws the newest camera frame.
    """
    state = websocket.app.state.service
    settings: Settings = state.settings

    if not settings.camera.capture_enabled:
        await reject_ws(websocket, 4432)
        return

    address = client_ip(websocket, settings.network.trusted_proxies)
    if not state.rate_limiter.check("media", address):
        await reject_ws(websocket, 4429)
        return

    presented = ws_token(websocket) or (token if query_token_allowed(websocket) else "")
    if not visitor_tokens.verify(settings.security, presented, code):
        await reject_ws(websocket, 4401)
        return

    async with state.session_factory() as db:
        room = await RoomRepository(db).get_by_code(code)
        if room is None or not room.active or room.session_id is None:
            await reject_ws(websocket, 4404)
            return
        session = await LiveSessionRepository(db).get(room.session_id)
        if session is None or session.status in (SessionStatus.ENDED, SessionStatus.FAILED):
            await reject_ws(websocket, 4404)
            return

    stream = await state.camera_relay.acquire_viewer(room.session_id)
    if stream is None:
        await reject_ws(websocket, 4429)
        return

    await accept_ws(websocket)
    credits = _INITIAL_VIEWER_CREDITS
    credit_ready = asyncio.Event()
    credit_ready.set()
    disconnect_event = asyncio.Event()
    send_timeout_s = max(1.0, settings.realtime.send_timeout_ms / 1000.0)

    async def _ack_reader() -> None:
        nonlocal credits
        try:
            while True:
                msg = await websocket.receive()
                if msg["type"] == "websocket.disconnect":
                    disconnect_event.set()
                    credit_ready.set()
                    return
                if credits < _MAX_VIEWER_CREDITS:
                    credits += 1
                    credit_ready.set()
        except WebSocketDisconnect:
            disconnect_event.set()
            credit_ready.set()
        except Exception:  # noqa: BLE001
            disconnect_event.set()
            credit_ready.set()

    reader_task = asyncio.create_task(_ack_reader())
    ait = stream.__aiter__()
    try:
        while not disconnect_event.is_set():
            while credits <= 0 and not disconnect_event.is_set():
                credit_ready.clear()
                if credits <= 0 and not disconnect_event.is_set():
                    await credit_ready.wait()
            if disconnect_event.is_set():
                break

            next_task = asyncio.create_task(ait.__anext__())
            disc_task = asyncio.create_task(disconnect_event.wait())
            done, pending = await asyncio.wait(
                {next_task, disc_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
                    await task

            if disconnect_event.is_set() and next_task not in done:
                break
            try:
                frame = next_task.result()
            except StopAsyncIteration:
                break

            credits -= 1
            await asyncio.wait_for(websocket.send_bytes(frame), timeout=send_timeout_s)
    except (WebSocketDisconnect, asyncio.TimeoutError, Exception):  # noqa: BLE001
        pass
    finally:
        disconnect_event.set()
        credit_ready.set()
        reader_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await reader_task
        with contextlib.suppress(Exception):
            await stream.aclose()
        with contextlib.suppress(Exception):
            from starlette.websockets import WebSocketState as _WSS

            if (
                websocket.client_state == _WSS.CONNECTED
                and websocket.application_state == _WSS.CONNECTED
            ):
                await websocket.close()