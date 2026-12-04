"""ADR-0026: the HTTPS listener that makes the microphone usable on the LAN.

The behaviour under test is the one that decides whether an operator's phone
gets a microphone at all, so the assertions are about *decisions*, not plumbing:
which port is bound, whether the TLS pair is attached, and where a plain-HTTP
request is sent.
"""

from __future__ import annotations

import ssl
from pathlib import Path

import pytest

from bayaan_server.config import Settings, TlsSettings
from bayaan_server.ops.serve import build_server_kwargs, redirect_target


def _pair(tmp_path: Path) -> tuple[Path, Path]:
    """A real, loadable certificate pair (skips when OpenSSL is unavailable)."""
    from bayaan_server.ops.tls_cert import CertificateError, generate_self_signed

    cert = tmp_path / "lan.crt"
    key = tmp_path / "lan.key"
    try:
        generate_self_signed(cert, key, extra_hosts=["192.168.1.17"])
    except CertificateError as exc:  # pragma: no cover - environment specific
        pytest.skip(f"OpenSSL unavailable: {exc}")
    return cert, key


class TestTlsSettings:
    def test_off_by_default_keeps_plain_http(self) -> None:
        # The historical deployment must be untouched: nginx/Traefik front-ends
        # terminate TLS themselves and must not be given a second listener.
        assert TlsSettings().enabled is False
        assert Settings().tls.enabled is False

    def test_enabled_without_paths_fails_loudly(self) -> None:
        with pytest.raises(ValueError) as excinfo:
            TlsSettings(enabled=True)
        assert "BAYAAN_TLS__CERT_FILE" in str(excinfo.value)
        assert "make_dev_cert" in str(excinfo.value)

    def test_enabled_with_absent_file_fails_loudly(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError) as excinfo:
            TlsSettings(
                enabled=True,
                cert_file=str(tmp_path / "missing.crt"),
                key_file=str(tmp_path / "missing.key"),
            )
        assert "does not exist" in str(excinfo.value)

    def test_relative_paths_resolve_against_the_backend_directory(self) -> None:
        settings = TlsSettings(cert_file="certs/lan.crt", key_file="certs/lan.key")
        assert settings.cert_path().is_absolute()
        assert settings.cert_path().parent.name == "certs"

    def test_enabled_with_a_real_pair_is_accepted(self, tmp_path: Path) -> None:
        cert, key = _pair(tmp_path)
        settings = TlsSettings(
            enabled=True, cert_file=str(cert), key_file=str(key)
        )
        assert settings.cert_path() == cert


class TestServerLaunch:
    def test_plain_http_launch_is_unchanged_when_tls_is_off(self) -> None:
        kwargs = build_server_kwargs(Settings(), host="0.0.0.0")
        assert kwargs["port"] == 8000
        assert kwargs["factory"] is True
        assert "ssl_certfile" not in kwargs

    def test_tls_launch_binds_the_https_port_with_the_pair(self, tmp_path: Path) -> None:
        cert, key = _pair(tmp_path)
        settings = Settings(
            tls=TlsSettings(enabled=True, cert_file=str(cert), key_file=str(key))
        )
        kwargs = build_server_kwargs(settings, host="0.0.0.0")
        assert kwargs["port"] == 8443
        assert kwargs["ssl_certfile"] == str(cert)
        assert kwargs["ssl_keyfile"] == str(key)

    def test_explicit_port_override_wins(self, tmp_path: Path) -> None:
        cert, key = _pair(tmp_path)
        settings = Settings(
            tls=TlsSettings(enabled=True, cert_file=str(cert), key_file=str(key))
        )
        assert build_server_kwargs(settings, host="127.0.0.1", port=9443)["port"] == 9443


class TestRedirectTarget:
    def test_host_port_is_replaced_by_the_https_port(self) -> None:
        assert (
            redirect_target("192.168.1.17:8000", "/r/AB12CD34", 8443)
            == "https://192.168.1.17:8443/r/AB12CD34"
        )

    def test_bare_host_and_query_are_preserved(self) -> None:
        assert (
            redirect_target("bayaan.local", "/join?room=AB12&lang=ar", 8443)
            == "https://bayaan.local:8443/join?room=AB12&lang=ar"
        )

    def test_missing_host_never_yields_a_relative_location(self) -> None:
        # A relative Location would be resolved against the http origin and
        # loop forever, which looks like "Bayaan is down" to the operator.
        assert redirect_target(None, "/", 8443) == "https://localhost:8443/"

    def test_ipv6_literal_keeps_its_brackets(self) -> None:
        assert (
            redirect_target("[fe80::1]:8000", "/r/AB12CD34", 8443)
            == "https://[fe80::1]:8443/r/AB12CD34"
        )

    def test_path_without_leading_slash_is_normalised(self) -> None:
        assert redirect_target("10.0.0.5", "health", 8443) == "https://10.0.0.5:8443/health"


class TestCertificate:
    def test_pair_matches_and_covers_the_lan_address(self, tmp_path: Path) -> None:
        from bayaan_server.ops.tls_cert import describe

        cert, key = _pair(tmp_path)
        # Matching key: load_cert_chain is the same check uvicorn performs.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=str(cert), keyfile=str(key))
        info = describe(cert)
        assert "IP:192.168.1.17" in (info.get("san") or [])
        assert "DNS:localhost" in (info.get("san") or [])

    def test_alt_name_block_numbers_each_type_independently(self) -> None:
        from bayaan_server.ops.tls_cert import _alt_name_block

        block = _alt_name_block(["DNS:localhost", "IP:127.0.0.1", "IP:192.168.1.17"])
        assert "DNS.1 = localhost" in block
        assert "IP.1 = 127.0.0.1" in block
        assert "IP.2 = 192.168.1.17" in block
