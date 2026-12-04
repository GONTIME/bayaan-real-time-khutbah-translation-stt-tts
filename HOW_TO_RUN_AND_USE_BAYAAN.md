# HOW TO RUN AND USE BAYAAN — Complete Beginner's Guide

> If you can open a folder, type on a keyboard, and use a web browser, you can run BAYAAN.
> This guide assumes **no coding experience**. Every click and command is explained.

## 0. What is BAYAAN in plain words?

**BAYAAN** turns a live Arabic mosque sermon (khutbah) into **live translated captions** on people's phones — and can also put a live video feed (an HLS broadcast, an MJPEG camera, or a webcam plugged into the operator's own PC) on the projector and phones, alongside the captions.

Think of it like subtitles (and optionally live video) for the sermon:

```
Imam speaks Arabic into mixer
  -> Computer listens
  -> Computer writes Arabic + translates to English / Italian
  -> Worshippers see the translation on their phone (live captions)
  -> (Optional) the projector shows a video feed beside the captions
```

There are **2 parts**:

1. **Backend** =  A Python program that runs on your PC. It does transcription, translation, safety checks, and — when you use one — the video/camera relaying.
2. **Frontend** = A website that people open on their phones to read captions, that you open on your PC to prepare sermons and control the broadcast, and that runs the projector screen.

You will run both on the **same PC** for testing. In a real mosque, the PC stays near the mixer and phones connect over Wi-Fi.

What you will be able to do after this guide:

- Start the backend and the frontend
- Log in to the operator console
- Upload a sermon file, review the translation, publish it
- Create a Room + QR code, join from your phone, see live captions
- Add a live video feed (HLS / MP4 / MJPEG / embed / **PC camera**) to the projector and, if you want, to phones

> **Security note (real mosques):** BAYAAN now has an **operator login** (default `admin` / `admin` — change it before a real event, see Section 2 Step 4). The worshipper room page (`/r/<CODE>`) needs no login — only the operator console does. Never share the operator console address or credentials with the public.

## 1. What you need BEFORE you start (checklist)

- [ ] A **Windows PC** (Windows 10 or 11). This guide is written for Windows.
- [ ] **Python 3.11 or newer** installed. Check like this.
- [ ] **Node.js 18 or newer** installed (only needed for the website part). Check like this.
- [ ] **Google Chrome or Microsoft Edge** browser.
- [ ] The BAYAAN folder on your PC. In this guide it is: `D:\bayaan-real-time-khutbah-translation-stt-tts`
- [ ] Internet for the one-time installations. After that, the demo works offline.

### 1a. Check if Python is installed (30 seconds)

1. Click the **Start** button (Windows logo, bottom-left).
2. Type `powershell` and press **Enter**. A blue window opens. This is called the **terminal** — a place where you type commands instead of clicking.
3. Copy-paste this line into the blue window and press **Enter**:

```powershell
python --version
```

4. What you want to see: `Python 3.11.x` or `Python 3.12.x` or `Python 3.13.x` (any number 11 or higher = OK).
   - ✅ Example good: `Python 3.13.5`
   - ❌ Not good: `Python 3.10...` (too old) or `python is not recognized...` (not installed).
5. If it is missing or too old: go to `https://www.python.org/downloads/`, download Python 3.12, run the installer, and **tick the box "Add python.exe to PATH"** before clicking Install. Then close and reopen PowerShell and check again.

### 1b. Check if Node.js is installed (30 seconds)

In the same blue window, type:

```powershell
node --version
npm --version
```

What you want: `v18.x.x` or higher (example `v24.13.0` is fine), and npm prints a number too.

If missing: go to `https://nodejs.org/`, download the LTS version, install it, close and reopen PowerShell.

### 1c. Understand the folder layout (look once, no typing)

Open **File Explorer** and go to your BAYAAN folder, e.g. `D:\bayaan-real-time-khutbah-translation-stt-tts`. You will see:

| Folder / File | What it is (simple) |
|---|---|
| `backend` | You start it first. |
| `backend\.venv` | Python's private toolbox for this project (created once). You do not open it. |
| `backend\.env` | Secret settings (keys, login, base URLs). Make one from `.env.example` if it is missing. |
| `frontend` | The website (the phone + admin pages + projector screen). |
| `README.md` | Short technical summary. This guide is the beginner version. |
| `docs` | Extra notes for the pilot. Readers can ignore for now. |

## 2. First-time setup — do this ONCE (about 12 minutes)

You only do this section the very first time on a new PC. Afterwards, skip to Section 3.

> Vocabulary: a **command** is one line you type into the blue PowerShell window and press Enter.
> Copy-paste is safer than typing. Right-click in PowerShell = paste.

### Step 1 — Open PowerShell inside the BAYAAN folder (the easy way)

1. Open **File Explorer** to `D:\bayaan-real-time-khutbah-translation-stt-tts`.
2. Click the **address bar** at the top (where the folder path shows), type `powershell`, press **Enter**.
3. A blue window opens, already "standing" inside the BAYAAN folder. ✅ Leave it open — you will use it for everything.

### Step 2 — Set up the backend (one-time install)

Copy-paste these **one line at a time** (wait for each to finish before the next):

```powershell
cd "D:\bayaan-real-time-khutbah-translation-stt-tts\backend"
```

What this does: moves ("cd" = change directory) into the `backend` folder. Like double-clicking into it, but for commands.

```powershell
python -m venv .venv
```

What this does: creates a private toolbox (`.venv`) so BAYAAN's Python pieces don't mix with other programs. It takes ~1 minute, shows no success message — silence = OK. If the folder `backend\.venv` already exists, this step safely does nothing.

```powershell
.\venv\Scripts\Activate.ps1
```

What this does: "enters" the toolbox. Your prompt changes to start with `(.venv)`. Think of it as putting on BAYAAN's work gloves — you must see `(.venv)` before the next commands.

> If Windows blocks this with a red error about "execution policies": run this once, then try activating again:
>
> ```powershell
> Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
> .\.venv\Scripts\Activate.ps1
> ```

```powershell
pip install -e ".[dev,tts_all,asr_local]"
```

What this does: downloads and installs everything the backend needs (web server, database, PDF reader, SileroVAD neural speech detector, and Edge/Kokoro neural TTS). Takes 2–5 minutes. Lots of text scrolling = normal. Wait until you see `Successfully installed ...` at the end. (Use `pip install -e ".[dev]"` for a lightweight core-only install.)

Check it worked:

```powershell
python -m pytest -q
```

What this does: runs the self-tests (the backend checking itself). What you want at the end: every test passes with `0 failed` (for example **`1010 passed`**). It takes ~2 minutes. If you see that, the backend is correctly installed. 🎉

### Step 3 — Set up the website (one-time install)

Still in the same blue window (with `(.venv)` showing), run:

```powershell
cd "D:\bayaan-real-time-khutbah-translation-stt-tts\frontend"
npm install --legacy-peer-deps
```

What this does: downloads the website's building blocks into `frontend\node_modules`. Takes 1–3 minutes. Progress bars = normal.

> Why `--legacy-peer-deps`? BAYAAN's build tool (Vite 8) is newer than a companion package officially supports, which makes plain `npm install` complain about a harmless "peer dependency" conflict. `--legacy-peer-deps` tells npm to skip that warning — this is the supported way to install BAYAAN's frontend.

### Step 4 — Create / keep your operator login (one-time, important!)

For security (bug-fix pass BUG-001/BUG-002), ALL operator functions — starting rooms, uploading sermons, ingesting audio, viewing metrics, etc. — now require a login. Out of the box the account is:

| Setting | Default value |
|---|---|
| Username | `admin` |
| Password | `admin` |

That is fine for testing on your own PC. **Before a real mosque event**, change both. Edit/create `backend\.env` and set:

```
BAYAAN_AUTH__USERNAME=your-operator-name
BAYAAN_AUTH__PASSWORD=make-this-a-long-secret
BAYAAN_AUTH__OPERATOR_TOKEN_SECRET=a-long-random-string-of-at-least-32-characters
BAYAAN_SECURITY__VISITOR_TOKEN_SECRET=another-long-random-string
```

(No quotes needed. If `backend\.env` does not exist, copy `backend\.env.example` to `backend\.env` first and edit that copy.)

> The operator key stays valid for 24 hours by default, and the login screen blocks repeated wrong passwords for a short time (that is a security feature, not a bug).

> That's IT for setup. You never need to repeat Section 2 unless you move to a brand-new PC.

## 3. Everyday start — do this EVERY time you use BAYAAN (2 minutes)

You need **TWO blue PowerShell windows** open at the same time:
- Window A = the backend
- Window B = the frontend

Think of it like turning on two machines: the kitchen (backend) and the serving counter (frontend). Both must stay ON while you use BAYAAN. **Don't close them.**

### Window A — Start the backend

1. Open a PowerShell inside `D:\bayaan-real-time-khutbah-translation-stt-tts` (File Explorer address bar trick from Section 2).
2. Run these two lines:

```powershell
cd "D:\bayaan-real-time-khutbah-translation-stt-tts\backend"
.\venv\Scripts\Activate.ps1
```

3. You should see `(.venv)` at the start of the line:

```powershell
python -m uvicorn bayaan_server.api.app:create_app --factory --host 127.0.0.1 --port 8000
```

> Use `--reload` only while editing backend code. On Windows, stopping a
> reloading server with Ctrl+C can print a `KeyboardInterrupt` traceback; the
> normal command above shuts down through the app lifespan cleanly.

4. What success looks like: lines saying `Uvicorn running on http://127.0.0.1:8000`, plus `startup complete`.
5. **Leave this window open.** Minimizing is fine. Closing = backend turns off.

> If the port is busy (`Address already in use`): an old process is still running. Close the other blue window, then free the ports automatically with
> `backend\.venv\Scripts\python.exe backend\tools\control_panel.py --free-ports`
> (this is exactly what `Start Bayaan.bat` does for you before it opens the panel — it stops leftover Bayaan servers and names any other program holding the port).

### Window B — Start the website

1. Open a **second, separate** PowerShell (Start → type `powershell` → Enter).
2. Run:

```powershell
cd "D:\bayaan-real-time-khutbah-translation-stt-tts\frontend"
npm run dev
```

3. What success looks like: `Local: http://localhost:5173/` plus `ready in ... ms`.
4. **Leave this window open too.**

### Quick "is it alive?" check

Open Chrome/Edge and visit these addresses (type into the address bar, press Enter):

| Address | What you should see | Meaning |
|---|---|---|
| `http://127.0.0.1:8000/health` | `{"status":"ok","database":"ok",...}` | ✅ backend is alive. (This public address shows only liveness — `status`, `version`, `environment`, `database`. It deliberately does NOT expose provider internals to the public.) |
| `http://localhost:5173/` | The **login page** ("Operator sign in") | ✅ Website is alive and asks you to log in the first time |
| After logging in: `http://localhost:5173/` again | The **Mosque Operations Cockpit** (dashboard) | ✅ You are signed in |

If those load, BAYAAN is running. 🎉

> Deep checks (providers, circuits, preflight, metrics) are **operator-only** now:
> - /api/v1/preflight               → must be opened while you're logged in (returns 401 without credentials)
> - /api/v1/diagnostics/system-summary → the dashboard's Diagnostics tab shows this for you
> - /metrics                        → also operator-only
> - /health                         → public, but only liveness (no secrets)

### How to STOP everything at the end of the day

1. Click into Window A, press **Ctrl + C** (this stops the backend), then type `exit`.
2. Click into Window B, press **Ctrl + C**, then type `exit`.
3. Done. Your data (sermons, rooms, sessions) is saved in `backend/bayaan_dev.db` and will be there tomorrow.

> **Easier: use the Bayaan Control Panel instead (Section 3b).** It does all of the above with two buttons — Start and Stop — and edits your settings in a friendly form, so you never need to type commands again.

### 3b. (Recommended) One-Click Launch with `Start Bayaan.bat`

Double-clicking **`Start Bayaan.bat`** starts the entire BAYAAN platform automatically in one step — no terminal commands or manual server buttons required.

**Step 1 — Double-click to launch**

1. Open **File Explorer** and go to your BAYAAN folder.
2. Double-click **`Start Bayaan.bat`**.
3. The launcher automatically:
   - Cleans up any leftover Bayaan processes on ports **8000, 8443, 5173, and 8765**,
   - Creates a timestamped WAL-safe snapshot of your database in `backups/`,
   - Starts the **Backend** first and verifies `/health` directly on loopback,
   - Starts the **Frontend** and opens the **Mosque Operations Cockpit** (`http://localhost:5173/`) in your browser.
4. Keep the console window open while you use BAYAAN. **Closing that window cleanly stops all servers** (leaving zero orphan processes).

**Step 2 — Optional: Change settings or view logs in the Control Panel**

While `Start Bayaan.bat` is running, the **Control Panel** stays live at `http://localhost:8765/` (or click **Control Panel** in the top bar of the Cockpit, or run `Start Bayaan.bat --panel-only` to open settings without auto-starting servers):

1. Click the **Settings** tab.
2. Use the search box to find any setting (try `tts`, `confidence`, or `base url`).
3. Change the value — booleans use switches, choices use dropdowns, everything else is a text box. Read the short description under each name.
4. Click **Save settings**.
   - Your `backend/.env` file is updated automatically; comments already in the file are preserved.
   - **Save only applies after you restart the servers** (press **■ Stop Bayaan**, then **▶ Start Bayaan**) — the panel reminds you of this. The restart is verified against the ports, so the process serving you afterwards is genuinely the new one.
   - **Secrets** (API keys, passwords, token secrets) are never shown back to you: a box that says "set — type to replace" means the current value is untouched unless you type over it.

**Step 4 — Watch the servers work**

- Click the **Logs** tab to see live output from the backend (uvicorn) and the frontend (Vite) — this is where clearer error messages appear if something fails to start.

**Step 5 — Stop everything at the end of the day**

- Just click **■ Stop Bayaan**. Both servers are stopped, and the processes are actually terminated (no leftover `python.exe` / `node.exe` holding port 8000 or 5173). Stopping also waits for a clean shutdown so the database is closed properly.
- You can also simply close the black window — that stops the panel **and** the servers.
- The panel verifies the result: if a port is still held by a program that is **not** Bayaan, it tells you which program (with its PID) instead of pretending everything stopped. It never kills an unrelated program.
- To leave the servers running after the panel closes (for example during a khutbah), launch the panel with:
  `Start Bayaan.bat --keep-running`
- One more guarantee: **every Start is a fresh process**. The panel refuses to start when the port is still taken, and it clears a stale Bayaan server left by an earlier window — so the settings you saved are always the ones that run (previously a leftover process kept serving the old `backend/.env`).

> **Phones on the same Wi-Fi?** In the left column, tick **"Allow phones to connect"** only when you're ready to expose Bayaan on your network — it is OFF by default (everything stays on 127.0.0.1). After turning it on, also set **`BAYAAN_PUBLIC_BASE_URL`** to your PC's LAN address (e.g. `http://192.168.1.20:5173`) in the Settings tab so QR codes work from phones, then restart.

> **[Amended 2026-11-01 — ADR-0026, corrects this section]** `http://` on a LAN address **cannot use a microphone**: browsers expose `navigator.mediaDevices` only on HTTPS or `localhost`, so the phrase "the cockpit works there" was true for reading and false for listening. Turn HTTPS on once:
>
> 1. `cd backend` then `.venv\Scripts\python.exe tools\make_dev_cert.py` (creates `certs\bayaan-lan.crt|.key`)
> 2. In Settings: `BAYAAN_TLS__ENABLED=true`, `BAYAAN_TLS__CERT_FILE=certs/bayaan-lan.crt`, `BAYAAN_TLS__KEY_FILE=certs/bayaan-lan.key`, and `BAYAAN_PUBLIC_BASE_URL=https://<your-lan-ip>:8443`
> 3. Restart. Phones then open `https://<your-lan-ip>:8443` (the old `http://…:8000` link now redirects there) and accept the certificate warning **once**.
>
> The cockpit shows a red bar naming the exact HTTPS address whenever it is opened on an address where the microphone is blocked. Full walkthrough: `docs/HTTPS_AND_MICROPHONE.md`.

## 4. Your first 15 minutes with BAYAAN — the full tour (follow in order)

Do this with the backend (Window A) and website (Window B) **both running**.

### Tour stop 1 — Log in and open the pages (1 minute)

1. In Chrome/Edge, open `http://localhost:5173/`.
2. You see the **Operator sign in** page. Type `admin` / `admin` (or the login you set in Section 2 Step 4) and sign in.
3. You land on the **Mosque Operations Cockpit** — the dashboard with tabs: **Live**, **Sermons**, **Diagnostics**, **Scripture**. Everything you do as the operator happens here. It is the same page for `/`, `/dashboard`, `/admin`, `/operator` — one unified cockpit.
4. Three page types share the same BAYAAN install:
   - **Operator cockpit**: `http://localhost:5173/` — requires the login above.
   - **Worshipper mobile view**: `http://localhost:5173/r/<ROOM_CODE>` — what worshippers see on their smartphones (lightweight, live captions, language switcher, no login needed).
   - **Mosque projector display**: `http://localhost:5173/projector/<ROOM_CODE>` — full-screen large-font mode for projectors and TV walls (shows captions + the video feed when one is set). It uses the **same light surface as the phone view**, so the wall and the phones match.

> ⚠️ Safety note (real mosques): the operator cockpit requires its login, but the worshipper room page intentionally needs none. Keep the operator PC with the cockpit address + credentials in trusted hands only — never print that address on the room QR or share it publicly.

### Tour stop 2 — Upload a sermon file (2 minutes)

Imagine: the imam gives you Friday's sermon as a Word file. You upload it so the translation is **pre-approved** before the live sermon.

1. In the **Sermons** tab, find the upload area (file picker + title box).
2. Click **Browse / Choose file**, pick any `.txt`, `.md`, `.docx`, or `.pdf` file with some Arabic text.
   - No file handy? Open Notepad, type a few Arabic lines, save as `khutbah.txt` on your Desktop, upload that.
3. Type a title (e.g. `Friday Khutbah Test`) and click **Upload**.
4. Success looks like: `Uploaded -> version 1 (DRAFT)` + the sermon appears in the list on the left.
5. Click the sermon in the list. You see it split into numbered **segments** (small pieces, in order).

What just happened (simple): BAYAAN read your file, cleaned it, and cut it into small numbered pieces so each piece can be translated and checked separately.

File rules to remember:

- `.txt` / `.md` = always works.
- `.docx` (Word) = works, but tracked deletions, comments, and hidden text are **ignored on purpose** (safety: only final text is used).
- `.pdf` = works only if the PDF has real selectable text. A scanned photo-PDF is rejected with error `422` (you need to retype or use a text PDF — BAYAAN never guesses with OCR in the demo).

### Tour stop 3 — Make drafts, edit, approve (5 minutes)

Each segment needs an approved translation before Friday.

1. Click **Generate drafts**. BAYAAN writes a draft translation (English + Italian) for every segment. It is safe to click again — it only fills any missing draft and never duplicates or overwrites one you already reviewed. (Out of the box BAYAAN ships a *mock* translator that echoes the Arabic with a `[MOCK-TRANSLATION]` tag; for real English/Italian text switch the provider to LibreTranslate — see `backend/.env.example` and section 5c below.)
2. Click a segment. You see: the **Arabic source**, the **draft translations**, **glossary hits** (special religious words), and yellow **⚠ warnings** (e.g. number changed, negation flipped — the safety engine explaining itself in plain words).
3. If a translation is wrong, click **Edit**, fix the text, optionally type a reason (e.g. `fixed number`), click **Save**. The old text is kept as `previously:` — nothing is silently overwritten.
4. When a draft is correct, click **Approve**. It gets a green **Approved** badge + your reviewer/operator name + date. To trust them all at once, click **Approve all drafts** (it approves every draft on this version as you). Editing any draft later resets just that one back to Unapproved.
5. Continue until every draft shows Approved.

Then move the whole version through its life stages (buttons in the version panel, in order):

```
DRAFT -> REVIEW -> APPROVED -> PUBLISHED
```

- Click **REVIEW** when drafts exist.
- Click **APPROVED** only when every draft is approved.
- Click **PUBLISHED** to lock it forever. 🔒

> Published = frozen. You cannot edit, re-publish, or delete its content anymore (trying gives error `409` — that is the safety lock working, not a bug). During the live sermon, BAYAAN reuses these approved translations instead of inventing new ones.

### Tour stop 4 — Start a room + QR code (2 minutes)

A **Room** is one live sermon event. The **QR code** is how worshippers join with their phones. No sermon file is needed for this:

1. Open the dashboard (`http://localhost:5173/`) — you're already logged in.
2. On the **Live** tab pick the **languages for this room** (the row of language buttons above **Start Room**). They start ticked for every language your server is configured for — untick any you don't need today.
3. Click **Start Room** (optionally typing a room title first). You instantly get a **room code**, a **QR code**, and a **join link** (`/r/<CODE>`). Clicking **New Room Code** rotates the join code cleanly while keeping your room title.
4. Click **Go live** (this moves the room CREATED → READY → LIVE; the badge turns green).
5. Share the QR: worshippers scan it (or you type the link) and land on the room page for that code.

> Adding a language you don't see (e.g. **اردو Urdu**, **Türkçe**, **Kiswahili**)? See **"Adding more languages"** below — the list is a curated catalog, and every screen follows whatever you enable.

What the worshipper sees (the room page / phone):

- A **LIVE / IDLE** badge at the top.
- Language buttons, one per language **this room** broadcasts (e.g. **Italiano / English**, or **اردو** for an Urdu room). Tap one.
- A checkbox **العربية** — tick it to also show the original Arabic under each line.
- The big current line + history of earlier lines scrolling below.
- A **🔊 / 🔇 audio control**. By default it reads **"🔇 Audio off (server)"** — that is honest: spoken audio is locked on the server (§201). See "Turning on spoken audio" below.
- If you enabled the video feed for phones, a live video box above the captions.

If you land on the bare home URL (`http://localhost:5173/`) and you are not logged in, you get the sign-in page — the room page itself always needs a code in the link (`/r/<CODE>`).

### Tour stop 5 — Go live and see captions (3 minutes)

**No microphone needed for a demo.** On the **Live** tab, once the room is LIVE, use the **"Send test line"** box:

1. The box already has an example Arabic sentence. Edit it if you like.
2. Click **Send test line**.
3. Open the worshipper view (`http://localhost:5173/r/YOUR_CODE`) — a translated caption appears within a second or two, newest at the bottom (last 30 kept).

That test line goes through the **exact same** pipeline as real audio: normalize → content routing → translation → safety validation → the safety gate → broadcast. It is not a shortcut and it bypasses no safety rule — if a line is unsafe or low-confidence you still get the safe **fallback message**, never a made-up line.

> **Real microphone path:** in production, audio is captured from the mixer line-in (`sounddevice` optional extra, §184) or from the operator's browser microphone (when capture is configured) and streamed through the same pipeline. When that is wired, you won't need the test-line button — but it stays handy for troubleshooting.

> **[Updated for SileroVAD + Mic Profiles]** In the **Audio Mixer & Microphone** card:
> - Keep **"Speech to text"** on **Server ASR** (`openrouter` / `whisper` / `whisper_local`) — that streams 16 kHz PCM through `SileroVAD` v6 on this server and reports **"Streamed N s to server"** while audio arrives. **Browser speech** sends audio to Chrome/Edge's vendor service and restarts after short pauses.
> - Use **"Mic profile:"** to pick **`Clean (PA / quiet)`** (default, disables browser AGC/noise-suppression for PA line-in or quiet rooms) or **`Noise-filtered (noisy hall)`** for reverberant/noisy spaces.

### Tour stop 6 — Add a live video feed (optional, 3 minutes)

In the **Live** tab there is a **"📹 Live Video Stream Feed"** card. It shows a feed on the projector (and, if you tick the box, on worshipper phones). Choose the **kind** that matches your source:

| Kind in the dropdown | For... | How it is shown |
|---|---|---|
| HLS (.m3u8) | Mosque CCTV / streaming servers (the common case) | Plays in every browser (Chrome/Edge/Firefox via hls.js, Safari natively) |
| MP4 / WebM | A plain recorded video file | Plain video player |
| MJPEG stream | Old-style CCTV IP cameras that output MJPEG | Refreshes like a live image |
| Embed | YouTube Live / other player with an embed link | Shows inside an embedded player |
| PC camera (relay) | A webcam plugged into the operator's own PC (see tour stop 7) | Your chosen camera feed, streamed through the server |

How to use it:

1. Pick the **kind**, then paste the stream URL (not needed for "PC camera (relay)" — it is automatic).
2. Tick **"Also show on worshipper phones (room page)"** only if you want phones to receive the video too (it costs Wi-Fi bandwidth per phone; default is projector-only).
3. Click **Save Stream Feed**. The projector screen (`/projector/<CODE>`) shows it right away.

> Cross-origin feeds "just work": BAYAAN routes HLS through a built-in same-origin media helper so even CCTV servers that send no CORS headers play fine. If a feed cannot be reached from the server's network at all, you get an honest **"Video feed unavailable + Retry"** message instead of a silent black box.

### Tour stop 7 — Use the PC camera (optional, 3 minutes)

1. On the **Live** tab, in the **"📷 PC Camera (relay)"** card, click **🎥 Start PC Camera**.
2. Your browser asks for camera permission — allow it. You see a small **preview** of the camera in the card.
3. Starting the camera **automatically makes it the live feed** on the projector — no second "Save" step needed. (If phones should get it too, tick the "show on worshipper phones" box and save once.)
4. Click **🛑 Stop Camera** when done.

What is happening (simple): the browser captures JPEG frames via `OffscreenCanvas` up to 15 times a second (`BAYAAN_CAMERA__FRAMES_PER_SECOND=15`) over a credit-paced binary WebSocket (`/ws/rooms/<CODE>/camera` with automatic MJPEG fallback); the server keeps only the newest frame so slow Wi-Fi viewers stay real-time instead of buffering old frames. No camera app, no codec setup.

> The camera needs a **secure context** (https or `localhost`) and a **LIVE** session — the button stays disabled until the room is live, and the dashboard asks the server *before* opening your webcam, so a refusal shows the real reason instead of switching the camera on and straight back off.

### Opening the room on phones on the same Wi-Fi

By default the QR points at `127.0.0.1`, which only the PC can reach. To open the room from other devices on your Wi-Fi:

1. **Bind both servers to your network** (not just localhost):
   - Backend (Window A): change the start command's `--host 127.0.0.1` to `--host 0.0.0.0`.
   - Frontend (Window B): run `npm run dev -- --host`.
2. **Find your PC's LAN address** in PowerShell:
   ```powershell
   (Get-NetIPAddress -AddressFamily IPv4 | Where-Object PrefixOrigin -ne 'WellKnown').IPAddress
   ```
   e.g. `192.168.1.20`.
3. **Tell BAYAAN that address** so the QR + join link use it. Add this line to `backend\.env`:
   ```
   BAYAAN_PUBLIC_BASE_URL=http://192.168.1.20:5173
   ```
   (Use your real address; use port `8000` instead of `5173` if you serve the built site from the backend.) Restart the backend so it re-reads `.env`.
4. Start a fresh room (so its QR encodes the new address) and scan it from a phone on the **same Wi-Fi**.

### Turning on spoken audio (optional)

BAYAAN is **text-first by design** (§201); spoken audio is off by default unless enabled in `backend\.env` (`BAYAAN_SAFETY__TTS_ENABLED=true`). To enable BAYAAN's **3-tier concurrent Neural TTS chain**, set in `backend\.env` (or via the Control Panel):

```
BAYAAN_SAFETY__TTS_ENABLED=true
BAYAAN_PROVIDERS__TTS=edge_tts
BAYAAN_PROVIDERS__TTS_FALLBACK=kokoro
BAYAAN_PROVIDERS__TTS_SECONDARY_FALLBACK=piper
BAYAAN_TTS__REQUIRE_TRANSLATION_CONFIDENCE=false
```

and restart the backend. Distinct active target languages (`it`, `en`, etc.) synthesize concurrently in strict FIFO order per language:

1. **Tier 1 — Microsoft Edge Neural TTS (`edge_tts`, online):** high-naturalness neural voices across **all 12 target languages** (defaults: `it-IT-ElsaNeural`, `en-US-AriaNeural`, `ar-SA-HamedNeural`; streamed as 24 kHz MP3).
2. **Tier 2 — Kokoro-82M ONNX (`kokoro`, offline CPU neural):** automatic failover when offline (`it`: `if_sara`, `en`: `af_heart`, plus `fr`/`es`; requires `pip install -e ".[tts_kokoro]"` and `kokoro-v1.0.int8.onnx` + `voices-v1.0.bin` in `backend/kokoro_voices/`). Any language Kokoro does not ship (e.g., Arabic) delegates cleanly to Tier 3 without tripping Kokoro's circuit breaker.
3. **Tier 3 — Piper / Sherpa-ONNX (`piper`, offline universal fallback):** warm persistent local worker (`ar_JO-kareem-medium`, `it_IT-paola-medium` with tuned prosody `0.55`/`0.65`, `en_US-lessac-medium`), configured via:
   ```
   BAYAAN_PROVIDERS__PIPER_EXEC=D:\...\backend\piper_bin\piper\piper.exe
   BAYAAN_PROVIDERS__PIPER_VOICE_DIR=D:\...\backend\piper_voices
   ```
   On Windows + CPython 3.13+, keep using the standalone `piper.exe` binary rather than `pip install piper-tts` (`0xC0000005` on `import piper`).

**Verify at preflight**: `/api/v1/preflight` (inside the **Diagnostics** tab) checks `edge_tts`, `kokoro`, and `piper` across your configured targets.

> ⚠️ **Confidence flag for real MT providers.** Real translation providers (Ollama, Ollama Cloud, OpenRouter, LibreTranslate) report no numeric confidence score (`None`, §0 rule 8), so `BAYAAN_TTS__REQUIRE_TRANSLATION_CONFIDENCE=false` is required to speak their validated output while keeping every §79/§80 safety rule active.

### The translation provider

`backend\.env` selects the machine-translation engine (see `docs/adr/0023`). The shipped default is **Ollama Cloud (gemma4:31b)** with a **local Ollama fallback** — the best Arabic→English/Italian quality we tested. Cloud translation sends the sermon text to the vendor you configure; that is the shipped posture and **no local fallback is required** (one is still worth having: if the cloud route dies, the line degrades instead of going blank). To keep the text on this machine instead, switch to a local chain:

```
BAYAAN_PROVIDERS__TRANSLATION=ollama
BAYAAN_PROVIDERS__TRANSLATION_FALLBACK=mock
```

If "Generate drafts" ever fails, the console shows the exact reason (e.g. the cloud key is missing or Ollama isn't running) — fix that and click **Generate drafts** again; it is safe to retry.

> **What leaves the mosque, plainly:** the room page itself talks only to the mosque's own server, but the khutbah can leave it in two ways. **(1) Translation:** the engine you select in `backend\.env` decides who receives the text — a cloud engine sends each finished line to that vendor, while a local engine (`ollama`, `libre`) keeps it on this machine. **(2) Speech recognition:** if you use the optional **browser speech** mode on the operator microphone, the browser's vendor service receives the imam's voice — it asks for your consent before it starts, and declining uses the server's own recogniser instead. Telling the congregation where their khutbah text and audio go is your call as the operator (ADR-0023).

### Post the translation to a Telegram channel (optional, 5 minutes)

Want people who are not in the mosque to follow the khutbah? BAYAAN can mirror
every finished caption line — the Arabic source line plus each translated
language — into a Telegram channel or bot chat. It is **off by default**.

1. **Create the bot.** In Telegram, chat with **@BotFather** → send `/newbot` →
   follow its questions. It replies with a token like `123456789:AAE...`. Keep it
   secret: anyone who has it controls the bot.
2. **Add the bot to your channel as an ADMIN.** Open the channel → Manage →
   Administrators → Add Admin → choose your bot. A bot cannot post to a channel
   without this step.
3. **Put the settings in `backend\.env`:**

   ```
   BAYAAN_TELEGRAM__ENABLED=true
   BAYAAN_TELEGRAM__BOT_TOKEN=123456789:AAE...your-token...
   BAYAAN_TELEGRAM__CHAT_ID=@your_channel_name
   ```

   Use `@your_channel_name` for a public channel, the `-100...` id for a private
   channel, or a numeric id for a group/private chat. To switch the mirror off
   again, set `BAYAAN_TELEGRAM__ENABLED=false`.

   > ⚠️ **Do not use the bot's own `@username` as the chat id.** `CHAT_ID` is
   > *where* the messages go, not *who* sends them: `@256bot`-style values
   > fail with `403 Forbidden: the bot can't send messages to the bot`.
   > For a **private chat (DM)** you need your own numeric id: open the bot in
   > Telegram, press **Start** (or send it any message), then ask the bot's
   > `getUpdates` API — the `chat.id` in the reply is the number to use. For a
   > **channel** the bot must be an admin (step 2) and the id is
   > `@channelusername` (public) or `-100...` (private).
4. **Restart the brain** (Window A) so the new settings load.
5. **Test it before going live** (PowerShell, using your operator login —
   `admin:admin` unless you changed it):

   ```powershell
   curl.exe -u admin:admin -X POST http://127.0.0.1:8000/api/v1/diagnostics/test-telegram
   ```

   `"success": true` means the token, the chat id and the bot's admin rights are
   all correct. `"chat not found"` = wrong chat id (redo step 3); a message about
   the bot not being an admin = redo step 2. The reply never contains your token.
6. **Use BAYAAN as usual.** Every line the room shows now also appears in
   Telegram:

   ```
   Bayaan · room ABC12345 · line #12
   ar (العربية): <the spoken Arabic line>
   it (Italiano): <the Italian translation>
   en (English): <the English translation>
   ```

> **What Telegram never gets:** anything the safety gate held back. If a line was
> blocked, the channel shows exactly what the room shows ("Translation
> unavailable"), never an internal reason. Posts are silent by default (no
> notification ping) — set `BAYAAN_TELEGRAM__DISABLE_NOTIFICATION=false` if you
> want the channel to ping. If Telegram is unreachable, captions keep working and
> the failures are counted in `/api/v1/metrics`.

### Let each worshipper choose their languages (optional, 3 minutes)

The channel above sends **every** language to everyone. If you want worshippers
to choose their own, switch on **subscriptions**: they open your bot, tap the
languages they want, and the bot sends them only those — plus the spoken Arabic
if they ask for it. Off by default.

1. **Add one line to `backend\.env`** (same bot as above):

   ```
   BAYAAN_TELEGRAM__SUBSCRIPTIONS_ENABLED=true
   ```

2. **Restart the brain** (Window A) so the setting loads.
3. **Tell the congregation:** find your bot in Telegram, press **Start**, tap the
   languages they want, then **Done ✓**. They can change the choice any time.

| What a worshipper sends | What happens |
|---|---|
| `/start` (or any message) | The bot shows the language picker for your configured languages. |
| Tapping a language | Switches it on (✅) or off (▫️) — for that worshipper only. |
| `Done ✓` | Saves the choice and confirms it in a message. |
| `/stop` | Stops their captions (the choice is remembered if they come back). |
| `/help` | A one-line reminder of the commands. |

> **One poller per bot.** The bot reads its own messages, so do not run a second
> tool that polls the same bot token. Each worshipper receives **one message per
> caption line**; the subscriber count is reported in
> `GET /api/v1/diagnostics/system-summary`. As with the channel, a line the
> safety gate held back travels as the same public "Translation unavailable"
> text — never an internal reason.

## 5. Glossary — the "holy words dictionary" (3 minutes, important!)

Some Arabic religious words must **always** translate the same way (e.g. الصلاة → prayer, never "worship" or "ritual"). The glossary enforces this.

1. In the **📖 Khutbah Studio** tab, find the **📿 Sacred Islamic Glossary** section.
2. Click **Add term**. Type the Arabic word (e.g. `الصلاة`), then its fixed translations: English `prayer`, Italian `preghiera`. Click Save.
3. The new term appears as **Pending**. Get it **Approved** (click Approve) — only approved glossary terms are enforced while the sermon is live.

When a prepared sermon segment contains an approved glossary word, the review panel highlights it ("glossary hit") and the translation is expected to use exactly the approved word. Approved terms are versioned — every published translation records which glossary version it was reviewed against, so nothing changes underneath you later.

## 5b. Adding more languages (5 minutes, no code)

BAYAAN ships with **Italiano + English**. You can add any language from the
curated catalog — no code, no restart-of-everything, and every screen follows
your choice (room page buttons, the diagnostics test, the Telegram mirror, the
`.srt` export, and what the translator actually translates).

The supported list is: `it en fr ur id bn fa ps tr sw de es` →
Italian, English, French, Urdu, Indonesian, Bengali, Persian, Pashto, Turkish,
Swahili, German, Spanish.

**Step 1 — enable the languages (the "list he chooses from")**

1. Open the **Control Panel** (`Start Bayaan (Control Panel).bat`, then
   `http://127.0.0.1:8765/`).
2. Go to the **Languages** group → `BAYAAN_LANGUAGES__TARGET_LANGUAGES`.
3. Tick the languages you want (e.g. Italiano, English, اردو, Türkçe). Ticking is
   the whole interface — you never type codes by hand, and a language that isn't
   in the catalog simply isn't offered.
4. Click **Save**, then **Restart backend**. On startup BAYAAN checks the list: a
   code it does not support is refused *with the supported codes printed*, so a
   typo can never silently produce a room nobody can read.

**Step 2 — narrow it per room (optional)**

On the **Live** tab, the row above **Start Room** lists the languages you just
enabled, all ticked. Untick the ones you don't need for this sermon, then click
**Start Room**. That room now translates *only* those languages — less waiting,
less provider cost — and only those buttons appear on the worshippers' phones.
The next room starts from your full configured list again.

**Step 3 — test one line before the khutbah (10 seconds)**

**Diagnostics** tab → *AI Providers & Health* → the **Target** buttons now show
one button per configured language. Pick e.g. `اردو (ur)`, click **Run Test**,
and you see the provider, the model and the latency for that language. (Before,
anything except Italiano/English returned a `422` error — that is fixed.)

**Step 4 — see WHY a line was held back (the safety card)**

On the same **Diagnostics** tab there is a card called **Safety Holds — why a
line was held back** (with timestamps for each entry). When the room shows the gray *"Translation unavailable"*
text (or holds spoken audio via `TTS_BLOCK`), this card tells you the reason BAYAAN recorded for that line — for example
`asr_confidence below 0.6` (the microphone did not hear the imam clearly) or a
validator code (a number, negation or Quran check failed). Worshippers never see
these reasons; only you do, in the dashboard. Nothing about the safety rules was
relaxed to make this work — the card just opens the black box for the operator.

**What about spoken audio for the new language?**

Text captions work for every language immediately. With **`BAYAAN_PROVIDERS__TTS=edge_tts`**
(primary), **all 12 target languages** synthesize online neural speech automatically. Offline fallback supports
`it`/`en`/`fr`/`es` via **Kokoro ONNX** and `ar`/`it`/`en` via **Piper** — any offline language without a local
voice keeps rendering full text captions (`speak=false`).

> **Safety is unchanged:** adding languages never loosens a safety rule. An
> unverified Quran line still shows *"Translation unavailable"* instead of a
> machine translation, in every language (§78/§134).

## 5c. The Quran store — sacred text is never machine-translated (5 minutes, once)

BAYAAN never machine-translates the Quran. When the imam recites an ayah, the
text is looked up in an **approved Quran store** inside the database, and the
translation that comes from that store is shown — in every language you enabled.
If BAYAAN cannot verify the line against the store, the room shows *"Translation
unavailable"* instead of a guess (§78/§134/§206).

The store ships **empty**. Seeding it is a one-time job, done once in the
PowerShell window (Window A, or the Control Panel's terminal):

```powershell
cd "D:\bayaan-real-time-khutbah-translation-stt-tts\backend"
python -m tools.load_quran_tanzil --root .. --dry-run   # check the files, no writes
python -m tools.load_quran_tanzil --root ..             # load (NOT reachable live yet)
python -m tools.load_quran_tanzil --root .. --approve    # load + reachable live
```

| Step | What it does |
|---|---|
| `--dry-run` | Parses the 13 files and reports `6236 ayat, 6236 with all 12 translations`. No database writes. |
| (no flag) | Writes the ayat and their translations. They exist but are **not** reachable live yet. |
| `--approve` | Your governance decision (§180): marks the verses approved so a recited ayah may use them. Recorded in the audit log. |

Safe to run again at any time — rows are updated in place (`0 new, 6236 updated`),
never duplicated.

### Where the Quran text comes from

These files sit in the BAYAAN folder; all come from [Tanzil](https://tanzil.net):

| File | Language | Translation |
|---|---|---|
| `quran-simple.sql` | العربية (source) | Tanzil Quran Text 1.1 |
| `en.sahih.sql` | English | Saheeh International |
| `it.piccardo.sql` | Italiano | Hamza Roberto Piccardo |
| `fr.hamidullah.sql` | Français | Muhammad Hamidullah |
| `ur.jalandhry.sql` | اردو | Fateh Muhammad Jalandhry |
| `id.indonesian.sql` | Bahasa Indonesia | Indonesian Ministry of Religious Affairs |
| `bn.bengali.sql` | বাংলা | Muhiuddin Khan |
| `fa.ghomshei.sql` | فارسی | Mahdi Elahi Ghomshei |
| `ps.abdulwali.sql` | پښتو | Abdulwali Khan |
| `tr.diyanet.sql` | Türkçe | Diyanet İşleri |
| `sw.barwani.sql` | Kiswahili | Ali Muhsin Al-Barwani |
| `de.bubenheim.sql` | Deutsch | Bubenheim & Elyas |
| `es.cortes.sql` | Español | Julio Cortés |

> **Licence (please keep this credit):** Tanzil's translations are for
> **non-commercial** use, the text must stay exactly as published, and because
> BAYAAN uses more than three of them we link back to
> <https://tanzil.net/trans/> so readers can find the latest updates. The same
> credit is stored on every verse row, so you can always see which edition and
> licence a line came from.

**Prefer a different translation for a language?** Download the edition you want
from <https://tanzil.net/trans/> as SQL, name the file as in the table above, and
re-run the loader with `--approve`. One language, one file.

### What to expect in the room

- A **whole ayah**, recited plainly, is verified — every enabled language shows its stored translation.
- A **part of an ayah** (or Quran mixed with ordinary speech in one breath) cannot be verified as a whole, so that line shows *"Translation unavailable"*. This is deliberate: showing a whole ayah's translation when only part was recited would put words in the imam's mouth. The **Safety Holds** card on the Diagnostics tab tells you the reason.
- A language with **no** approved translation in the store falls back to *"Translation unavailable"* for Quran lines — never to machine translation.
- **Basmala note:** Tanzil's Arabic carries the Basmala at the start of the first ayah of most surahs. An imam reciting that ayah *without* the Basmala is not an exact match and also shows *"Translation unavailable"* — the safe default.

### Checking the store yourself

SQLite (the default): open `backend\bayaan_dev.db` with **DB Browser for SQLite**
(free) and look at `scripture_verses` — `6236` rows, `approved` ticked, and
`translations_json` holding one entry per language. With PostgreSQL:
`docker compose exec db psql -U bayaan -d bayaan -c "select count(*), count(*) filter (where approved) from scripture_verses where kind='QURAN';"` → `6236 | 6236`.

### If you run a bigger mosque (optional)

The default database is a single SQLite file (`backend\bayaan_dev.db`) — right for
one PC. For a larger pilot you can point BAYAAN at PostgreSQL instead: one setting
(`BAYAAN_DATABASE__URL`) plus `docker compose up -d db`. The template lives in
`backend\.env.example`, the service in `docker-compose.yml`. **Back up the
database file** (or run `pg_dump`) regularly — it holds your sermons, glossary,
approved scripture and audit log. Note that sermon uploads accept
`txt/md/docx/pdf` only; a `.sql` or `.xml` download is rejected on purpose.


## 6. Where to click — cheat-sheet for the cockpit

The one-page cockpit has four tabs. A quick map:

| You want to... | Go to |
|---|---|
| Start a room, go live, sell test lines, watch the live feed, add a video/camera feed | 🎙️ **Live Broadcast Cockpit** |
| Add a language (Urdu, Turkish, Swahili...) or narrow a room's languages | **Control Panel → Languages** (tick list) + the language row above **Start Room** |
| Upload sermons, review segments, approve drafts, manage glossary | 📖 **Khutbah Studio** |
| See health, providers, latency, run a translation test | **Diagnostics** |
| Browse + approve Quran/Hadith scripture references | **Scripture** |
| Open the projector screen | 📽️ **Projector Mode** button (top right) |

**Khutbah Studio (sermon panel) cheat-sheet:**

| What you see | What it means |
|---|---|
| Sermon list (left) | All uploaded sermons. Click one to open it. The **✕** button deletes an unpublished sermon (asks first; a published one is frozen and cannot be deleted — §41). |
| Segments (#1, #2...) | The sermon cut into small numbered pieces. |
| `GENERAL / QURAN / HADITH` badge | What kind of text this piece is. Quran pieces are extra strict. |
| Draft (English / Italiano) | The proposed translation for that piece + language. |
| `Approved / Unapproved` badge | Green = a human said "this is correct". Red = not yet. |
| `provider / model · gv g1` small print | Who wrote the draft + which glossary version. Proof, not decoration. |
| Glossary hits | "This piece contains a holy word from the dictionary — check it." |
| ⚠ warnings | The safety engine saying *why* it worries (number changed, negation flipped, unverified verse...). Each warning has a code + sentence. |
| Edit / Save (§169) | Fix the text. Old text is kept as `previously:`. |
| Approve | "I, the reviewer, stand behind this translation." |
| Approve all drafts | Approve every draft on this version at once (§96). |
| Generate drafts | "Write first translations for all pieces." Safe to click again — it only fills gaps, never duplicates. |
| DRAFT → REVIEW → APPROVED → PUBLISHED | The life stages. Only PUBLISHED pieces are used live. PUBLISHED = frozen forever. |
| Refresh | Re-read from the backend. Click it if the screen looks stale. |

**Room page (`/r/YOUR_CODE`) — the worshipper's phone:**

| What you see | What it means |
|---|---|
| LIVE (green) / IDLE (gray) | Is the sermon happening right now? |
| `connecting / open / closed` | Is my phone connected? `open` = good. |
| Italiano / English buttons | One button per language **this room** broadcasts — tap to switch. Your choice is remembered. A room started with Urdu shows an **اردو** button here. |
| العربية checkbox | Also show the original Arabic under each line. |
| Video box (when the operator enabled it) | The live feed, once the operator turns it on for the room. |
| Big current line | The newest caption. |
| History list | Older captions (last 30). Scroll up to re-read. |
| 🔊 Audio on / 🔇 Audio off | Spoken translation. Off by default; tap to allow. Only plays lines that passed the strict audio safety gate. |
| Room unavailable | Wrong code or room closed. Check the QR and try again. |
| Fallback message (gray text) | "The safe translation is not available right now." This is BAYAAN protecting you from a wrong line — not an error to fix by tapping. |

## 7. Safety rules you must know (read once — 2 minutes)

BAYAAN is strict on purpose. These are not bugs; they are the product:

1. **Quran verses are never machine-translated.** A Quran line is shown only if it matches an **approved** verse in the scripture library — word-for-word. Anything else is **BLOCKED** and the audience sees the safe fallback. No exceptions.
2. **Hadith is shown without attribution unless approved.** An approved hadith shows its approved translation. Anything else becomes a general teaching with **no** "the Prophet said" wording. BAYAAN never invents religious attribution.
3. **Numbers, negations, and names are checked every time.** "3 days" vs "7 days", "allowed" vs "forbidden", "Zayd" vs "Amr" — any change BLOCKS the line. The reviewer must fix and re-approve it.
4. **Low confidence = silence, not guessing.** If the computer is unsure, it shows the fallback message instead of a risky translation (spec rule: never auto-broadcast unsure output).
5. **Spoken audio is doubly locked.** Text captions are the main product. Audio (TTS) is OFF by default and only speaks lines that pass an extra-strict gate twice — plus it never plays old lines late (stale audio is dropped, not played).
6. **Published sermons are frozen.** PUBLISHED content cannot be edited — error `409` means the lock is working.
7. **The mosque speakers are never touched.** BAYAAN only adds captions/phones (and optionally the projector video). The original Arabic PA stays exactly as it is.
8. **The operator console is guarded.** Every operator action now needs the login (Section 2 Step 4). Wrong passwords are rate-limited, and minutes before an event you should test that your login works so you are never locked out.

## 8. Fix-it table — when something looks wrong

| Problem | What it usually means | What to do (in order) |
|---|---|---|
| `/health` won't open | Backend not running | Start Window A; visit `http://127.0.0.1:8000/health` |
| `/health` shows `"status":"degraded"` | A provider chain failed over (by design) | Open the **Diagnostics** tab (login first) and read the reason; the room still shows fallback, never fake text |
| Dashboard shows the login page even though "I logged in" | Login expired (tokens last 24h) | Sign in again — normal |
| `401` on `/api/v1/...` | Missed the login / token expired | Sign in on `http://localhost:5173/` first; the dashboard sends your token automatically |
| "Sermon upload rejected 422" | Image-only PDF or unreadable file | Use a text `.txt` / `.docx` / real-text PDF instead |
| Publish blocked / `409` | Trying to edit a PUBLISHED version | Correct — create a new version instead; published content is immutable |
| `Room unavailable` on phone | Wrong code / room closed / backend down | Check the code letter-by-letter; confirm Window A is running; re-scan QR |
| Phone can't open the room at all | QR points at `127.0.0.1` (PC-only) | Set `BAYAAN_PUBLIC_BASE_URL` to your LAN address, bind servers with `--host 0.0.0.0` / `npm run dev -- --host`, start a fresh room (see "same Wi-Fi" above) |
| No captions on the room page | No audio is being fed to the session | On the **Live Broadcast Cockpit** (room LIVE) click **Send test line** — a translated caption appears. For real audio, wire the mixer/mic path |
| Generate drafts fails | MT provider chain is down (cloud key missing, or Ollama not running) | The console shows the exact reason. Fix it (start Ollama / set the key) and click **Generate drafts** again — retry is safe |
| A language I enabled is missing (no button, or `422 unknown target language(s)`) | The backend was not restarted after saving, **or** the room was started with a narrower language set | Restart the backend so it reloads `BAYAAN_LANGUAGES__TARGET_LANGUAGES`; then check the language buttons above **Start Room** on the **Live** tab — a room only broadcasts what was ticked when it was started. Start a new room to change it |
| Translation test says `not configured on this server` | You tested a language that is not in your configured list | Enable it in the Control Panel → **Languages** (tick list) and restart the backend — the message names the configured targets |
| Video feed shows "🎬 unavailable + Retry" | The feed URL can't be reached from the server's network | Confirm the stream is reachable *from the PC* (not just your phone); check the address/kind; click Retry |
| Video feed plays on nothing / black box | Wrong kind chosen for that URL | Re-pick the kind on the Live tab (e.g. an `.m3u8` link must be HLS, not MP4) and Save |
| Camera turns on then **closes after ~1 second** | The camera button was pressed while the room was not **LIVE** — the server refuses to relay a non-live session, and the old UI only said "closed" | Fixed: the button stays disabled until the room is LIVE, and the dashboard asks the server *first* (`/camera/ready`). If it refuses you get the exact reason (e.g. *"The room must be LIVE … Click Go LIVE first"*) and the webcam is never switched on. If it closes mid-sermon, read the toast — it names the cause (frames rejected → camera in use by another app; relay disabled → `BAYAAN_CAMERA__CAPTURE_ENABLED`) |
| "Start PC Camera" does nothing | Not a secure context or no LIVE session | Use `http://localhost:5173` (or https); start the room and go live first |
| Camera shows feed on the PC but not the projector | Feed was never saved as the camera kind | Starting the camera now saves it automatically; if you stopped it, click **Start PC Camera** again (one click re-arms the feed) |
| No audio / "🔇 Audio off (server)" | Server TTS is locked (§201) | Set `BAYAAN_SAFETY__TTS_ENABLED=true` (+ `BAYAAN_PROVIDERS__TTS=edge_tts`, `TTS_FALLBACK=kokoro`, `TTS_SECONDARY_FALLBACK=piper`, `TTS__REQUIRE_TRANSLATION_CONFIDENCE=false`) in `backend\.env` and **restart the backend** |
| Audio on, but phones stay silent | Backend not restarted after saving `.env`, phone audio toggle not tapped, or an `ok` line failed TTS gating (`TTS_BLOCK`) | Restart uvicorn; on each phone tap **🔊 Audio on**; select a target language; check **Safety Holds** & `/api/v1/preflight` (`tts_engine`) |
| Captions stuck on `connecting` | Phone Wi-Fi / backend down | Same Wi-Fi as PC? Window A running? Reload the page |
| `(.venv)` missing in Window A | Forgot to activate | Run `.\venv\Scripts\Activate.ps1` before starting uvicorn |
| After **End Broadcast** there is no button to start the next room | Old build (fixed): the closed room stayed in the cockpit with status ENDED, which matched none of the buttons (Start / Go LIVE / End) | Update + reload the dashboard: closing a room now returns the cockpit to **IDLE** immediately (message *"Room … closed. You can start a new room now."*) and **Start New Live Room** is clickable again — no page refresh |
| Control Panel: typing in a setting does nothing / the value jumps back | Old panel build (fixed): every keystroke re-rendered the list and stole the focus, so only the first character ever registered | Restart the Control Panel, then type normally — the row is highlighted, the **Save** bar appears, and **Save** writes `backend\.env` (restart the servers afterwards to apply) |
| `npm install` errors about a "peer dependency" | Expected with Vite 8 | Use `npm install --legacy-peer-deps` (Section 2 Step 3) |

Still stuck? Copy the **last 20 lines** of the red text in the blue window and show them to whoever set up the PC — that text is the clue.

## 9. Friday checklist for the operator (print this)

**Thursday — prepare:**

- [ ] Sermon file received from the imam.
- [ ] Uploaded in **Khutbah Studio**, segments look correct.
- [ ] Drafts generated, every draft reviewed.
- [ ] Glossary terms added + approved (holy words fixed).
- [ ] Version moved DRAFT → REVIEW → APPROVED → PUBLISHED. Locked. 🔒
- [ ] Room created, QR printed / ready for projector.
- [ ] Test join from your own phone: language buttons work, العربية toggle works.
- [ ] (Optional) Video feed URL tested, and/or the PC camera tested in the Live tab.

**Friday — 30 minutes before:**

- [ ] Operator PC on, plugged into power (not battery).
- [ ] Window A (backend) started — `/health` says `ok` and `database: ok`.
- [ ] Window B (frontend) started — sign in at `http://localhost:5173/` and confirm the cockpit loads.
- [ ] **Diagnostics** tab looks normal (preflight-style checks green; login confirmed).
- [ ] Session status → READY, then → **LIVE** when the imam starts.
- [ ] QR visible. One volunteer confirms captions appear on their phone.
- [ ] (If using video) the feed/camera shows on the projector screen.

**During:**

- [ ] Watch the room page, not the code windows.
- [ ] If captions show fallback (gray) — normal protection, do nothing.
- [ ] If phones show `connecting` — check Wi-Fi, don't restart the backend mid-sermon unless told to.

**After:**

- [ ] Session → ENDED. Rooms deactivated. Stop the camera (if running) so the webcam light turns off.
- [ ] Stop Window A + B (Ctrl+C). Note any wrong lines for next week's glossary.

## 10. Where to go next (when you're comfortable)

- `README.md` — the short technical summary (for IT people).
- `docs/adr/` — why each big decision was made (0001–0018).
- Want proof the safety works? In Window A (activated): `python -m pytest -q` → **`1010 passed`**.

---

*Guide version: BAYAAN v0.1.2 (SileroVAD v6 + OpenRouter ASR, concurrent 3-tier neural TTS `edge_tts` → `kokoro` → `piper`, low-latency WebSocket camera `<canvas>`, prepared sermons & sacred-text governance, Telegram mirror/subscriptions).*
