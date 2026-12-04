"""Generate the LAN certificate that makes the microphone usable (ADR-0026).

The browser rule is absolute: ``getUserMedia`` exists only in a secure context,
which for a mosque means ``https://192.168.x.y``. There is no way to talk Chrome
out of it — so Bayaan needs a certificate for the LAN address, and the operator
needs to trust it once per device.

A self-signed certificate is the honest choice here: this server is reached by
IP on a private network, so there is no public name to validate and no CA that
would sign one. ``mkcert`` would be nicer but it is another install the operator
does not have; OpenSSL ships with Git for Windows, which is already required to
run the project, so that is what this module drives.
"""

from __future__ import annotations

import shutil
import socket
import ssl
import subprocess
import tempfile
from pathlib import Path

# Apple rejects server certificates valid for more than 398 days (iOS 13+), and
# this certificate is meant to be installed on phones, so stay well inside it.
DEFAULT_DAYS = 365


class CertificateError(RuntimeError):
    """Raised with an operator-actionable message, never a bare traceback."""


def local_ipv4_addresses() -> list[str]:
    """Every IPv4 address this machine answers on, best effort, de-duplicated.

    Includes the address the OS would use to reach the internet (a UDP
    ``connect`` sends nothing, it only asks the kernel to choose a route) and
    anything the hostname resolves to. Loopback is added separately by the
    caller. A machine with no network yields an empty list, which is not an
    error: the certificate then covers ``localhost`` only.
    """
    found: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.settimeout(0.2)
            probe.connect(("192.0.2.1", 9))  # TEST-NET-1: reserved, never routed
            found.append(probe.getsockname()[0])
    except OSError:
        pass
    try:
        _, _, addresses = socket.gethostbyname_ex(socket.gethostname())
        found.extend(addresses)
    except OSError:
        pass
    ordered: list[str] = []
    for address in found:
        if not address or address in ordered or address.startswith("127."):
            continue
        # 169.254/16 is the "no DHCP" self-assigned range: it can appear on a
        # laptop's idle adapter and would only add noise to the SAN list a
        # phone is asked to trust.
        if address.startswith("169.254."):
            continue
        ordered.append(address)
    return ordered


def subject_alt_names(extra_hosts: list[str] | tuple[str, ...] = ()) -> list[str]:
    """The SAN entries a certificate for this machine must carry.

    ``localhost``/``127.0.0.1`` are always present so the operator's own browser
    works, the hostname too (some machines are reached by name), and every LAN
    IP so the phones do not have to be told a different URL per candidate.
    """
    names = ["DNS:localhost", "IP:127.0.0.1"]
    try:
        names.append(f"DNS:{socket.gethostname()}")
    except OSError:
        pass
    for host in list(extra_hosts):
        host = host.strip()
        if not host:
            continue
        entry = f"IP:{host}" if _looks_like_ip(host) else f"DNS:{host}"
        if entry not in names:
            names.append(entry)
    for address in local_ipv4_addresses():
        entry = f"IP:{address}"
        if entry not in names:
            names.append(entry)
    return names


def _looks_like_ip(value: str) -> bool:
    try:
        socket.inet_aton(value)
        return True
    except OSError:
        return False


def openssl_executable() -> str | None:
    """Locate OpenSSL: PATH first, then the copy Git for Windows installs."""
    found = shutil.which("openssl")
    if found:
        return found
    for candidate in (
        Path(r"C:\Program Files\Git\usr\bin\openssl.exe"),
        Path(r"C:\Program Files\Git\mingw64\bin\openssl.exe"),
        Path("/usr/bin/openssl"),
        Path("/usr/local/bin/openssl"),
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def _alt_name_block(san: list[str]) -> str:
    """Turn ``["IP:192.168.1.17", "DNS:localhost"]`` into OpenSSL config lines.

    The config file is not decoration: ``openssl req -x509 -addext ...`` appends
    to the extensions OpenSSL already emits, and its default
    ``basicConstraints=critical,CA:TRUE`` then sits next to a second, critical
    ``CA:FALSE``. The result parses in OpenSSL but CPython refuses to load it
    ("invalid certificate"), which is how the first version of this tool broke.
    Declaring the extension block once, in a config, removes the duplicate.
    """
    counters: dict[str, int] = {}
    lines: list[str] = []
    for entry in san:
        kind, _, value = entry.partition(":")
        index = counters.get(kind, 0) + 1
        counters[kind] = index
        lines.append(f"{kind}.{index} = {value}")
    return "\n".join(lines)


def _openssl_config(san: list[str], days: int) -> str:
    return "\n".join(
        [
            "[req]",
            "prompt = no",
            "distinguished_name = dn",
            "x509_extensions = v3_leaf",
            "",
            "[dn]",
            "CN = BAYAAN LAN",
            "O = BAYAAN LAN",
            "",
            "[v3_leaf]",
            "basicConstraints = critical,CA:FALSE",
            "keyUsage = critical,digitalSignature,keyEncipherment",
            "extendedKeyUsage = serverAuth",
            "subjectKeyIdentifier = hash",
            "authorityKeyIdentifier = keyid:always",
            "subjectAltName = @alt_names",
            "",
            "[alt_names]",
            _alt_name_block(san),
            "",
        ]
    )


def generate_self_signed(
    cert_path: Path,
    key_path: Path,
    days: int = DEFAULT_DAYS,
    extra_hosts: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """Write a PEM certificate/key pair covering this machine's addresses.

    Returns the SAN entries that were requested, so the caller can show the
    operator exactly which URLs the certificate vouches for. Raises
    :class:`CertificateError` when OpenSSL is missing or refuses.
    """
    openssl = openssl_executable()
    if openssl is None:
        raise CertificateError(
            "OpenSSL was not found. Install Git for Windows (which ships it) or "
            "put openssl on PATH, then run this again. The certificate is only "
            "needed once per machine."
        )
    san = subject_alt_names(extra_hosts)
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bayaan-cert-") as tmp:
        config_path = Path(tmp) / "openssl.cnf"
        config_path.write_text(_openssl_config(san, days), encoding="ascii")
        command = [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-sha256",
            "-nodes",
            "-days",
            str(int(days)),
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-config",
            str(config_path),
        ]
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=120
            )
        except OSError as exc:  # pragma: no cover - environment specific
            raise CertificateError(f"OpenSSL could not be run: {exc}") from exc
    if result.returncode != 0:
        raise CertificateError(
            "OpenSSL refused to create the certificate: "
            + (result.stderr.strip() or result.stdout.strip() or "no output")
        )
    verify_pair(cert_path, key_path)
    return san


def verify_pair(cert_path: Path, key_path: Path) -> None:
    """Prove the pair loads and matches before an operator points .env at it.

    ``load_cert_chain`` fails when the key does not belong to the certificate,
    which is exactly the mistake a hand-made PEM pair produces. Failing here -
    at generation time - beats failing at the next restart with the microphone
    silently unavailable.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        context.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    except (ssl.SSLError, OSError) as exc:
        raise CertificateError(
            f"The generated pair does not load ({exc}). Delete {cert_path.name} "
            f"and {key_path.name} and run the tool again."
        ) from exc


def describe(cert_path: Path) -> dict[str, object]:
    """Readable facts about a certificate, for the operator and for tests."""
    info: dict[str, object] = {"path": str(cert_path)}
    decoder = getattr(getattr(ssl, "_ssl", None), "_test_decode_cert", None)
    if decoder is None:  # pragma: no cover - CPython always has it
        return info
    try:
        decoded = decoder(str(cert_path))
    except (ssl.SSLError, OSError):
        return info
    # CPython returns (((\"commonName\", \"...\"),), ...) - one tuple per RDN.
    info["subject"] = {
        key: value
        for rdn in decoded.get("subject", ())
        for key, value in rdn
    }
    info["not_after"] = decoded.get("notAfter")
    san = []
    for kind, value in decoded.get("subjectAltName", ()):
        # CPython renders an address entry as "IP Address:1.2.3.4"; report the
        # same "IP:1.2.3.4" spelling the generator takes, so the two can be
        # compared without a translation table.
        label = "IP" if kind == "IP Address" else kind
        san.append(f"{label}:{value}")
    info["san"] = san
    return info
