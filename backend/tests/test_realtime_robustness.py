"""Realtime robustness: frame parsing, delivered close codes, client identity.

* BUG-WS-005: one malformed frame must never end a phone's caption stream.
* BUG-WS-013: rejection codes (4400/4401/4404/4429) must reach the browser;
  closing before ``accept()`` answers with HTTP 403, i.e. code 1006.
* BUG-RL-002: rate limits key on the REAL client behind a trusted proxy, and the
  media bucket is independent of the connection bucket (BUG-MEDIA-007).
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from bayaan_server.config import (
    DatabaseSettings,
    NetworkSettings,
    ProviderSettings,
    RateLimitSettings,
    Settings,
)
from bayaan_server.utils.ratelimit import RateLimiter

from .conftest import expect_ws_close, make_client


def _settings(tmp_path, name: str = "rt", **kwargs) -> Settings:
    base = dict(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/{name}.db"),
        providers=ProviderSettings(
            mock_asr_confidence=0.99, mock_translation_confidence=0.99
        ),
    )
    base.update(kwargs)
    return Settings(**base)


def _live(client: TestClient) -> tuple[dict, dict]:
    started = client.post(
        "/api/v1/rooms/start", json={"active_languages": ["en"]}
    ).json()
    client.post(f"/api/v1/sessions/{started['session_id']}/status", json={"status": "READY"})
    client.post(f"/api/v1/sessions/{started['session_id']}/status", json={"status": "LIVE"})
    return started, client.get(f"/api/v1/rooms/{started['code']}").json()


# --------------------------------------------------------------------------- #
# BUG-WS-005
# --------------------------------------------------------------------------- #


def test_room_ws_survives_malformed_frames(tmp_path) -> None:
    with make_client(_settings(tmp_path)) as client:
        started, info = _live(client)
        with client.websocket_connect(
            f"/ws/rooms/{started['code']}?lang=en&token={info['visitor_token']}"
        ) as ws:
            assert ws.receive_json()["type"] == "hello"
            ws.send_text("[]")          # valid JSON, not an object
            ws.send_text("not json at all")
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}
            ws.send_json({"type": "set_language", "lang": "en"})
            assert ws.receive_json() == {"type": "language", "lang": "en"}


# --------------------------------------------------------------------------- #
# BUG-WS-013
# --------------------------------------------------------------------------- #


def test_rejection_close_codes_reach_the_client(tmp_path) -> None:
    with make_client(_settings(tmp_path)) as client:
        started, info = _live(client)
        # unknown room
        with client.websocket_connect("/ws/rooms/NOSUCH12?lang=en") as ws:
            expect_ws_close(ws, 4404)
        # missing token
        with client.websocket_connect(f"/ws/rooms/{started['code']}?lang=en") as ws:
            expect_ws_close(ws, 4401)
        # language the room does not broadcast
        with client.websocket_connect(
            f"/ws/rooms/{started['code']}?lang=fr&token={info['visitor_token']}"
        ) as ws:
            expect_ws_close(ws, 4400)


# --------------------------------------------------------------------------- #
# BUG-RL-002 / BUG-MEDIA-007
# --------------------------------------------------------------------------- #


def test_media_and_ws_buckets_are_independent() -> None:
    limiter = RateLimiter(
        RateLimitSettings(enabled=True, ws_per_minute=1, media_per_minute=5)
    )
    assert limiter.check("ws", "10.0.0.5")
    assert not limiter.check("ws", "10.0.0.5")  # ws budget exhausted
    for _ in range(5):  # ...yet media traffic is untouched
        assert limiter.check("media", "10.0.0.5")
    assert not limiter.check("media", "10.0.0.5")


def test_forwarded_for_is_ignored_from_an_untrusted_peer(tmp_path) -> None:
    """A client cannot escape its bucket by sending the header itself."""
    with make_client(
        _settings(
            tmp_path,
            "rl1",
            rate_limit=RateLimitSettings(discovery_per_minute=2),
            network=NetworkSettings(trusted_proxies=["10.9.9.9"]),
        )
    ) as client:
        started = client.post(
            "/api/v1/rooms/start", json={"active_languages": ["en"]}
        ).json()
        codes = [
            client.get(
                f"/api/v1/rooms/{started['code']}",
                headers={"X-Forwarded-For": f"203.0.113.{i}"},
            ).status_code
            for i in range(3)
        ]
        assert codes == [200, 200, 429], codes


def test_forwarded_for_is_honoured_from_a_trusted_proxy(tmp_path) -> None:
    """Behind the trusted proxy each phone gets its own identity (BUG-RL-002)."""
    with make_client(
        _settings(
            tmp_path,
            "rl2",
            rate_limit=RateLimitSettings(discovery_per_minute=2),
            # TestClient's peer address is "testclient"; trust it as our proxy.
            network=NetworkSettings(trusted_proxies=["testclient"]),
        )
    ) as client:
        started = client.post(
            "/api/v1/rooms/start", json={"active_languages": ["en"]}
        ).json()
        codes = [
            client.get(
                f"/api/v1/rooms/{started['code']}",
                headers={"X-Forwarded-For": f"203.0.113.{i}"},
            ).status_code
            for i in range(40)
        ]
        assert set(codes) == {200}, codes
