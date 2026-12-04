# HTTPS and the microphone — one-time setup

Browsers give a page a microphone **only** on a secure origin: `https://`, or `http://localhost`.
A phone that opens `http://192.168.1.17:8000` gets no microphone at all — the browser refuses
before Bayaan is involved, and that is not configurable. This guide turns HTTPS on for the LAN
and trusts the certificate on each device. See **ADR-0026**.

You do this **once per PC** (generate the certificate) and **once per device** (accept it).

---

## 1. Generate the certificate (on the PC that runs Bayaan)

```powershell
cd "D:\bayaan-real-time-khutbah-translation-stt-tts\backend"
.venv\Scripts\python.exe tools\make_dev_cert.py
```

It writes `backend\certs\bayaan-lan.crt` and `backend\certs\bayaan-lan.key`, checks that the key
matches the certificate, and prints the addresses it covers, for example:

```
Covers: DNS:localhost, IP:127.0.0.1, DNS:DESKTOP-3D6E0KK, IP:192.168.1.17
```

Run it again any time: it refuses to overwrite a valid pair unless you pass `--force`.
It needs OpenSSL — Git for Windows ships it, and the tool finds that copy automatically.

> **Why self-signed?** The server is reached by IP on your own Wi-Fi, so no public certificate
> authority can issue a certificate for that address. You accept the certificate once per device
> instead of paying a CA for a name you do not have.

## 2. Point `.env` at it (the Control Panel can do this too)

In `backend\.env`:

```ini
BAYAAN_TLS__ENABLED=true
BAYAAN_TLS__CERT_FILE=certs/bayaan-lan.crt
BAYAAN_TLS__KEY_FILE=certs/bayaan-lan.key
BAYAAN_TLS__HTTPS_PORT=8443
BAYAAN_TLS__HTTP_REDIRECT_PORT=8000
BAYAAN_PUBLIC_BASE_URL=https://192.168.1.17:8443
```

Replace `192.168.1.17` with the address the tool printed. Then restart Bayaan (Control Panel →
**Restart**, or `Start Bayaan.bat` again).

To confirm it is live:

```powershell
curl.exe -k https://127.0.0.1:8443/health
curl.exe -I http://127.0.0.1:8000/            # 301 -> https://…:8443/
```

The `-k` is only for the check on the PC; the browser will ask you to accept the certificate once.

## 3. Accept the certificate on each device

Open **`https://192.168.1.17:8443`** on the phone, tablet or laptop.

**Android (Chrome):** *Advanced* → *Proceed to 192.168.1.17 (unsafe)*.
The page is now a secure context and the microphone prompt appears.

**iPhone / iPad (Safari):** *Show Details* → *visit this website* → *Visit Website*.

**Windows (Chrome/Edge):** *Advanced* → *Continue to 192.168.1.17 (unsafe)*.

To remove the warning permanently, install the certificate as a trusted root:

- **Android:** copy `bayaan-lan.crt` to the phone → *Settings* → *Security* → *Encryption &
  credentials* → *Install a certificate* → *CA certificate*.
- **iOS:** AirDrop/mail the `.crt` → *Settings* → *Profile Downloaded* → *Install* → then
  *Settings* → *General* → *About* → *Certificate Trust Settings* → enable full trust.
- **Windows:** double-click the `.crt` → *Install Certificate* → *Local Machine* → *Place all
  certificates in the following store* → *Trusted Root Certification Authorities*.

## 4. What changes in normal use

| | Before | Now |
|---|---|---|
| Phone URL | `http://192.168.1.17:8000` | `https://192.168.1.17:8443` |
| QR codes | http address (mic blocked) | https address (mic allowed) |
| Old links / bookmarks | — | `http://…:8000` returns a 301 to the https page |
| Cockpit microphone | worked only on `localhost` | works on the LAN too |
| Projector, room page | unchanged | unchanged, now also over https |

The cockpit states the situation itself: if it is opened on a plain-http address it shows a bar
saying the microphone is blocked and links to the https address (`frontend/src/secureContext.ts`).

## 5. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Banner: *"this server is not serving HTTPS yet"* | `BAYAAN_TLS__ENABLED` is false (or the cert files are missing) | Run step 1, then set the five lines of step 2 and restart |
| Banner: *"did not accept this server's HTTPS certificate"* | The interstitial was dismissed, or the certificate changed | Re-open the https address and accept again; install the root (step 3) to stop repeating it |
| `curl https://…` or `openssl` says *certificate has expired* | The 365-day certificate lapsed | Re-run `make_dev_cert.py --force`, restart, accept once on each device |
| Phone cannot reach 8443 at all | Windows Firewall | `Start Bayaan.bat` adds the rule automatically; otherwise allow TCP 8443 inbound |
| Vite dev server (`:5173`) shows API errors after switching | Its proxy still points at http | Restart the dev server — it reads `backend/.env` and follows the scheme |
| Backend logs *"serving plain HTTP … microphone only works on this machine"* | TLS is off | That line is the warning, not a failure |
