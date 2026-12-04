"""Kokoro-82M ONNX offline neural TTS adapter (§194, §63, §186).

Runs ``kokoro-onnx`` fully offline on CPU at 24 kHz with high naturalness
for supported languages (Italian ``if_sara``, English ``af_heart``, Spanish,
French). Requests for languages Kokoro does not ship (e.g. Arabic) raise
``ProviderLanguageUnsupportedError`` so ``FailoverRunner`` delegates cleanly
to ``piper`` without opening Kokoro's circuit breaker.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

from bayaan_server.config import Settings
from bayaan_server.logging_setup import get_logger
from bayaan_server.providers.errors import (
    ProviderLanguageUnsupportedError,
    ProviderOutageError,
)
from bayaan_server.providers.interfaces import TtsResult

logger = get_logger(__name__)
KOKORO_PROVIDER_NAME = "kokoro"

_DEFAULT_BACKEND_DIR = Path(__file__).resolve().parents[2]

#: ISO-639-1 -> (kokoro phonemizer lang code, default voice name)
_LANGUAGE_DEFAULTS: dict[str, tuple[str, str]] = {
    "it": ("it", "if_sara"),
    "en": ("en-us", "af_heart"),
    "es": ("es", "ef_dora"),
    "fr": ("fr-fr", "ff_siwis"),
}

SUPPORTED_LANGUAGES: frozenset[str] = frozenset(_LANGUAGE_DEFAULTS)


def library_available() -> bool:
    """Side-effect-free import probe for preflight."""
    import importlib.util

    try:
        return importlib.util.find_spec("kokoro_onnx") is not None
    except (ImportError, ValueError, AttributeError):
        return False


class KokoroTTSProvider:
    """Offline neural ONNX TTS adapter behind the §63 TTSProvider port."""

    def __init__(self, settings: Settings) -> None:
        self.name = KOKORO_PROVIDER_NAME
        self._settings = settings
        cfg = settings.providers
        self._speed = cfg.kokoro_speed
        self._timeout = cfg.kokoro_timeout_seconds
        self.min_timeout_ms = int(self._timeout * 1000)
        self._model: Any | None = None
        self._load_lock = threading.Lock()

    def resolve_paths(self) -> tuple[Path, Path]:
        cfg = self._settings.providers
        base = (
            Path(cfg.kokoro_model_dir)
            if cfg.kokoro_model_dir
            else (_DEFAULT_BACKEND_DIR / "kokoro_voices")
        )
        return base / cfg.kokoro_model_file, base / cfg.kokoro_voices_file

    def voice_for(self, language: str) -> tuple[str, str] | None:
        norm = (language or "").lower().split("-")[0]
        entry = _LANGUAGE_DEFAULTS.get(norm)
        if entry is None:
            return None
        lang_tag, default_voice = entry
        cfg = self._settings.providers
        if norm == "it" and cfg.kokoro_voice_it:
            return lang_tag, cfg.kokoro_voice_it
        if norm == "en" and cfg.kokoro_voice_en:
            return lang_tag, cfg.kokoro_voice_en
        return lang_tag, default_voice

    def _load_model(self) -> Any:
        with self._load_lock:
            if self._model is not None:
                return self._model
            model_path, voices_path = self.resolve_paths()
            if not model_path.is_file() or not voices_path.is_file():
                raise ProviderOutageError(
                    KOKORO_PROVIDER_NAME,
                    f"kokoro voice files missing: {model_path} / {voices_path}",
                )
            try:
                from kokoro_onnx import Kokoro  # noqa: PLC0415
            except Exception as exc:  # noqa: BLE001
                raise ProviderOutageError(
                    KOKORO_PROVIDER_NAME,
                    "kokoro-onnx is not installed (pip install kokoro-onnx)",
                ) from exc
            try:
                self._model = Kokoro(str(model_path), str(voices_path))
            except Exception as exc:  # noqa: BLE001
                raise ProviderOutageError(
                    KOKORO_PROVIDER_NAME,
                    f"could not load kokoro model: {exc}",
                ) from exc
            logger.info(
                "kokoro TTS model loaded",
                extra={
                    "event": "kokoro_tts_loaded",
                    "data": {"model": model_path.name},
                },
            )
            return self._model

    def _synthesize_sync(
        self, text: str, kokoro_lang: str, voice: str
    ) -> tuple[bytes, int, int]:
        import numpy as np  # noqa: PLC0415

        model = self._load_model()
        samples, sample_rate = model.create(
            text, voice=voice, speed=self._speed, lang=kokoro_lang
        )
        arr = np.asarray(samples, dtype=np.float32)
        if arr.size == 0:
            raise ProviderOutageError(
                KOKORO_PROVIDER_NAME, "kokoro produced empty audio"
            )
        pcm_int16 = (np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2")
        duration_ms = int(arr.size / max(1, int(sample_rate)) * 1000)
        return pcm_int16.tobytes(), int(sample_rate), duration_ms

    async def synthesize(self, text: str, target_language: str) -> TtsResult:
        resolved = self.voice_for(target_language)
        if resolved is None:
            raise ProviderLanguageUnsupportedError(
                KOKORO_PROVIDER_NAME, target_language
            )
        clean = (text or "").strip()
        if not clean:
            raise ProviderOutageError(KOKORO_PROVIDER_NAME, "empty text")

        kokoro_lang, voice = resolved
        try:
            pcm_bytes, sample_rate, duration_ms = await asyncio.wait_for(
                asyncio.to_thread(
                    self._synthesize_sync, clean, kokoro_lang, voice
                ),
                timeout=self._timeout,
            )
        except ProviderOutageError:
            raise
        except asyncio.TimeoutError as exc:
            raise ProviderOutageError(
                KOKORO_PROVIDER_NAME,
                f"synthesis timed out after {self._timeout:.1f}s",
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise ProviderOutageError(
                KOKORO_PROVIDER_NAME,
                f"synthesis failed: {type(exc).__name__}",
            ) from exc

        return TtsResult(
            audio=pcm_bytes,
            audio_format="pcm_s16le",
            voice=voice,
            sample_rate=sample_rate,
            duration_ms=duration_ms,
        )
