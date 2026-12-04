"""Whisper ASR adapter for OpenAI, Groq, and OpenAI-compatible endpoints (§63).

Receives raw PCM 16kHz mono audio, packages it into a WAV file in-memory,
and calls the transcriptions API endpoint with language="ar".
"""

from __future__ import annotations

import base64
import io
import wave
from typing import Any

import httpx

from bayaan_server.config import Settings
from bayaan_server.logging_setup import get_logger
from bayaan_server.providers.errors import ProviderOutageError
from bayaan_server.providers.interfaces import AsrResult
from ._http import LoopScopedHttpClient

logger = get_logger(__name__)
PROVIDER_NAME = "whisper"
#: Concise domain conditioning prompt. Avoid enumerating honorifics/phrases
#: verbatim so Whisper never echoes the prompt list back on noisy audio.
DEFAULT_WHISPER_PROMPT = "بسم الله الرحمن الرحيم. خطبة جمعة باللغة العربية الفصحى."


def _extract_asr_result(body: dict[str, Any], source_language: str) -> AsrResult:
    text = str(body.get("text") or "").strip()
    segments = body.get("segments") or []
    logprobs = [
        float(s["avg_logprob"])
        for s in segments
        if isinstance(s, dict) and s.get("avg_logprob") is not None
    ]
    no_speech = [
        float(s["no_speech_prob"])
        for s in segments
        if isinstance(s, dict) and s.get("no_speech_prob") is not None
    ]
    ratios = [
        float(s["compression_ratio"])
        for s in segments
        if isinstance(s, dict) and s.get("compression_ratio") is not None
    ]
    return AsrResult(
        text=text,
        language=body.get("language") or source_language,
        confidence=None,
        avg_logprob=(sum(logprobs) / len(logprobs)) if logprobs else None,
        no_speech_prob=(max(no_speech) if no_speech else None),
        compression_ratio=(max(ratios) if ratios else None),
    )


class WhisperASRProvider:
    """ASR adapter sending audio to OpenAI / Groq / OpenRouter / Whisper-compatible API."""

    def __init__(self, settings: Settings) -> None:
        self.name = PROVIDER_NAME
        self._settings = settings
        cfg = settings.providers
        self._endpoint = cfg.whisper_endpoint.rstrip("/")
        self._api_key = cfg.whisper_api_key.strip()
        self._model = cfg.whisper_model
        self._timeout = cfg.whisper_timeout_seconds
        # Phase 1: the domain prompt is configuration (empty = built-in Arabic
        # khutbah prompt), and the response carries decode statistics so the
        # pipeline can derive a confidence the API itself does not report.
        self._prompt = cfg.whisper_prompt or DEFAULT_WHISPER_PROMPT
        # BUG-LAT-007: OpenRouter's transcription endpoint answers 400 for
        # ``verbose_json`` and the provider retries as ``json``. Cache protocol
        # choices once learned so every later line completes in 1 round-trip.
        self._verbose_json_supported: bool | None = None
        self._use_json_input_audio: bool = "openrouter.ai" in self._endpoint.lower()
        self._minimal_json_payload: bool = False
        self._http = LoopScopedHttpClient()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def transcribe(self, audio: bytes, source_language: str = "ar") -> AsrResult:
        if not audio:
            return AsrResult(text="", language=source_language, confidence=1.0)

        # Build in-memory WAV file from raw PCM frames (16kHz, 16-bit, mono)
        wav_buf = io.BytesIO()
        channels = self._settings.audio.channels
        sample_rate = self._settings.audio.sample_rate
        sample_width = 2  # 16-bit

        try:
            with wave.open(wav_buf, "wb") as wf:
                wf.setnchannels(channels)
                wf.setsampwidth(sample_width)
                wf.setframerate(sample_rate)
                wf.writeframes(audio)
            wav_bytes = wav_buf.getvalue()
        except Exception as exc:
            logger.error("Failed to package PCM to WAV: %s", exc)
            raise ProviderOutageError(PROVIDER_NAME, f"audio packaging error: {exc}") from exc

        headers: dict[str, str] = {}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        async def _post_json_input_audio(client: httpx.AsyncClient) -> httpx.Response:
            b64_audio = base64.b64encode(wav_bytes).decode("ascii")
            json_headers = {
                **headers,
                "Content-Type": "application/json",
                "HTTP-Referer": "https://bayaan.local",
                "X-Title": "BAYAAN",
            }
            payload: dict[str, Any] = {
                "model": self._model,
                "input_audio": {"data": b64_audio, "format": "wav"},
                "language": source_language,
            }
            if not self._minimal_json_payload:
                payload["prompt"] = self._prompt
                payload["temperature"] = 0.0
                if self._verbose_json_supported is not False:
                    payload["response_format"] = "verbose_json"
            resp = await client.post(
                self._endpoint,
                headers=json_headers,
                json=payload,
                timeout=self._timeout,
            )
            if resp.status_code == 400 and "response_format" in payload and self._verbose_json_supported is not False:
                self._verbose_json_supported = False
                payload.pop("response_format", None)
                resp = await client.post(
                    self._endpoint,
                    headers=json_headers,
                    json=payload,
                    timeout=self._timeout,
                )
            if resp.status_code == 400 and not self._minimal_json_payload and "input_audio" not in resp.text:
                self._minimal_json_payload = True
                minimal: dict[str, Any] = {
                    "model": self._model,
                    "input_audio": {"data": b64_audio, "format": "wav"},
                    "language": source_language,
                }
                resp = await client.post(
                    self._endpoint,
                    headers=json_headers,
                    json=minimal,
                    timeout=self._timeout,
                )
            if resp.status_code == 200 and "response_format" in payload:
                self._verbose_json_supported = True
            return resp

        try:
            client = self._http.get()
            if self._use_json_input_audio:
                resp = await _post_json_input_audio(client)
            else:
                files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
                data = {
                    "model": self._model,
                    "language": source_language,
                    "prompt": self._prompt,
                    "temperature": "0.0",
                    "response_format": (
                        "json" if self._verbose_json_supported is False else "verbose_json"
                    ),
                }
                resp = await client.post(
                    self._endpoint,
                    headers=headers,
                    files=files,
                    data=data,
                    timeout=self._timeout,
                )
                if resp.status_code in (400, 415, 422) and "input_audio" in resp.text:
                    # Endpoint expects OpenRouter JSON input_audio rather than multipart.
                    self._use_json_input_audio = True
                    resp = await _post_json_input_audio(client)
                elif resp.status_code == 400 and self._verbose_json_supported is not False:
                    # Endpoint does not implement verbose_json: retry plainly.
                    self._verbose_json_supported = False
                    data["response_format"] = "json"
                    resp = await client.post(
                        self._endpoint,
                        headers=headers,
                        files=files,
                        data=data,
                        timeout=self._timeout,
                    )
                elif resp.status_code == 200:
                    self._verbose_json_supported = (
                        data["response_format"] == "verbose_json"
                    )
            if resp.status_code != 200:
                err_msg = f"HTTP {resp.status_code}: {resp.text[:200]}"
                logger.warning("Whisper ASR returned error: %s", err_msg)
                raise ProviderOutageError(PROVIDER_NAME, err_msg)

            return _extract_asr_result(resp.json(), source_language)
        except httpx.RequestError as exc:
            logger.warning("Whisper ASR connection failed: %s", exc)
            raise ProviderOutageError(PROVIDER_NAME, f"connection failed: {exc}") from exc
