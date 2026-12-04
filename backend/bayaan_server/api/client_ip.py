"""Client identity behind a reverse proxy (BUG-RL-002).

Every rate limit is per client address, so *whose* address we use decides
whether a congregation can join. Worshippers reach the app through a reverse
proxy (Vite in development, nginx/Traefik in production), which makes every
phone look like the same socket peer unless the proxy forwards the original
address and we trust it.

``X-Forwarded-For`` is honoured ONLY when the peer itself is a configured
trusted proxy. A remote client that sends the header on its own is ignored, so
the header can never be used to invent an identity.
"""

from __future__ import annotations

from typing import Sequence


def client_ip(conn, trusted_proxies: Sequence[str]) -> str:
    """Real client address for a ``Request`` or a ``WebSocket``.

    Returns the socket peer unless that peer is a trusted proxy, in which case
    the FIRST hop of ``X-Forwarded-For`` (the original client) is used. The
    first hop is the only value a well-behaved proxy appends; later hops are
    proxy infrastructure.
    """
    peer_obj = getattr(conn, "client", None)
    peer = getattr(peer_obj, "host", None) or "unknown"
    if not trusted_proxies or peer not in trusted_proxies:
        return peer
    headers = getattr(conn, "headers", None)
    if headers is None:
        return peer
    forwarded = headers.get("x-forwarded-for", "") or ""
    first = forwarded.split(",")[0].strip()
    return first or peer
