"""Same-origin media proxy for external video feeds (ADR-0015 follow-up).

Why this exists
---------------
hls.js plays HLS through browser ``fetch``/XHR reads of the .m3u8 playlist and
its .ts/.m4s segments. Cross-origin, the browser refuses to *read* those
responses unless the upstream sends CORS headers — and most mosque CCTV / HLS
servers send none. The CSP also deliberately keeps ``connect-src 'self'``.
So the projector/room pages load cross-origin HLS through THIS endpoint:
the browser fetch targets our own origin (allowed by ``connect-src 'self'``,
no CORS involved), and the server does the upstream read and streams the bytes
back unchanged.

Security model (BUG-SSRF-001)
-----------------------------
The proxy used to fetch ANY http(s) URL for ANY caller, which made the mosque
server an anonymous SSRF gateway into its own LAN (and into cloud metadata).
It now refuses unless BOTH hold:

1. **Credential** — an operator bearer/basic credential, or a visitor token
   (``?token=``; an hls fetch cannot always set headers) that is
   signature-valid and unexpired.
2. **Allowlisted host** — the URL's host must be a video feed configured on a
   non-terminal session, or listed in ``settings.media_proxy.allowed_hosts``.
   A mosque CCTV box on a private range is still allowed *because the operator
   configured that host* — nothing is reachable just by asking for it.

Redirects are followed manually so EVERY hop is re-validated (an upstream
redirect must not be able to escape the allowlist), the body is capped
(``max_stream_bytes``), and media traffic has its own rate-limit bucket so a
feed can never consume the room-connect budget (BUG-MEDIA-007). ``Range`` and
conditional headers are forwarded and the upstream status (206/304) is mirrored
so seeking and revalidation work.

The httpx client is created OUTSIDE the streaming context manager and closed in
the generator's ``finally``; if it were created with ``async with`` the client
would shut down before the first body chunk is ever produced.
"""

from __future__ import annotations

import base64
import hmac
import time
from urllib.parse import urljoin, urlparse

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from bayaan_server.api.client_ip import client_ip
from bayaan_server.db.repository import LiveSessionRepository
from bayaan_server.providers._http import LoopScopedHttpClient
from bayaan_server.security import operator_tokens, visitor_tokens

router = APIRouter(tags=["media-proxy"])

# Cap the total streamed bytes per request (§149: bounded resources). Referenced
# at call time so tests can monkeypatch it.
_MAX_STREAM_BYTES = 512 * 1024 * 1024  # 512 MiB

# Client headers worth forwarding upstream (range requests + revalidation).
_FORWARD_HEADERS = ("range", "if-none-match", "if-modified-since", "accept")

_VIDEO_FEED_VERSION = 0
_ALLOWED_HOSTS_TTL_SECONDS = 2.0


def note_video_feeds_changed() -> int:
    """Invalidate the short-lived allowed-hosts cache on video feed updates."""
    global _VIDEO_FEED_VERSION
    _VIDEO_FEED_VERSION += 1
    return _VIDEO_FEED_VERSION


def _is_allowed_url(url: str) -> bool:
    try:
        parts = urlparse(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


async def _allowed_hosts(state) -> set[str]:
    """Hosts the operator actually configured as a video feed.

    Cached for 2 s (invalidated immediately by ``note_video_feeds_changed()``)
    so HLS segment storms across a congregation do not query SQLite per chunk.
    """
    now = time.monotonic()
    cached = getattr(state, "_media_allowed_hosts_cache", None)
    if (
        cached is not None
        and cached[0] == _VIDEO_FEED_VERSION
        and (now - cached[1]) < _ALLOWED_HOSTS_TTL_SECONDS
    ):
        return cached[2]

    hosts = {h.lower() for h in state.settings.media_proxy.allowed_hosts if h}
    async with state.session_factory() as db:
        sessions = await LiveSessionRepository(db).list_non_terminal()
    for session in sessions:
        if session.video_feed_url:
            host = _host_of(session.video_feed_url)
            if host:
                hosts.add(host)
    state._media_allowed_hosts_cache = (_VIDEO_FEED_VERSION, now, hosts)
    return hosts


def _credential_ok(request: Request, state) -> bool:
    """Operator credential (Authorization header ONLY) OR visitor token (?token=)."""
    settings = state.settings
    auth = request.headers.get("authorization", "")
    scheme, _, value = auth.partition(" ")
    scheme = scheme.lower()
    value = value.strip()
    if scheme == "bearer":
        return bool(operator_tokens.verify(settings.auth, value))
    if scheme == "basic":
        try:
            decoded = base64.b64decode(value).decode("utf-8")
            username, password = decoded.split(":", 1)
        except Exception:  # noqa: BLE001 - malformed basic auth
            return False
        # Byte-wise comparison: a non-ASCII credential must not raise (BUG-AUTH-004).
        return hmac.compare_digest(
            username.encode("utf-8"), settings.auth.username.encode("utf-8")
        ) and hmac.compare_digest(
            password.encode("utf-8"), settings.auth.password.encode("utf-8")
        )
    token = (request.query_params.get("token") or "").strip()
    if not token:
        return False
    # Only visitor tokens travel in the query string (needed for hls.js / <img>);
    # operator credentials must stay in the Authorization header (H3).
    return visitor_tokens.verify(settings.security, token)



@router.get("/api/v1/media/proxy")
async def media_proxy(url: str, request: Request) -> StreamingResponse:
    state = request.app.state.service
    settings = state.settings
    policy = settings.media_proxy

    if not policy.enabled:
        raise HTTPException(status_code=404, detail="media proxy disabled")
    if not _is_allowed_url(url):
        raise HTTPException(
            status_code=400,
            detail="only http/https URLs are allowed",
        )
    # BUG-SSRF-001: no credential, no fetch.
    if not _credential_ok(request, state):
        raise HTTPException(status_code=401, detail="authentication required")

    ip = client_ip(request, settings.network.trusted_proxies)
    if not state.rate_limiter.check("media", ip):
        raise HTTPException(
            status_code=429,
            detail="too many media requests; try again in a minute",
            headers={"Retry-After": "60"},
        )

    allowed_hosts = await _allowed_hosts(state)
    if _host_of(url) not in allowed_hosts:
        # Refused BEFORE any socket is opened: only a feed the operator actually
        # configured (or listed) is reachable, never an arbitrary LAN host.
        raise HTTPException(
            status_code=403,
            detail="this host is not a configured video feed",
        )

    # Overridable in tests (custom transport); None reuses a pooled client on state.
    transport = getattr(state, "http_transport", None)
    owns_client = transport is not None
    if owns_client:
        client = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=False,
            headers={"user-agent": "bayaan-media-proxy/0.1"},
        )
    else:
        pool = getattr(state, "_media_proxy_http", None)
        if pool is None:
            pool = LoopScopedHttpClient()
            state._media_proxy_http = pool
        client = pool.get()

    req_timeout = httpx.Timeout(30.0, connect=10.0)
    forward = {
        "user-agent": "bayaan-media-proxy/0.1",
        **{k: v for k, v in request.headers.items() if k.lower() in _FORWARD_HEADERS},
    }
    try:
        target = url
        upstream = await client.send(
            client.build_request("GET", target, headers=forward, timeout=req_timeout),
            stream=True,
            follow_redirects=False,
        )
        hops = 0
        while upstream.status_code in (301, 302, 303, 307, 308):
            location = upstream.headers.get("location", "")
            await upstream.aclose()
            hops += 1
            if hops > policy.max_redirects or not location:
                if owns_client:
                    await client.aclose()
                raise HTTPException(
                    status_code=502, detail="too many upstream redirects"
                )
            target = urljoin(target, location)
            if not _is_allowed_url(target) or _host_of(target) not in allowed_hosts:
                if owns_client:
                    await client.aclose()
                raise HTTPException(
                    status_code=403, detail="redirect target is not allowed"
                )
            upstream = await client.send(
                client.build_request("GET", target, headers=forward, timeout=req_timeout),
                stream=True,
                follow_redirects=False,
            )
    except HTTPException:
        raise
    except httpx.HTTPError as exc:  # noqa: BLE001
        if owns_client:
            await client.aclose()
        raise HTTPException(
            status_code=502,
            detail=f"upstream unavailable: {exc.__class__.__name__}",
        ) from exc

    if upstream.status_code >= 400:
        await upstream.aclose()
        if owns_client:
            await client.aclose()
        raise HTTPException(
            status_code=502,
            detail=f"upstream error: {upstream.status_code}",
        )

    content_type = upstream.headers.get("content-type") or "application/octet-stream"
    response_headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate",
        "Pragma": "no-cache",
        "X-Accel-Buffering": "no",
    }
    for header in ("content-range", "accept-ranges", "etag", "last-modified"):
        value = upstream.headers.get(header)
        if value:
            response_headers[header] = value

    max_bytes = min(policy.max_stream_bytes, _MAX_STREAM_BYTES)

    async def generate():
        sent = 0
        try:
            async for chunk in upstream.aiter_raw():
                remaining = max_bytes - sent
                if remaining <= 0:
                    break
                if len(chunk) > remaining:
                    yield chunk[:remaining]
                    break
                sent += len(chunk)
                yield chunk
        finally:
            await upstream.aclose()
            if owns_client:
                await client.aclose()

    return StreamingResponse(
        generate(),
        status_code=upstream.status_code,
        media_type=content_type,
        headers=response_headers,
    )