"""Credential transport for the operator and room WebSockets (BUG-TOKEN-003).

A browser cannot attach an ``Authorization`` header to a WebSocket, so the only
options are the URL (which uvicorn writes to the access log) or the offered
subprotocol list, which browsers DO let a page set and which no access log
records.

    new WebSocket(url, ["bayaan.v1", "bayaan.token." + token])

The server echoes ``bayaan.v1`` when it was offered and reads the token from the
``bayaan.token.*`` entry. The ``Authorization`` header is still preferred for
non-browser clients. The legacy ``?token=`` query parameter is accepted in
**development only**: D-0 (Phase 0) refuses it in production, because a
credential in a URL is written to every proxy and access log between the browser
and the app. The frontend has used the subprotocol since BUG-TOKEN-003; only
stale cached pages and non-browser test clients still present a query token.
"""

from __future__ import annotations

from bayaan_server.logging_setup import get_logger

logger = get_logger(__name__)

#: Subprotocol the server echoes so the browser accepts the handshake.
SUBPROTOCOL = "bayaan.v1"
#: Prefix of the pseudo-subprotocol that carries the credential.
TOKEN_PREFIX = "bayaan.token."


def offered_subprotocols(websocket) -> list[str]:
    raw = websocket.headers.get("sec-websocket-protocol", "") or ""
    return [part.strip() for part in raw.split(",") if part.strip()]


def _subprotocol_token(websocket) -> str:
    for proto in offered_subprotocols(websocket):
        if proto.startswith(TOKEN_PREFIX):
            return proto[len(TOKEN_PREFIX):].strip()
    return ""


def query_token_allowed(websocket) -> bool:
    """Whether the legacy ``?token=`` fallback may be honoured (D-0).

    True outside production. ``websocket.app.state`` is absent in some unit
    tests that call the helpers with a stub, and an absent environment is
    treated as development (fail-open for local work, fail-closed for a real
    production app, which always carries ``state.service.settings``).
    """
    try:
        environment = websocket.app.state.service.settings.environment
    except Exception:  # noqa: BLE001 - stub websocket / no app state
        return True
    return environment != "production"


def query_token(websocket) -> str:
    """Legacy ``?token=`` fallback, honoured outside production only (D-0)."""
    if not query_token_allowed(websocket):
        return ""
    try:
        token = (dict(websocket.query_params).get("token") or "").strip()
    except Exception:  # noqa: BLE001 - malformed params mean no token
        return ""
    if token:
        logger.warning(
            "websocket credential presented as a query parameter; the "
            "'bayaan.token.*' subprotocol is required in production"
        )
    return token


def ws_token(websocket) -> str:
    """The credential a browser WebSocket presented, header first."""
    auth = websocket.headers.get("authorization", "") or ""
    if auth.lower().startswith("bearer "):
        return auth.split(" ", 1)[1].strip()
    return _subprotocol_token(websocket) or query_token(websocket)


async def accept_ws(websocket) -> None:
    """Accept, echoing our subprotocol when the client offered it.

    Echoing matters: a browser that offered subprotocols but is answered with
    none still connects, but some client libraries (and the future strict mode)
    require the negotiation to succeed.
    """
    if SUBPROTOCOL in offered_subprotocols(websocket):
        await websocket.accept(subprotocol=SUBPROTOCOL)
    else:
        await websocket.accept()


async def reject_ws(websocket, code: int) -> None:
    """Refuse a connection WITH its documented close code (BUG-WS-013).

    ``await websocket.close(code=...)`` before ``accept()`` makes Starlette
    answer the HTTP handshake with 403, so the browser sees 1006 and none of the
    documented codes (4400/4401/4404/4429/4430/4432) ever reach the page - the
    operator just sees "connection failed". Accepting first, then closing with
    the code, delivers the real reason.
    """
    try:
        await accept_ws(websocket)
    except Exception:  # noqa: BLE001 - the peer may already be gone
        pass
    try:
        await websocket.close(code=code)
    except Exception:  # noqa: BLE001 - already closed
        pass
