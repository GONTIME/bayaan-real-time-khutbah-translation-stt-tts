"""Microsoft Edge Neural TTS adapter (§194, §63, §186).

Streams studio-quality online neural speech (e.g. ``it-IT-ElsaNeural``,
``en-US-AriaNeural``, ``ar-SA-HamedNeural``) covering all 12 Bayaan target
languages cleanly. Network/timeout failures raise ``ProviderOutageError`` so
``FailoverRunner`` seamlessly falls over to offline ``kokoro`` / ``piper``.
"""

from __future__ import annotations

import asyncio

from bayaan_server.config import Settings
from bayaan_server.providers.errors import (
    ProviderLanguageUnsupportedError,
    ProviderOutageError,
)
from bayaan_server.providers.interfaces import TtsResult

EDGE_TTS_PROVIDER_NAME = "edge_tts"

_DEFAULT_VOICES: dict[str, str] = {
    "ar": "ar-SA-HamedNeural",
    "it": "it-IT-ElsaNeural",
    "en": "en-US-AriaNeural",
    "fr": "fr-FR-DeniseNeural",
    "de": "de-DE-KatjaNeural",
    "es": "es-ES-ElviraNeural",
    "tr": "tr-TR-EmelNeural",
    "ur": "ur-PK-UzmaNeural",
    "fa": "fa-IR-DilaraNeural",
    "id": "id-ID-GadisNeural",
    "bn": "bn-BD-NabanitaNeural",
    "ps": "ps-AF-LatifaNeural",
    "sw": "sw-KE-ZuriNeural",
}

#: Edge TTS outputs 24 kHz mono MP3 at ~48 kbps.
_EDGE_MP3_SAMPLE_RATE = 24000
_EDGE_MP3_KBPS = 48.0


def library_available() -> bool:
    """Side-effect-free import probe for preflight."""
    import importlib.util

    try:
        return importlib.util.find_spec("edge_tts") is not None
    except (ImportError, ValueError, AttributeError):
        return False


class EdgeTTSProvider:
    """Online neural TTS adapter behind the §63 TTSProvider port."""

    def __init__(self, settings: Settings) -> None:
        self.name = EDGE_TTS_PROVIDER_NAME
        self._settings = settings
        cfg = settings.providers
        self._rate = cfg.edge_tts_rate
        self._timeout = cfg.edge_tts_timeout_seconds
        self.min_timeout_ms = int(self._timeout * 1000)

    def voice_for(self, language: str) -> str:
        norm = (language or "").lower().split("-")[0]
        cfg = self._settings.providers
        if norm == "it":
            return cfg.edge_tts_voice_it or _DEFAULT_VOICES["it"]
        if norm == "en":
            return cfg.edge_tts_voice_en or _DEFAULT_VOICES["en"]
        if norm == "ar":
            return cfg.edge_tts_voice_ar or _DEFAULT_VOICES["ar"]
        return _DEFAULT_VOICES.get(norm, "")

    async def _stream_mp3(self, text: str, voice: str) -> bytes:
        try:
            import edge_tts  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            raise ProviderOutageError(
                EDGE_TTS_PROVIDER_NAME,
                "edge-tts package is not installed (pip install edge-tts)",
            ) from exc

        communicate = edge_tts.Communicate(text, voice, rate=self._rate)
        audio_buf = bytearray()
        async for chunk in communicate.stream():
            if isinstance(chunk, dict) and chunk.get("type") == "audio":
                data = chunk.get("data")
                if data:
                    audio_buf.extend(data)
        return bytes(audio_buf)

    async def synthesize(self, text: str, target_language: str) -> TtsResult:
        voice = self.voice_for(target_language)
        if not voice:
            raise ProviderLanguageUnsupportedError(
                EDGE_TTS_PROVIDER_NAME, target_language
            )
        clean = (text or "").strip()
        if not clean:
            raise ProviderOutageError(EDGE_TTS_PROVIDER_NAME, "empty text")

        try:
            audio_bytes = await asyncio.wait_for(
                self._stream_mp3(clean, voice),
                timeout=self._timeout,
            )
        except ProviderOutageError:
            raise
        except asyncio.TimeoutError as exc:
            raise ProviderOutageError(
                EDGE_TTS_PROVIDER_NAME,
                f"timed out after {self._timeout:.1f}s",
            ) from exc
        except Exception as exc:  # noqa: BLE001 - aiohttp / WS / service errors
            raise ProviderOutageError(
                EDGE_TTS_PROVIDER_NAME,
                f"synthesis failed: {type(exc).__name__}",
            ) from exc

        if not audio_bytes:
            raise ProviderOutageError(
                EDGE_TTS_PROVIDER_NAME, "stream returned no audio"
            )

        duration_ms = max(100, int((len(audio_bytes) * 8) / _EDGE_MP3_KBPS))
        return TtsResult(
            audio=audio_bytes,
            audio_format="audio/mpeg",
            voice=voice,
            sample_rate=_EDGE_MP3_SAMPLE_RATE,
            duration_ms=duration_ms,
        )
