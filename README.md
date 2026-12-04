# BAYAAN
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue?logo=python)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/backend-FastAPI-009688?logo=fastapi)](https://fastapi.tiangolo.com/)
[![React + Vite](https://img.shields.io/badge/frontend-React%20%2B%20Vite-61DAFB?logo=react)](https://vitejs.dev/)
[![SQLite](https://img.shields.io/badge/database-SQLITE-07405E?logo=sqlite)](https://www.sqlite.org/)
[![Windows](https://img.shields.io/badge/platform-Windows%2010%2F11-0078D6?logo=windows)](https://www.microsoft.com/windows)
[![License: TBD](https://img.shields.io/badge/license-TBD-lightgrey)](LICENSE)

Real-time sermon translation platform for mosques. BAYAAN takes Arabic speech from the digital mixer, transcribes it, aligns it against approved prepared sermons, translates it into the
configured target languages (curated catalog, ADR-0017: `it en fr ur id bn fa ps tr sw de es`), safety-validates every caption, and broadcasts live captions with optional gated
text-to-speech to worshippers' phones, projectors, and headsets over the local network. Operators can additionally mirror every finalized caption line to a Telegram channel
(ADR-0016) and see exactly why a line was withheld (ADR-0017).

---
## Demo

Every image and clip below is a **real run of the project** (operator console at `localhost:5173`,
live room, real provider chain translating into all 12 configured targets — nothing staged or mocked up):

**Operator cockpit → live captions** (sign in → start room → QR → Go LIVE → caption in 12 languages):

<img src="docs/media/bayaan-demo.gif" width="860" alt="BAYAAN operator cockpit: LIVE room with QR code and one Arabic line translated into 12 languages">

[**▶ Watch the full 68-second walkthrough (MP4, 750 KB)**](docs/media/bayaan-demo.mp4) — cockpit, projector wall display and the worshipper phone, back to back.

**Worshipper phone** (Arabic source toggle + Italian translation, captions arriving live):

<img src="docs/media/bayaan-phone-demo.gif" width="260" alt="BAYAAN worshipper phone view receiving live translated captions">

---
## About
BAYAAN is built for Friday khutbahs and mosque events where worshippers need live translated captions on their own phones. An operator PC near the sound mixer runs the backend and the web frontend; phones on the same Wi-Fi scan a QR code and read captions in their language, with no app install required. 
Core design principles:
- **Text-first:** captions are the product; audio/TTS stays locked unless the operator explicitly enables it.
- **Safety by default:** no unverified Quranic content is ever machine-translated or broadcast; low-confidence output is never auto-broadcast.
- **Offline-capable:** after the one-time dependency installation, the demo pipeline runs on the local network without internet.
- **No magic values:** every threshold is configured, validated, and versioned (`BAYAAN_*` environment variables).

---
## Key Features
| Area | Capability |
|------|------------|
| **Live captions & ASR** | Clean/filtered mic profiles, `SileroVAD` v6 / adaptive `EnergyVAD`, Arabic ASR (OpenRouter JSON `input_audio` / Whisper / offline `faster-whisper`) with prompt-echo filtering → Arabic normalization → segment detection → translation routing → safety validation → WebSocket broadcast. |
| **Language catalog** | Curated target list (12 languages) validated at startup; each room picks its own targets, and every rejection names the valid codes — never a bare `422` (ADR-0017). |
| **Prepared sermons** | Upload txt/md/docx/pdf, semantic segmentation, translation drafts with full provenance, glossary governance, reviewer edit/approve, immutable publish. |
| **Rooms & QR** | One-click live room creation, room code + QR + join link, visitor tokens, rate limiting, security headers, caption history replay. Closing a room returns the cockpit to IDLE immediately (ADR-0018). |
| **3-tier Neural TTS (opt-in)** | Concurrent per-language synthesis across **Edge Neural TTS** (online, all 12 targets) → **Kokoro-82M ONNX** (offline neural `it`/`en`/`fr`/`es`) → warm persistent **Piper TTS** (`ar`/`it`/`en`), strictly gated twice (§80 enqueue + dequeue) with arrival-ordered browser MP3/PCM playback. |
| **Video & PC camera (optional)** | Low-latency credit/ack-paced binary WebSocket `<canvas>` (`15 fps`) with MJPEG fallback, low-latency HLS (`hls.js`), MP4/WebM, or iframe embeds on projector and (optionally) phones — LIVE-session gated with `/camera/ready` pre-flight (ADR-0015). |
| **Scripture authority** | An unmarked recited ayah is verified against the approved Tanzil store (6,236 ayat × 12 languages) and broadcast as the approved translation in every configured language; a *partial* recitation is held back rather than machine-translated or cited (ADR-0019). |
| **Telegram mirror (optional)** | Mirror every finalized caption line (source + translated) to a bot chat or channel: off by default, bounded queue, retries/429 handling, token never logged, and a `test-telegram` endpoint to verify setup (ADR-0016). |
| **Telegram subscriptions (optional)** | Worshippers pick their own languages — including the spoken Arabic — from an inline picker in the bot, and receive only that, from the same post-gate event the room sees (ADR-0020). |
| **Operator diagnostics** | Provider latency, language preflight, Telegram test message, camera readiness, and admin-only safety-hold explanations (which signal withheld a line) — the safety gate itself is untouched (ADR-0017). |
| **Resilience** | Per-capability failover chains, circuit breakers, failover budgets, watchdog heartbeats, degraded mode with a public fallback — never a crash, never fabricated output. |
| **Accessibility** | Arabic language toggle, right-to-left support, §134 public fallback display, and a projector surface that matches the phone view (ADR-0018). |

---
## Architecture
```
Microphone → Mixer → Audio Capture → VAD/DSP → Arabic ASR
→ Normalization → Segment Detection → Prepared Alignment / Religious Retrieval
→ Translation Routing → Safety Validation → Captions → (optional) TTS
→ WebSocket → PWA / Projector / Headset clients
```
Layers (domain → db → providers + ops → api):
- **domain** — pure contracts
- **db** — repositories only
- **providers** — ports + adapters; all network I/O isolated
- **ops** — resilience: alerts, health, watchdog
- **api** — FastAPI HTTP + WebSocket surface
Every provider call crosses a failover layer first: per-capability chains (primary + fallback) guarded by circuit breakers, with time budgets and `SAFE_UNAVAILABLE` when a chain is exhausted. A watchdog polls capability heartbeats and soft-reboots stale chains; degraded mode is surfaced through `/health` and preflight checks.
For the full architecture narrative, see [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) and [`docs/adr/`](docs/adr).

---
## Interfaces
| Surface | URL | Notes |
|---------|-----|-------|
| Operator console | `/` (or `/dashboard`) | Login required (default `admin` / `admin`). Live cockpit, sermon studio, diagnostics, Control Panel. |
| Worshipper mobile view | `/r/<CODE>` | No login. Language switcher, Arabic toggle, optional audio, optional video, caption history. |
| Projector wall display | `/projector/<CODE>` | Large-font full screen for projectors and TV walls; same light surface as the phone view (ADR-0018). |
| Room discovery | `GET /api/v1/rooms/<CODE>` | Visitor token, room languages, video feed — used by both viewer surfaces. |
| Diagnostics | `/api/v1/diagnostics/*` | `system-summary`, `preflight`, `test-translation`, `safety-blocks`, `test-telegram` (admin auth). |
| Control Panel | `python tools/control_panel.py` → `http://127.0.0.1:8765` | GUI for every `BAYAAN_*` setting, plus start/stop of backend and frontend. |

---
## Screenshots

Every capture below comes from a real run of the stack — FastAPI + SQLite backend, Vite frontend and
the Ollama Cloud translation chain. Click an image to open it at full resolution.

### Operator console

<img src="docs/media/04-operator-live-cockpit.png" width="860" alt="Operator cockpit: LIVE room, QR code and one Arabic line translated into 12 languages">

**Live cockpit** — session `LIVE` with room code, QR code and LAN join link, and one Arabic line broadcast in all 12 configured targets.

<img src="docs/media/02-operator-cockpit-idle.png" width="860" alt="Operator cockpit in IDLE state with the language picker and one-click room start">

**IDLE** — the 12-language picker and the one-click room start; captions, audio, camera and video are all operator-controlled.

<img src="docs/media/03-operator-room-created-qr.png" width="860" alt="Room created with room code, QR code, LAN join link and the Go LIVE button">

**Room created** — worshippers can already scan the QR; `Go LIVE` starts the broadcast.

### Safety gate

<img src="docs/media/05-operator-safety-block-fallback.png" width="860" alt="A blocked Quranic line showing Translation unavailable for every language">

**Unsafe output is never broadcast.** The lower line is Quranic text with no approved reference in that language: instead of machine-translating it, every target shows the §134 public fallback. The line above it *does* have an approved reference and is broadcast normally.

<img src="docs/media/06-ai-providers-safety-holds.png" width="860" alt="Safety holds panel listing each blocked line and its reason">

**Safety holds** — the operator-only record of *why* a line was withheld (`scripture_unverified`), never exposed to the room (§98/§168).

| | |
|---|---|
| <img src="docs/media/07-provider-chains-circuits.png" width="430" alt="Provider circuit breakers and active deployment tuning"> | <img src="docs/media/01-operator-login.png" width="330" alt="Operator sign-in page"> |
| **Provider chains** — per-capability failover chains and their circuit states | **Operator sign-in** — the console is protected (default `admin` / `admin`) |

### Khutbah preparation &amp; governance

<img src="docs/media/08-khutbah-studio.png" width="860" alt="Khutbah Studio: sermon upload and version list">

**Khutbah Studio** — upload `txt` / `md` / `docx` / `pdf`; versions move DRAFT → REVIEW → APPROVED → PUBLISHED.

<img src="docs/media/09-reviewer-console.png" width="860" alt="Reviewer console showing a published sermon with per-segment classification">

**Reviewer console** — a published version with per-segment classification (GENERAL / QURAN) and full translation provenance.

<img src="docs/media/10-scripture-glossary.png" width="860" alt="Approved Quran references and strict glossary terms">

**Scripture &amp; glossary governance** — approved Tanzil references (never machine-translated) and the strict glossary that pins religious terminology.

### Viewer surfaces

<img src="docs/media/11-projector-wall-display.png" width="860" alt="Projector wall display with large Arabic and Italian captions">

**Projector / wall display** — large-font Arabic with the selected translation, for mosque screens.

| | |
|---|---|
| <img src="docs/media/12-worshipper-phone-live-captions-it.png" width="260" alt="Worshipper phone view receiving Italian captions"> | <img src="docs/media/13-worshipper-phone-arabic-english.png" width="260" alt="Worshipper phone view with the Arabic source toggle on and English selected"> |
| **Phone — Italian** (room default) | **Phone — Arabic toggle + English** |

---

## Tech Stack
**Backend** (`backend/`)
- Python 3.11+, FastAPI, Uvicorn, Pydantic v2, pydantic-settings, pooled `httpx`
- SQLAlchemy 2.0 (async) + aiosqlite (SQLite WAL); `asyncpg` optional for Postgres
- `pypdf` for sermon ingestion; `qrcode` for room QR codes; `faster-whisper` + `onnxruntime` for SileroVAD v6 & optional local ASR
- 3-tier TTS: `edge-tts` (tier 1 online neural), `kokoro-onnx` INT8 (tier 2 offline neural, weights placed in `backend/kokoro_voices/`), and warm persistent `piper.exe` worker (tier 3 offline universal fallback)
- `pytest` + `pytest-asyncio` + `httpx` + `ruff` + `mypy` for backend testing & static checks (stdlib-only control panel tool)
- Optional Telegram caption mirror & subscriber bot built on pooled `httpx` with priority dual-queueing
**Frontend** (`frontend/`)
- React 18, TypeScript, Vite
- hls.js for video feeds; PWA with manifest + service worker
**Infrastructure**
- Windows 10/11 operator PC; phones connect over LAN Wi-Fi
- Docker support via `docker-compose.yml`

---
## Prerequisites
- **Windows PC** (Windows 10 or 11) — the guide is written for Windows
- **Python 3.11 or newer** (with `python.exe` on PATH)
- **Node.js 18 or newer** (only for the website/frontend part)
- **Google Chrome or Microsoft Edge**
- Internet for the one-time installations; after that the demo works offline on LAN
Verify with:
```powershell
python --version
node --version
npm --version
```
---
## Quick Start
1. Clone the repo:
```powershell
git clone <repo-url>
cd BAYAAN-Real-time-khutbah-transaltion-STT-TTS
```
2. Backend (the brain):
```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
pip install -e ".[tts_all]"          # optional: add edge-tts + kokoro-onnx neural TTS
pip install -e ".[asr_local]"        # optional: add faster-whisper / SileroVAD ONNX runtime
# for offline Kokoro tier 2 TTS, place kokoro-v1.0.int8.onnx + voices-v1.0.bin in backend/kokoro_voices/
python -m uvicorn bayaan_server.api.app:create_app --factory --reload
```
3. Frontend (the face), in a second terminal:
```powershell
cd frontend
npm install          # if npm complains about peer dependencies (Vite 8): npm install --legacy-peer-deps
npm run dev
```
4. Open `http://localhost:5173/` in your browser, sign in to the operator console (default `admin` / `admin` — change before any real event), create a room, and share the QR code with worshippers on the same Wi-Fi.
The easiest Windows path is to double-click **`Start Bayaan.bat`** at the repository root, or run the built-in Control Panel
(`python tools/control_panel.py` → `http://127.0.0.1:8765`), which starts/stops both servers and edits every setting with validation.

---
## How to Use
Step-by-step, click-by-click instructions for non-technical users live in the separate guide **`HOW_TO_RUN_AND_USE_BAYAAN.md`** — it covers the pre-flight checklist, starting the brain and the website, logging in, uploading and publishing sermons, creating rooms with QR codes, picking the room's languages, adding optional video/PC-camera feeds, the Telegram mirror, troubleshooting, and the Friday operator checklist.
To keep this README focused, usage details are **not duplicated here**; refer to that guide for the complete operator workflow.

---
## Configuration
Runtime settings live in `backend/.env` — copy `backend/.env.example` and edit it, or use the Control Panel, which lists every key with its
description, validates before saving and can restart the servers. Every key the code reads is listed in `.env.example` (audited against the
settings model, so the reference cannot silently drift).
Highlights:
- `BAYAAN_PROVIDERS__*` & `BAYAAN_VAD__*` — configure ASR (`openrouter` / `whisper` / `whisper_local`), VAD (`silero` v6 ONNX vs `energy`), MT (`ollama_cloud` / `openrouter` / `ollama` / `libre`), and the 3-tier TTS chain (`edge_tts` → `kokoro` → `piper`).
- `BAYAAN_LANGUAGES__TARGET_LANGUAGES` — the targets a room may broadcast, picked from the curated catalog (`it en fr ur id bn fa ps tr sw de es`); unknown codes are rejected with the valid list (ADR-0017).
- `BAYAAN_TELEGRAM__*` — optional caption mirror. Needs BOTH `BOT_TOKEN` and `CHAT_ID`; the chat id must not be the bot's own `@username`.
- `BAYAAN_CAMERA__*` — PC camera relay (15 fps `OffscreenCanvas` ingest, credit-paced binary WS viewer, LIVE-session gated with `/camera/ready` pre-flight).
- `BAYAAN_SAFETY__*` / `BAYAAN_SCRIPTURE__*` — the safety gate. `BAYAAN_SAFETY__TTS_ENABLED` (default `false` in `.env.example`, opt-in) controls spoken audio; set `BAYAAN_TTS__REQUIRE_TRANSLATION_CONFIDENCE=false` when using score-less MT providers (`ollama_cloud`, `openrouter`, `ollama`).
- `BAYAAN_PUBLIC_BASE_URL` — set it to your PC's LAN address so room QRs and join links work from phones on the same Wi-Fi.

---
## Testing & Benchmarks
Run the backend suite from `backend/` with the virtualenv activated (`conftest.py` automatically isolates bare `pytest` onto a temporary SQLite database and refuses to touch `bayaan_dev.db`):
```powershell
python -m pytest -q
python -m ruff check bayaan_server tests tools/control_panel.py
python -m mypy
```
Frontend checks:
```powershell
cd frontend
npm run typecheck            # TypeScript type-check
npm test                     # Pure module unit tests
npm run build                # Production bundle (route-split)
```
Empirical 12-language pipeline & Windows Piper TTS benchmark (from repo root):
```powershell
.\backend\.venv\Scripts\python.exe scripts\bench_live_pipeline.py
```
---
## Security & Privacy

**Where the khutbah goes (ADR-0023).** This deployment is cloud by design: the translation engine you select in `backend/.env` receives the sermon text, and a cloud speech recogniser receives the imam's audio. Choose a local engine (`ollama`, `libre`) and the text stays on this machine; the browser-speech mode asks for consent before any voice is sent. Telling the congregation where their khutbah goes is the operator's job.

- **Operator login** protects the console (`/admin`); worshipper room pages (`/r/<CODE>`) need no login. Console and API calls carry a bearer token, logs redact credentials instead of printing them, and room pages use room-scoped visitor tokens — a link to one room does not open another. Never share operator credentials publicly.
- **Text-first:** TTS is locked by default; only safety-approved, non-stale captions are ever synthesized or broadcast (§80 gate runs at enqueue and again at dequeue).
- **Audio events carry PCM bytes only** — no raw transcript, no identity.
- **Adapters see only what they must:** a translation adapter receives the sermon text plus a fixed translate-only instruction — never page content, room state or operator data, so there is no injected instruction for a model to follow.
- **Degraded mode:** provider outages are absorbed by failover; exhausted chains degrade gracefully with a public fallback — never a crash, never fabricated output.
- **Religious safety:** unverified Quran is blocked (never machine-translated); Hadith routes to approved-or-general non-attributed text.
- **Safety holds are explainable, not loosened:** `/api/v1/diagnostics/safety-blocks` (admin only) reports which signal withheld a line; the gate itself is unchanged (ADR-0017).
- **Telegram mirror is opt-in and output-only:** it sends what the room already published (blocked lines appear as the public fallback text, never an internal reason); the bot token is never logged or returned by any endpoint (ADR-0016).
- **PC camera relay is LIVE-session gated:** the server answers a readiness pre-flight before the webcam is opened, viewers are visitor-token gated and capped per session, and the MJPEG route 404s when the relay is off (ADR-0015).

---
## Code of Conduct
Please be respectful and inclusive in issues, pull requests, and discussions. This project serves houses of worship; keep contributions focused on reliability, safety, and accessibility for that context.

---
## Roadmap & Status
Implementation is organized by phases:
See [`docs/adr/`](docs/adr) (0001–0020) for the decisions behind each phase.

Recent changes:
- **Neural VAD, ASR quality & 3-tier concurrent TTS.** Added streaming ONNX `SileroVAD` v6 + adaptive `EnergyVAD`, OpenRouter JSON `input_audio` ASR support, prompt-echo rejection, `MicAudioProfile` (`"clean"` vs `"filtered"`), and a concurrent per-language 3-tier TTS chain (`edge_tts` → `kokoro` INT8 → tuned `piper`), plus `+ 6` short-phrase Arabic morphology slack in `check_unexpected_additions` so faithful short English translations always speak alongside Italian.
- **Low-latency camera & UI/watchdog fixes.** Added credit/ack-paced `/ws/rooms/{code}/camera` binary WebSocket `<canvas>` streaming (`15 fps`), preserved Arabic hamzas (`raw_arabic`) on captions, fixed the false `ARABIC_ONLY` watchdog trip on Demo-Line/browser-speech sessions, preserved room titles on `"New Room Code"`, and improved mobile button contrast and projector history rendering.
- **ADR-0020 — Per-worshipper Telegram subscriptions (optional).** A worshipper opens the bot, picks languages from an inline multi-select picker (plus the spoken Arabic) and receives only that; `/stop` opts out. Stored per chat, bounded fan-out, one message per caption line, delivered from the same post-gate event as the room.
- **ADR-0019 — Scripture detection no longer depends on ornate brackets.** An unmarked recited ayah is now verified against the approved store and broadcast as the approved translation in every configured language (previously only `en`/`it` reached worshippers, because the §79 MT heuristics blocked the other ten). A *partial* recitation is held back with the §134 fallback and an operator-visible reason — never machine-translated, never cited. Matching is index-based: ~0.02 ms containment lookups and no per-line store reload (was ~2.6 s per language).
- **All 12 target languages seeded with approved Quran translations.** `ur.jalandhry`, `id.indonesian`, `bn.bengali`, `fa.ghomshei`, `ps.abdulwali`, `tr.diyanet`, `sw.barwani`, `de.bubenheim`, `es.cortes`, `fr.hamidullah` alongside `en.sahih`/`it.piccardo`; the loader records edition and licence per verse and HOW_TO_RUN carries the Tanzil attribution.
- **Demo media added.** `docs/media/` now carries real captures of the running product — 13 screenshots, a 68-second walkthrough MP4 and two inline GIFs (see [Demo](#demo) / [Screenshots](#screenshots)). Regenerated from a live stack: operator console, projector wall display and the worshipper phone view, with the real Ollama Cloud translation chain and a genuine safety block (§134 fallback).
- **ADR-0016 — Telegram caption mirror (optional).** Every finalized caption line can be mirrored to a bot chat or channel: off by default, bounded queue with an asyncio worker, stdlib `urllib` (no new dependency), retries with 429 `retry_after`, 4096-char splitting, token scrubbing, and `POST /api/v1/diagnostics/test-telegram` to verify setup before a khutbah.
- **ADR-0017 — Curated language catalog + per-room targets.** Targets come from a validated catalog (`ar` source; `it en fr ur id bn fa ps tr sw de es`); the Control Panel renders a tick list, each room picks its own languages, and every rejection (rooms, WebSocket, diagnostics) names the valid codes. Room discovery, the projector, SRT export and the Telegram mirror all follow what the room actually broadcasts.
- **ADR-0017 — Safety-hold visibility (gate unchanged).** `GET /api/v1/diagnostics/safety-blocks` plus a Dashboard "Safety Holds" card show which signal withheld a line, so an operator can fix the input instead of guessing. The safety gate itself was not relaxed.
- **ADR-0015 follow-up — Camera refusal now explains itself.** `GET /api/v1/sessions/{id}/camera/ready` pre-flights the relay, the button stays disabled until the room is LIVE, and close codes are translated to operator words (no more "camera starts then closes").
- **ADR-0018 — Cockpit & projector UX.** Closing a room returns the cockpit to IDLE immediately (no page refresh before starting the next room), and the projector screen uses the same light surface as the phone view.

---
## Support
Open an issue in this repository for bugs, feature requests, or operational questions.

---
## Acknowledgments
Built for mosques and worshippers who need access to the khutbah in their own language.
Thanks to the open-source projects behind FastAPI, SQLAlchemy, React, Vite, hls.js, and SQLite that make this platform possible.

---
<p align="center">
<b>BAYAAN</b> — live translated captions for the mosque, text-first and safety-by-default.
</p>
