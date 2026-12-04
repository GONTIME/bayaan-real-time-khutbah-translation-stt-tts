"""Operator CLI: create the LAN certificate the microphone needs (ADR-0026).

    cd backend
    .venv\\Scripts\\python.exe tools\\make_dev_cert.py

Writes ``backend/certs/bayaan-lan.crt`` and ``certs/bayaan-lan.key``, verifies
that the pair actually matches, and prints the two ``.env`` lines plus the URL
to open on the phone. Safe to run twice: an existing, still-valid pair is left
alone unless ``--force`` is given.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# This file lives in backend/tools; the package root is one level up.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bayaan_server.ops.tls_cert import (  # noqa: E402
    CertificateError,
    describe,
    generate_self_signed,
    local_ipv4_addresses,
    openssl_executable,
)

DEFAULT_OUT_DIR = Path(__file__).resolve().parents[1] / "certs"
CERT_NAME = "bayaan-lan.crt"
KEY_NAME = "bayaan-lan.key"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"where to write the pair (default: {DEFAULT_OUT_DIR})",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=365,
        help="validity in days (default 365, must stay under Apple's 398)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="replace an existing pair (a phone that trusted the old one must "
        "trust the new one too)",
    )
    parser.add_argument(
        "--host",
        action="append",
        default=[],
        metavar="IP_OR_NAME",
        help="extra address to cover (repeatable); LAN IPs are detected already",
    )
    args = parser.parse_args(argv)

    out_dir: Path = args.out_dir
    cert_path = out_dir / CERT_NAME
    key_path = out_dir / KEY_NAME

    print("BAYAAN - LAN certificate for the microphone (ADR-0026)")
    print()
    if openssl_executable() is None:
        print("  [X] OpenSSL was not found on this machine.")
        print("      Install Git for Windows (it ships OpenSSL), then retry.")
        return 1

    if cert_path.is_file() and key_path.is_file() and not args.force:
        info = describe(cert_path)
        print(f"  [=] {cert_path.name} already exists (expires {info.get('not_after')}).")
        print("      Re-run with --force to replace it.")
        san = info.get("san") or []
        print("      Covers: " + (", ".join(str(s) for s in san) or "unknown"))
    else:
        try:
            san = generate_self_signed(
                cert_path, key_path, days=args.days, extra_hosts=args.host
            )
        except CertificateError as exc:
            print(f"  [X] {exc}")
            return 1
        print(f"  [ok] Wrote {cert_path}")
        print(f"       Wrote {key_path}  (private key - never commit or share it)")
        print("       Verified: the key matches the certificate.")
        print("       Covers: " + ", ".join(san))

    addresses = local_ipv4_addresses()
    lan = addresses[0] if addresses else "<this-pc-ip>"
    print()
    print("Next: put these two lines in backend/.env")
    print("  BAYAAN_TLS__ENABLED=true")
    print(f"  BAYAAN_TLS__CERT_FILE=certs/{CERT_NAME}")
    print(f"  BAYAAN_TLS__KEY_FILE=certs/{KEY_NAME}")
    print(f"  BAYAAN_PUBLIC_BASE_URL=https://{lan}:8443")
    print()
    print("Then open  https://%s:8443  on the phone and accept the warning" % lan)
    print("once (Android: Advanced -> Proceed; iPhone: Show Details -> visit).")
    print("Full walkthrough: docs/HTTPS_AND_MICROPHONE.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
