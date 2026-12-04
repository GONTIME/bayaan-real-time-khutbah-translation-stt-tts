# ADR-0026 — HTTPS on the LAN, because the microphone needs a secure context

**Status:** accepted (operator decision, 2026-11-01) · **Record type:** adoption
**Defect it closes:** BUG-MIC-001 — "browser is blocking microphone as site is not secure"
**Related:** ADR-0014 (PC audio input), ADR-0023 (cloud data policy — the egress statement,
unchanged by this ADR)

---

## 1. What happened (the finding)

`navigator.mediaDevices` — the only door to a microphone in a browser — exists **only in a
secure context**. A secure context is `https://`, or `http://localhost` / `127.0.0.1`. Nothing
else qualifies. This is a platform rule with no bypass and no permission that can be granted to
work around it.

The documented LAN flow told the operator to open `http://192.168.1.x:5173` (or `:8000`) on a
phone and use the cockpit. On that origin the browser does not merely *ask* for the microphone
and get refused — `navigator.mediaDevices` is **undefined**. The operator sees the browser's own
"this site is not secure" notice, and Bayaan's capture code reports a secure-context error. It is
not possible to have a working microphone on a plain-HTTP LAN origin, in any browser.

So the deployment had **no** browser audio capture on the LAN at all. The audio path that did work
(the PC's own capture via the operator's `localhost` page) worked *only* on that machine, which
is why the failure looked intermittent: it depended on which address was open.

## 2. Decision

Bayaan serves the application over TLS from its LAN address, using a locally generated
self-signed certificate, and:

- the default HTTPS port is **8443** (`BAYAAN_TLS__HTTPS_PORT`);
- the historical plain port **8000** stays open as a **301 redirect** to the HTTPS origin, so a
  QR code or bookmark printed before the switch still reaches a live page instead of a TLS
  handshake error;
- `BAYAAN_PUBLIC_BASE_URL` becomes the https origin, so every generated QR code and join link
  hands the phone a secure address;
- a certificate-vs-identity choice is left to the operator: the certificate is trusted **once per
  device** by accepting the warning (or by installing it), which is the only step no software can
  do for them.

Configuration (all optional; TLS is **off** by default so an nginx/Traefik-fronted deployment is
unchanged):

```ini
BAYAAN_TLS__ENABLED=true
BAYAAN_TLS__CERT_FILE=certs/bayaan-lan.crt
BAYAAN_TLS__KEY_FILE=certs/bayaan-lan.key
BAYAAN_TLS__HTTPS_PORT=8443
BAYAAN_TLS__HTTP_REDIRECT_PORT=8000
BAYAAN_PUBLIC_BASE_URL=https://192.168.1.17:8443
```

## 3. Why a self-signed certificate, and why not a tunnel

The server is reached **by IP on a private network**. There is no public name to validate, so no
public CA will issue a certificate for it; a DKIM-style validation of `https://192.168.1.17` is
not available. The honest options were: a self-signed certificate (trust once per device), a
local CA installed on each device (better, but requires installing a root on every phone), or a
public tunnel (adds a third party to the middle of a live khutbah and contradicts the LAN-first
design).

A self-signed certificate is what the task needs: browsers accept it after the interstitial, and
the page is then a secure context. `mkcert` would be preferable for a fleet, and remains
compatible: it produces the same PEM pair, so pointing `CERT_FILE`/`KEY_FILE` at its output needs
no code change.

## 4. Where the logic lives

| Concern | Place | Why there |
|---|---|---|
| The TLS decision and its two listeners | `bayaan_server/ops/serve.py` | uvicorn takes certificates at **launch** time; the app cannot add HTTPS to itself afterwards |
| Certificate generation and verification | `bayaan_server/ops/tls_cert.py`, CLI `tools/make_dev_cert.py` | one implementation, testable, no second copy in a script |
| Port/scheme the panel watches | `tools/control_panel.py` (`backend_port()`, `backend_health_url()`) | the operator can flip TLS in the panel; the panel must follow the `.env`, not a constant |
| Dev-server proxy scheme | `frontend/vite.config.ts` | reads the same `backend/.env`, so `/api` and `/ws` follow without a second setting |
| Why a microphone is refused, and which address works | `frontend/src/secureContext.ts` + a cockpit banner | the refusal must be explained **before** a button is pressed, and it is testable as a pure function |

## 5. What this ADR does not change

- **No safety rule moves.** The gate, the fallback, the confidence composition, the per-line
  deadline and the post-gate-only persistence are byte-identical under TLS: HTTPS changes
  transport, not policy.
- **No data-residency claim returns.** This ADR is silent on egress; ADR-0023 owns it. Serving the
  page over TLS adds no new recipient.
- **The microphone is not the only path.** Server-side capture (or any other configured input)
  keeps working exactly as before; TLS only restores the browser path that was silently dead.

## 6. Consequences

- One extra port (8443) to allow through the host firewall; `Start Bayaan.bat` adds it.
- Each phone accepts the certificate warning **once**; a browser that later rejects it is told so
  in plain language by the cockpit (`untrusted-certificate` guidance).
- The certificate expires (365 days, deliberately under Apple's 398-day limit for TLS certs).
  `tools/make_dev_cert.py` is idempotent and reports the expiry date; a replacement means each
  device trusts it once more.
- Plain HTTP on 8000 is a redirect only. Anyone who pastes `http://…/api/...` gets a 301; API
  clients must use the https origin.
