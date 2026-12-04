# BAYAAN Architecture Overview

BAYAAN is a real-time Arabic Friday khutbah (sermon) transcription, safety-gated multi-language translation (12 languages), live caption broadcast, and optional text-to-speech platform engineered for mosque deployments on Windows LAN hardware.

---

## 1. End-to-End Real-Time Data Flow

```mermaid
flowchart LR
    subgraph OperatorBrowser["Operator Browser (Zero Root Re-renders on Audio)"]
        Worklet["AudioWorklet\n40ms (640 samples)\nTransferable ArrayBuffer"] -->|"25 frames/s WS\n+ 4s Reconnect Ring"| IngestWS["WS /ws/sessions/{id}/ingest"]
        Worklet -->|"rAF ~15Hz"| LeafVU["Isolated Leaf\nLiveAudioStrip"]
    end

    subgraph FastAPIBackend["FastAPI Backend (Zero Per-Language DB Sessions)"]
        IngestWS -->|"O(1) offset slice"| VAD["SileroVAD v6 / EnergyVAD +\nDeque Coalesce (appendleft)"]
        VAD -->|"Pooled httpx"| ASR["ASR Failover + Quality Gate\n(OpenRouter / Whisper / Local)"]
        ASR --> PreFetch["1x Utterance Pre-Fetch (Single DB Session)\n- Sacred-Text Check (ALL ContentTypes)\n- Cached Glossary & Sermon Drafts\n- Persist LiveSegment + Commit"]
        PreFetch -->|"lines Queue(8)"| FanOut["Parallel Individual MT Fan-Out\n(Pooled HTTP/2 Keep-Alive, ZERO DB Sessions)"]
        FanOut -->|"FIRST_COMPLETED +\n250ms Trailing Flush"| Partials["Progressive Partial Captions\n(1x JSON Encode WS Broadcast)"]
        FanOut --> GateCommit["Per-Lang R4 Validators & Safety Gate\n-> 1x Atomic DB Commit (Targets + Audits)"]
    end

    GateCommit --> Broker["RoomBroker\n(Pre-serialized WS Broadcast)"]
    GateCommit --> TTS["Concurrent Per-Lang 3-Tier TTS\n(EdgeTTS -> Kokoro ONNX -> Warm Piper)"]
    GateCommit --> TG["Dual-Queue Telegram\n(Mirror Priority + Pooled httpx)"]
```

---

## 2. Backend Layers (`backend/bayaan_server/`)

Strict dependency direction: **`domain` → `db` → `providers` + `pipeline` + `ops` → `api`**.

| Layer | Responsibility | Key Modules |
|---|---|---|
| **Domain** | Pure contracts, enums, language catalog (12 targets), safety scoring, TTS gate | `domain/models.py`, `domain/safety.py`, `domain/tts.py`, `domain/languages.py` |
| **Database** | SQLAlchemy 2.0 async ORM + repositories; SQLite WAL (`synchronous=NORMAL`, `temp_store=MEMORY`, `foreign_keys=ON`) + PostgreSQL-portable DDL | `db/engine.py`, `db/orm.py`, `db/repository.py` |
| **Providers** | External I/O adapters behind typed protocols, shared event-loop-scoped pooled `httpx.AsyncClient` (`providers/_http.py`), circuit-breaker failover with language-skip delegation (`providers/failover.py`), 3-tier TTS (`edge_tts` → `kokoro` ONNX → warm persistent `piper`) | `providers/edge_tts.py`, `providers/kokoro_tts.py`, `providers/piper.py`, `providers/openrouter.py`, `providers/whisper.py`, `providers/whisper_local.py`, `providers/ollama_cloud.py`, `providers/ollama.py`, `providers/libre.py` |
| **Pipeline** | `SileroVAD` v6 / adaptive `EnergyVAD`, calibrated ASR confidence & prompt-echo filtering, `raw_arabic` hamza display preservation, Arabic normalization & discourse segmentation, sacred-text matching, concurrent 12-language MT fan-out, R4 validators (+6 word slack on short Arabic additions), concurrent per-language TTS worker | `audio/vad.py`, `pipeline/live_pipeline.py`, `pipeline/translation_router.py`, `pipeline/validators.py`, `pipeline/numbers.py`, `pipeline/negation.py`, `pipeline/asr_quality.py`, `pipeline/tts_service.py` |
| **Sermon Studio** | Upload/parse (`txt`/`md`/`docx`/`pdf`), concurrent draft generation with sacred-text store authority and atomic persistence, bulk review panels, immutable publish | `sermon/preparation.py`, `sermon/scripture.py`, `sermon/alignment.py`, `sermon/glossary.py` |
| **Realtime & Media** | Room WebSocket broker (single JSON pre-serialization, parallel room close), `asyncio.Condition`-based PC camera relay over credit/ack-paced binary WS (`/ws/rooms/{code}/camera`) + MJPEG fallback, pooled SSRF-checked media proxy, dual-queue Telegram mirror + subscriber bot | `ws/broker.py`, `camera/relay.py`, `api/routes/camera_ws.py`, `notify/telegram.py`, `notify/telegram_bot.py` |
| **API & Ops** | FastAPI routes, pure ASGI `SecurityHeadersMiddleware`, operator bearer/Basic auth + room-scoped visitor tokens, heartbeat watchdog, session hygiene, Control Panel | `api/app.py`, `api/middleware.py`, `ops/watchdog.py`, `services/session_hygiene.py`, `tools/control_panel.py` |

---

## 3. Sacred-Text & Safety Guarantees

1. **Approved Scripture Store Authority:** Every live utterance — regardless of classified `ContentType` (`QURAN`, `HADITH`, `DUA`, or `GENERAL`) — and every prepared sermon segment is checked against the approved Tanzil Quran store (`6,236` ayat × `12` languages) *before* machine translation can ever run. Unverified or partial Quranic recitations are held back (`BLOCK` → public fallback); they are never machine-translated.
2. **12-Language Deterministic Validators (`R4`):** Both negation polarity (`pipeline/negation.py`) and numeral preservation (`pipeline/numbers.py`) enforce full catalog parity across all 12 supported target languages (`it en fr ur id bn fa ps tr sw de es`), folding Arabic-Indic (`٠-٩`), Extended Arabic/Urdu/Persian (`۰-۹`), and Bengali (`০-৯`) digits while separating critical omissions from idiomatic single-word ambiguity.
3. **Honest Absence (`None` ≠ `0.0`):** Providers that do not report confidence leave `confidence=None`; scores are never fabricated.
4. **Post-Gate Persistence & Strict TTS Gate:** Only post-gate caption targets are written durably (`CaptionTargetRepository.add_many`, idempotent per `(session, sequence, lang)`), and TTS requires an additional stricter gate (`domain/tts.py`, evaluated at enqueue and again at dequeue with staleness drop).

---

## 4. Concurrency, Resource Bounds & Performance

- **Zero Per-Language DB Sessions:** `LiveIngestService._build_caption_event` pre-fetches the session's languages, cached approved scripture matcher, cached glossary, and published prepared drafts once per utterance on the caller's session. Concurrent per-language tasks perform pure async HTTP + CPU validation and commit targets + audit rows in one atomic transaction at the end (`2` DB sessions per utterance total).
- **Provider-Aware Concurrency & Progressive Delivery:** `BAYAAN_LIVE_TRANSCRIPT__TRANSLATION_CONCURRENCY=0` (default) auto-selects `6` parallel workers for cloud providers (`openrouter`, `ollama_cloud`), `2` for local providers (`ollama`, `libre`), and `1` for `mock`. Completed languages stream via `asyncio.FIRST_COMPLETED` with a `250 ms` trailing-edge flush timer.
- **3-Tier Concurrent Neural TTS & Ordered MP3 Playback:** `TtsService` dispatches distinct target languages concurrently (`Semaphore(4)`) with strict FIFO chaining per `(room_id, language)` across `edge_tts` (online neural `audio/mpeg` 24 kHz) → `kokoro` (offline `kokoro-onnx` INT8) → warm persistent `piper.exe --json-input --quiet` (offline CPU fallback). Language-unsupported responses (`ProviderLanguageUnsupportedError`, e.g., Arabic on Kokoro) fall through to Piper without opening Kokoro's circuit breaker. Client `AudioPlayer` decodes `audio/mpeg` via an arrival-ordered `decodeChain`, cancels `speechSynthesis` races when server TTS is active, and `flush()`es immediately on mute/language change.
- **Low-Latency PC Camera & Watchdog Hygiene:** `CameraRelayClient` captures via `OffscreenCanvas` @ 15 fps (`96 KB` backpressure), and viewers stream over credit/ack-paced `/ws/rooms/{code}/camera` into a `createImageBitmap` `<canvas>` (`CameraCanvas`) with automatic MJPEG fallback. `LiveIngestService.__init__` initializes `bayaan_audio_frames_total = 0.0` so `WatchdogService` never false-degrades idle/Demo-Line sessions into `ARABIC_ONLY`.
- **Event-Driven Background Workers:** Both `TtsService` and `TelegramNotifier` sleep on `asyncio.Event` (`0` idle wakeups/sec), and `TelegramNotifier` isolates high-priority channel mirror traffic from worshipper DM fan-out.
- **Frontend Capture & Bundle Isolation:** `PcmCaptureProcessor` batches `640` samples (`40 ms`, `25` WS frames/sec) using transferable `ArrayBuffer`s with a 4-second reconnect PCM ring buffer and selectable `"clean"` (`autoGainControl: false`) vs `"filtered"` mic profile; audio level metering renders inside an `rAF`-throttled `<LiveAudioStrip />` leaf (`0` root `Dashboard` re-renders/sec); `main.tsx` lazy-loads `Dashboard`, `ProjectorView`, and `LoginPage` so mobile worshippers (`/r/:code`) download a minimal initial bundle.

---

## 5. Verification & Benchmarking

- **Backend tests (hermetic — auto-isolates from `backend/bayaan_dev.db`):**
  ```powershell
  cd backend
  .\.venv\Scripts\python.exe -m pytest -q
  .\.venv\Scripts\python.exe -m ruff check bayaan_server tests tools/control_panel.py
  .\.venv\Scripts\python.exe -m mypy
  ```
- **Frontend typecheck, tests & production build:**
  ```powershell
  cd frontend
  npm run typecheck
  npm test
  npm run build
  ```
- **Empirical pipeline & Piper benchmark:**
  ```powershell
  .\backend\.venv\Scripts\python.exe scripts\bench_live_pipeline.py
  ```
- **Architectural Decision Records:** See [`docs/adr/`](adr/) for individual ADRs, [`docs/DATABASE.md`](DATABASE.md) for database operations, [`docs/HTTPS_AND_MICROPHONE.md`](HTTPS_AND_MICROPHONE.md) for LAN TLS setup, and [`docs/TRANSLATION_PROVIDERS.md`](TRANSLATION_PROVIDERS.md) for provider tuning.
