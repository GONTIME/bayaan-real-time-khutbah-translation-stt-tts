"""Rooms API tests (§197 Room/QR, §115 discovery rate limit, §116 token)."""

from __future__ import annotations

import uuid

from bayaan_server.config import RateLimitSettings, Settings
from fastapi.testclient import TestClient

from .conftest import make_client


def _make_session(client: TestClient) -> dict:
    return client.post(
        "/api/v1/sessions",
        json={"room_id": str(uuid.uuid4()), "active_languages": ["it", "en"]},
    ).json()


def test_create_room_and_discover(client: TestClient) -> None:
    session = _make_session(client)
    room = client.post(
        "/api/v1/rooms", json={"session_id": session["id"]}
    ).json()
    assert room["code"] and room["active"] and room["session_id"] == session["id"]

    discovery = client.get(f"/api/v1/rooms/{room['code']}")
    assert discovery.status_code == 200
    body = discovery.json()
    assert body["room_code"] == room["code"]
    assert body["session_status"] == "CREATED"
    assert body["languages"] == ["it", "en"]
    # §116: visitor token issued at discovery, expiring, no identity
    assert "." in body["visitor_token"]


def test_discover_unknown_room_is_404(client: TestClient) -> None:
    assert client.get("/api/v1/rooms/NOPE1234").status_code == 404


def test_room_qr_endpoint(client: TestClient) -> None:
    room = client.post("/api/v1/rooms", json={}).json()
    resp = client.get(f"/api/v1/rooms/{room['code']}/qr.svg")
    assert resp.status_code == 200
    assert "image/svg+xml" in resp.headers["content-type"]
    assert "<svg" in resp.text


def test_discovery_rate_limit_is_separate(client: TestClient, tmp_path) -> None:
    """§115: discovery has its own bucket."""
    from bayaan_server.config import DatabaseSettings

    limited = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/rl.db"),
        rate_limit=RateLimitSettings(discovery_per_minute=2),
    )
    with make_client(limited) as c:
        room = c.post("/api/v1/rooms", json={}).json()
        assert c.get(f"/api/v1/rooms/{room['code']}").status_code == 200
        assert c.get(f"/api/v1/rooms/{room['code']}").status_code == 200
        assert c.get(f"/api/v1/rooms/{room['code']}").status_code == 429
def test_qr_encodes_the_configured_public_base_not_the_request_host() -> None:
    """ADR-0026: a QR code must hand the phone the HTTPS origin.

    The QR is the one path into the app that cannot be corrected by the reader:
    whatever string it encodes is the address the phone opens. If it encoded the
    plain-http request base, every scanned phone would land on a page where the
    browser refuses the microphone.
    """
    from types import SimpleNamespace

    from bayaan_server.api.routes.rooms import _public_base

    settings = Settings(public_base_url="https://192.168.1.17:8443/")
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(service=SimpleNamespace(settings=settings))),
        base_url="http://127.0.0.1:8000/",
    )
    assert _public_base(request) == "https://192.168.1.17:8443"


def test_public_base_falls_back_to_the_request_when_unconfigured() -> None:
    from types import SimpleNamespace

    from bayaan_server.api.routes.rooms import _public_base

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(service=SimpleNamespace(settings=Settings()))
        ),
        base_url="http://127.0.0.1:8000/",
    )
    assert _public_base(request) == "http://127.0.0.1:8000"
