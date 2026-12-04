"""Room WebSocket (BAYAAN_MASTER_SPEC.md §55, §116, §188, §191).

Protocol:
  server -> client:
    {"type": "hello", room_code, session_id, status, languages, tts_enabled}
    {"type": "session", status}                    lifecycle changes
    {"type": "caption", sequence, content_type, created_at,
     arabic, targets: {<lang>: {text, state}}, partial?: true}
                                                    live output (§55)
    {"type": "language", lang}                     ack of client switch
  client -> server:
    {"type": "set_language", lang}
    {"type": "ping"}

Credential transport (BUG-TOKEN-003): the visitor token is sent as the
``bayaan.token.<token>`` WebSocket subprotocol (never logged), with the legacy
``?token=`` query fallback kept for cached pages and redacted from logs.

Close codes (§188 reconnect semantics):
  4400 invalid language | 4401 invalid token | 4404 room unavailable
  4405 broadcast ended (server closed the room on END/FAILED)
  4429 connect rate limit
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from bayaan_server.api.client_ip import client_ip
from bayaan_server.api.ws_auth import (
    accept_ws,
    query_token_allowed,
    reject_ws,
    ws_token,
)
from bayaan_server.db.repository import LiveSessionRepository, RoomRepository
from bayaan_server.security import visitor_tokens
from bayaan_server.ws.broker import Connection

router = APIRouter(tags=["ws"])


async def _send_bounded(websocket: WebSocket, event: dict, timeout_s: float) -> None:
    """Send one replay event with a deadline (a slow phone cannot hang us)."""
    await asyncio.wait_for(websocket.send_json(event), timeout=timeout_s)


@router.websocket("/ws/rooms/{code}")
async def room_ws(websocket: WebSocket, code: str, lang: str = "ar", token: str = "") -> None:
    state = websocket.app.state.service
    settings = state.settings

    address = client_ip(websocket, settings.network.trusted_proxies)
    if not state.rate_limiter.check("ws", address):
        await reject_ws(websocket, 4429)
        return

    async with state.session_factory() as db:
        room = await RoomRepository(db).get_by_code(code)
        if room is None or not room.active:
            await reject_ws(websocket, 4404)
            return
        session = None
        if room.session_id is not None:
            session = await LiveSessionRepository(db).get(room.session_id)

    # D-0 (Phase 0): the ``?token=`` query parameter is a development-only
    # fallback; in production the credential must arrive as the
    # ``bayaan.token.*`` subprotocol or an Authorization header.
    presented = ws_token(websocket) or (token if query_token_allowed(websocket) else "")
    # BUG-TOKEN-010: the token is bound to THIS room (``room.code``).
    if not visitor_tokens.verify(settings.security, presented, room.code):
        await reject_ws(websocket, 4401)
        return

    # ADR-0017: a room speaks the languages its OWN session was started with
    # (per-room selection), falling back to the configured defaults when the
    # session has none - so a phone can never pick a language this room will
    # not broadcast, and never gets locked out of one it will.
    room_languages = (
        session.active_languages
        if session is not None and session.active_languages
        else settings.languages.target_languages
    )
    allowed = {"ar", *room_languages}
    if lang not in allowed:
        await reject_ws(websocket, 4400)
        return

    await accept_ws(websocket)
    conn = Connection(
        websocket=websocket,
        language=lang,
        address=address,
        session_id=room.session_id,
    )
    state.broker.subscribe(room.id, conn)
    send_timeout = settings.realtime.send_timeout_ms / 1000.0
    try:
        await _send_bounded(
            websocket,
            {
                "type": "hello",
                "room_code": room.code,
                "session_id": str(room.session_id) if room.session_id else None,
                "status": session.status.value if session else None,
                "languages": room_languages,
                # §201: tell the client whether the server will emit spoken
                # audio at all, so the room page can show "Audio disabled on
                # the server" instead of a dead toggle (honest UI, §0 rule 8),
                # and whether a real server TTS provider is active (so the client
                # does not race browser speechSynthesis against server audio).
                "tts_enabled": settings.safety.tts_enabled,
                "server_audio_active": (
                    settings.safety.tts_enabled
                    and settings.providers.tts not in ("mock", "disabled", "")
                ),
            },
            send_timeout,
        )
        for event in state.broker.history(room.id):
            await _send_bounded(websocket, event, send_timeout)
        # §80/§88: replay recent spoken audio too, so a phone that connects or
        # re-connects mid-line still hears the current line (the room client
        # applies its 8s staleness drop, so only fresh audio actually sounds).
        # D-3 (Phase 0): only this connection's language, not every language.
        for event in state.broker.recent_audio(room.id, language=lang):
            await _send_bounded(websocket, event, send_timeout)

        while True:
            # BUG-WS-005: one malformed frame must never end a phone's stream.
            try:
                message = await websocket.receive_json()
            except WebSocketDisconnect:
                raise
            except ValueError:
                # Not JSON at all (or empty): ignore and keep listening.
                continue
            if not isinstance(message, dict):
                # Valid JSON but not an object (list/str/number): ignore.
                continue
            match message.get("type"):
                case "set_language":
                    requested = str(message.get("lang", ""))
                    if requested in allowed:
                        state.broker.set_connection_language(conn, requested)
                        await websocket.send_json(
                            {"type": "language", "lang": requested}
                        )
                case "ping":
                    await websocket.send_json({"type": "pong"})
    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    except Exception:  # noqa: BLE001 - a broken socket must not leak state
        pass
    finally:
        state.broker.unsubscribe(room.id, conn)
