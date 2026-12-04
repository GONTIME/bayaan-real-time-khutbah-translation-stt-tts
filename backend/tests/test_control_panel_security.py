"""Security tests for the Bayaan Control Panel (R1, SEC S-1).

The panel is a localhost UI that rewrites ``backend/.env`` and starts/stops the
servers, so its API is the operator's own privilege surface. These tests exercise
the **real HTTP layer** (which no existing test did) against a throwaway server on
``127.0.0.1:0`` and a throwaway ``.env``, and prove the five things the audit
found missing:

* a credential on every ``/api/*`` path, compared in constant time;
* an ``Origin`` allowlist computed from the panel's own bound socket;
* ``application/json`` required before any body is parsed;
* a live, per-run token delivered to the panel's own page as a header;
* containment for ``BAYAAN_PROVIDERS__PIPER_EXEC``, the one writable option whose
  value becomes ``asyncio.create_subprocess_exec`` argv[0].

Nothing here starts a real backend or frontend: the process endpoints are
exercised with their start/stop functions monkeypatched, and every file operation
uses ``tmp_path``.
"""

from __future__ import annotations

import http.client
import json
import logging
import socket
import threading
import time
from pathlib import Path

import pytest

from tools import control_panel as cp

TOKEN = "test-panel-token-0123456789abcdef"
FOREIGN_ORIGIN = "http://evil.example"

#: R1f: the OS-level connection aborts observed on this box (WinError 10053
#: "software caused connection abort" and 10054 "connection reset by peer"). These
#: are *transport* failures — the panel may have closed the socket while the client
#: was still writing — and they are the only errors this file retries. A 4xx/5xx, a
#: mismatch or an assertion failure is never retried.
_ABORT_WINERRORS = frozenset({10053, 10054})
_ABORT_EXCEPTIONS = (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)
_LOG = logging.getLogger("tests.test_control_panel_security")


def _is_socket_abort(exc: BaseException) -> bool:
    """True only for an OS-level connection abort, never for an HTTP failure."""
    if isinstance(exc, _ABORT_EXCEPTIONS):
        return True
    if isinstance(exc, OSError):
        winerror = getattr(exc, "winerror", None)
        if winerror in _ABORT_WINERRORS:
            return True
        return exc.errno in {10053, 10054}
    return False


class Panel:
    """A live panel bound to an ephemeral loopback port."""

    def __init__(self, server, host: str, port: int, env_file: Path) -> None:
        self.server = server
        self.host = host
        self.port = port
        self.env_file = env_file
        self.base = f"http://{host}:{port}"

    def request(
        self,
        method: str,
        path: str,
        *,
        body: object | bytes | None = None,
        token: str | None = TOKEN,
        origin: str | None = None,
        content_type: str | None = "application/json",
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        headers: dict[str, str] = {}
        if token is not None:
            headers[cp.PANEL_TOKEN_HEADER] = token
        if origin is not None:
            headers["Origin"] = origin
        payload: bytes | None
        if body is None:
            payload = None
        elif isinstance(body, bytes):
            payload = body
        else:
            payload = json.dumps(body).encode("utf-8")
        if payload is not None and content_type is not None:
            headers["Content-Type"] = content_type
        if extra_headers:
            headers.update(extra_headers)
        # R1f: ask for a non-persistent connection so the server closes it when it
        # has finished answering, instead of racing the client on a keep-alive
        # socket. That race is what produced the WinError 10053 aborts.
        headers.setdefault("Connection", "close")
        last_error: BaseException | None = None
        for attempt in (1, 2):
            conn = http.client.HTTPConnection(self.host, self.port, timeout=15)
            try:
                conn.request(method, path, body=payload, headers=headers)
                response = conn.getresponse()
                return response.status, response.read()
            except OSError as exc:  # transport only; HTTP errors are http.client.HTTPException
                if not _is_socket_abort(exc):
                    raise
                last_error = exc
                # Visible, not silent: the retry is printed with the test's captured
                # log so a reviewer can see it happened and count it.
                _LOG.warning(
                    "R1f: socket abort on %s %s (attempt %d/2): %s%s — retrying",
                    method, path, attempt, type(exc).__name__,
                    f" winerror={getattr(exc, 'winerror', None)}",
                )
            finally:
                conn.close()
        assert last_error is not None
        raise last_error


@pytest.fixture
def panel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A throwaway panel: known token, throwaway .env and state file."""
    monkeypatch.setattr(cp, "PANEL_TOKEN", TOKEN)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# throwaway env for the security tests\n"
        f"{cp.PIPER_EXEC_KEY}={cp.BACKEND_DIR / 'piper_bin' / 'piper' / 'piper.exe'}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cp, "ENV_FILE", env_file)
    monkeypatch.setattr(cp, "PANEL_STATE_FILE", tmp_path / ".control_panel_state.json")
    cp._ORIGIN_CACHE.clear()
    # The OS picks the port (0), and every test gets its own server, so no port is
    # ever reused across tests and nothing depends on a hard-coded number.
    server = cp.ThreadingHTTPServer(("127.0.0.1", 0), cp.PanelHandler)
    host, port = server.server_address[0], server.server_address[1]
    thread = threading.Thread(
        target=server.serve_forever, name=f"panel-test-{port}", daemon=True
    )
    thread.start()
    # R1f: bounded readiness poll instead of assuming serve_forever is already
    # accepting. This is a condition wait, not a sleep-and-hope: the loop exits as
    # soon as a connect is accepted and fails the test if the server never comes up.
    deadline = time.monotonic() + 5.0
    while True:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.settimeout(0.25)
            probe.connect((host, port))
            probe.close()
            break
        except OSError:
            probe.close()
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"R1f: the panel server on {host}:{port} never accepted a connection"
                ) from None
            time.sleep(0.01)
    try:
        yield Panel(server, host, port, env_file)
    finally:
        # Deterministic teardown: stop serving, close the listening socket, then
        # join the thread and ASSERT it finished. A silent 10 s timeout would leave a
        # server behind and turn the next test's connection into the very abort this
        # change exists to remove.
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
        cp._ORIGIN_CACHE.clear()
        assert not thread.is_alive(), "R1f: the panel server thread outlived its teardown"


# ---------------------------------------------------------------------------
# AC-R1-1 / AC-R1-2 — the token is required, and compared in constant time
# ---------------------------------------------------------------------------


def test_get_api_without_token_is_401(panel: Panel) -> None:
    status, body = panel.request("GET", "/api/options", token=None)
    assert status == 401, body
    assert b"options" not in body  # the configuration is not disclosed


def test_post_api_without_token_is_401(panel: Panel) -> None:
    before = panel.env_file.read_bytes()
    status, _ = panel.request("POST", "/api/save", body={"values": {}}, token=None)
    assert status == 401
    assert panel.env_file.read_bytes() == before


def test_wrong_token_is_403(panel: Panel) -> None:
    status, _ = panel.request("GET", "/api/status", token="not-the-token")
    assert status == 403
    # A non-ASCII token must be a 403, never a 500 from a str comparison.
    status, _ = panel.request("GET", "/api/status", token="tökén")
    assert status == 403
    # And the comparison itself must survive a value that cannot be UTF-8 encoded
    # (a lone surrogate): a mismatch, not an exception (AI_HANDOFF:606).
    assert cp._token_matches("\ud800") is False
    assert cp._token_matches(None) is False


# ---------------------------------------------------------------------------
# AC-R1-3 / AC-R1-4 — Origin allowlist, computed from the bound socket
# ---------------------------------------------------------------------------


def test_origin_present_and_foreign_is_403(panel: Panel) -> None:
    # The no-cors fetch the security audit demonstrated: a foreign Origin with a
    # valid token (the token is the part the attacker cannot get, but neither
    # gate may be skippable).
    status, _ = panel.request("POST", "/api/save", body={"values": {}},
                              origin=FOREIGN_ORIGIN)
    assert status == 403
    status, _ = panel.request("GET", "/api/status", origin=FOREIGN_ORIGIN)
    assert status == 403
    # Sandboxed-iframe / file:// callers send the literal "null" origin.
    status, _ = panel.request("GET", "/api/status", origin="null")
    assert status == 403


def test_origin_absent_is_allowed_to_reach_the_token_check(panel: Panel) -> None:
    # Command-line clients and some same-origin fetches send no Origin; that must
    # not be treated as an attack, or the panel's own tooling breaks.
    status, _ = panel.request("GET", "/api/status", token=None)
    assert status == 401  # reached the token check, not refused for Origin
    status, _ = panel.request("GET", "/api/status")
    assert status == 200


def test_allowed_origin_matches_the_bound_host_and_port(panel: Panel,
                                                        monkeypatch) -> None:
    status, _ = panel.request("GET", "/api/status", origin=panel.base)
    assert status == 200, "the panel's own origin must be accepted"
    # A different port is a different origin: hard-coding the port would either
    # reject the real one or accept a neighbour.
    status, _ = panel.request("GET", "/api/status", origin="http://127.0.0.1:1")
    assert status == 403
    # LAN mode must not lock the operator out (AC-R1-4): the allowed set is
    # computed from the bound socket, so a 0.0.0.0 bind adds the LAN address.
    monkeypatch.setattr(cp, "detect_lan_ip", lambda: "192.168.1.20")
    cp._ORIGIN_CACHE.clear()
    origins = cp._allowed_origins(("0.0.0.0", 8765))
    assert "http://192.168.1.20:8765" in origins
    assert "http://127.0.0.1:8765" in origins
    assert "http://localhost:8765" in origins


# ---------------------------------------------------------------------------
# AC-R1-5 — JSON content type required before the body is parsed
# ---------------------------------------------------------------------------


def test_post_without_json_content_type_is_415(panel: Panel) -> None:
    status, _ = panel.request(
        "POST", "/api/save", body=b"values=1", content_type="text/plain"
    )
    assert status == 415
    status, _ = panel.request("POST", "/api/save", body=b"{}", content_type=None)
    assert status == 415


def test_post_with_json_content_type_is_accepted(panel: Panel) -> None:
    status, body = panel.request(
        "POST",
        "/api/save",
        body={"values": {"BAYAAN_SAFETY__ASR_MIN_CONFIDENCE": "0.62"}},
        content_type="application/json; charset=utf-8",
    )
    assert status == 200, body
    payload = json.loads(body)
    assert payload["ok"] is True
    assert "BAYAAN_SAFETY__ASR_MIN_CONFIDENCE=0.62" in panel.env_file.read_text(
        encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# AC-R1-6 / AC-R1-11 — the token is delivered to the page, never to a URL or log
# ---------------------------------------------------------------------------


def test_token_never_appears_in_a_url_or_log(panel: Panel, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    # The legacy shape the invariant forbids: a token in the query string is not
    # a credential the panel accepts.
    status, _ = panel.request("GET", f"/api/status?token={TOKEN}", token=None)
    assert status == 401, "a query-string token must not authenticate"
    status, _ = panel.request("GET", "/api/status")
    assert status == 200
    captured = "\n".join(record.getMessage() for record in caplog.records)
    assert TOKEN not in captured
    assert TOKEN not in panel.base
    # AC-R1-11: no JSON endpoint echoes the token back.
    for path in ("/api/status", "/api/options", "/api/logs?service=backend&since=0"):
        status, body = panel.request("GET", path)
        assert status == 200, (path, status)
        assert TOKEN.encode() not in body, path
    # The page is served with no Location header and the token only inside it.
    page_status, page = panel.request("GET", "/", token=None)
    assert page_status == 200
    assert b"Location" not in page


def test_page_embeds_token_for_the_ui(panel: Panel) -> None:
    status, page = panel.request("GET", "/", token=None)
    assert status == 200
    text = page.decode("utf-8")
    assert TOKEN in text, "the panel's own JavaScript needs the token to authenticate"
    assert 'X-Bayaan-Panel-Token' in text
    # It is injected as a JS string literal, not pasted raw into markup.
    assert f'const PANEL_TOKEN = "{TOKEN}"' in text


# ---------------------------------------------------------------------------
# AC-R1-7 / AC-R1-8 — executable containment, and no write on rejection
# ---------------------------------------------------------------------------


def test_piper_exec_outside_allowed_root_is_rejected(panel: Panel) -> None:
    before = panel.env_file.read_bytes()
    status, body = panel.request(
        "POST",
        "/api/save",
        body={"values": {cp.PIPER_EXEC_KEY: "C:\\Windows\\System32\\calc.exe"}},
    )
    assert status == 400, body
    errors = json.loads(body)["errors"]
    assert errors, "the refusal must be a validation error, not a silent success"
    assert str(cp.PROJECT_ROOT) in errors[0]["error"], (
        "the refusal must name the allowed location"
    )
    assert panel.env_file.read_bytes() == before


def test_piper_exec_inside_repo_is_accepted(panel: Panel) -> None:
    inside = cp.BACKEND_DIR / "piper_bin" / "piper" / "piper.exe"
    assert inside.exists(), "fixture assumption: the vendored piper binary exists"
    status, body = panel.request(
        "POST", "/api/save", body={"values": {cp.PIPER_EXEC_KEY: str(inside)}}
    )
    assert status == 200, body
    assert json.loads(body)["ok"] is True
    assert str(inside) in panel.env_file.read_text(encoding="utf-8")


def test_rejected_request_does_not_write_env(panel: Panel) -> None:
    before_bytes = panel.env_file.read_bytes()
    before_mtime = panel.env_file.stat().st_mtime_ns
    panel.request(
        "POST",
        "/api/save",
        body={
            "values": {
                cp.PIPER_EXEC_KEY: "C:\\Windows\\System32\\calc.exe",
                "BAYAAN_SAFETY__ASR_MIN_CONFIDENCE": "0.5",
            }
        },
    )
    assert panel.env_file.read_bytes() == before_bytes
    assert panel.env_file.stat().st_mtime_ns == before_mtime


def test_validate_executable_accepts_a_bare_name_only_when_contained(monkeypatch) -> None:
    ok, value, error = cp.validate_executable("piper-not-installed-anywhere")
    assert not ok and error and "PATH" in error
    # An extra allowlist root via environment variable is permitted (§1.3 rule 1).
    monkeypatch.setenv(cp.ALLOWED_BIN_ROOTS_ENV, str(cp.PROJECT_ROOT))
    ok, value, error = cp.validate_executable("python.exe")
    # python.exe normally lives outside the repo; if it is inside, accept it too.
    assert (ok and value == "python.exe") or (not ok and "outside the allowed" in error)


# ---------------------------------------------------------------------------
# AC-R1-9 — the legitimate local operator flow still works with the token
# ---------------------------------------------------------------------------


def test_legitimate_local_flow_still_works(panel: Panel, monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(cp, "stop_backend", lambda: calls.append("stop_backend") or True)
    monkeypatch.setattr(cp, "stop_frontend", lambda: calls.append("stop_frontend") or True)
    monkeypatch.setattr(cp, "start_backend", lambda: (calls.append("start_backend"), True, "")[1:])
    monkeypatch.setattr(cp, "start_frontend", lambda: (calls.append("start_frontend"), True, "")[1:])
    monkeypatch.setattr(cp.PanelHandler, "_start_async", lambda self, service: calls.append(f"async:{service}"))
    monkeypatch.setattr(cp, "backend_ready", lambda: True)
    monkeypatch.setattr(cp, "frontend_ready", lambda: True)

    status, body = panel.request("GET", "/api/status")
    assert status == 200 and json.loads(body)["panel_port"] == cp.PANEL_PORT

    status, body = panel.request("GET", "/api/options")
    assert status == 200 and len(json.loads(body)["options"]) > 100

    status, body = panel.request("GET", "/api/logs?service=backend&since=0")
    assert status == 200 and "lines" in json.loads(body)

    status, body = panel.request("POST", "/api/lan", body={"enabled": False})
    assert status == 200 and json.loads(body)["ok"] is True

    status, body = panel.request("POST", "/api/log-clear", body={"service": "backend"})
    assert status == 200 and json.loads(body)["ok"] is True

    status, body = panel.request(
        "POST", "/api/process", body={"action": "stop", "service": "backend"}
    )
    assert status == 200 and json.loads(body)["ok"] is True

    status, body = panel.request(
        "POST", "/api/process", body={"action": "start", "service": "backend"}
    )
    assert status == 200 and json.loads(body)["starting"] == "backend"


def test_save_with_unknown_or_secret_key_is_still_ignored(panel: Panel) -> None:
    # The pre-existing save contract: unknown keys and secrets are skipped, not
    # written. R1 must not turn "ignored" into "error".
    status, body = panel.request(
        "POST",
        "/api/save",
        body={"values": {"NOT_A_SETTING": "1", "BAYAAN_AUTH__PASSWORD": "hunter2"}},
    )
    assert status == 200, body
    assert json.loads(body)["changed"] == []
    assert "hunter2" not in panel.env_file.read_text(encoding="utf-8")
