"""Operator browser ingest WebSocket (ADR-0014, BAYAAN_MASTER_SPEC.md §190).

Phase 2, ``browser`` PC-input mode: the operator's browser captures the PC
microphone with ``getUserMedia`` and streams 16 kHz mono int16 PCM frames to
this channel. The server reframes the byte stream to fixed 20 ms frames and
calls ``LiveIngestService.ingest_stream_frames`` - the SAME pipeline a WAV
upload and a server-side device capture use, so a live browser stream is never
a second, weaker path (§0 rule 5).

Protocol (client -> server), all on one accepted WebSocket:
  binary frames : raw PCM16 bytes, concatenated by the server (§184: the client
                  sends exactly 16 kHz mono int16; the server never resamples)
  {"type":"stop"}: end the stream gracefully (server flushes + closes)

Trusted-operator assumption (docs/adr/0004): no admin auth in the MVP, same as
the operator console. The channel is gated on ``audio.capture_mode == "browser"``
and ``audio.ingest_ws_enabled``, and only accepts a session that exists and is
LIVE (§190, §110).

Close codes:
  4404 session not found | 4409 session not LIVE | 4429 rate limit
  4430 PC ingest disabled (browser mode off / ingest channel locked)
"""

from __future__ import annotations

import asyncio
import json
import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from bayaan_server.audio.format import PcmFormat
from bayaan_server.config import Settings
from bayaan_server.api.client_ip import client_ip
from bayaan_server.api.ws_auth import accept_ws, reject_ws, ws_token
from bayaan_server.db.repository import LiveSessionRepository
from bayaan_server.domain.enums import SessionStatus
from bayaan_server.logging_setup import get_logger
from bayaan_server.security import operator_tokens

logger = get_logger(__name__)

router = APIRouter(tags=["ingest-ws"])

# Bound the receive buffer so a stuck/bursting client cannot grow it without
# limit (§149 bounded resources). 20 ms mono @ 16 kHz int16 = 640 bytes/frame.
_MAX_BUFFER_BYTES = 2048 * 1024


def _ws_operator_token(websocket: WebSocket) -> str:
    """Credential from the header or the ``bayaan.token.*`` subprotocol.

    Kept as a module-level helper for callers/tests; the transport itself lives
    in :mod:`bayaan_server.api.ws_auth` (BUG-TOKEN-003: a browser cannot set a
    WebSocket header, and a token in the URL ends up in the access log).
    """
    return ws_token(websocket)


@router.websocket("/ws/sessions/{session_id}/ingest")
async def session_ingest_ws(websocket: WebSocket, session_id: uuid.UUID) -> None:
    state = websocket.app.state.service
    settings: Settings = state.settings
    tok = _ws_operator_token(websocket)
    if not tok or not operator_tokens.verify(settings.auth, tok):
        await reject_ws(websocket, 4401)
        return

    # Rate-limit operator ingest connects on the same admin bucket (§115).
    address = client_ip(websocket, settings.network.trusted_proxies)
    if not state.rate_limiter.check("admin", address):
        await reject_ws(websocket, 4429)
        return

    # §184: browser PC input only when explicitly configured.
    audio = settings.audio
    if (
        not audio.capture_enabled
        or audio.capture_mode != "browser"
        or not audio.ingest_ws_enabled
    ):
        await reject_ws(websocket, 4430)
        return

    fmt = PcmFormat(
        sample_rate=audio.sample_rate, channels=audio.channels
    )
    frame_bytes = fmt.frame_bytes

    async with state.session_factory() as db:
        session = await LiveSessionRepository(db).get(session_id)
    if session is None:
        await reject_ws(websocket, 4404)
        return
    if session.status is not SessionStatus.LIVE:
        await reject_ws(websocket, 4409)
        return

    await accept_ws(websocket)

    async def _closer() -> None:
        """Unblock a stream parked on receive() when the session ends (§110)."""
        try:
            await websocket.close(code=4409)
        except Exception:  # noqa: BLE001 - socket may already be closed
            pass

    state.ingest_service.register_stream_closer(session_id, _closer)

    async def frames():
        buffer = bytearray()
        while True:
            if state.ingest_service.is_stream_stopped(session_id):
                break
            # Poll with a short timeout so a session end interrupts a stream that
            # is parked on network input even when closing the socket from another
            # task does not deliver a disconnect (see §110 close_session).
            try:
                message = await asyncio.wait_for(websocket.receive(), timeout=0.25)
            except asyncio.TimeoutError:
                continue
            except Exception:  # noqa: BLE001 - socket already gone
                break
            if message["type"] == "websocket.disconnect":
                break
            if message["type"] != "websocket.receive":
                continue
            if text := message.get("text"):
                # Strict control-frame parsing: a JSON {"type":"stop"} ends the
                # stream. Never substring-match, so payload text cannot end a
                # live sermon by accident.
                try:
                    control = json.loads(text)
                except ValueError:
                    continue
                if isinstance(control, dict) and control.get("type") == "stop":
                    break
                continue
            if data := message.get("bytes"):
                buffer.extend(data)
                if len(buffer) > _MAX_BUFFER_BYTES:
                    # Drop the oldest whole-frame excess rather than grow
                    # unbounded (§149). Count it so audio loss is visible.
                    excess = len(buffer) - _MAX_BUFFER_BYTES
                    drop = excess - (excess % frame_bytes)
                    if drop > 0:
                        del buffer[:drop]
                        state.metrics.incr(
                            "bayaan_ingest_buffer_dropped_bytes_total", drop
                        )
                offset = 0
                available = len(buffer)
                while available - offset >= frame_bytes:
                    yield bytes(buffer[offset : offset + frame_bytes])
                    offset += frame_bytes
                if offset:
                    del buffer[:offset]

    try:
        await state.ingest_service.ingest_stream_frames(
            session_id, state.session_factory, frames()
        )
        # Best-effort ack so a test/operator knows the stream was fully drained.
        try:
            from starlette.websockets import WebSocketState as _WSS
            if websocket.client_state == _WSS.CONNECTED and websocket.application_state == _WSS.CONNECTED:
                await websocket.send_json({"type": "stopped"})
        except Exception:
            pass
    except WebSocketDisconnect:
        pass
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - report, never fail silently
        logger.error(
            "ingest stream failed",
            extra={
                "event": "ingest_stream_failed",
                "data": {"session_id": str(session_id), "error": str(exc)[:300]},
            },
        )
        try:
            await websocket.close(code=1011)
        except Exception:
            pass
    finally:
        state.ingest_service.unregister_stream_closer(session_id, _closer)
        try:
            from starlette.websockets import WebSocketState as _WSS2
            if websocket.client_state == _WSS2.CONNECTED and websocket.application_state == _WSS2.CONNECTED:
                await websocket.close()
        except Exception:
            pass
