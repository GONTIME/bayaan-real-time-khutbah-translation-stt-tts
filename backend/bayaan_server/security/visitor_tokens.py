"""Visitor tokens (BAYAAN_MASTER_SPEC.md §116).

For worshippers: random session token, expiration, no identity. Issued at
room discovery, verified at WebSocket connect. HMAC-signed and stateless;
contains no personal data.
"""

from __future__ import annotations

import base64
import hmac
import hashlib
import json
from datetime import datetime, timedelta, timezone

from bayaan_server.config import SecuritySettings


def issue(settings: SecuritySettings, room_code: str, now: datetime | None = None) -> str:
    """Mint a visitor token FOR ONE ROOM (BUG-TOKEN-010).

    The token is bound to the room code it was discovered for, so a token from
    room A cannot be replayed against room B and a shared QR screenshot only
    grants the room it actually belongs to.
    """
    issued = now or datetime.now(timezone.utc)
    expires = issued + timedelta(minutes=settings.visitor_token_ttl_minutes)
    body = json.dumps(
        {"room": (room_code or "").strip().upper(), "exp": expires.isoformat()},
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    sig = hmac.new(
        settings.visitor_token_secret.encode(), body, hashlib.sha256
    ).hexdigest()
    return (
        base64.urlsafe_b64encode(body).decode().rstrip("=")
        + "."
        + sig
    )


def verify(
    settings: SecuritySettings,
    token: str,
    room_code: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Verify a visitor token, optionally requiring it to belong to a room.

    ``room_code=None`` checks only the signature and expiry - used by the media
    proxy, which serves a host allowlist rather than one room's captions.
    """
    try:
        body_b64, sig = token.split(".", 1)
        body = base64.urlsafe_b64decode(body_b64 + "=" * (-len(body_b64) % 4))
        expected = hmac.new(
            settings.visitor_token_secret.encode(), body, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return False
        payload = json.loads(body)
        exp = datetime.fromisoformat(payload["exp"])
        if not (now or datetime.now(timezone.utc)) < exp:
            return False
        if room_code is not None:
            return str(payload.get("room", "")).upper() == room_code.strip().upper()
        return True
    except Exception:  # noqa: BLE001 - any malformed token is invalid
        return False