"""Event-loop-scoped pooled httpx.AsyncClient helper for providers and notifiers.

Why loop-scoped (WeakKeyDictionary[AbstractEventLoop, AsyncClient]):
- In production (single uvicorn event loop), every provider reuses one warm
  keep-alive connection pool across all concurrent requests (eliminating
  per-call TCP+TLS handshakes and blocking urllib executor threads).
- In tests (repeated ``asyncio.run(...)`` calls creating fresh loops), each
  loop gets its own client instead of crashing with ``Event loop is closed``.
- Uses ``httpx.AsyncClient(...)`` attribute lookup at creation time so tests
  monkeypatching ``httpx.AsyncClient`` work seamlessly.
"""

from __future__ import annotations

import asyncio
from weakref import WeakKeyDictionary

import httpx


class LoopScopedHttpClient:
    """Lazily creates and reuses one ``httpx.AsyncClient`` per asyncio event loop."""

    def __init__(
        self,
        *,
        max_connections: int = 32,
        max_keepalive_connections: int = 16,
        keepalive_expiry: float = 60.0,
        follow_redirects: bool = True,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._limits = httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            keepalive_expiry=keepalive_expiry,
        )
        self._follow_redirects = follow_redirects
        self._headers = dict(headers) if headers else None
        self._clients: WeakKeyDictionary[
            asyncio.AbstractEventLoop, httpx.AsyncClient
        ] = WeakKeyDictionary()

    def get(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        client = self._clients.get(loop)
        if client is None or client.is_closed:
            kwargs: dict = {
                "limits": self._limits,
                "follow_redirects": self._follow_redirects,
            }
            if self._headers is not None:
                kwargs["headers"] = self._headers
            client = httpx.AsyncClient(**kwargs)
            self._clients[loop] = client
        return client

    async def aclose(self) -> None:
        """Close the client bound to the current running loop, if any."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        client = self._clients.pop(loop, None)
        if client is not None and not client.is_closed:
            await client.aclose()


async def close_provider_set(provider_set) -> None:
    """Close any pooled HTTP clients or persistent workers owned by provider routes."""
    if provider_set is None:
        return
    runners = getattr(provider_set, "runners", None) or {}
    seen: set[int] = set()
    for runner in runners.values():
        for route in getattr(runner, "routes", ()):
            provider = getattr(route, "provider", None)
            if provider is None or id(provider) in seen:
                continue
            seen.add(id(provider))
            close_fn = getattr(provider, "aclose", None)
            if callable(close_fn):
                try:
                    await close_fn()
                except Exception:  # noqa: BLE001 - shutdown cleanup must not raise
                    pass
