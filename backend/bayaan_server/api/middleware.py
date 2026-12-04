"""Security headers (BAYAAN_MASTER_SPEC.md §114).

Implemented as a pure ASGI middleware (zero BaseHTTPMiddleware task/body
wrapping overhead on streaming MJPEG/media-proxy responses).
"""

from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send

CSP = (
    "default-src 'self'; "
    "script-src 'self' blob: 'wasm-unsafe-eval'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: https: http:; "
    "font-src 'self'; "
    "connect-src 'self' ws: wss:; "
    "media-src 'self' blob: data: https: http:; "
    "worker-src 'self' blob:; "
    "frame-src 'self' https: http:;"
)

_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "geolocation=(), microphone=(self), camera=(self)",
    "X-Frame-Options": "DENY",
}

_HEADER_BYTES: tuple[tuple[bytes, bytes, bytes], ...] = tuple(
    (name.lower().encode("latin-1"), name.encode("latin-1"), value.encode("latin-1"))
    for name, value in _HEADERS.items()
)
_CSP_KEY = b"content-security-policy"
_CSP_HEADER = (b"Content-Security-Policy", CSP.encode("latin-1"))


class SecurityHeadersMiddleware:
    """Pure ASGI middleware injecting security headers on HTTP responses."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        add_csp = not path.startswith(("/docs", "/redoc", "/openapi.json"))

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                raw_headers = list(message.get("headers", ()))
                present = {k.lower() for k, _ in raw_headers}
                if add_csp and _CSP_KEY not in present:
                    raw_headers.append(_CSP_HEADER)
                for lower_k, key_bytes, val_bytes in _HEADER_BYTES:
                    if lower_k not in present:
                        raw_headers.append((key_bytes, val_bytes))
                message = {**message, "headers": raw_headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
