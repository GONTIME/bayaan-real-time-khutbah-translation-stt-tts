"""Launch the backend exactly as BAYAAN_TLS__* asks (ADR-0026, BUG-MIC-001).

Why this module exists instead of a bare ``uvicorn`` command line: the
microphone only works in a secure context, so a LAN deployment must be served
over TLS, and TLS is a *launch-time* uvicorn argument (``--ssl-certfile`` /
``--ssl-keyfile``) that the application itself cannot add afterwards. Keeping the
decision here means the control panel, ``Start Bayaan.bat`` and a hand-typed
command all get the same behaviour from the same ``backend/.env``.

Two listeners, one process, when TLS is enabled:

* ``https://<lan-ip>:8443``  the real app (secure context -> microphone works)
* ``http://<lan-ip>:8000``   a 301 redirect to the HTTPS origin, so a QR code or
  bookmark printed before TLS was switched on still reaches a live page instead
  of a TLS handshake error.

With TLS disabled the process is a plain ``http://<lan-ip>:8000`` server, byte
for byte the historical behaviour.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import threading

import uvicorn

from bayaan_server.config import Settings, get_settings
from bayaan_server.logging_setup import configure_logging, get_logger

_APP_TARGET = "bayaan_server.api.app:create_app"


def redirect_target(host_header: str | None, path: str, https_port: int) -> str:
    """Build the https URL an http request must be sent to.

    ``host_header`` may carry a port (``192.168.1.17:8000``); the redirect must
    keep the *hostname* and swap in the HTTPS port, otherwise the phone is sent
    back to the plain-HTTP port it came from and loops.

    A missing or unusable Host header falls back to ``localhost`` rather than
    producing a relative Location, which browsers resolve against the http
    origin and loop on.
    """
    raw = (host_header or "").strip()
    ipv6_literal = raw.startswith("[")
    if ipv6_literal:
        # An IPv6 literal arrives as "[fe80::1]:8000"; its own colons must not
        # be mistaken for a port separator.
        closing = raw.find("]")
        host = raw[1:closing] if closing != -1 else raw.strip("[]")
    else:
        host = raw.split(":", 1)[0]
    host = host or "localhost"
    if not path.startswith("/"):
        path = "/" + path
    authority = f"[{host}]" if ipv6_literal else host
    return f"https://{authority}:{https_port}{path}"


_MAX_REDIRECT_HEADERS = 64
_MAX_REDIRECT_LINE_BYTES = 8192


async def _handle_redirect(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    https_port: int,
) -> None:
    """Answer one plain-HTTP request with a permanent redirect, then hang up."""
    try:
        request_line = await asyncio.wait_for(reader.readline(), timeout=10)
        if not request_line or len(request_line) > _MAX_REDIRECT_LINE_BYTES:
            return
        try:
            method, path, _version = request_line.decode("latin-1").split(" ", 2)
        except ValueError:
            return
        if method not in ("GET", "HEAD"):
            writer.write(
                b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n"
                b"Connection: close\r\n\r\n"
            )
            await writer.drain()
            return
        host_header = None
        header_count = 0
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=10)
            if line in (b"\r\n", b"\n", b""):
                break
            header_count += 1
            if header_count > _MAX_REDIRECT_HEADERS or len(line) > _MAX_REDIRECT_LINE_BYTES:
                writer.write(
                    b"HTTP/1.1 431 Request Header Fields Too Large\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                await writer.drain()
                return
            name, _, value = line.decode("latin-1").partition(":")
            if name.strip().lower() == "host":
                host_header = value.strip()
        location = redirect_target(host_header, path, https_port)
        writer.write(
            b"HTTP/1.1 301 Moved Permanently\r\n"
            + b"Location: "
            + location.encode("latin-1")
            + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )
        await writer.drain()
    except (TimeoutError, ConnectionError, asyncio.IncompleteReadError):
        # A probe that opens a socket and says nothing must not leak a task.
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionError, OSError):
            pass


async def _serve_redirects(port: int, https_port: int) -> None:
    async def _on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _handle_redirect(reader, writer, https_port)

    server = await asyncio.start_server(_on_client, host="0.0.0.0", port=port)
    logger = get_logger(__name__)
    logger.info(
        "plain HTTP on :%d redirects to HTTPS on :%d (ADR-0026)", port, https_port
    )
    async with server:
        await server.serve_forever()


def build_server_kwargs(settings: Settings, host: str, port: int | None = None) -> dict:
    """Return the ``uvicorn.run`` keyword arguments for this deployment.

    Pure so it can be asserted in tests without binding a socket: the TLS
    decision, the port and the certificate paths are exactly what an operator's
    ``.env`` says.
    """
    tls = settings.tls
    if not tls.enabled:
        return {
            "app": _APP_TARGET,
            "factory": True,
            "host": host,
            "port": port or tls.http_redirect_port,
        }
    return {
        "app": _APP_TARGET,
        "factory": True,
        "host": host,
        "port": port or tls.https_port,
        "ssl_certfile": str(tls.cert_path()),
        "ssl_keyfile": str(tls.key_path()),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the BAYAAN backend (HTTPS when BAYAAN_TLS__ENABLED=true)."
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="bind address (default 0.0.0.0 so phones on the LAN can connect)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="override the configured port (default: TLS__HTTPS_PORT or 8000)",
    )
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_logging(settings.log_level)
    logger = get_logger(__name__)
    kwargs = build_server_kwargs(settings, args.host, args.port)

    tls = settings.tls
    if tls.enabled:
        logger.info(
            "serving HTTPS on %s:%d with %s; microphone is available "
            "(secure context, ADR-0026)",
            args.host,
            kwargs["port"],
            tls.cert_path().name,
        )
        if not args.port and tls.http_redirect_port != kwargs["port"]:
            # The redirect listener is a convenience, never a dependency: it runs
            # in a daemon thread so a busy port (or a socket the firewall drops)
            # can never stop the real HTTPS listener from serving the mosque.
            thread = threading.Thread(
                target=lambda: asyncio.run(
                    _serve_redirects(tls.http_redirect_port, tls.https_port)
                ),
                name="bayaan-http-redirect",
                daemon=True,
            )
            thread.start()
    else:
        logger.warning(
            "serving plain HTTP on %s:%d. Browsers refuse microphone access on a "
            "non-localhost http page, so audio capture only works on this "
            "machine. Set BAYAAN_TLS__ENABLED=true for LAN use (ADR-0026).",
            args.host,
            kwargs["port"],
        )
    uvicorn.run(**kwargs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
