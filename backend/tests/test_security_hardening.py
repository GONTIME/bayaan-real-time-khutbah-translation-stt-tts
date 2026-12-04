"""Security hardening regression tests.

* BUG-AUTH-004: a non-ASCII credential must be a 401/403, never a 500.
* BUG-TOKEN-003: tokens never reach a log record; WebSockets accept them as a
  subprotocol instead of a URL parameter.
* BUG-TOKEN-010: a visitor token only opens the room that issued it.
* BUG-DOCS-011: the API browser is not published in production.
"""

from __future__ import annotations

import base64
import logging

from fastapi.testclient import TestClient

from bayaan_server.api.app import create_app
from bayaan_server.config import DatabaseSettings, Settings
from bayaan_server.logging_setup import RedactCredentialsFilter
from bayaan_server.security import visitor_tokens

from .conftest import DEFAULT_AUTH_HEADERS, expect_ws_close, make_client


def _settings(tmp_path) -> Settings:
    return Settings(
        database=DatabaseSettings(
            url=f"sqlite+aiosqlite:///{tmp_path}/security.db"
        )
    )


# --------------------------------------------------------------------------- #
# BUG-AUTH-004: malformed credentials are a plain mismatch, never an exception
# --------------------------------------------------------------------------- #


def test_non_ascii_basic_credentials_are_rejected_not_500(tmp_path) -> None:
    with make_client(_settings(tmp_path)) as client:
        encoded = base64.b64encode("adm\u00efn:admin".encode("utf-8")).decode()
        resp = client.get(
            "/api/v1/sessions/active",
            headers={"Authorization": f"Basic {encoded}"},
        )
        assert resp.status_code == 403
        assert "comparison" not in resp.text.lower()


def test_non_ascii_login_is_rejected_not_500(tmp_path) -> None:
    with make_client(_settings(tmp_path)) as client:
        resp = client.post(
            "/api/v1/auth/login",
            json={"username": "adm\u00efn", "password": "anything"},
        )
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Invalid username or password"


# --------------------------------------------------------------------------- #
# BUG-TOKEN-003: log hygiene + subprotocol credential transport
# --------------------------------------------------------------------------- #


def test_access_log_records_never_keep_a_token() -> None:
    redactor = RedactCredentialsFilter()
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "WebSocket %s" %d',
        ("1.2.3.4", "/ws/rooms/ABC123?lang=ar&token=SUPERSECRET", 101),
        None,
    )
    redactor.filter(record)
    message = record.getMessage()
    assert "SUPERSECRET" not in message
    assert "token=***" in message


def test_subprotocol_token_is_scrubbed_too() -> None:
    redactor = RedactCredentialsFilter()
    record = logging.LogRecord(
        "bayaan.test",
        logging.INFO,
        __file__,
        1,
        "offered %s",
        ("bayaan.token.abcdef.0123456789",),
        None,
    )
    redactor.filter(record)
    assert "abcdef.0123456789" not in record.getMessage()
    assert "bayaan.token.***" in record.getMessage()


def test_room_ws_accepts_the_token_as_a_subprotocol(tmp_path) -> None:
    """The token rides in Sec-WebSocket-Protocol, so it never touches the URL."""
    with make_client(_settings(tmp_path)) as client:
        room = client.post("/api/v1/rooms", json={}).json()
        token = client.get(f"/api/v1/rooms/{room['code']}").json()["visitor_token"]
        with client.websocket_connect(
            f"/ws/rooms/{room['code']}?lang=ar",
            subprotocols=["bayaan.v1", f"bayaan.token.{token}"],
        ) as ws:
            hello = ws.receive_json()
        assert hello["type"] == "hello"
        assert hello["room_code"] == room["code"]


def test_query_token_is_refused_in_production(tmp_path) -> None:
    """D-0: production refuses a credential carried in the URL.

    The ``?token=`` fallback stays for local work (many tests and stale cached
    pages use it) but a production room socket requires the subprotocol, so the
    credential never reaches a proxy or access log.
    """
    app = create_app(
        Settings(
            database=DatabaseSettings(
                url=f"sqlite+aiosqlite:///{tmp_path}/prod_token.db"
            ),
            environment="production",
        )
    )
    with TestClient(app, headers=DEFAULT_AUTH_HEADERS) as client:
        room = client.post("/api/v1/rooms", json={}).json()
        token = client.get(f"/api/v1/rooms/{room['code']}").json()["visitor_token"]

        # A *valid* token in the query string is still refused in production.
        with client.websocket_connect(
            f"/ws/rooms/{room['code']}?lang=ar&token={token}"
        ) as ws:
            expect_ws_close(ws, 4401)

        # The same token via the subprotocol is accepted.
        with client.websocket_connect(
            f"/ws/rooms/{room['code']}?lang=ar",
            subprotocols=["bayaan.v1", f"bayaan.token.{token}"],
        ) as ws:
            hello = ws.receive_json()
        assert hello["type"] == "hello"


# --------------------------------------------------------------------------- #
# BUG-TOKEN-010: visitor tokens are room-scoped
# --------------------------------------------------------------------------- #


def test_visitor_token_is_bound_to_its_room(tmp_path) -> None:
    settings = _settings(tmp_path)
    token = visitor_tokens.issue(settings.security, "ROOMAAA")
    assert visitor_tokens.verify(settings.security, token, "ROOMAAA")
    assert not visitor_tokens.verify(settings.security, token, "ROOMBBB")
    # The media proxy verifies signature/expiry only (the host allowlist bounds
    # reach), so a room-less check still passes for a genuine token.
    assert visitor_tokens.verify(settings.security, token)


def test_room_ws_rejects_a_token_issued_for_another_room(tmp_path) -> None:
    with make_client(_settings(tmp_path)) as client:
        room_a = client.post("/api/v1/rooms", json={}).json()
        room_b = client.post("/api/v1/rooms", json={}).json()
        token_a = client.get(f"/api/v1/rooms/{room_a['code']}").json()["visitor_token"]
        with client.websocket_connect(
            f"/ws/rooms/{room_b['code']}?lang=ar",
            subprotocols=["bayaan.v1", f"bayaan.token.{token_a}"],
        ) as ws:
            expect_ws_close(ws, 4401)


def test_visitor_token_expires(tmp_path) -> None:
    from datetime import datetime, timedelta, timezone

    settings = _settings(tmp_path)
    issued_at = datetime.now(timezone.utc) - timedelta(
        minutes=settings.security.visitor_token_ttl_minutes + 1
    )
    token = visitor_tokens.issue(settings.security, "ROOMAAA", now=issued_at)
    assert not visitor_tokens.verify(settings.security, token, "ROOMAAA")


# --------------------------------------------------------------------------- #
# BUG-DOCS-011: no API browser in production
# --------------------------------------------------------------------------- #


def test_docs_are_hidden_in_production(tmp_path) -> None:
    app = create_app(
        Settings(
            database=DatabaseSettings(
                url=f"sqlite+aiosqlite:///{tmp_path}/prod.db"
            ),
            environment="production",
        )
    )
    assert app.docs_url is None
    assert app.redoc_url is None
    assert app.openapi_url is None
    # And the SPA catch-all must not answer them with index.html either.
    with TestClient(app, headers=DEFAULT_AUTH_HEADERS) as client:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert client.get(path).status_code == 404, path


def test_docs_stay_available_in_development(tmp_path) -> None:
    with make_client(_settings(tmp_path)) as client:
        assert client.get("/openapi.json").status_code == 200
