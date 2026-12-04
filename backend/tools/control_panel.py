"""Bayaan Control Panel — edit backend/.env in a browser and run the servers.

Same UI style as the Bayaan frontend (dark dashboard tokens from
frontend/src/styles.css) but built with Python's standard library only so it
works before any packaging step:

    python backend/tools/control_panel.py

Then open http://127.0.0.1:8765/ . The panel:

  * lists every setting from ``bayaan_server.config`` with a description,
  * saves changes back into ``backend/.env`` preserving comments/order,
  * starts/stops the backend (uvicorn) and frontend (Vite dev server),
  * checks real readiness (``/health`` and the frontend port) and surfaces
    startup failures for both in the Logs tab,
  * is bound to 127.0.0.1 (localhost) only and never exposes secrets in the
    HTTP API (secret fields are shown as "set"/"empty", never their value).

Allowed LAN reachability of Bayaan itself is an opt-in toggle (default OFF);
the panel always stays on 127.0.0.1.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Fixed paths (this file lives in backend/tools/)
# ---------------------------------------------------------------------------

BACKEND_DIR = Path(__file__).resolve().parents[1]  # <repo>/backend
PROJECT_ROOT = BACKEND_DIR.parent                   # <repo>
FRONTEND_DIR = PROJECT_ROOT / "frontend"            # <repo>/frontend
ENV_FILE = BACKEND_DIR / ".env"
PANEL_STATE_FILE = BACKEND_DIR / ".control_panel_state.json"

BACKEND_PORT = 8000
# ADR-0026: with BAYAAN_TLS__ENABLED=true the app itself listens here over TLS
# and BACKEND_PORT only redirects to it (so old QR codes keep working).
TLS_HTTPS_PORT = 8443
FRONTEND_PORT = 5173
PANEL_PORT = 8765
DEFAULT_HOST = "127.0.0.1"


def _env_settings() -> dict[str, str]:
    """backend/.env as plain strings.

    Deliberately not ``bayaan_server.config``: the panel must start (and explain
    itself) even when the backend's own dependencies or settings are broken.
    """
    values: dict[str, str] = {}
    try:
        text = ENV_FILE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return values
    for line in text.splitlines():
        kind, key, value, _commented = parse_env_line(line)
        if kind == "assign" and key and value is not None:
            values[key] = value.strip().strip('"').strip("'")
    return values


def tls_enabled() -> bool:
    return _env_settings().get("BAYAAN_TLS__ENABLED", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def backend_port() -> int:
    """The port the backend actually listens on for this .env."""
    if not tls_enabled():
        return BACKEND_PORT
    raw = _env_settings().get("BAYAAN_TLS__HTTPS_PORT", "")
    try:
        return int(raw) if raw else TLS_HTTPS_PORT
    except ValueError:
        return TLS_HTTPS_PORT


def backend_base_url() -> str:
    scheme = "https" if tls_enabled() else "http"
    return f"{scheme}://{DEFAULT_HOST}:{backend_port()}"


def backend_health_url() -> str:
    return f"{backend_base_url()}/health"

BACKEND_READY_TIMEOUT_S = 60
FRONTEND_READY_TIMEOUT_S = 120
MAX_LOG_LINES = 800

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

# ---------------------------------------------------------------------------
# Runtime detection
# ---------------------------------------------------------------------------


def resolve_python() -> str | None:
    """Pick a Python that has the backend deps (project venvs first, else PATH)."""
    candidates = [
        BACKEND_DIR / ".venv" / "Scripts" / "python.exe",
        PROJECT_ROOT / ".venv" / "Scripts" / "python.exe",
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return shutil.which("python") or shutil.which("python3")


def detect_backend_deps(python: str | None) -> str | None:
    """Return None when the chosen Python can run the backend, else a message."""
    if not python:
        return (
            "Python was not found. Install Python 3.11+ from "
            "https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), "
            "then run this file again."
        )
    probe = "import uvicorn, fastapi, pydantic_settings, bayaan_server; print('ok')"
    try:
        result = subprocess.run(
            [python, "-c", probe],
            capture_output=True,
            timeout=30,
            cwd=str(BACKEND_DIR),
            text=True,
        )
        if result.returncode == 0:
            return None
        tail = (result.stderr or result.stdout or "").strip().splitlines()
        detail = tail[-1] if tail else "unknown error"
    except Exception as exc:  # noqa: BLE001
        detail = str(exc)
    return (
        "The backend Python could not import its dependencies.\n\n"
        f"Python: {python}\nProblem: {detail}\n\n"
        "Fix: open a terminal in the backend folder and run:\n"
        "  python -m venv .venv\n"
        "  .\\.venv\\Scripts\\python -m pip install -e \".[all]\"\n"
    )


def resolve_node() -> str | None:
    return shutil.which("node")
# ---------------------------------------------------------------------------
# Option enumeration — introspect the pydantic Settings model so the list of
# settings can never drift out of sync with config.py.
# ---------------------------------------------------------------------------


def _iter_option_fields():
    """Yield leaf option metadata, mirroring how pydantic-settings builds env
    var names: ``BAYAAN_<GROUP>__<FIELD>``."""
    from pydantic_settings import BaseSettings

    from bayaan_server.config import Settings

    def walk(model, prefix, path):
        for name, field in model.model_fields.items():
            annotation = field.annotation
            if isinstance(annotation, type) and issubclass(annotation, BaseSettings):
                child_prefix = getattr(annotation.model_config, "env_prefix", None)
                if not child_prefix:
                    child_prefix = prefix + name.upper() + "__"
                yield from walk(annotation, child_prefix, path + [name])
                continue
            env_key = prefix + name.upper()
            yield {"env_key": env_key, "name": name, "parent": path, "field": field}

    root_prefix = getattr(Settings.model_config, "env_prefix", None) or "BAYAAN_"
    yield from walk(Settings, root_prefix, [])


def group_for_path(path) -> str:
    if not path:
        return "Core"
    return path[0].replace("_", " ").title()


def _option_type(field):
    """Return ``(kind, choices)`` where kind is bool|int|float|str|select|list."""
    import enum
    from typing import Literal, get_args, get_origin

    annotation = field.annotation
    origin = get_origin(annotation)
    if origin is Literal:
        return "select", list(get_args(annotation))
    if isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        return "select", [m.value for m in annotation]
    if origin is list:
        return "list", None
    if annotation is bool:
        return "bool", None
    if annotation is int:
        return "int", None
    if annotation is float:
        return "float", None
    return "str", None


def _option_default(field):
    """Serialized default value for a field (pydantic default or factory)."""
    from pydantic_core import PydanticUndefined

    raw = field.default
    if raw is PydanticUndefined and field.default_factory is not None:
        try:
            raw = field.default_factory()
        except Exception:  # noqa: BLE001 - best-effort default display
            raw = None
    return raw


def is_secret_key(env_key: str) -> bool:
    upper = env_key.upper()
    if "API_KEY" in upper:
        return True
    if upper.endswith("_PASSWORD") or upper.endswith("_PASS"):
        return True
    if "TOKEN_SECRET" in upper:
        return True
    # A bare *_TOKEN is a credential too (e.g. the Telegram bot token, ADR-0016);
    # it must be shown as "set/empty" in the panel, never echoed. TTL-style keys
    # end in _TTL_HOURS / _TTL_MINUTES and stay visible.
    if upper.endswith("_TOKEN"):
        return True
    return False


def serialize_value(kind: str, raw) -> str:
    """Turn a python default into .env storage text."""
    if kind == "bool":
        return "true" if bool(raw) else "false"
    if kind == "list":
        try:
            return json.dumps(list(raw), ensure_ascii=False)
        except Exception:  # noqa: BLE001
            return ""
    if raw is None:
        return ""
    return str(raw)


TARGET_LANGUAGES_KEY = "BAYAAN_LANGUAGES__TARGET_LANGUAGES"


def language_picker_choices() -> list[dict[str, str]]:
    """Curated target languages for the picker (ADR-0017).

    Imported lazily so this module keeps working without the backend package on
    the path (the panel is stdlib-only by design).
    """
    from bayaan_server.domain.languages import LANGUAGE_CATALOG

    return [
        {"code": entry.code, "label": entry.endonym, "english": entry.english}
        for entry in LANGUAGE_CATALOG
        if entry.code != "ar"  # the source language is never a target (§63)
    ]


def build_options() -> list[dict]:
    """Enumerate every config option with default + description + type."""
    options = []
    for meta in _iter_option_fields():
        field = meta["field"]
        kind, choices = _option_type(field)
        env_key = meta["env_key"]
        default = _option_default(field)
        description = OPTION_DESCRIPTIONS.get(env_key, "")
        if env_key == TARGET_LANGUAGES_KEY:
            # ADR-0017: the admin picks from the curated catalog, so the panel
            # renders a checkbox list (never free-typed codes) and the
            # description spells out what is supported.
            choices = language_picker_choices()
            description = (
                "Languages to translate into. Tick them below - the list is the "
                "curated catalog the server supports: "
                + ", ".join(c["code"] for c in choices)
                + ". A room can be narrowed further when starting it."
            )
        options.append(
            {
                "key": env_key,
                "group": group_for_path(meta["parent"]),
                "name": meta["name"],
                "kind": kind,
                "choices": choices,
                "secret": is_secret_key(env_key),
                "default": serialize_value(kind, default),
                "description": description,
            }
        )
    return options
# ---------------------------------------------------------------------------
# Human-readable descriptions for every setting, keyed by env var name.
# ---------------------------------------------------------------------------

OPTION_DESCRIPTIONS: dict[str, str] = {
    # Core
    "BAYAAN_APP_NAME": "Display name for the server (shown in page titles/logs).",
    "BAYAAN_ENVIRONMENT": "development | staging | production. Set to production for a real event.",
    "BAYAAN_LOG_LEVEL": "How chatty the server logs are. DEBUG is noisiest; ERROR only reports problems.",
    # Languages
    "BAYAAN_LANGUAGES__SOURCE_LANGUAGE": "Language code spoken from the minbar (the source), e.g. ar.",
    "BAYAAN_LANGUAGES__TARGET_LANGUAGES": 'JSON list of languages to translate into, e.g. ["it","en"].',
    # Audio capture
    "BAYAAN_AUDIO__INPUT_DEVICE": "Which PC audio device to capture (default = system default).",
    "BAYAAN_AUDIO__SAMPLE_RATE": "Audio sample rate in Hz (16000 is the speech standard).",
    "BAYAAN_AUDIO__CHANNELS": "Number of audio channels (1 = mono).",
    "BAYAAN_AUDIO__CAPTURE_ENABLED": "Master switch for PC audio input. WAV uploads always work; this enables live mic/system capture.",
    "BAYAAN_AUDIO__CAPTURE_MODE": "server_device = this PC captures its input; browser = the operator's browser streams the mic.",
    "BAYAAN_AUDIO__INGEST_WS_ENABLED": "Allow the operator browser to open the audio ingest WebSocket.",
    # Camera
    "BAYAAN_CAMERA__CAPTURE_ENABLED": "Master switch for the PC camera relay (hides the Start PC Camera button when off).",
    "BAYAAN_CAMERA__WIDTH": "Target webcam capture width in pixels.",
    "BAYAAN_CAMERA__HEIGHT": "Target webcam capture height in pixels.",
    "BAYAAN_CAMERA__FRAMES_PER_SECOND": "Webcam frames captured per second (15 is a good balance).",
    "BAYAAN_CAMERA__JPEG_QUALITY": "JPEG compression quality 0.1-1.0 (higher = bigger frames).",
    "BAYAAN_CAMERA__MAX_FRAME_BYTES": "Reject camera frames larger than this many bytes.",
    "BAYAAN_CAMERA__MAX_VIEWERS_PER_SESSION": "Max concurrent viewers of one camera stream (bounded fan-out).",
    "BAYAAN_CAMERA__MAX_INVALID_FRAMES": "Non-JPEG frames received before the camera WebSocket is closed.",
    "BAYAAN_CAMERA__VIEWER_POLL_INTERVAL_SECONDS": "How often MJPEG viewers wake up if a frame wake is missed.",
    # VAD
    "BAYAAN_VAD__RMS_SPEECH_THRESHOLD": "RMS audio level that counts as speech (lower = more sensitive).",
    "BAYAAN_VAD__SILENCE_MS_TO_CLOSE": "Silence this long closes the current utterance.",
    "BAYAAN_VAD__MIN_UTTERANCE_MS": "Ignore sound blips shorter than this.",
    "BAYAAN_VAD__MAX_UTTERANCE_MS": "Hard cap on one utterance length (lower = lower latency, more cuts).",
    "BAYAAN_VAD__SNAP_WINDOW_MS": "When the cap is hit, cut at the most recent pause within this window instead of mid-word.",
    "BAYAAN_VAD__OVERLAP_MS": "Audio repeated at the start of the next chunk after a capped cut, so the boundary word is complete.",
    "BAYAAN_VAD__PRE_SPEECH_PAD_MS": "Audio kept before speech starts so the first word is not cut off.",
    # Database
    "BAYAAN_DATABASE__URL": "Database connection string. SQLite for a simple local file; Postgres for production.",
    "BAYAAN_DATABASE__ECHO_SQL": "Log every SQL statement (diagnostics only).",
    "BAYAAN_DATABASE__SQLITE_WAL": "SQLite only: use WAL so room reads keep working while a live line is being written.",
    "BAYAAN_DATABASE__SQLITE_BUSY_TIMEOUT_MS": "SQLite only: how long a second writer waits for the database lock before failing.",
    # Providers
    "BAYAAN_PROVIDERS__ASR": "Speech-to-text engine: mock | mock-failing | openrouter | whisper | whisper_local.",
    "BAYAAN_PROVIDERS__TRANSLATION": "Translation engine: mock | mock-failing | libre | ollama | ollama_cloud | openrouter.",
    "BAYAAN_PROVIDERS__TTS": "Text-to-speech engine: mock | disabled | edge_tts | kokoro | piper.",
    "BAYAAN_PROVIDERS__ASR_FALLBACK": "Second-choice ASR engine used if the primary fails (empty = none).",
    "BAYAAN_PROVIDERS__TRANSLATION_FALLBACK": "Second-choice translation engine if the primary fails (empty = none).",
    "BAYAAN_PROVIDERS__TTS_FALLBACK": "Second-choice TTS engine if the primary fails (empty = none).",
    "BAYAAN_PROVIDERS__MOCK_ASR_CONFIDENCE": "Confidence score the mock ASR reports (0.0-1.0).",
    "BAYAAN_PROVIDERS__MOCK_TRANSLATION_CONFIDENCE": "Confidence score the mock translator reports (0.0-1.0).",
    "BAYAAN_PROVIDERS__MOCK_ASR_FAIL_ALWAYS": "Make the mock ASR always fail (for testing failover).",
    "BAYAAN_PROVIDERS__MOCK_TRANSLATION_FAIL_ALWAYS": "Make the mock translator always fail (for testing failover).",
    "BAYAAN_PROVIDERS__MOCK_ASR_TEXT": "Fixed Arabic text the mock ASR returns (test/dev only).",
    "BAYAAN_PROVIDERS__ALLOW_MOCK_IN_PRODUCTION": "Demo only: allow mock ASR/translation in production (preflight otherwise FAILs).",
    "BAYAAN_PROVIDERS__WHISPER_ENDPOINT": "URL of the Whisper-compatible transcription API.",
    "BAYAAN_PROVIDERS__WHISPER_API_KEY": "Secret API key for the Whisper provider.",
    "BAYAAN_PROVIDERS__WHISPER_MODEL": "Whisper model name (e.g. whisper-1).",
    "BAYAAN_PROVIDERS__WHISPER_TIMEOUT_SECONDS": "Seconds to wait for a Whisper response before failing over.",
    "BAYAAN_PROVIDERS__WHISPER_PROMPT": "Optional decode prompt for the cloud Whisper API (empty = built-in Arabic khutbah prompt).",
    "BAYAAN_PROVIDERS__WHISPER_LOCAL_MODEL": "Local faster-whisper model (large-v3-turbo recommended; medium/small for a CPU-only PC).",
    "BAYAAN_PROVIDERS__WHISPER_LOCAL_DEVICE": "Where the local model runs: auto | cpu | cuda.",
    "BAYAAN_PROVIDERS__WHISPER_LOCAL_COMPUTE_TYPE": "Local model precision: default | int8 | int8_float16 | float16 | float32 (int8 is the CPU choice).",
    "BAYAAN_PROVIDERS__WHISPER_LOCAL_BEAM_SIZE": "Beam search width for the local model (higher = slightly better, slower).",
    "BAYAAN_PROVIDERS__WHISPER_LOCAL_CPU_THREADS": "CPU threads for the local model.",
    "BAYAAN_PROVIDERS__WHISPER_LOCAL_VAD_FILTER": "Skip non-speech with Silero VAD before decoding (major hallucination guard; keep on).",
    "BAYAAN_PROVIDERS__WHISPER_LOCAL_PROMPT": "Optional decode prompt for the local model (empty = built-in Arabic khutbah prompt).",
    "BAYAAN_PROVIDERS__WHISPER_LOCAL_TIMEOUT_SECONDS": "Seconds to wait for one local transcription before failing over.",
    # ASR output quality (Phase 1): provider-agnostic hallucination/loop guards.
    "BAYAAN_ASR_QUALITY__ENABLED": "Reject hallucinated, repeated or too-short ASR output instead of broadcasting it.",
    "BAYAAN_ASR_QUALITY__MIN_CONFIDENCE": "Derived ASR confidence below which the transcript is refused rather than shown.",
    "BAYAAN_ASR_QUALITY__EXTRA_HALLUCINATION_PHRASES": "Extra whole-line phrases to treat as hallucination (comma-separated).",
    "BAYAAN_ASR_QUALITY__REPETITION_NGRAM": "Word-run length used to detect a repeated (looping) transcript.",
    "BAYAAN_ASR_QUALITY__REPETITION_MIN_WORDS": "Only check for repetition above this transcript length.",
    "BAYAAN_ASR_QUALITY__REPETITION_MAX_RATIO": "Duplicate n-gram ratio above which the transcript is treated as a loop.",
    "BAYAAN_ASR_QUALITY__TINY_OUTPUT_MS": "Audio this long (ms) with almost no transcript is treated as unreliable (0 disables).",
    "BAYAAN_ASR_QUALITY__TINY_OUTPUT_MAX_WORDS": "Word count that counts as 'almost no transcript' for the rule above.",
    "BAYAAN_PROVIDERS__LIBRE_ENDPOINT": "URL of your LibreTranslate server.",
    "BAYAAN_PROVIDERS__LIBRE_TIMEOUT_SECONDS": "Seconds to wait for LibreTranslate before failing over.",
    "BAYAAN_PROVIDERS__LIBRE_API_KEY": "Optional API key if your LibreTranslate instance requires one.",
    "BAYAAN_PROVIDERS__LIBRE_PROMPT_VERSION": "Prompt style tag sent to LibreTranslate (version marker).",
    "BAYAAN_PROVIDERS__OLLAMA_ENDPOINT": "URL of your local Ollama server.",
    "BAYAAN_PROVIDERS__OLLAMA_MODEL": "Ollama model used for translation (Arabic-strong e.g. aya:8b).",
    "BAYAAN_PROVIDERS__OLLAMA_TIMEOUT_SECONDS": "Seconds to wait for Ollama before failing over.",
    "BAYAAN_PROVIDERS__OLLAMA_TEMPERATURE": "Creativity 0.0-2.0 (lower = more precise).",
    "BAYAAN_PROVIDERS__OLLAMA_PROMPT_VERSION": "Prompt style tag for the local Ollama adapter.",
    "BAYAAN_PROVIDERS__OLLAMA_KEEP_ALIVE": "-1 pins the model in RAM for fast replies; otherwise seconds after use.",
    "BAYAAN_PROVIDERS__OLLAMA_NUM_CTX": "Context window in tokens (2048 is plenty for a khutbah segment).",
    "BAYAAN_PROVIDERS__OLLAMA_NUM_THREAD": "CPU threads for Ollama (0 = auto-detect).",
    "BAYAAN_PROVIDERS__OLLAMA_NUM_BATCH": "Token batch size for Ollama generation.",
    "BAYAAN_PROVIDERS__OLLAMA_CLOUD_ENDPOINT": "Ollama Cloud / hosted-compatible endpoint URL.",
    "BAYAAN_PROVIDERS__OLLAMA_CLOUD_MODEL": "Cloud model tag (e.g. gemma4:31b).",
    "BAYAAN_PROVIDERS__OLLAMA_CLOUD_API_KEY": "Secret key for Ollama Cloud. Sends khutbah text off-box (opt-in only).",
    "BAYAAN_PROVIDERS__OLLAMA_CLOUD_TIMEOUT_SECONDS": "Seconds to wait for Ollama Cloud before failing over.",
    "BAYAAN_PROVIDERS__OLLAMA_CLOUD_PROMPT_VERSION": "Prompt style tag for the cloud adapter.",
    "BAYAAN_PROVIDERS__OLLAMA_CLOUD_TEMPERATURE": "Cloud sampling temperature 0.0-2.0.",
    "BAYAAN_PROVIDERS__OLLAMA_CLOUD_TOP_P": "Cloud nucleus sampling 0.0-1.0.",
    "BAYAAN_PROVIDERS__OLLAMA_CLOUD_TOP_K": "Cloud top-k sampling (64 is typical).",
    "BAYAAN_PROVIDERS__OLLAMA_CLOUD_THINKING": "Keep false to translate directly without chain-of-thought (true enables reasoning, which is slower).",
    "BAYAAN_PROVIDERS__PIPER_EXEC": "Path to the Piper/sherpa CLI executable.",
    "BAYAAN_PROVIDERS__PIPER_VOICE_DIR": "Folder containing the Piper voice (.onnx+json) files.",
    "BAYAAN_PROVIDERS__PIPER_VOICE_AR": "Voice name used for Arabic, e.g. ar_JO-kareem-medium.",
    "BAYAAN_PROVIDERS__PIPER_VOICE_IT": "Voice name used for Italian, e.g. it_IT-paola-medium.",
    "BAYAAN_PROVIDERS__PIPER_VOICE_EN": "Voice name used for English, e.g. en_US-lessac-medium.",
    # Safety
    "BAYAAN_SAFETY__ASR_MIN_CONFIDENCE": "Lowest ASR confidence allowed (below = blocked, not broadcast).",
    "BAYAAN_SAFETY__ALIGNMENT_MIN_CONFIDENCE": "Lowest alignment confidence allowed.",
    "BAYAAN_SAFETY__TRANSLATION_MIN_CONFIDENCE": "Lowest translation confidence allowed.",
    "BAYAAN_SAFETY__TTS_MIN_CONFIDENCE": "Lowest confidence a line needs before it may be spoken aloud.",
    "BAYAAN_SAFETY__OVERALL_MIN_CONFIDENCE": "Composite minimum; below this the output becomes a safe fallback, never broadcast.",
    "BAYAAN_SAFETY__WEIGHTS__ASR": "Weight of the ASR signal in the overall confidence (all four weights sum to 1.0).",
    "BAYAAN_SAFETY__WEIGHTS__ALIGNMENT": "Weight of alignment in the overall confidence.",
    "BAYAAN_SAFETY__WEIGHTS__TRANSLATION": "Weight of translation in the overall confidence.",
    "BAYAAN_SAFETY__WEIGHTS__VALIDATION": "Weight of validation in the overall confidence.",
    "BAYAAN_SAFETY__ALIGNMENT_ENABLED": "Enable the alignment engine signal (Phase 4).",
    "BAYAAN_SAFETY__VALIDATION_ENABLED": "Enable the validator-chain signal (Phase 4).",
    "BAYAAN_SAFETY__MIN_ACTIVE_SIGNALS": "How many enabled signals a machine-translated line must carry before it can be broadcast (0 = no requirement).",
    "BAYAAN_SAFETY__COVERAGE_FACTOR_FLOOR": "How much a line is scaled down when only one verification signal ran (1.0 = no scaling).",
    "BAYAAN_SAFETY__TTS_ENABLED": "MASTER switch for spoken audio. Off = captions only, nothing spoken aloud.",
    "BAYAAN_SAFETY__FALLBACK_SHOW_ARABIC": "Show Arabic alongside the safe-fallback text when confidence is low.",
    # Validation
    "BAYAAN_VALIDATION__CHECK_NUMBERS": "Flag translations that change numbers (CRITICAL).",
    "BAYAAN_VALIDATION__CHECK_NEGATION": "Flag translations that flip yes/no meaning (CRITICAL).",
    "BAYAAN_VALIDATION__CHECK_ENTITIES": "Enforce named-entity consistency (names, places).",
    "BAYAAN_VALIDATION__CHECK_GLOSSARY": "Require approved terms from the glossary.",
    "BAYAAN_VALIDATION__CHECK_ADDITIONS": "Flag invented commentary not present in the source.",
    "BAYAAN_VALIDATION__CHECK_SCRIPTURE": "Apply the sacred-text reference policy.",
    "BAYAAN_VALIDATION__MAX_LENGTH_RATIO": "Flag output longer than source * this ratio.",
    "BAYAAN_VALIDATION__HIGH_RISK_THRESHOLD": "Risk at/above this value becomes display-only, never broadcast.",
    "BAYAAN_VALIDATION__MEDIUM_RISK_THRESHOLD": "Risk at/above this value is a warning.",
    "BAYAAN_VALIDATION__HADITH_REQUIRES_REFERENCE": "True = a hadith without a reference is blocked; false = it falls back to a general translation.",
    # TTS tuning
    "BAYAAN_TTS__MAX_STALENESS_MS": "Drop synthesized audio older than this; speaking an old line is worse than silence.",
    "BAYAAN_TTS__QUEUE_MAXSIZE": "Max queued TTS jobs (bounded, never infinite).",
    "BAYAAN_TTS__SAMPLE_RATE": "Audio sample rate used for TTS output.",
    "BAYAAN_TTS__MAX_AUDIO_SECONDS": "Cap one spoken segment's length in seconds.",
    "BAYAAN_TTS__REQUIRE_TRANSLATION_CONFIDENCE": "IMPORTANT: real MT providers report no confidence score, so True (default) silences TTS for them. "
    "Set False to allow speaking translations from score-less providers (ollama/ollama_cloud). Other safety rules still apply.",
    # Failover
    "BAYAAN_FAILOVER__REQUEST_TIMEOUT_MS": "Millis budget for a primary provider call.",
    "BAYAAN_FAILOVER__FALLBACK_TIMEOUT_MS": "Millis budget for a fallback provider call.",
    "BAYAAN_FAILOVER__TRANSLATION_REQUEST_TIMEOUT_MS": "Millis budget for LLM translation (needs more time than ASR/TTS).",
    "BAYAAN_FAILOVER__TRANSLATION_FALLBACK_TIMEOUT_MS": "Millis budget for the translation fallback chain.",
    "BAYAAN_FAILOVER__FAILURE_THRESHOLD": "Consecutive failures before a provider's circuit opens.",
    "BAYAAN_FAILOVER__COOLDOWN_MS": "Millis a provider stays 'open' before being retried.",
    "BAYAAN_FAILOVER__HEARTBEAT_TIMEOUT_MS": "Millis before a capability is considered stale.",
    "BAYAAN_FAILOVER__WATCHDOG_INTERVAL_MS": "Millis between watchdog health polls.",
    # Alerts
    "BAYAAN_ALERTS__ENABLED": "Master switch for operator alerts.",
    "BAYAAN_ALERTS__MIN_SEVERITY": "Lowest severity that triggers an alert: info | warning | error.",
    "BAYAAN_ALERTS__WEBHOOK_URL": "URL to receive alert webhooks (empty = log-only).",
    # Telegram caption mirror (ADR-0016)
    "BAYAAN_TELEGRAM__ENABLED": "Mirror every caption line (source + translations) to a Telegram bot/channel.",
    "BAYAAN_TELEGRAM__BOT_TOKEN": "Secret bot token from @BotFather. Never displayed or logged.",
    "BAYAAN_TELEGRAM__CHAT_ID": "Target chat: @channelname, -100... channel id, or a numeric chat id.",
    "BAYAAN_TELEGRAM__SEND_CAPTIONS": "Mirror live caption lines (the mirror's only scope).",
    "BAYAAN_TELEGRAM__QUEUE_MAXSIZE": "Bounded queue size; overflow drops the OLDEST line.",
    "BAYAAN_TELEGRAM__MIN_INTERVAL_MS": "Minimum millis between two sends (0 = every line).",
    "BAYAAN_TELEGRAM__TIMEOUT_SECONDS": "Per-request timeout for one Telegram send.",
    "BAYAAN_TELEGRAM__MAX_ATTEMPTS": "Bounded send attempts before a line is reported as failed.",
    "BAYAAN_TELEGRAM__DISABLE_NOTIFICATION": "Post silently (no notification ping in the channel).",
    "BAYAAN_TELEGRAM__INCLUDE_SOURCE": "Include the spoken source-language line in each message.",
    "BAYAAN_TELEGRAM__INCLUDE_ROOM_CODE": "Add a header line with the room code and line number.",
    "BAYAAN_TELEGRAM__SKIP_UNAVAILABLE": "Hide languages whose translation was blocked/unavailable.",
    "BAYAAN_TELEGRAM__API_BASE_URL": "Telegram API base URL (change only for a local mock).",
    "BAYAAN_TELEGRAM__PARSE_MODE": "Empty = plain text (safest); HTML or MarkdownV2 escape the text.",
    "BAYAAN_TELEGRAM__SUBSCRIPTIONS_ENABLED": "Let worshippers choose their own languages: /start in the bot sends a multi-select language picker.",
    "BAYAAN_TELEGRAM__SUBSCRIBERS_MAX": "Maximum number of per-worshipper subscriptions to send captions to.",
    "BAYAAN_TELEGRAM__POLL_TIMEOUT_SECONDS": "How long the bot's getUpdates long-poll waits (seconds).",
    "BAYAAN_TELEGRAM__SUBSCRIBER_REFRESH_SECONDS": "How often the subscriber list is re-read (seconds; a new subscriber is picked up within this window).",
    # Alignment
    "BAYAAN_ALIGNMENT__ENABLED": "Enable the alignment engine (Phase 4).",
    "BAYAAN_ALIGNMENT__WINDOW_SIZE": "Local window radius for alignment candidates.",
    "BAYAAN_ALIGNMENT__CONFIRM_THRESHOLD": "Alignment score that auto-confirms a match (0-1).",
    "BAYAAN_ALIGNMENT__CANDIDATE_THRESHOLD": "Alignment score to become a candidate (must be below confirm).",
    "BAYAAN_ALIGNMENT__LEXICAL_WEIGHT": "Weight of lexical similarity in the alignment score.",
    "BAYAAN_ALIGNMENT__FUZZY_WEIGHT": "Weight of fuzzy similarity in the alignment score.",
    "BAYAAN_ALIGNMENT__TEMPORAL_WEIGHT": "Weight of timing in the alignment score.",
    "BAYAAN_ALIGNMENT__CONTINUITY_WEIGHT": "Weight of neighbour continuity in the alignment score.",
    # Scripture
    "BAYAAN_SCRIPTURE__NEAR_MATCH_THRESHOLD": "Score for a near-verified scripture quote (VERIFIED_NEAR).",
    "BAYAAN_SCRIPTURE__REVIEW_THRESHOLD": "Score at/above which a quote needs manual review.",
    "BAYAAN_SCRIPTURE__QURAN_BLOCK_WITHOUT_REFERENCE": "Block Quran verses that have no approved reference.",
    "BAYAAN_SCRIPTURE__HADITH_FALLBACK_GENERAL": "Allow a general (non-attributed) translation when a hadith reference is missing.",
    "BAYAAN_SCRIPTURE__PARTIAL_MATCH_ENABLED": "Recognise a recited PART of an ayah (or an ayah quoted in speech) and hold it back instead of machine-translating it.",
    "BAYAAN_SCRIPTURE__PARTIAL_MIN_WORDS": "How many words a Quran fragment needs before it counts as scripture (guards common phrases).",
    "BAYAAN_SCRIPTURE__PARTIAL_MIN_CHARS": "How many characters a Quran fragment needs before it counts as scripture.",
    "BAYAAN_SCRIPTURE__PARTIAL_SHOW_CONTAINING_REFERENCE": "Opt-in: show the containing ayah's approved translation for a fragment (off = hold it back).",
    "BAYAAN_SCRIPTURE__FUZZY_CANDIDATE_LIMIT": "How many candidate verses the fuzzy scripture match may compare per line.",
    "BAYAAN_SCRIPTURE__INDEX_TTL_SECONDS": "Seconds an approved-verse index is cached before the store is re-read (0 = every line).",
    # Auth / operator login
    "BAYAAN_AUTH__USERNAME": "Operator console login username. CHANGE BEFORE AN EVENT.",
    "BAYAAN_AUTH__PASSWORD": "Operator console login password. CHANGE BEFORE AN EVENT.",
    "BAYAAN_AUTH__OPERATOR_TOKEN_SECRET": "Secret used to sign operator session tokens. CHANGE TO A LONG RANDOM VALUE.",
    "BAYAAN_AUTH__TOKEN_TTL_HOURS": "Hours an operator login stays valid before re-authentication.",
    # Live transcript
    "BAYAAN_LIVE_TRANSCRIPT__ENABLED": "Segment the live khutbah into transcript segments.",
    "BAYAAN_LIVE_TRANSCRIPT__MIN_WORDS_PER_SEGMENT": "Fewest words a transcript segment may contain.",
    "BAYAAN_LIVE_TRANSCRIPT__MAX_WORDS_PER_SEGMENT": "Most words a transcript segment may contain.",
    "BAYAAN_LIVE_TRANSCRIPT__MAX_CHARS_PER_SEGMENT": "Most characters a transcript segment may contain.",
    "BAYAAN_LIVE_TRANSCRIPT__TRANSLATION_CONCURRENCY": "How many target languages translate in parallel (1 = sequential; needs each language to use its own DB session).",
    "BAYAAN_LIVE_TRANSCRIPT__LINE_DEADLINE_MS": "Max ms a line may spend translating; languages not ready by then are published as the public fallback (0 disables).",
    "BAYAAN_LIVE_TRANSCRIPT__PROVIDER_CONCURRENCY_CAP": "Ceiling for translation concurrency, by provider (0 = derive from the active provider: local 3, cloud 8).",
    "BAYAAN_LIVE_TRANSCRIPT__STOP_DRAIN_TIMEOUT_MS": "Max ms a stopped microphone may spend finishing already-queued lines before stale audio is dropped.",
    # Security
    "BAYAAN_SECURITY__VISITOR_TOKEN_SECRET": "Secret used to sign worshipper visitor tokens. CHANGE TO A LONG RANDOM VALUE.",
    "BAYAAN_SECURITY__VISITOR_TOKEN_TTL_MINUTES": "Minutes a visitor token stays valid.",
    # Rate limiting
    "BAYAAN_RATE_LIMIT__ENABLED": "Master switch for per-category rate limits.",
    "BAYAAN_RATE_LIMIT__DISCOVERY_PER_MINUTE": "Max discovery requests per minute.",
    "BAYAAN_RATE_LIMIT__WS_PER_MINUTE": "Max WebSocket connections per minute.",
    "BAYAAN_RATE_LIMIT__ADMIN_PER_MINUTE": "Max admin/operator requests per minute.",
    # Realtime
    "BAYAAN_REALTIME__HISTORY_SIZE": "Recent caption messages replayed to a late-joining viewer.",
    "BAYAAN_REALTIME__SEND_TIMEOUT_MS": "Max ms to wait for one viewer's send before disconnecting it as too slow.",
    "BAYAAN_REALTIME__HISTORY_TTL_MS": "How long an empty room keeps recent captions for a reconnecting viewer.",
    "BAYAAN_REALTIME__SESSION_IDLE_TIMEOUT_MS": "Close a LIVE session whose room has had no viewer for this long (0 disables the idle sweep).",
    "BAYAAN_REALTIME__SESSION_SWEEP_INTERVAL_MS": "How often abandoned rooms are closed automatically.",
    "BAYAAN_NETWORK__TRUSTED_PROXIES": 'JSON list of reverse-proxy addresses whose X-Forwarded-For header is trusted (e.g. ["127.0.0.1"]).',
    "BAYAAN_MEDIA_PROXY__ENABLED": "Allow the same-origin HLS proxy for operator-configured video feeds.",
    "BAYAAN_MEDIA_PROXY__ALLOWED_HOSTS": 'JSON list of extra video-feed hosts the media proxy may fetch (hostnames only).',
    "BAYAAN_MEDIA_PROXY__MAX_STREAM_BYTES": "Largest response the media proxy will stream for one request, in bytes.",
    "BAYAAN_MEDIA_PROXY__MAX_REDIRECTS": "How many upstream redirects the media proxy may follow (each hop is re-validated).",
    "BAYAAN_RATE_LIMIT__MEDIA_PER_MINUTE": "Max media-proxy/MJPEG requests per minute per viewer.",
    # Room
    "BAYAAN_ROOM__CODE_LENGTH": "Number of characters in a room join code (4-32).",
    # Sermon
    "BAYAAN_SERMON__MAX_UPLOAD_BYTES": "Maximum allowed sermon upload size in bytes (10 MB default).",
    "BAYAAN_SERMON__ALLOWED_EXTENSIONS": 'JSON list of accepted upload formats, e.g. ["txt","md","docx","pdf"].',
    "BAYAAN_SERMON__MIN_SEGMENT_CHARS": "Shortest sermon segment kept after segmentation.",
    "BAYAAN_SERMON__MAX_SEGMENT_CHARS": "Longest sermon segment allowed after segmentation.",
    "BAYAAN_SERMON__STORAGE_ROOT": "Folder where uploaded sermon drafts are stored.",
    # Common
    "BAYAAN_MAX_ACTIVE_SESSIONS": "Max simultaneous active sermon sessions (bounded resources).",
    "BAYAAN_PUBLIC_BASE_URL": "URL phones actually reach the app at, e.g. http://192.168.1.20:5173. "
    "Set to your LAN address so QR codes/join links work from phones. Empty = use the request's address. "
    "With HTTPS on this must be the https address, e.g. https://192.168.1.20:8443.",
    # HTTPS / microphone (ADR-0026)
    "BAYAAN_TLS__ENABLED": "Serve the app over HTTPS so browsers allow the microphone on a LAN IP. "
    "Browsers block microphone capture on http:// pages that are not localhost. "
    "Run backend\\tools\\make_dev_cert.py first, then set the two file paths below.",
    "BAYAAN_TLS__CERT_FILE": "Path to the PEM certificate, e.g. certs/bayaan-lan.crt (relative to backend\\).",
    "BAYAAN_TLS__KEY_FILE": "Path to the PEM private key, e.g. certs/bayaan-lan.key. Never share or commit it.",
    "BAYAAN_TLS__HTTPS_PORT": "Port the HTTPS app listens on (default 8443).",
    "BAYAAN_TLS__HTTP_REDIRECT_PORT": "Plain-HTTP port that only redirects to HTTPS (default 8000), "
    "so QR codes printed before the switch keep working.",
    # Safety verification profile (ADR-0022)
    "BAYAAN_SAFETY__VERIFICATION_PROFILE": (
        "A-03 profile (ADR-0022): full_verification requires 3 active signals; "
        "general_speech_without_mt_score requires 2 and measures coverage over that "
        "set, for a provider that declares no translation score. Select the profile "
        "by name - it carries the number; MIN_ACTIVE_SIGNALS cannot set it."
    ),
    # OpenRouter MT & ASR
    "BAYAAN_PROVIDERS__OPENROUTER_ENDPOINT": (
        "OpenRouter API base (OpenAI-compatible). The adapter appends /chat/completions."
    ),
    "BAYAAN_PROVIDERS__OPENROUTER_MODEL": (
        "OpenRouter model id for translation (default openai/gpt-4o-mini: strong multilingual, "
        "adherent, low cost per 12-language khutbah)."
    ),
    "BAYAAN_PROVIDERS__OPENROUTER_API_KEY": (
        "OpenRouter API key. Never committed; a missing key yields a typed 401 that routes to the "
        "failover chain instead of a fabricated translation."
    ),
    "BAYAAN_PROVIDERS__OPENROUTER_TIMEOUT_SECONDS": (
        "Socket timeout for one OpenRouter call; the per-line budget caps it (R6)."
    ),
    "BAYAAN_PROVIDERS__OPENROUTER_PROMPT_VERSION": (
        "Provenance label carried on every result; bump when the prompt changes."
    ),
    "BAYAAN_PROVIDERS__OPENROUTER_TEMPERATURE": (
        "Sampling temperature for translation (low by default: this is a constrained task)."
    ),
    "BAYAAN_PROVIDERS__OPENROUTER_TOP_P": "Nucleus sampling top_p for translation.",
    "BAYAAN_PROVIDERS__OPENROUTER_ASR_ENDPOINT": (
        "OpenRouter ASR transcription endpoint (supports /audio/transcriptions or OpenRouter /chat/completions JSON input_audio)."
    ),
    "BAYAAN_PROVIDERS__OPENROUTER_ASR_API_KEY": (
        "OpenRouter API key for ASR (falls back to openrouter_api_key or whisper_api_key if blank)."
    ),
    "BAYAAN_PROVIDERS__OPENROUTER_ASR_MODEL": (
        "OpenRouter model id for speech-to-text (e.g. openai/gpt-4o-mini-transcribe, microsoft/mai-transcribe-2)."
    ),
    "BAYAAN_PROVIDERS__OPENROUTER_ASR_PROMPT": (
        "Domain-specific initial prompt for Arabic ASR (empty = built-in Islamic khutbah prompt)."
    ),
    "BAYAAN_PROVIDERS__OPENROUTER_ASR_TIMEOUT_SECONDS": (
        "Socket timeout for one OpenRouter ASR transcription call."
    ),
    # VAD tuning
    "BAYAAN_VAD__ENGINE": "Voice activity detector engine: silero (neural ONNX, recommended) or energy.",
    "BAYAAN_VAD__ADAPTIVE_NOISE_FLOOR": "Adapt energy VAD threshold upward for noisy mosque sound systems.",
    "BAYAAN_VAD__POST_SPEECH_PAD_MS": "Trailing silence (ms) kept after speech ends before closing a chunk.",
    "BAYAAN_VAD__SILERO_THRESHOLD": "Speech probability threshold (0-1) for Silero VAD.",
    "BAYAAN_VAD__SILERO_SPEECH_PAD_MS": "Padding (ms) around Silero speech segments to avoid word clipping.",
    # TTS chain & neural voices
    "BAYAAN_PROVIDERS__TTS_SECONDARY_FALLBACK": "Third TTS tier when primary and primary fallback cannot speak a language.",
    "BAYAAN_PROVIDERS__EDGE_TTS_VOICE_IT": "Microsoft Edge neural voice for Italian (e.g. it-IT-ElsaNeural).",
    "BAYAAN_PROVIDERS__EDGE_TTS_VOICE_EN": "Microsoft Edge neural voice for English (e.g. en-US-AriaNeural).",
    "BAYAAN_PROVIDERS__EDGE_TTS_VOICE_AR": "Microsoft Edge neural voice for Arabic (e.g. ar-SA-HamedNeural).",
    "BAYAAN_PROVIDERS__EDGE_TTS_RATE": "Edge TTS speaking rate offset (e.g. +0%, +10%, -5%).",
    "BAYAAN_PROVIDERS__EDGE_TTS_TIMEOUT_SECONDS": "Timeout (seconds) for an online Edge TTS request before failover.",
    "BAYAAN_PROVIDERS__KOKORO_MODEL_DIR": "Directory containing Kokoro ONNX model and voice files (empty = backend/kokoro_voices).",
    "BAYAAN_PROVIDERS__KOKORO_MODEL_FILE": "Kokoro ONNX model filename (e.g. kokoro-v1.0.int8.onnx).",
    "BAYAAN_PROVIDERS__KOKORO_VOICES_FILE": "Kokoro voices bundle filename (e.g. voices-v1.0.bin).",
    "BAYAAN_PROVIDERS__KOKORO_VOICE_IT": "Offline Kokoro neural voice id for Italian (e.g. if_sara).",
    "BAYAAN_PROVIDERS__KOKORO_VOICE_EN": "Offline Kokoro neural voice id for English (e.g. af_heart).",
    "BAYAAN_PROVIDERS__KOKORO_SPEED": "Kokoro speaking speed multiplier (1.0 = normal).",
    "BAYAAN_PROVIDERS__KOKORO_TIMEOUT_SECONDS": "Timeout (seconds) for offline Kokoro CPU synthesis.",
    "BAYAAN_PROVIDERS__PIPER_NOISE_SCALE": "Piper default noise scale (lower = calmer/clearer prosody).",
    "BAYAAN_PROVIDERS__PIPER_NOISE_W": "Piper default phoneme width noise scale.",
    "BAYAAN_PROVIDERS__PIPER_LENGTH_SCALE": "Piper speaking duration scale (>1.0 slows speech slightly).",
    "BAYAAN_PROVIDERS__PIPER_IT_NOISE_SCALE": "Piper Italian voice noise scale override (tuned for naturalness).",
    "BAYAAN_PROVIDERS__PIPER_IT_NOISE_W": "Piper Italian voice phoneme width noise scale override.",
}
# ---------------------------------------------------------------------------
# .env read / write  (preserves comments and line order)
# ---------------------------------------------------------------------------

KEYLINE_RE = re.compile(
    r"^\s*(?P<mark>#)?\s*(?P<key>[A-Z0-9_]+)\s*=\s*(?P<val>.*?)(\s+#.*)?$"
)


def parse_env_line(line: str):
    """Return ``(kind, key, value, commented)`` for a .env line.

    kind is 'blank' | 'comment' | 'assign'. Keys are uppercase.
    """
    stripped = line.rstrip()
    if not stripped.strip():
        return ("blank", None, None, None)
    match = KEYLINE_RE.match(stripped)
    if match:
        val = match.group("val").strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1].strip()
        return ("assign", match.group("key").upper(), val, match.group("mark") == "#")
    return ("comment", None, None, None)


def read_env_values(path: Path) -> dict[str, str]:
    """Active (un-commented) KEY=VALUE pairs in a .env file."""
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        kind, key, value, commented = parse_env_line(line)
        if kind == "assign" and not commented:
            out[key] = value
    return out


def apply_env_updates(path: Path, updates: dict[str, str]) -> list[str]:
    """Write KEY=VALUE lines, preserving order and existing comment state.

    * A line that is currently ACTIVE stays active (updated in place) — we
      never comment out an existing setting the user has configured, even if
      its new value happens to equal the built-in default.
    * A line that is currently COMMENTED stays commented unless the new value
      differs from the default (then it must become active to take effect).
    * A key that does not exist yet is appended; if it equals the default it
      is appended commented to stay consistent with ``.env.example``.

    Returns the keys that actually changed.
    """
    original = path.read_text(encoding="utf-8").splitlines(keepends=True)
    defaults = {opt["key"]: opt["default"] for opt in build_options()}
    changed: list[str] = []
    output: list[str] = []
    remaining = dict(updates)
    for line in original:
        stripped = line.rstrip("\n").rstrip("\r")
        kind, key, _value, commented = parse_env_line(stripped)
        if kind == "assign" and key in remaining:
            new_value = remaining.pop(key)
            if commented and new_value != defaults.get(key):
                # Was commented but the value moved off-default -> activate.
                new_line = f"{key}={new_value}\n"
            elif commented:
                # Was commented and still matches the default -> stay commented.
                new_line = f"#{key}={new_value}\n"
            else:
                # Was active -> keep it active no matter what.
                new_line = f"{key}={new_value}\n"
            if new_line.rstrip() != stripped:
                changed.append(key)
            output.append(new_line)
        else:
            output.append(line)
    if remaining:
        if output and not output[-1].endswith("\n"):
            output[-1] += "\n"
        output.append("\n# --- Set from the Bayaan Control Panel ---\n")
        for key, new_value in remaining.items():
            if new_value == defaults.get(key):
                output.append(f"#{key}={new_value}\n")
            else:
                output.append(f"{key}={new_value}\n")
            changed.append(key)
    if not changed:
        return []
    _atomic_write(path, "".join(output))
    return changed


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Value validation
# ---------------------------------------------------------------------------


def _validated_list(opt: dict, items: list) -> tuple[bool, str, str | None]:
    """Final check for ``list`` values; the language list is curated (ADR-0017).

    The server refuses an unknown language or an empty target set at startup, so
    the panel refuses to write one in the first place (§184: fail where the
    operator can still fix it).
    """
    if opt.get("key") != TARGET_LANGUAGES_KEY:
        return True, json.dumps(items, ensure_ascii=False), None
    allowed = {choice["code"] for choice in language_picker_choices()}
    unknown = [item for item in items if item not in allowed]
    if unknown:
        return (
            False,
            "",
            f"Unsupported language(s): {', '.join(map(str, unknown))}. "
            f"Choose from: {', '.join(sorted(allowed))}.",
        )
    if not items:
        return False, "", "Pick at least one language."
    return True, json.dumps(items, ensure_ascii=False), None


def validate_value(opt: dict, raw) -> tuple[bool, str, str | None]:
    """Validate input against the option. Returns (ok, value_to_save, error)."""
    kind = opt["kind"]
    value = str(raw).strip() if not isinstance(raw, bool) else ("true" if raw else "false")
    if opt.get("key") == PIPER_EXEC_KEY:
        # SEC S-1 (AC-R1-7): this value becomes a subprocess argv[0] while TTS is
        # enabled, so it is the one plain-string option that needs containment.
        return validate_executable(value)
    if kind == "bool":
        lowered = value.lower()
        if lowered in ("true", "1", "yes", "on"):
            return True, "true", None
        if lowered in ("false", "0", "no", "off", ""):
            return True, "false", None
        return False, "", "Enter true or false."
    if kind == "int":
        try:
            return True, str(int(value)), None
        except (TypeError, ValueError):
            return False, "", "Enter a whole number."
    if kind == "float":
        try:
            return True, str(float(value)), None
        except (TypeError, ValueError):
            return False, "", "Enter a number."
    if kind == "select":
        if value in opt["choices"]:
            return True, value, None
        return False, "", f"Choose one of: {', '.join(map(str, opt['choices']))}."
    if kind == "list":
        cleaned = value if value.startswith("[") else f"[{value}]"
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError:
            # Fall back to a plain comma-separated list of bare strings,
            # e.g. "fr, en" -> ["fr", "en"] (comma required on this path).
            if "," in value:
                items = [item.strip() for item in value.split(",") if item.strip()]
                if items and all(isinstance(i, str) for i in items):
                    return _validated_list(opt, items)
            return False, "", "Enter a JSON list, e.g. [\"it\",\"en\"]."
        if not isinstance(parsed, list):
            return False, "", "Enter a JSON list, e.g. [\"it\",\"en\"]."
        return _validated_list(opt, parsed)
    return True, str(value), None
# ---------------------------------------------------------------------------
# LAN / reachability state (persisted next to .env, never committed)
# ---------------------------------------------------------------------------


def load_panel_state() -> dict:
    if PANEL_STATE_FILE.is_file():
        try:
            return json.loads(PANEL_STATE_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - corrupt state file, start clean
            pass
    return {"lan": False}


def save_panel_state(state: dict) -> None:
    _atomic_write(PANEL_STATE_FILE, json.dumps(state, indent=2))


def lan_enabled() -> bool:
    return bool(load_panel_state().get("lan", False))


def set_lan_enabled(enabled: bool) -> None:
    state = load_panel_state()
    state["lan"] = bool(enabled)
    save_panel_state(state)

def detect_lan_ip() -> str:
    """GAP-N3 / ADD-6: Detect primary LAN IPv4 address for QR code / phone reachability."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except Exception:
            ip = "127.0.0.1"
    finally:
        s.close()
    return ip


def prevent_windows_sleep() -> None:
    """GAP-H1 / ADD-3: Prevent Windows from sleeping/idling out during Friday Khutbah."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        ES_DISPLAY_REQUIRED = 0x00000002
        ctypes.windll.kernel32.SetThreadExecutionState(
            ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
        )
    except Exception:  # noqa: BLE001
        pass


def _configured_database_file() -> Path | None:
    """The file behind the *effective* database URL, if it is SQLite on disk.

    R2 (AC-R2-6): the live store is whatever ``Settings()`` resolves to, which is
    not always ``backend/bayaan_dev.db`` (the operator may point
    ``BAYAAN_DATABASE__URL`` elsewhere). Reading it through the same settings the
    server uses is the only way the backup can follow the real database.
    """
    try:
        from bayaan_server.config import Settings

        url = str(Settings().database.url)
    except Exception:  # noqa: BLE001 - a settings failure must not break backups
        return None
    if not url.startswith("sqlite"):
        return None
    _, _, tail = url.partition("://")
    tail = tail.split("?", 1)[0]
    if not tail or ":memory:" in tail:
        return None
    path_text = tail
    if path_text.startswith("/") and len(path_text) > 2 and path_text[2] == ":":
        path_text = path_text[1:]
    try:
        path = Path(path_text)
        if not path.is_absolute():
            path = BACKEND_DIR / path
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


#: The one name shape a backup may have: ``<stem>_YYYYmmdd_HHMMSS.db``. The stamp
#: is parsed with this expression rather than by splitting on ``_`` (repair R2-R-03:
#: ``rpartition`` read only the last segment, so a family name containing an
#: underscore — ``bayaan_dev`` — looked unstamped, and an unstamped or foreign name
#: could win the retention sort by accident).
_BACKUP_STAMP_RE = re.compile(r"(\d{8}_\d{6})")


def _backup_timestamp(path: Path) -> str:
    """The ``YYYYmmdd_HHMMSS`` stamp in a backup filename, or '' when absent.

    R2 (AC-R2-7): ``shutil.copy2`` preserves mtime, so sorting by mtime carries no
    information — every copy of the same file ties. The filename stamp is the only
    deterministic key the backup itself owns, and an unstamped name sorts first
    (``''``), i.e. it is the first to be deleted.
    """
    match = _BACKUP_STAMP_RE.search(path.stem)
    return match.group(1) if match else ""


def _backup_family(backup_dir: Path, stem: str) -> list[Path]:
    """The backups of *this* stem — and stray files that belong to no other family.

    Repair R2-R-03/R2-R-09. Two rules, both load-bearing:

    * membership is the **exact** name shape ``<stem>_<stamp>.db`` — a plain
      ``glob(f"{stem}_*.db")`` lets one family consume another's retention, because
      ``bayaan`` matches ``bayaan_dev_20261031_120000.db``;
    * a file in this directory that carries no stamp and no other family's prefix
      (e.g. ``bayaan_dev_notes.db``) is a stray: it sorts first (empty stamp) and is
      therefore the first thing deleted, so it cannot accumulate forever.
    """
    members: list[Path] = []
    for candidate in backup_dir.glob(f"{stem}_*.db"):
        suffix = candidate.stem[len(stem) + 1:]
        stamp = _backup_timestamp(candidate)
        if stamp and suffix == stamp:
            members.append(candidate)
        elif not stamp and "_" not in suffix:
            members.append(candidate)
    return sorted(members, key=lambda p: (_backup_timestamp(p), p.name))


def _snapshot_sqlite(source: Path, destination: Path) -> None:
    """Copy a SQLite database **WAL-safely** (repair R2-R-01).

    ``shutil.copy2`` copies the main file only: with ``journal_mode=wal`` and a live
    writer, committed frames can still sit in ``-wal`` and the copy silently loses
    them. ``sqlite3.Connection.backup`` uses SQLite's own backup API, which reads a
    consistent snapshot *including* the WAL, and it does so without blocking readers.
    The destination is rebuilt, never appended to.

    A non-database file (the frozen control-panel test writes a text stub) cannot be
    snapshotted this way; that case falls back to a plain copy so the frozen return
    contract (``str | None``, file exists) still holds — recorded here rather than
    discovered later.
    """
    try:
        with sqlite3.connect(str(source)) as src, sqlite3.connect(str(destination)) as dst:
            src.backup(dst)
        return
    except sqlite3.DatabaseError:
        try:
            destination.unlink()
        except OSError:
            pass
        shutil.copy2(source, destination)


def auto_backup_database() -> str | None:
    """GAP-H3 / ADD-4: Automatically create a timestamped backup of the database, retaining last 5.

    R2: the candidate order now follows the *live* database (AC-R2-6). Before this,
    ``PROJECT_ROOT/bayaan_dev.db`` was probed before ``BACKEND_DIR/bayaan_dev.db``,
    and the root file is a dead 147 456-byte shell — so every automated "backup"
    was a copy of a stale file and the 28.9 MB live store had none. Retention is
    keyed on the timestamp embedded in the filename (AC-R2-7), not on an mtime
    that ``copy2`` makes identical for every copy.
    """
    db_candidates = [
        _configured_database_file(),
        BACKEND_DIR / "bayaan.db",
        BACKEND_DIR / "bayaan_dev.db",
    ]
    db_file = None
    for cand in db_candidates:
        if cand is not None and cand.is_file() and cand.stat().st_size > 0:
            db_file = cand
            break
    if not db_file:
        return None

    backup_dir = PROJECT_ROOT / "backups"
    backup_dir.mkdir(exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    backup_file = backup_dir / f"{db_file.stem}_{ts}.db"
    try:
        _snapshot_sqlite(db_file, backup_file)
        all_backups = _backup_family(backup_dir, db_file.stem)
        while len(all_backups) > 5:
            oldest = all_backups.pop(0)
            try:
                oldest.unlink()
            except OSError:
                pass
        return str(backup_file)
    except Exception:  # noqa: BLE001
        # Never leave a half-written file behind to win a later retention sort.
        try:
            backup_file.unlink()
        except OSError:
            pass
        return None



# ---------------------------------------------------------------------------
# Process management (backend = uvicorn, frontend = Vite dev server)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Windows process hygiene (BUG-PROC-001)
# ---------------------------------------------------------------------------
#
# The old stop path only knew the Popen object it created. On Windows that left
# real orphans behind, which is why "Stop" then "Start" kept serving the OLD
# .env: the stale uvicorn still held :8000 (bound to 127.0.0.1) while the new
# one bound 0.0.0.0, so Windows routed localhost traffic to the old process and
# both reported "running". Closing the panel or pressing Ctrl+C made it worse,
# because nothing kills a child on Windows when its parent exits.
#
# Three defences, all here:
#   1. a Job Object with KILL_ON_JOB_CLOSE, so the whole tree dies with the
#      panel (Ctrl+C, window close, crash);
#   2. port ownership discovery (netstat -ano) instead of trusting the Popen
#      handle, so an orphan from a previous panel run can be reaped;
#   3. a start/stop that VERIFIES the port is free / owned by us and reports the
#      truth instead of assuming.

_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

_job_handle: int | None = None
_job_ready = False
_proc_table_cache: tuple[float, dict[int, dict]] = (0.0, {})
_PROC_TABLE_TTL_S = 3.0


def _parse_netstat(text: str, port: int) -> list[int]:
    """PIDs listening on ``port`` from ``netstat -ano`` output (pure, testable)."""
    suffix = f":{port}"
    pids: list[int] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if parts[3].upper() != "LISTENING":
            continue
        if not parts[1].endswith(suffix):
            continue
        try:
            pid = int(parts[4])
        except ValueError:
            continue
        if pid > 0 and pid not in pids:
            pids.append(pid)
    return pids


def port_pids(port: int) -> list[int]:
    """Every PID currently LISTENING on ``port`` (0.0.0.0 and 127.0.0.1 alike)."""
    if os.name != "nt":
        return []
    try:
        result = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception:  # noqa: BLE001 - discovery must never break the panel
        return []
    return _parse_netstat(result.stdout or "", port)


def _windows_process_table() -> dict[int, dict]:
    """pid -> {name, parent, cmd} for this machine, cached for a few seconds."""
    global _proc_table_cache
    now = time.monotonic()
    stamp, cached = _proc_table_cache
    if cached and now - stamp < _PROC_TABLE_TTL_S:
        return cached
    table: dict[int, dict] = {}
    if os.name == "nt":
        script = (
            "Get-CimInstance Win32_Process | "
            "Select-Object ProcessId,ParentProcessId,Name,CommandLine | "
            "ConvertTo-Json -Compress"
        )
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True,
                text=True,
                timeout=25,
            )
            rows = json.loads(result.stdout or "[]")
            if isinstance(rows, dict):
                rows = [rows]
            for row in rows:
                try:
                    pid = int(row.get("ProcessId"))
                except (TypeError, ValueError):
                    continue
                table[pid] = {
                    "name": str(row.get("Name") or "").lower(),
                    "parent": int(row.get("ParentProcessId") or 0),
                    "cmd": str(row.get("CommandLine") or ""),
                }
        except Exception:  # noqa: BLE001 - best effort, never fatal
            table = {}
    _proc_table_cache = (now, table)
    return table


def _is_bayaan_service(
    pid: int, table: dict[int, dict] | None = None, port: int | None = None
) -> bool:
    """Is ``pid`` one of OUR server processes (safe to reap)?

    Deliberately conservative: only a command line that mentions this project's
    app or this panel qualifies. A foreign program on the same port is never
    killed - the panel refuses to start and names it instead.

    ``port`` is only needed for the ambiguous Vite case: when the frontend is
    started with a *relative* entry path (``npm run dev`` inside ``frontend``, or
    ``node node_modules/vite/bin/vite.js``) its command line says nothing about
    the project. Such a process counts as ours only while it is the listener on
    our frontend port.
    """
    info = (table if table is not None else _windows_process_table()).get(pid)
    if not info:
        return False
    cmd = info["cmd"].lower()
    if "bayaan_server.api" in cmd or "control_panel.py" in cmd:
        return True
    if "vite" not in cmd:
        return False
    if str(FRONTEND_DIR).lower() in cmd:
        return True
    return port == FRONTEND_PORT and "node_modules" in cmd and "vite.js" in cmd


def _kill_tree(pid: int) -> bool:
    """Kill a process AND its children. True when it is gone afterwards."""
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        result = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception:  # noqa: BLE001
        return False
    text = f"{result.stdout or ''}{result.stderr or ''}".lower()
    # 0 = killed; 128 = "no running instance" (already gone, which is success).
    return result.returncode == 0 or "not found" in text or "no running instance" in text


def _kill_on_close_job() -> int | None:
    """A Windows Job Object that kills its members when closed (panel exit)."""
    global _job_handle, _job_ready
    if _job_ready:
        return _job_handle
    _job_ready = True
    if os.name != "nt":
        return None
    try:
        import ctypes

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class _BasicLimits(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.POINTER(ctypes.c_ulong)),
                ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32),
            ]

        class _ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimits),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _ExtendedLimits()
        info.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        _job_handle = job if ok else None
        return _job_handle
    except Exception:  # noqa: BLE001 - older Windows: taskkill remains the fallback
        return None


def _assign_to_job(job: int | None, proc: subprocess.Popen) -> bool:
    """Put the child in the job so it dies with the panel (BUG-PROC-001)."""
    if job is None or os.name != "nt":
        return False
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        return bool(
            kernel32.AssignProcessToJobObject(job, ctypes.c_void_p(int(proc._handle)))  # noqa: SLF001
        )
    except Exception:  # noqa: BLE001
        return False


def _is_ours_or_child_of_ours(
    pid: int, table: dict[int, dict], port: int | None = None
) -> bool:
    """Our own server process, or a launcher/wrapper started by one of ours.

    Covers the venv ``python.exe`` shim (same command line as its child) and the
    ``npm.cmd`` fallback whose own command line says nothing about the project.
    """
    if _is_bayaan_service(pid, table, port):
        return True
    parent = table.get(pid, {}).get("parent", 0)
    return bool(parent) and parent != os.getpid() and _is_bayaan_service(parent, table, port)


def service_env() -> dict[str, str]:
    """The child's environment: no inherited ``BAYAAN_*`` overrides.

    ``backend/.env`` is the single source of truth for a panel-started server.
    The panel (and any wrapper) can hold BAYAAN_* values in its own environment -
    from a shell export, or from ``get_settings()`` having run ``load_dotenv``
    in-process - and a child would inherit them. Because the app loads ``.env``
    with ``override=False``, those inherited values would then WIN over the file
    the operator just saved, which is the "Stop/Start keeps old settings" trap.
    Stripping them makes every Start read the current file.

    Loopback hosts are always added to ``NO_PROXY`` / ``no_proxy`` so Vite's dev
    proxy and local adapters never route ``127.0.0.1`` / ``localhost`` through a
    system HTTP/VPN proxy.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("BAYAAN_")}
    existing = [
        item.strip()
        for item in (env.get("NO_PROXY") or env.get("no_proxy") or "").split(",")
        if item.strip()
    ]
    for host in ("127.0.0.1", "localhost", "::1"):
        if host not in existing:
            existing.append(host)
    merged = ",".join(existing)
    env["NO_PROXY"] = merged
    env["no_proxy"] = merged
    return env


def _describe_pid(pid: int) -> str:
    info = _windows_process_table().get(pid, {})
    name = info.get("name") or "unknown"
    cmd = (info.get("cmd") or "").strip()
    if len(cmd) > 90:
        cmd = cmd[:87] + "..."
    return f"PID {pid} ({name}) {cmd}".strip()


def _wait_port_free(port: int, timeout_s: float = 3.0, ignore: int | None = None) -> list[int]:
    """Poll ``port`` until nothing listens on it (or the timeout expires)."""

    def _live() -> list[int]:
        return [pid for pid in port_pids(port) if pid != ignore]

    deadline = time.monotonic() + max(0.0, timeout_s)
    pids = _live()
    while pids and time.monotonic() < deadline:
        time.sleep(0.2)
        pids = _live()
    return pids


def free_ports(
    ports: tuple[int, ...] | None = None,
    *,
    kill_foreign: bool = False,
    wait_s: float = 3.0,
) -> dict:
    """Make Bayaan's ports free before the launcher opens the panel (BUG-PROC-003).

    ``Start Bayaan.bat`` runs this before starting anything. A server left behind
    by an earlier session keeps serving the OLD ``backend/.env``, and Windows lets
    a second copy bind next to it (``0.0.0.0:8000`` beside ``127.0.0.1:8000``), so
    the new run *looks* like it ignored the saved settings. Clearing the ports
    first makes every launch a genuinely fresh process.

    Safety rule (the same one the panel follows): only processes that identify as
    Bayaan are stopped automatically. A foreign program is reported by PID and
    name and left untouched unless the operator passes ``kill_foreign``.

    Returns ``{ports, stopped, blocked, busy, ok}``; ``ok`` is True when every
    port is free afterwards.
    """
    targets = tuple(
        ports
        if ports
        # 8443 is freed too: after a TLS switch the old listener can be sitting
        # there, and the panel must not leave a second copy behind (ADR-0026).
        else (BACKEND_PORT, TLS_HTTPS_PORT, FRONTEND_PORT, PANEL_PORT)
    )
    stopped: list[str] = []
    blocked: list[str] = []
    busy: dict[int, list[int]] = {}
    for port in targets:
        owners = [pid for pid in port_pids(port) if pid != os.getpid()]
        if owners:
            table = _windows_process_table()
            for pid in owners:
                desc = _describe_pid(pid)
                if not (_is_ours_or_child_of_ours(pid, table, port) or kill_foreign):
                    blocked.append(f"{desc} holds :{port}")
                    continue
                parent = table.get(pid, {}).get("parent", 0)
                target = pid
                if parent and parent != os.getpid() and _is_bayaan_service(parent, table, port):
                    target = parent  # the launcher's tree covers the listener too
                if _kill_tree(target):
                    stopped.append(f"{desc} on :{port}")
                else:
                    blocked.append(f"{desc} holds :{port} and could not be stopped")
        remaining = _wait_port_free(port, wait_s, ignore=os.getpid())
        if remaining:
            busy[port] = remaining
            for pid in remaining:
                note = f"{_describe_pid(pid)} holds :{port}"
                if note not in blocked:
                    blocked.append(note)
    return {
        "ports": list(targets),
        "stopped": stopped,
        "blocked": blocked,
        "busy": busy,
        "ok": not busy,
    }


class ServiceProcess:
    """One server process, with Windows-safe start/stop (BUG-PROC-001).

    Logs go to a bounded ring buffer. Stop is verified against the PORT, not just
    the Popen handle, so an orphan from an earlier panel run can never keep
    serving the old configuration while the panel reports "started".
    """

    def __init__(self, name: str, port: int):
        self.name = name
        self.port = port
        self.process: subprocess.Popen | None = None
        self.lines: deque[tuple[int, str]] = deque(maxlen=MAX_LOG_LINES)
        self.lock = threading.Lock()
        self._seq = 0
        self.last_error: str = ""

    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def log_append(self, line: str) -> None:
        with self.lock:
            self._seq += 1
            self.lines.append((self._seq, line))

    def log_tail(self, since: int = 0) -> tuple[list[tuple[int, str]], int]:
        with self.lock:
            return [item for item in self.lines if item[0] > since], self._seq

    def clear_log(self) -> None:
        with self.lock:
            self.lines.clear()

    # -- port ownership ----------------------------------------------------

    def port_owners(self) -> list[int]:
        return [pid for pid in port_pids(self.port) if pid != os.getpid()]

    def reap_orphans(self) -> list[int]:
        """Kill OUR stale listeners on this port (left by a previous panel run)."""
        table = _windows_process_table()
        killed: list[int] = []
        for pid in self.port_owners():
            if not _is_ours_or_child_of_ours(pid, table, self.port):
                continue
            parent = table.get(pid, {}).get("parent", 0)
            target = pid
            if (
                parent
                and parent != os.getpid()
                and _is_bayaan_service(parent, table, self.port)
            ):
                # Kill the launcher: its tree covers the real listener too.
                target = parent
            if _kill_tree(target):
                killed.append(pid)
                self.log_append(
                    f"[panel] reaped a stale {self.name} process (PID {pid}) "
                    f"that was still holding :{self.port}"
                )
        return killed

    def start(self, cmd: list[str], cwd: Path) -> tuple[bool, str]:
        if self.running():
            return False, f"{self.name} is already running."
        # BUG-PROC-001: never start on top of a listener. Windows happily accepts
        # 0.0.0.0:8000 while 127.0.0.1:8000 is taken, and then localhost traffic
        # goes to the OLD process - the "restart picks up old .env" symptom.
        self.reap_orphans()
        busy = self.port_owners()
        if busy:
            names = ", ".join(_describe_pid(pid) for pid in busy)
            self.last_error = (
                f"Port {self.port} is already in use by {names}. "
                "Stop that program (or click Stop again) and retry."
            )
            return False, self.last_error
        try:
            self.process = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                # BUG-PROC-002: a clean env, so backend/.env (not a stale
                # inherited BAYAAN_* value) decides the settings.
                env=service_env(),
                # The backend gets its own process group so stop() can send a
                # graceful CTRL_BREAK instead of killing the FastAPI lifespan.
                creationflags=(
                    CREATE_NO_WINDOW
                    | (CREATE_NEW_PROCESS_GROUP if self.name == "backend" else 0)
                ),
                bufsize=1,
            )
        except FileNotFoundError as exc:
            self.last_error = f"Executable not found: {exc.filename}"
            return False, self.last_error
        except OSError as exc:
            self.last_error = f"Could not start {self.name}: {exc}"
            return False, self.last_error
        # Kill-on-close: Ctrl+C, closing the window or a panel crash takes the
        # whole tree with it (Windows does NOT do this by itself).
        job = _kill_on_close_job()
        if job and not _assign_to_job(job, self.process):
            self.log_append(
                "[panel] note: could not attach the kill-on-close job; "
                "stop the servers from the panel before closing it"
            )
        threading.Thread(target=self._pump, daemon=True, name=f"log-{self.name}").start()
        return True, ""


    def _pump(self) -> None:
        proc = self.process
        if proc is None or proc.stdout is None:
            return
        try:
            for raw_line in proc.stdout:
                self.log_append(raw_line.rstrip("\n"))
            rest = proc.stdout.read()
            if rest:
                for raw_line in rest.splitlines():
                    self.log_append(raw_line.rstrip("\n"))
        except Exception:  # noqa: BLE001 - log reader must never raise
            pass

    def stop(self) -> bool:
        """Stop the service and VERIFY the port is free (BUG-PROC-001).

        Returns True only when no Bayaan listener remains. A foreign program on
        the port is reported, never killed.
        """
        proc = self.process
        tracked = proc.pid if proc is not None else None
        self.process = None
        if proc is not None and proc.poll() is None:
            if os.name == "nt":
                # Ask the backend to shut down through uvicorn/FastAPI first, so
                # the lifespan runs (flush/closures/engine.dispose).
                if self.name == "backend":
                    try:
                        proc.send_signal(signal.CTRL_BREAK_EVENT)
                    except (OSError, ValueError):
                        pass
                    else:
                        try:
                            proc.wait(timeout=8)
                        except subprocess.TimeoutExpired:
                            pass
                if proc.poll() is None:
                    _kill_tree(tracked or proc.pid)
            else:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        # Whatever still holds the port (an orphan from an earlier panel run, or
        # the launcher child a single taskkill missed) is ours to clean up.
        for _attempt in range(3):
            busy = self.port_owners()
            if not busy:
                self.last_error = ""
                return True
            table = _windows_process_table()
            acted = False
            for pid in busy:
                if pid == tracked or _is_ours_or_child_of_ours(pid, table):
                    acted = _kill_tree(pid) or acted
            if not acted:
                break
            time.sleep(0.5)
        remaining = self.port_owners()
        if remaining:
            self.last_error = (
                f"Port {self.port} is still held by "
                + ", ".join(_describe_pid(pid) for pid in remaining)
                + ". That program is not Bayaan, so the panel will not kill it - "
                "close it (Task Manager) and try again."
            )
            return False
        self.last_error = ""
        return True


BACKEND_PROC = ServiceProcess("backend", backend_port())
FRONTEND_PROC = ServiceProcess("frontend", FRONTEND_PORT)


def _sync_backend_port() -> None:
    """Follow the .env the backend will actually read (ADR-0026).

    The operator can flip TLS (and therefore the port) in the panel and press
    Start without restarting the panel, so the watched port cannot be a
    module-level constant captured at import: it has to be re-resolved at every
    start/stop/status, or the panel polls 8000 while the server answers on 8443
    and reports a healthy backend as dead.
    """
    BACKEND_PROC.port = backend_port()


def backend_command(host: str) -> list[str]:
    python = resolve_python() or sys.executable
    # ADR-0026: tools/serve.py owns the TLS decision. uvicorn needs the
    # certificate at launch time, so the app cannot add HTTPS to itself; and
    # serve.py re-reads backend/.env, which keeps the panel and the launcher on
    # exactly the same behaviour.
    return [python, "-m", "bayaan_server.ops.serve", "--host", host]


def frontend_command(host: str) -> list[str]:
    node = resolve_node()
    vite_js = FRONTEND_DIR / "node_modules" / "vite" / "bin" / "vite.js"
    if node and vite_js.is_file():
        return [
            node,
            str(vite_js),
            "--host",
            host,
            "--port",
            str(FRONTEND_PORT),
            "--strictPort",
            "--clearScreen",
            "false",
        ]
    return [
        "npm.cmd",
        "run",
        "dev",
        "--",
        "--host",
        host,
        "--port",
        str(FRONTEND_PORT),
        "--strictPort",
    ]


def service_host() -> str:
    return "0.0.0.0" if lan_enabled() else DEFAULT_HOST


def start_backend() -> tuple[bool, str]:
    err = detect_backend_deps(resolve_python())
    if err is not None:
        return False, err
    _sync_backend_port()
    # The backend reads backend/.env at import time; log its timestamp so the
    # operator can see a restart really picked up the saved settings.
    if ENV_FILE.is_file():
        stamp = time.strftime("%H:%M:%S", time.localtime(ENV_FILE.stat().st_mtime))
        BACKEND_PROC.log_append(
            f"[panel] backend/.env last saved at {stamp}; the new process reads it now"
        )
    if tls_enabled():
        BACKEND_PROC.log_append(
            f"[panel] HTTPS is on (ADR-0026): serving https://<lan-ip>:{backend_port()} "
            f"and redirecting :{BACKEND_PORT} to it"
        )
    return BACKEND_PROC.start(backend_command(service_host()), BACKEND_DIR)


def start_frontend() -> tuple[bool, str]:
    node = resolve_node()
    vite_js = FRONTEND_DIR / "node_modules" / "vite" / "bin" / "vite.js"
    if not node and not vite_js.is_file():
        return False, (
            "Node.js or the frontend dependencies were not found. "
            "Install Node.js from https://nodejs.org, then run `npm install` "
            "inside the `frontend` folder."
        )
    return FRONTEND_PROC.start(frontend_command(service_host()), FRONTEND_DIR)


def stop_backend() -> bool:
    _sync_backend_port()
    return BACKEND_PROC.stop()


def stop_frontend() -> bool:
    return FRONTEND_PROC.stop()


def backend_ready() -> bool:
    url = backend_health_url()
    # Always bypass system HTTP/VPN proxies on loopback health checks: Windows
    # proxy settings otherwise route 127.0.0.1 through external proxies that
    # reject direct IPs with HTTP 400 and stall startup for 60s.
    handlers: list[urllib.request.BaseHandler] = [urllib.request.ProxyHandler({})]
    if url.startswith("https://"):
        # The LAN certificate is self-signed on purpose (ADR-0026); the panel is
        # asking its own machine whether it is up, not validating a public name.
        context = ssl._create_unverified_context()
        handlers.append(urllib.request.HTTPSHandler(context=context))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(url, timeout=2) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def frontend_ready() -> bool:
    try:
        with socket.create_connection((DEFAULT_HOST, FRONTEND_PORT), timeout=2):
            return True
    except Exception:  # noqa: BLE001
        return False


def wait_ready(check, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.4)
    return check()


def start_all() -> dict:
    """Start backend first, wait for it to be healthy, then start the frontend."""
    results: dict[str, str | None] = {"backend": None, "frontend": None}
    ok, err = start_backend()
    results["backend"] = None if ok else err
    if ok and not wait_ready(backend_ready, BACKEND_READY_TIMEOUT_S):
        BACKEND_PROC.last_error = (
            f"Backend started but /health did not answer in "
            f"{BACKEND_READY_TIMEOUT_S}s. See the Logs tab."
        )
    ok2, err2 = start_frontend()
    results["frontend"] = None if ok2 else err2
    if ok2 and not wait_ready(frontend_ready, FRONTEND_READY_TIMEOUT_S):
        FRONTEND_PROC.last_error = (
            f"Frontend started but :{FRONTEND_PORT} did not answer in "
            f"{FRONTEND_READY_TIMEOUT_S}s. See the Logs tab."
        )
    return results


def stop_all() -> dict[str, str | None]:
    """Stop both services and report which one (if any) could not be stopped."""
    failures: dict[str, str | None] = {"backend": None, "frontend": None}
    if not stop_frontend():
        failures["frontend"] = FRONTEND_PROC.last_error
    if not stop_backend():
        failures["backend"] = BACKEND_PROC.last_error
    return failures


def _stale_port_note(proc: ServiceProcess) -> str:
    """Explain a listener this panel does not own (BUG-PROC-001).

    Distinguishes a healthy Bayaan server started outside the panel (e.g. from
    the launcher before the panel opened) from a dead/stale holder, because the
    operator's next action differs.
    """
    if proc.running():
        return ""
    owners = proc.port_owners()
    if not owners:
        return ""
    healthy = backend_ready() if proc.name == "backend" else frontend_ready()
    if healthy:
        return (
            f"Bayaan's {proc.name} is already running on :{proc.port} "
            "(started outside this panel). Press Start to take it over, or Stop "
            "to shut it down."
        )
    return (
        f"Port {proc.port} is held by "
        + ", ".join(_describe_pid(pid) for pid in owners)
        + " but is not answering. Press Stop to reap it (if it is Bayaan) or "
        "close that program."
    )


def service_status() -> dict[str, Any]:
    _sync_backend_port()
    backend_note = BACKEND_PROC.last_error or _stale_port_note(BACKEND_PROC)
    frontend_note = FRONTEND_PROC.last_error or _stale_port_note(FRONTEND_PROC)
    return {
        "backend": {
            "running": BACKEND_PROC.running(),
            "ready": backend_ready() if BACKEND_PROC.running() else False,
            "error": backend_note,
            "port_pids": BACKEND_PROC.port_owners(),
        },
        "frontend": {
            "running": FRONTEND_PROC.running(),
            "ready": frontend_ready() if FRONTEND_PROC.running() else False,
            "error": frontend_note,
            "port_pids": FRONTEND_PROC.port_owners(),
        },
        "lan": lan_enabled(),
        "lan_ip": detect_lan_ip(),
        "host": service_host(),
        "backend_port": backend_port(),
        "backend_scheme": "https" if tls_enabled() else "http",
        "tls": tls_enabled(),
        # ADR-0026: the URL a phone must open for the microphone to be allowed.
        # The Vite dev server on :5173 stays http (fine on localhost, blocked on
        # a LAN IP), so telling the operator which one is "the real one" matters.
        "secure_url": (
            f"https://{detect_lan_ip()}:{backend_port()}" if tls_enabled() else None
        ),
        "frontend_port": FRONTEND_PORT,
        "panel_port": PANEL_PORT,
        "open_url": (
            f"http://localhost:{FRONTEND_PORT}/"
            if (FRONTEND_PROC.running() and frontend_ready())
            else None
        ),
    }
# ---------------------------------------------------------------------------
# HTTP API + UI
# ---------------------------------------------------------------------------

PANEL_TOKEN = os.environ.get("BAYAAN_PANEL_TOKEN") or os.urandom(16).hex()

#: HTTP header carrying the panel token (H-14-1 / SI-5: a header, never a URL).
PANEL_TOKEN_HEADER = "X-Bayaan-Panel-Token"

#: The one writable option whose value becomes a subprocess argv[0].
PIPER_EXEC_KEY = "BAYAAN_PROVIDERS__PIPER_EXEC"

#: Optional, per-install extension of the executable allowlist (§1.3 rule 1:
#: R1 may not add a config.py field, so this stays a panel-local env var).
ALLOWED_BIN_ROOTS_ENV = "BAYAAN_PANEL_ALLOWED_BIN_ROOTS"

#: Allowed origins are derived from the bound socket, not hard-coded (AC-R1-4).
#: Cached because it is computed per request and may resolve the LAN IP.
_ORIGIN_CACHE: dict[tuple[str, int], frozenset[str]] = {}


def _token_matches(presented: str | None) -> bool:
    """Constant-time token comparison on UTF-8 bytes (AC-R1-2).

    ``hmac.compare_digest`` needs bytes on both sides; a non-ASCII or surrogate
    token must be a mismatch, never a 500 (AI_HANDOFF:606).
    """
    if not isinstance(presented, str):
        return False
    try:
        return hmac.compare_digest(
            presented.encode("utf-8"), PANEL_TOKEN.encode("utf-8")
        )
    except UnicodeEncodeError:
        return False


def _allowed_origins(server_address: tuple[str, int]) -> frozenset[str]:
    """Origins the panel accepts, from its own bound host/port (AC-R1-4)."""
    host, port = str(server_address[0]), int(server_address[1])
    key = (host, port)
    cached = _ORIGIN_CACHE.get(key)
    if cached is not None:
        return cached
    hosts = {"127.0.0.1", "localhost", "::1"}
    if host not in ("0.0.0.0", "::", ""):
        hosts.add(host)
    if host in ("0.0.0.0", "::"):
        # LAN mode: the panel is reachable at the machine's LAN address too, so
        # the operator must not be locked out (AC-R1-4).
        lan_ip = detect_lan_ip()
        if lan_ip:
            hosts.add(lan_ip)
    machine = socket.gethostname()
    if machine:
        hosts.add(machine)
    origins = set()
    for name in hosts:
        if not name:
            continue
        literal = f"[{name}]" if ":" in name else name
        origins.add(f"http://{literal}:{port}")
    result = frozenset(origins)
    _ORIGIN_CACHE[key] = result
    return result


def _origin_allowed(origin: str | None, server_address: tuple[str, int]) -> bool:
    """A present ``Origin`` must be the panel's own; absent is allowed (AC-R1-3)."""
    if origin is None:
        return True
    candidate = origin.strip().rstrip("/").lower()
    if not candidate:
        return False
    return candidate in {o.lower() for o in _allowed_origins(server_address)}


def _content_type_is_json(content_type: str | None) -> bool:
    """``application/json`` with optional parameters, nothing else (AC-R1-5)."""
    if not content_type:
        return False
    mime = content_type.split(";", 1)[0].strip().lower()
    return mime == "application/json"


def _allowed_bin_roots() -> list[Path]:
    """Directories a writable executable path may resolve inside (AC-R1-7)."""
    roots = [PROJECT_ROOT.resolve()]
    extra = os.environ.get(ALLOWED_BIN_ROOTS_ENV, "")
    for part in extra.split(os.pathsep):
        candidate = part.strip()
        if not candidate:
            continue
        try:
            resolved = Path(candidate).expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _is_within(path: Path, roots: list[Path]) -> bool:
    for root in roots:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _executable_candidates(value: str) -> list[Path]:
    """Where a relative executable value could mean, in order of intent."""
    raw = Path(value)
    if raw.is_absolute():
        return [raw]
    candidates = [Path.cwd() / raw, PROJECT_ROOT / raw, BACKEND_DIR / raw]
    unique: list[Path] = []
    for candidate in candidates:
        if candidate not in unique:
            unique.append(candidate)
    return unique


def validate_executable(value: str) -> tuple[bool, str, str | None]:
    """Accept a binary path only inside the allowlist (AC-R1-7).

    A bare command name is resolved through ``PATH`` and then containment-checked;
    an explicit path is resolved against the panel's working directory, the repo
    root and ``backend/``. Everything else is refused with a message naming the
    allowed locations — never written to ``.env``.
    """
    roots = _allowed_bin_roots()
    allowed_text = ", ".join(str(root) for root in roots)
    if not value:
        return (
            False,
            "",
            f"Enter a path to the executable. Allowed location(s): {allowed_text}.",
        )
    path_like = ("/" in value) or ("\\" in value) or (":" in value)
    if not path_like:
        found = shutil.which(value)
        if not found:
            return (
                False,
                "",
                f"'{value}' was not found on PATH. Allowed location(s): {allowed_text}.",
            )
        resolved = Path(found)
    else:
        resolved = None
        for candidate in _executable_candidates(value):
            try:
                candidate_resolved = candidate.resolve()
            except (OSError, RuntimeError):
                continue
            if candidate_resolved.exists():
                resolved = candidate_resolved
                break
        if resolved is None:
            first = _executable_candidates(value)[0]
            return (
                False,
                "",
                f"'{value}' does not exist (looked for {first}). "
                f"Allowed location(s): {allowed_text}.",
            )
    if not _is_within(resolved, roots):
        return (
            False,
            "",
            f"'{value}' resolves to {resolved}, which is outside the allowed "
            f"location(s): {allowed_text}. Set {ALLOWED_BIN_ROOTS_ENV} to add a "
            f"directory if the executable legitimately lives elsewhere.",
        )
    return True, value, None


_REDACT_ENV_CACHE: tuple[tuple[int, int] | None, list[str]] = (None, [])
_REDACT_PATTERNS = (
    re.compile(r"(Bearer\s+)[^\s\"',;]+", re.IGNORECASE),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(/bot)[0-9]+:[A-Za-z0-9_-]+"),
    re.compile(r"([?&]token=)[^&\s\"']+"),
)
_MAX_JSON_BODY_BYTES = 1024 * 1024  # 1 MiB cap for local control-panel POSTs


def _cached_env_secrets() -> list[str]:
    global _REDACT_ENV_CACHE
    try:
        st = ENV_FILE.stat()
        sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    cached_sig, cached_vals = _REDACT_ENV_CACHE
    if sig == cached_sig:
        return cached_vals
    values = [v for v in read_env_values(ENV_FILE).values() if len(v) >= 6]
    # Scrub longest secrets first to avoid partial substring residue.
    values.sort(key=len, reverse=True)
    _REDACT_ENV_CACHE = (sig, values)
    return values


def _redact(line: str) -> str:
    """Unconditionally hide stored secret values and common token shapes in log lines."""
    for secret in _cached_env_secrets():
        if secret in line:
            line = line.replace(secret, "••••••")
    line = _REDACT_PATTERNS[0].sub(r"\1••••••", line)
    line = _REDACT_PATTERNS[1].sub("••••••", line)
    line = _REDACT_PATTERNS[2].sub(r"\1••••••", line)
    line = _REDACT_PATTERNS[3].sub(r"\1••••••", line)
    return line


def build_options_payload(env_file: Path | None = None) -> dict:
    """Assemble the options payload for the UI. Secret values are never
    transmitted, only whether they are currently set (source == 'env')."""
    env_values = read_env_values(env_file or ENV_FILE)
    options = build_options()
    for opt in options:
        value = env_values.get(opt["key"])
        if value is None:
            opt.update({"value": opt["default"], "source": "default"})
        else:
            opt.update({"value": value, "source": "env"})
        if opt["secret"]:
            opt["value"] = ""  # UI shows "set"/"empty" instead
    return {"options": options, "env_file": str(env_file or ENV_FILE)}


class PanelHandler(BaseHTTPRequestHandler):
    """Local-only handler. The panel is bound to DEFAULT_HOST (127.0.0.1)."""

    server_version = "BayaanPanel/1.0"

    def log_message(self, fmt, *args):  # noqa: A003 - silence default logging
        return

    def _send_json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_page(self) -> None:
        # AC-R1-6: the token reaches the panel's own JavaScript as a header
        # value, injected per response. It is never in the URL, the query string
        # or a Location, and log_message() below is silenced.
        body = PAGE_HTML.replace("{__PANEL_TOKEN__}", json.dumps(PANEL_TOKEN))
        # ADR-0026: label the log pane with the port that is actually serving.
        body = body.replace("__BACKEND_PORT__", str(backend_port()))
        payload = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _read_json(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            if length > _MAX_JSON_BODY_BYTES:
                self._send_json({"error": "Request body too large"}, status=413)
                return None
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def _api_allowed(self) -> bool:
        """Origin (AC-R1-3), token (AC-R1-1/2) and JSON body (AC-R1-5) gates.

        Order matters: the Origin is decided first so a cross-origin page is
        refused before any credential is examined; the token is required on GET
        and POST alike; the content type is checked before the body is read, so
        the classic ``no-cors`` ``text/plain`` POST never reaches ``json.loads``.
        Every refusal is a clear status, never a silent 200 (MS-L3702).
        """
        address = self.server.server_address  # type: ignore[attr-defined]
        if not _origin_allowed(self.headers.get("Origin"), address):
            self._send_json({"error": "Forbidden origin"}, status=403)
            return False
        presented = self.headers.get(PANEL_TOKEN_HEADER)
        if presented is None:
            self._send_json({"error": "Panel token required"}, status=401)
            return False
        if not _token_matches(presented):
            self._send_json({"error": "Invalid panel token"}, status=403)
            return False
        if self.command == "POST" and not _content_type_is_json(
            self.headers.get("Content-Type")
        ):
            self._send_json(
                {"error": "Content-Type must be application/json"}, status=415
            )
            return False
        return True

    def _options_payload(self) -> dict:
        return build_options_payload(ENV_FILE)

    def do_GET(self):  # noqa: C901 - small route table
        from urllib.parse import parse_qs, urlparse

        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            return self._send_page()
        if path.startswith("/api/") and not self._api_allowed():
            return
        if path == "/api/status":
            return self._send_json(service_status())
        if path == "/api/options":
            return self._send_json(self._options_payload())
        if path == "/api/logs":
            query = parse_qs(parsed.query)
            service = query.get("service", ["backend"])[0]
            since = int(query.get("since", ["0"])[0] or "0")
            proc = BACKEND_PROC if service == "backend" else FRONTEND_PROC
            tail, seq = proc.log_tail(since)
            lines = [{"id": i, "text": _redact(t)} for i, t in tail]
            return self._send_json({"lines": lines, "next": seq, "service": service})
        return self._send_json({"error": "Not found"}, status=404)

    def do_POST(self):  # noqa: C901 - small route table
        from urllib.parse import urlparse

        if not self._api_allowed():
            return
        path = urlparse(self.path).path
        payload = self._read_json()
        if payload is None:
            return
        if path == "/api/process":
            return self._handle_process(payload)
        if path == "/api/save":
            return self._handle_save(payload)
        if path == "/api/lan":
            enabled = bool(payload.get("enabled", False))
            need_restart = bool(BACKEND_PROC.running() or FRONTEND_PROC.running())
            set_lan_enabled(enabled)
            return self._send_json(
                {
                    "ok": True,
                    "lan": enabled,
                    "notice": (
                        "Servers are running; restart them for the new address "
                        "to take effect."
                        if need_restart
                        else ""
                    ),
                }
            )
        if path == "/api/log-clear":
            service = payload.get("service", "backend")
            proc = BACKEND_PROC if service == "backend" else FRONTEND_PROC
            proc.clear_log()
            return self._send_json({"ok": True})
        return self._send_json({"error": "Not found"}, status=404)

    def _handle_process(self, payload: dict) -> None:
        action = payload.get("action")
        service = payload.get("service", "all")
        if action == "start":
            if service in ("backend", "frontend", "all"):
                # Start in a background thread so the browser request returns
                # immediately; the UI polls /api/status until services are ready.
                threading.Thread(
                    target=self._start_async, args=(service,), daemon=True
                ).start()
                return self._send_json({"ok": True, "starting": service})
            return self._send_json({"error": f"Unknown service {service}"}, status=400)
        if action == "stop":
            if service == "all":
                result = stop_all()
            elif service == "backend":
                result = {"backend": None if stop_backend() else BACKEND_PROC.last_error}
            else:
                result = {
                    "frontend": None if stop_frontend() else FRONTEND_PROC.last_error
                }
            failures = {k: v for k, v in result.items() if v}
            # BUG-PROC-001: report a stop that did NOT free the port instead of
            # claiming success while an orphan keeps serving the old settings.
            return self._send_json({"ok": not failures, "errors": failures})
        return self._send_json({"error": f"Unknown action {action}"}, status=400)

    def _start_async(self, service: str) -> None:
        if service in ("backend", "all"):
            ok, err = start_backend()
            if not ok:
                BACKEND_PROC.last_error = err
            elif not wait_ready(backend_ready, BACKEND_READY_TIMEOUT_S):
                BACKEND_PROC.last_error = (
                    f"Backend started but /health did not answer in "
                    f"{BACKEND_READY_TIMEOUT_S}s. See the Logs tab."
                )
        if service in ("frontend", "all"):
            ok, err = start_frontend()
            if not ok:
                FRONTEND_PROC.last_error = err
            elif not wait_ready(frontend_ready, FRONTEND_READY_TIMEOUT_S):
                FRONTEND_PROC.last_error = (
                    f"Frontend started but :{FRONTEND_PORT} did not answer in "
                    f"{FRONTEND_READY_TIMEOUT_S}s. See the Logs tab."
                )

    def _handle_save(self, payload: dict) -> None:
        values = payload.get("values", {})
        options = [opt for opt in build_options() if not opt["secret"]]
        options_map = {opt["key"]: opt for opt in options}
        updates: dict[str, str] = {}
        errors: list[dict] = []
        for key, raw in values.items():
            opt = options_map.get(key)
            if opt is None or raw is None:
                continue  # unchanged / unknown / secret
            ok, saved, err = validate_value(opt, raw)
            if ok:
                updates[key] = saved
            else:
                errors.append({"key": key, "error": err or "Invalid value"})
        if errors:
            return self._send_json({"ok": False, "errors": errors}, status=400)
        changed = apply_env_updates(ENV_FILE, updates)
        return self._send_json({"ok": True, "changed": changed})
# ---------------------------------------------------------------------------
# UI — one self-contained page using the Bayaan design tokens.
# ---------------------------------------------------------------------------

_PAGE_CSS = r"""
:root {
  --bg:#0f1310; --surface:#161c17; --surface-2:#1b231d;
  --border:#26302a; --border-strong:#36443b;
  --text:#e7ece6; --text-2:#b4bdb2; --muted:#8d988c;
  --primary:#1c6d4d; --primary-hover:#23825d; --primary-strong:#2fa376;
  --primary-soft:rgba(47,163,118,.13); --primary-line:rgba(47,163,118,.3);
  --accent:#34d399; --accent-ring:rgba(52,211,153,.2);
  --success:#4ade80; --success-soft:rgba(74,222,128,.12);
  --warning:#f0b84e; --warning-soft:rgba(240,184,78,.12);
  --danger:#f5847b; --danger-soft:rgba(245,132,123,.13);
  --gold:#f2c94c; --green:#1c6d4d;
}
* { box-sizing:border-box; }
html,body { margin:0; padding:0; }
body {
  background:var(--bg); color:var(--text);
  font-family:"Segoe UI",system-ui,-apple-system,sans-serif;
  font-size:14px; line-height:1.5;
  display:flex; flex-direction:column; min-height:100vh;
}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-thumb{background:var(--border-strong);border-radius:999px}

.dash-nav {
  display:flex; align-items:center; justify-content:space-between; gap:12px;
  padding:12px 24px; background:var(--surface);
  border-bottom:1px solid var(--border); position:sticky; top:0; z-index:50;
  flex-wrap:wrap;
}
.nav-brand{display:flex;align-items:center;gap:12px}
.brand-badge{
  background:var(--primary); color:var(--gold); font-weight:800;
  font-size:13px; letter-spacing:.12em; padding:5px 11px; border-radius:7px;
}
.brand-title{font-weight:700;font-size:15px}
.nav-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.pill{
  display:inline-flex; align-items:center; gap:6px; padding:4px 10px;
  border-radius:999px; font-size:12px; font-weight:600; white-space:nowrap;
  border:1px solid var(--border-strong);
}
.pill.on{background:var(--success-soft);color:var(--success);border-color:transparent}
.pill.off{background:var(--danger-soft);color:var(--danger);border-color:transparent}
.pill.starting{background:var(--warning-soft);color:var(--warning);border-color:transparent}
.pill .dot{width:8px;height:8px;border-radius:50%;background:currentColor}

.layout{flex:1;display:grid;grid-template-columns:340px 1fr;gap:18px;padding:18px 24px}
@media (max-width:980px){ .layout{grid-template-columns:1fr} }
.side{display:flex;flex-direction:column;gap:14px}
.main{display:flex;flex-direction:column;gap:14px;min-width:0}

.card{
  background:var(--surface); border:1px solid var(--border);
  border-radius:12px; padding:16px; display:flex; flex-direction:column; gap:12px;
}
.card h2{margin:0;font-size:15px;font-weight:700}
.card .sub{color:var(--muted);font-size:12px;margin:0}

.hero{display:flex;flex-direction:column;gap:12px}
.hero-buttons{display:flex;gap:10px;flex-wrap:wrap}
.btn{
  border:1px solid var(--border-strong); background:var(--surface-2);
  color:var(--text); border-radius:9px; padding:8px 16px; font-size:14px;
  font-weight:600; cursor:pointer; transition:filter .12s, transform .03s;
}
.btn:hover{border-color:var(--primary);color:var(--primary-strong)}
.btn:active{transform:translateY(.5px)}
.btn:disabled{opacity:.55;cursor:not-allowed}
.btn-primary{background:var(--primary);color:#fff;border-color:transparent}
.btn-primary:hover{background:var(--primary-hover);color:#fff}
.btn-live{background:#d43b2e;color:#fff;font-weight:700;border-color:transparent}
.btn-live:hover{background:#b9362a;color:#fff}
.btn-lg{font-size:16px;padding:12px 22px;border-radius:11px}
.btn-danger{background:var(--danger);color:#fff;border-color:transparent}
.btn-danger:hover{background:#d4594e}
.btn-sm{font-size:12px;padding:5px 10px;border-radius:7px;border:1px solid var(--border-strong)}

.service-row{
  display:flex; align-items:center; gap:10px; padding:10px 0;
  border-bottom:1px solid var(--border);
}
.service-row:last-child{border-bottom:none}
.service-info{flex:1;min-width:0}
.service-name{font-weight:600}
.service-meta{color:var(--muted);font-size:12px}

.switch{position:relative;display:inline-block;width:44px;height:24px;flex:none}
.switch input{opacity:0;width:0;height:0}
.slider{
  position:absolute;cursor:pointer;inset:0;background:var(--border-strong);
  transition:.15s;border-radius:999px;
}
.slider:before{
  content:"";position:absolute;height:18px;width:18px;left:3px;bottom:3px;
  background:#fff;transition:.15s;border-radius:50%;
}
input:checked + .slider{background:var(--primary)}
input:checked + .slider:before{transform:translateX(20px)}
input:focus + .slider{box-shadow:0 0 0 3px var(--accent-ring)}

.tabs{display:flex;gap:6px;border-bottom:1px solid var(--border);padding-bottom:8px}
.tab-btn{
  border:1px solid transparent; background:transparent; color:var(--muted);
  padding:7px 14px; border-radius:8px; font-size:13px; font-weight:600; cursor:pointer;
}
.tab-btn.active{background:var(--surface-2);color:var(--text);border-color:var(--border-strong)}
.tab-panel{display:none}
.tab-panel.active{display:block}

.searchbar{
  width:100%; padding:9px 12px; border-radius:9px; border:1px solid var(--border-strong);
  background:var(--surface-2); color:var(--text); font-size:13px;
}
.searchbar::placeholder{color:var(--muted)}

.group{margin-bottom:18px}
.group-title{
  font-size:12px; font-weight:700; text-transform:uppercase; letter-spacing:.08em;
  color:var(--gold); margin:14px 0 6px;
}
.opt-row{
  display:grid; grid-template-columns:minmax(240px,1.2fr) minmax(200px,1fr); gap:14px;
  padding:11px 0; border-bottom:1px solid var(--border); align-items:center;
}
.opt-row.dirty{background:var(--primary-soft);border-radius:8px;padding-left:8px}
.opt-desc{color:var(--muted);font-size:12px;margin-top:2px}
.opt-key{font-family:Consolas,monospace;font-weight:600;font-size:12px;color:var(--text-2);word-break:break-all}
.opt-control{display:flex;flex-direction:column;gap:4px;align-items:flex-start}
.opt-input{
  width:100%; padding:7px 10px; border-radius:8px; border:1px solid var(--border-strong);
  background:var(--surface-2); color:var(--text); font-size:13px;
}
.opt-input:focus{outline:none;border-color:var(--primary-strong)}
.check-label{display:flex;gap:8px;align-items:center;cursor:pointer;font-size:13px;gap:10px}
.lang-picker{display:flex;flex-wrap:wrap;gap:6px}
.lang-chip{
  display:inline-flex; align-items:center; gap:6px; padding:5px 10px; border-radius:999px;
  border:1px solid var(--border-strong); background:var(--surface-2); cursor:pointer; font-size:12px;
}
.lang-chip.on{border-color:var(--primary-strong); background:var(--primary-soft); font-weight:600}

.savebar{
  position:sticky; bottom:14px; display:flex; gap:10px; align-items:center;
  background:var(--surface); border:1px solid var(--border-strong); border-radius:12px;
  padding:12px 16px; margin:10px 24px 0; flex-wrap:wrap;
  box-shadow:0 4px 20px rgba(0,0,0,.4);
}
.savebar .hint{color:var(--warning);font-size:12px;flex:1;min-width:200px}
.notice{padding:9px 12px; border-radius:9px; font-size:13px; display:none}
.notice.show{display:block}
.notice.ok{background:var(--success-soft);color:var(--success)}
.notice.err{background:var(--danger-soft);color:var(--danger)}

.logs-wrap{display:flex;flex-direction:column;gap:10px}
.log-meta{display:flex;justify-content:space-between;align-items:center;gap:10px}
.log-pane{
  background:#0b0e0b; border:1px solid var(--border); border-radius:10px;
  font-family:Consolas,monospace; font-size:12px; padding:10px 12px;
  height:240px; overflow:auto; white-space:pre-wrap; word-break:break-word;
  color:var(--text-2);
}
.footer{
  padding:14px 24px; border-top:1px solid var(--border); color:var(--muted);
  font-size:12px; text-align:center;
}
"""
_PAGE_BODY = r"""
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bayaan Control Panel</title>
<style>
{__CSS__}
</style>
</head>
<body>
<nav class="dash-nav">
  <div class="nav-brand">
    <span class="brand-badge">BAYAAN</span>
    <span class="brand-title">Control Panel</span>
  </div>
  <div class="nav-actions">
    <span id="lanPill" class="pill off"><span class="dot"></span>Local</span>
    <span id="bePill" class="pill off"><span class="dot"></span>Backend</span>
    <span id="fePill" class="pill off"><span class="dot"></span>Frontend</span>
  </div>
</nav>

<div class="layout">
  <aside class="side">
    <div class="card">
      <h2>Bayaan</h2>
      <p class="sub">Starts the backend (the brain) first, then the frontend (the website).</p>
      <div class="hero-buttons">
        <button id="startAllBtn" class="btn btn-primary btn-lg">▶ Start Bayaan</button>
        <button id="stopAllBtn" class="btn btn-danger btn-lg">■ Stop Bayaan</button>
      </div>
      <button id="openBtn" class="btn btn-lg" disabled>Open Bayaan</button>
      <div id="heroNotice" class="notice"></div>
    </div>

    <div class="card">
      <h2>Services</h2>
      <div id="services"><p class="sub">Loading…</p></div>
      <p class="sub">Use the individual Start/Stop buttons when you only need one of the two.</p>
    </div>

    <div class="card">
      <h2>Phones on the same Wi-Fi</h2>
      <p class="sub">OFF by default: Bayaan then only works on this PC (127.0.0.1). Turn this on only when you are ready to allow phones/tablets on your network to connect. The control panel itself always stays on 127.0.0.1.</p>
      <label class="check-label">
        <span class="switch"><input type="checkbox" id="lanToggle"><span class="slider"></span></span>
        Allow phones to connect
      </label>
      <p id="lanNotice" class="notice"></p>
      <p class="sub">When on, remember to set <b>BAYAAN_PUBLIC_BASE_URL</b> in Settings to your PC's LAN address so QR codes work from phones.</p>
    </div>
  </aside>

  <main class="main">
    <div class="card">
      <div class="tabs">
        <button class="tab-btn active" data-tab="settings">Settings</button>
        <button class="tab-btn" data-tab="logs">Logs</button>
      </div>

      <div class="tab-panel active" id="tab-settings">
        <input id="search" class="searchbar" type="text" placeholder="Search settings, e.g. TTS, port, key…">
        <div id="options"></div>
      </div>

      <div class="tab-panel" id="tab-logs">
        <div class="logs-wrap">
          <div class="log-meta">
            <h2>Backend — uvicorn (port __BACKEND_PORT__)</h2>
            <button class="btn btn-sm" data-clear="backend">Clear</button>
          </div>
          <div class="log-pane" id="log-backend"></div>
          <div class="log-meta">
            <h2>Frontend — Vite (port 5173)</h2>
            <button class="btn btn-sm" data-clear="frontend">Clear</button>
          </div>
          <div class="log-pane" id="log-frontend"></div>
        </div>
      </div>
    </div>
  </main>
</div>

<div id="savebar" class="savebar" hidden>
  <span class="hint">Changes are saved to backend/.env. Restart the servers for them to take effect.</span>
  <button id="discardBtn" class="btn">Discard</button>
  <button id="saveBtn" class="btn btn-primary">Save settings</button>
</div>

<footer class="footer">
  Bayaan Control Panel · runs locally on this PC · settings apply after a server restart
</footer>

<script>
{__JS__}
</script>
</body>
</html>
"""
_PAGE_JS = r"""
// SEC S-1 (AC-R1-6): injected per response by _send_page(). The token is a
// header value only - it never appears in a URL and is never logged.
const PANEL_TOKEN = {__PANEL_TOKEN__};
let status = null;
let options = [];
let edited = {};       // key -> new value (only changed fields)
let logCursor = { backend: 0, frontend: 0 };

async function api(path, body) {
  const headers = { "X-Bayaan-Panel-Token": PANEL_TOKEN };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const req = {
    method: body === undefined ? "GET" : "POST",
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  };
  const res = await fetch(path, req);
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 || res.status === 403) {
    // The token is per panel run; a stale page after a restart must say so
    // rather than failing silently.
    notice("err", "Panel session expired — reload this page to reconnect.");
  }
  if (!res.ok) throw new Error((data && (data.error || (data.errors && JSON.stringify(data.errors)))) || ("HTTP " + res.status));
  return data;
}

function el(id) { return document.getElementById(id); }
function pill(id, state, label) {
  const map = { on: ["on", label], off: ["off", label], starting: ["starting", label + "…"] };
  const [cls, text] = map[state] || map.off;
  const node = el(id);
  node.className = "pill " + cls;
  node.innerHTML = '<span class="dot"></span>' + text;
}
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
}
function notice(kind, msg) {
  const node = el("heroNotice");
  node.className = "notice show " + kind;
  node.textContent = msg;
  clearTimeout(window.__nt);
  window.__nt = setTimeout(() => { node.className = "notice"; }, 8000);
}

async function refreshStatus() {
  try {
    const st = await api("/api/status");
    status = st;
    const be = st.backend, fe = st.frontend;
    pill("bePill", be.running ? (be.ready ? "on" : "starting") : "off", "Backend");
    pill("fePill", fe.running ? (fe.ready ? "on" : "starting") : "off", "Frontend");
    pill("lanPill", st.lan ? "on" : "off", st.lan ? "LAN enabled" : "Local only");
    el("lanToggle").checked = !!st.lan;
    const openBtn = el("openBtn");
    openBtn.disabled = !st.open_url;
    openBtn.textContent = st.open_url ? "Open Bayaan" : (fe.running ? "Waiting for frontend…" : "Open Bayaan");
    if (be.error || fe.error) notice("err", [be.error, fe.error].filter(Boolean).join(" | "));
    renderServices(st);
  } catch (e) { /* transient */ }
}

function renderServices(st) {
  const wrap = el("services");
  const rows = ["backend", "frontend"].map((name) => {
    const info = st[name];
    const state = info.running ? (info.ready ? "on" : "starting") : "off";
    const label =
      name === "backend"
        ? // ADR-0026: the backend is on the HTTPS port when TLS is on, and the
          // plain port only redirects - say which one is serving.
          `Backend · port ${st.backend_port}${st.backend_scheme === "https" ? " (HTTPS)" : ""}`
        : "Frontend · port 5173";
    const stateText = info.running ? (info.ready ? "Running" : "Starting…") : "Stopped";
    const verb = info.running ? "Stop" : "Start";
    return `<div class="service-row">
      <span class="pill ${state}"><span class="dot"></span>${stateText}</span>
      <div class="service-info">
        <div class="service-name">${label}</div>
        <div class="service-meta">${esc(info.error || "")}</div>
      </div>
      <button class="btn btn-sm" onclick="toggleService('${name}')">${verb}</button>
    </div>`;
  }).join("");
  wrap.innerHTML = rows;
}

async function toggleService(name) {
  const running = status && status[name] && status[name].running;
  await api("/api/process", { action: running ? "stop" : "start", service: name });
  refreshStatus();
}

function groupTitle(group) {
  const g = (group || "").replace("BAYAAN_", "");
  return g.split("__")[0] || "Core";
}
function renderOptions() {
  const q = (el("search").value || "").toLowerCase();
  const groups = {};
  for (const opt of options) {
    const g = groupTitle(opt.key);
    (groups[g] = groups[g] || []).push(opt);
  }
  let html = "";
  for (const [g, list] of Object.entries(groups)) {
    const visible = list.filter(o =>
      !q ||
      (o.key || "").toLowerCase().includes(q) ||
      (o.description || "").toLowerCase().includes(q) ||
      (o.name || "").toLowerCase().includes(q));
    if (!visible.length) continue;
    html += `<div class="group"><div class="group-title">${esc(g)}</div>`;
    for (const opt of visible) html += optRow(opt);
    html += "</div>";
  }
  el("options").innerHTML = html || '<p class="sub">No settings match your search.</p>';
  updateSavebar();
  // Re-bind after every render: the rows are recreated on each change, so a
  // listener attached only once (at load) would stop working after the first
  // edit.
  document.querySelectorAll("[data-key]").forEach((node) => {
    const opt = options.find((o) => o.key === node.dataset.key);
    if (opt) bindRow(opt);
  });
}

function parseListValue(raw) {
  try {
    const parsed = JSON.parse(raw || "[]");
    return Array.isArray(parsed) ? parsed.map(String) : [];
  } catch (_e) {
    return [];
  }
}

function optRow(opt) {
  const dirty = edited[opt.key] !== undefined;
  // A pending edit wins over the server value: re-rendering (search box, save,
  // discard) must never silently drop what the operator just typed.
  const pending = dirty ? edited[opt.key] : opt.value;
  const desc = opt.description ? `<div class="opt-desc">${esc(opt.description)}</div>` : "";
  let control = "";
  const key = `data-key="${esc(opt.key)}"`;
  if (opt.kind === "bool") {
    const checked = pending === "true" || pending === "1";
    control = `<label class="check-label">
      <span class="switch"><input type="checkbox" ${key} ${checked ? "checked" : ""}><span class="slider"></span></span>
      ${checked ? "Enabled" : "Disabled"}</label>`;
  } else if (opt.kind === "select") {
    control = `<select ${key} class="opt-input">${opt.choices.map(c =>
      `<option value="${esc(c)}" ${String(pending) === String(c) ? "selected" : ""}>${esc(c)}</option>`).join("")}</select>`;
  } else if (opt.kind === "list" && Array.isArray(opt.choices) && opt.choices.length) {
    // ADR-0017: curated pick-list (languages) - tick, never type. The hidden
    // input keeps the JSON value the rest of the panel already reads/writes.
    const selected = parseListValue(pending);
    const chips = opt.choices.map(c => {
      const on = selected.includes(c.code);
      return `<label class="lang-chip ${on ? "on" : ""}" title="${esc(c.english)}">
        <input type="checkbox" class="lang-chip-box" data-code="${esc(c.code)}" ${on ? "checked" : ""}>
        ${esc(c.label)} <span class="sub">(${esc(c.code)})</span></label>`;
    }).join("");
    control = `<div class="lang-picker">${chips}</div>
      <input type="hidden" ${key} value="${esc(JSON.stringify(selected))}">`;
  } else if (opt.secret) {
    control = `<input type="password" ${key} class="opt-input" value="" placeholder="${dirty ? "new value set — type to replace" : (opt.source === "env" ? "•••••• set — type to replace" : "empty (default)")}">`;
  } else {
    control = `<input type="text" ${key} class="opt-input" value="${esc(pending)}" placeholder="${esc(opt.default)}">`;
  }
  return `<div class="opt-row ${dirty ? "dirty" : ""}">
    <div><div class="opt-key">${esc(opt.key)}</div>${desc}</div>
    <div class="opt-control">${control}</div>
  </div>`;
}

function applyEdit(opt, v) {
  if (opt.secret) {
    if (v) edited[opt.key] = v; else delete edited[opt.key];
  } else if (v === opt.value) {
    delete edited[opt.key];
  } else {
    edited[opt.key] = v;
  }
}

function syncRow(opt) {
  // Update only what changed: the dirty highlight and the save bar. Re-rendering
  // the whole list here would destroy the focused input after every keystroke,
  // which made the panel feel like it "could not change" a setting.
  const node = document.querySelector(`[data-key="${CSS.escape(opt.key)}"]`);
  const row = node ? node.closest(".opt-row") : null;
  if (row) row.classList.toggle("dirty", edited[opt.key] !== undefined);
  updateSavebar();
}

function bindRow(opt) {
  const node = document.querySelector(`[data-key="${CSS.escape(opt.key)}"]`);
  if (!node) return;
  const read = () => (opt.kind === "bool" ? (node.checked ? "true" : "false") : node.value);
  node.addEventListener("input", () => {
    applyEdit(opt, read());
    syncRow(opt);
  });
  node.addEventListener("change", () => {
    applyEdit(opt, read());
    syncRow(opt);
  });
  // ADR-0017 curated list picker: each chip writes the hidden JSON input, so
  // the saved value stays a normal JSON list the server already validates.
  const picker = node.parentElement;
  if (picker) {
    picker.querySelectorAll(".lang-chip-box").forEach((box) => {
      box.addEventListener("change", () => {
        // Catalog order (DOM order), not click order: the configured order is
        // what worshippers see on the room page.
        const codes = Array.from(picker.querySelectorAll(".lang-chip-box"))
          .filter((b) => b.checked)
          .map((b) => b.dataset.code);
        // Keep the hidden JSON input in sync with what we save, so the DOM and
        // `edited` can never disagree.
        node.value = JSON.stringify(codes);
        applyEdit(opt, JSON.stringify(codes));
        // Toggle the chips in place - never re-render while the operator works.
        picker.querySelectorAll(".lang-chip").forEach((chip) => {
          const inner = chip.querySelector(".lang-chip-box");
          chip.classList.toggle("on", Boolean(inner && inner.checked));
        });
        syncRow(opt);
      });
    });
  }
}

function updateSavebar() {
  el("savebar").hidden = Object.keys(edited).length === 0;
}

async function saveSettings() {
  try {
    const res = await api("/api/save", { values: edited });
    if (res.ok) {
      edited = {};
      notice("ok", "Saved " + res.changed.length + " setting(s) to backend/.env. Restart the servers to apply.");
      loadOptions();
    }
  } catch (e) {
    notice("err", "Save failed: " + e.message);
  }
}

async function loadOptions() {
  try {
    const data = await api("/api/options");
    options = data.options;
    // renderOptions() binds every row it renders.
    renderOptions();
  } catch (e) {
    el("options").innerHTML = '<p class="notice err show">Could not load settings: ' + esc(e.message) + '</p>';
  }
}

async function refreshLog(name) {
  try {
    const data = await api(`/api/logs?service=${name}&since=${logCursor[name]}`);
    const pane = el("log-" + name);
    for (const line of data.lines) pane.textContent += line.text + "\n";
    pane.scrollTop = pane.scrollHeight;
    logCursor[name] = data.next;
  } catch (e) { /* polling */ }
}

async function clearLog(name) {
  await api("/api/log-clear", { service: name });
  logCursor[name] = 0;
  el("log-" + name).textContent = "";
}

el("startAllBtn").addEventListener("click", async () => {
  notice("ok", "Starting backend first, then frontend… this can take up to a minute.");
  try {
    const res = await api("/api/process", { action: "start", service: "all" });
    if (res.ok) notice("ok", "Servers started.");
    refreshStatus();
  } catch (e) { notice("err", e.message); }
});
el("stopAllBtn").addEventListener("click", async () => {
  try {
    await api("/api/process", { action: "stop", service: "all" });
    notice("ok", "Servers stopped.");
    refreshStatus();
  } catch (e) { notice("err", e.message); }
});
el("openBtn").addEventListener("click", () => {
  if (status && status.open_url) window.open(status.open_url, "_blank");
});
el("lanToggle").addEventListener("change", async (e) => {
  try {
    const res = await api("/api/lan", { enabled: e.target.checked });
    if (res.notice) notice("err", res.notice);
    refreshStatus();
  } catch (err) { e.target.checked = !e.target.checked; notice("err", err.message); }
});
el("saveBtn").addEventListener("click", saveSettings);
el("discardBtn").addEventListener("click", () => { edited = {}; loadOptions(); });
el("search").addEventListener("input", renderOptions);
document.querySelectorAll(".tab-btn").forEach((btn) =>
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === "tab-" + btn.dataset.tab));
  })
);
document.querySelectorAll("[data-clear]").forEach((btn) =>
  btn.addEventListener("click", () => clearLog(btn.dataset.clear))
);

loadOptions();
setInterval(refreshStatus, 2500);
setInterval(() => { refreshLog("backend"); refreshLog("frontend"); }, 1500);
refreshStatus();
"""
PAGE_HTML = (
    _PAGE_BODY.replace("{__CSS__}", _PAGE_CSS).replace("{__JS__}", _PAGE_JS)
)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _install_exit_hooks(keep_running: bool) -> None:
    """Stop the servers when the panel is closed from the window/signal too.

    Ctrl+C raises ``KeyboardInterrupt`` (handled by ``run_panel``'s ``finally``);
    closing the console window or a ``taskkill`` on the panel arrives as
    SIGBREAK/SIGTERM, which would otherwise kill the panel and leave the
    servers orphaned (BUG-PROC-001).
    """
    if keep_running:
        return

    def _on_signal(_signum, _frame) -> None:  # noqa: ANN001 - signal handler
        try:
            stop_all()
        finally:
            os._exit(0)

    for name in ("SIGBREAK", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _on_signal)
        except (OSError, ValueError, RuntimeError):
            pass


def run_panel(
    port: int = PANEL_PORT,
    open_browser: bool = True,
    keep_running: bool = False,
    *,
    auto_start: bool = False,
    open_app: bool = False,
    kill_foreign: bool = False,
) -> int:
    """Start the local-only panel server; blocks until Ctrl+C.

    ``keep_running=True`` leaves the servers up when the panel closes (the old
    behaviour). The default stops them, because Windows does not kill children
    when the parent exits and orphans silently served stale settings
    (BUG-PROC-001).
    """
    prevent_windows_sleep()
    _install_exit_hooks(keep_running)

    if auto_start:
        report = free_ports(kill_foreign=kill_foreign)
        for note in report["stopped"]:
            print(f"  [Cleaned] Stopped previous Bayaan process: {note}")
        if not report["ok"]:
            print("\n  [X] Cannot start because a port is busy:")
            for note in report["blocked"]:
                print(f"      - {note}")
            print(
                "\n  Close that program, or run:  Start Bayaan.bat --kill-foreign"
            )
            return 2

    bak = auto_backup_database()
    if bak:
        print(f"  [Backup]  Database snapshot saved to {Path(bak).name}")

    server = ThreadingHTTPServer((DEFAULT_HOST, port), PanelHandler)
    lan_ip = detect_lan_ip()
    cockpit_url = f"http://localhost:{FRONTEND_PORT}/"
    panel_url = f"http://localhost:{port}/"
    phone_url = (
        f"https://{lan_ip}:{backend_port()}/"
        if tls_enabled()
        else (f"http://{lan_ip}:{FRONTEND_PORT}/" if lan_enabled() else None)
    )

    print("=" * 62)
    print(f"  BAYAAN Cockpit (this PC) :  {cockpit_url}")
    if phone_url:
        print(f"  Worshipper Phones (LAN)  :  {phone_url}")
    print(f"  Settings & Control Panel :  {panel_url}")
    if keep_running:
        print("  Closing this window leaves Bayaan RUNNING (--keep-running).")
    else:
        print("  Keep this window open while using Bayaan (closing stops all).")
    print("=" * 62)

    if auto_start:
        def _boot_sequence() -> None:
            print("  [1/2] Starting Bayaan backend server...", flush=True)
            ok_be, err_be = start_backend()
            if not ok_be:
                BACKEND_PROC.last_error = err_be
                print(f"  [!] Backend failed to launch: {err_be}", flush=True)
                if open_browser:
                    webbrowser.open(panel_url)
                return
            if not wait_ready(backend_ready, BACKEND_READY_TIMEOUT_S):
                BACKEND_PROC.last_error = (
                    f"Backend started but /health did not answer in "
                    f"{BACKEND_READY_TIMEOUT_S}s. See the Logs tab."
                )
                print(f"  [!] {BACKEND_PROC.last_error}", flush=True)
                if open_browser:
                    webbrowser.open(panel_url)
                return
            print("  [2/2] Starting Bayaan web cockpit...", flush=True)
            ok_fe, err_fe = start_frontend()
            if not ok_fe:
                FRONTEND_PROC.last_error = err_fe
                print(f"  [!] Frontend failed to launch: {err_fe}", flush=True)
                if open_browser:
                    webbrowser.open(panel_url)
                return
            if not wait_ready(frontend_ready, FRONTEND_READY_TIMEOUT_S):
                FRONTEND_PROC.last_error = (
                    f"Frontend started but :{FRONTEND_PORT} did not answer in "
                    f"{FRONTEND_READY_TIMEOUT_S}s. See the Logs tab."
                )
                print(f"  [!] {FRONTEND_PROC.last_error}", flush=True)
                if open_browser:
                    webbrowser.open(panel_url)
                return
            print(f"  [OK]  Bayaan is LIVE and ready -> {cockpit_url}", flush=True)
            if open_browser:
                webbrowser.open(cockpit_url if open_app else panel_url)

        threading.Thread(
            target=_boot_sequence, name="bayaan-autostart", daemon=True
        ).start()
    elif open_browser:
        webbrowser.open(panel_url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Bayaan...")
    finally:
        server.server_close()
        if not keep_running:
            # Never leave an orphaned uvicorn/vite behind (BUG-PROC-001).
            failures = stop_all()
            for name, err in failures.items():
                if err:
                    print(f"  [!] {name} did not stop: {err}")
    return 0


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="bayaan-control-panel",
        description="Edit backend/.env in a browser and run Bayaan's servers.",
    )
    parser.add_argument("--port", type=int, default=PANEL_PORT, help="panel port")
    parser.add_argument("--no-browser", action="store_true", help="don't open a browser")
    parser.add_argument(
        "--auto-start",
        action="store_true",
        help="clean stale ports and start backend + frontend automatically",
    )
    parser.add_argument(
        "--open-app",
        action="store_true",
        help="with --auto-start: open the Bayaan Cockpit directly once ready",
    )
    parser.add_argument(
        "--panel-only",
        action="store_true",
        help="open only the Control Panel without auto-starting servers",
    )
    parser.add_argument(
        "--keep-running",
        action="store_true",
        help="leave the servers running when the panel closes",
    )
    parser.add_argument(
        "--dump-options",
        action="store_true",
        help="print all config options as JSON, then exit",
    )
    parser.add_argument(
        "--check-deps",
        action="store_true",
        help="verify backend/frontend prerequisites, then exit",
    )
    parser.add_argument(
        "--free-ports",
        action="store_true",
        help="stop stale Bayaan servers on 8000/5173/8765, then exit",
    )
    parser.add_argument(
        "--kill-foreign",
        action="store_true",
        help="with --free-ports or --auto-start: also stop non-Bayaan port holders",
    )
    parser.add_argument(
        "--lang",
        choices=("en", "ar"),
        default="en",
        help="UI language (English only for now)",
    )
    args = parser.parse_args(argv)

    if args.dump_options:
        print(json.dumps(build_options(), ensure_ascii=False, indent=2))
        return 0

    if args.check_deps:
        problems = []
        py = resolve_python()
        err = detect_backend_deps(py)
        if err:
            problems.append(err)
        node = resolve_node()
        vite_js = FRONTEND_DIR / "node_modules" / "vite" / "bin" / "vite.js"
        if not node and not vite_js.is_file():
            problems.append(
                "Frontend needs Node.js and its npm packages. Install Node.js "
                "from https://nodejs.org then run `npm install` in `frontend`."
            )
        if problems:
            print("\n\n".join(problems))
            return 1
        print("OK: backend and frontend prerequisites look ready.")
        return 0

    if args.free_ports:
        report = free_ports(kill_foreign=args.kill_foreign)
        print("Port check: " + ", ".join(str(p) for p in report["ports"]))
        for note in report["stopped"]:
            print(f"  [stopped] {note}")
        for note in report["blocked"]:
            print(f"  [busy]    {note}")
        if report["ok"]:
            print("  OK: all Bayaan ports are free.")
            return 0
        print("  Close the program(s) above and try again, or let Bayaan stop")
        print("  them for you:  --free-ports --kill-foreign")
        # 2 = "ports busy" (actionable); 1 is reserved for a failing check, so
        # the launcher never blames the ports when Python itself broke.
        return 2

    should_auto_start = bool(args.auto_start and not args.panel_only)
    return run_panel(
        port=args.port,
        open_browser=not args.no_browser,
        keep_running=args.keep_running,
        auto_start=should_auto_start,
        open_app=bool(args.open_app and should_auto_start),
        kill_foreign=args.kill_foreign,
    )


if __name__ == "__main__":
    sys.exit(main())
