"""OpenRouter translation & ASR adapters (Feature 2) — OpenAI-compatible HTTP routes.

Why this file exists: the operator wants to choose a translation/ASR *vendor and model*
without a code change. Endpoint, model, key, timeout, sampling and prompt version all
come from ``Settings.providers`` (``openrouter_*``).

All HTTP I/O uses a loop-scoped pooled ``httpx.AsyncClient`` for warm keep-alive
connection reuse and clean async deadline cancellation.
"""

from __future__ import annotations

import base64
import io
import wave
from datetime import datetime, timezone
from typing import Any

import httpx

from bayaan_server.config import Settings
from bayaan_server.logging_setup import get_logger
from bayaan_server.providers.errors import ProviderOutageError

from ._http import LoopScopedHttpClient
from ._prompt import SYSTEM_PROMPT as _SYSTEM_PROMPT
from ._prompt import language_name
from .failover import current_call_budget_ms
from .interfaces import AsrResult, TranslationResult
from .whisper import DEFAULT_WHISPER_PROMPT as DEFAULT_OPENROUTER_ASR_PROMPT

logger = get_logger(__name__)
OPENROUTER_PROVIDER_NAME = "openrouter"
OPENROUTER_ASR_PROVIDER_NAME = "openrouter"


class OpenRouterProvider:
    """Translation over OpenRouter's OpenAI-compatible ``/chat/completions`` endpoint."""

    def __init__(self, settings: Settings) -> None:
        cfg = settings.providers
        self._endpoint = cfg.openrouter_endpoint.rstrip("/")
        self._model = cfg.openrouter_model
        self._api_key = cfg.openrouter_api_key
        self._timeout = cfg.openrouter_timeout_seconds
        self._prompt_version = cfg.openrouter_prompt_version
        self._temperature = cfg.openrouter_temperature
        self._top_p = cfg.openrouter_top_p
        # §87/§185: the failover budget must not cut this adapter off before its own
        # timeout — a cloud call is network-bound (TLS + queue + inference). R6 then
        # caps the socket timeout at the line's remaining budget, so a floor can never
        # outlive a deadline.
        self.min_timeout_ms = int(self._timeout * 1000)
        self._http = LoopScopedHttpClient()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ helpers
    def _headers(self) -> dict[str, str]:
        headers = {
            "content-type": "application/json",
            "HTTP-Referer": "https://bayaan.local",
            "X-Title": "BAYAAN",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def effective_timeout_seconds(self) -> float:
        """The request timeout this call would use right now (R6 semantics)."""
        budget_ms = current_call_budget_ms()
        if budget_ms is None:
            return float(self._timeout)
        return max(0.001, min(float(self._timeout), float(budget_ms) / 1000.0))

    def _build_payload(self, text: str, target_language: str) -> dict:
        language = language_name(target_language)
        return {
            "model": self._model,
            "stream": False,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT.format(language=language)},
                {"role": "user", "content": text},
            ],
            "temperature": self._temperature,
            "top_p": self._top_p,
        }

    @staticmethod
    def _extract_content(data: object) -> str:
        """The translation from an OpenAI-shaped response, or '' when absent."""
        if not isinstance(data, dict):
            return ""
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            return ""
        first = choices[0]
        if not isinstance(first, dict):
            return ""
        message = first.get("message")
        if not isinstance(message, dict):
            return ""
        content = message.get("content")
        return content if isinstance(content, str) else ""

    # ------------------------------------------------------------------- the port
    async def translate(
        self, text: str, source_language: str, target_language: str
    ) -> TranslationResult:
        payload = self._build_payload(text, target_language)
        headers = self._headers()
        timeout_s = self.effective_timeout_seconds()
        client = self._http.get()

        try:
            resp = await client.post(
                f"{self._endpoint}/chat/completions",
                json=payload,
                headers=headers,
                timeout=timeout_s,
            )
            if resp.status_code >= 400:
                reason = resp.reason_phrase or "error"
                raise ProviderOutageError(
                    OPENROUTER_PROVIDER_NAME,
                    f"openrouter HTTP {resp.status_code}: {reason}",
                )
            data = resp.json()
        except ProviderOutageError:
            raise
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise ProviderOutageError(
                OPENROUTER_PROVIDER_NAME,
                f"openrouter request failed: {type(exc).__name__}",
            ) from exc

        translated = self._extract_content(data)
        if not translated.strip():
            raise ProviderOutageError(
                OPENROUTER_PROVIDER_NAME, "model returned no translation"
            )

        return TranslationResult(
            text=translated.strip(),
            source_language=source_language,
            target_language=target_language,
            confidence=None,
            provider=OPENROUTER_PROVIDER_NAME,
            model=self._model,
            prompt_version=self._prompt_version,
            glossary_version="gv0",
            retrieval_version="none",
            created_at=datetime.now(timezone.utc).isoformat(),
        )


# ------------------------------------------------------------------ ASR adapter


class OpenRouterASRProvider:
    """ASR adapter sending audio to OpenRouter's OpenAI-compatible transcription endpoint."""

    def __init__(self, settings: Settings) -> None:
        self.name = OPENROUTER_ASR_PROVIDER_NAME
        self._settings = settings
        cfg = settings.providers
        endpoint = (
            cfg.openrouter_asr_endpoint.strip()
            if cfg.openrouter_asr_endpoint
            else f"{cfg.openrouter_endpoint.rstrip('/')}/audio/transcriptions"
        )
        self._endpoint = endpoint
        self._api_key = (
            cfg.openrouter_asr_api_key
            or cfg.openrouter_api_key
            or cfg.whisper_api_key
        ).strip()
        self._model = cfg.openrouter_asr_model
        self._timeout = cfg.openrouter_asr_timeout_seconds
        self.min_timeout_ms = int(self._timeout * 1000)
        self._prompt = cfg.openrouter_asr_prompt or DEFAULT_OPENROUTER_ASR_PROMPT
        self._verbose_json_supported: bool | None = None
        self._minimal_json_payload: bool = False
        self._use_multipart: bool = False
        self._http = LoopScopedHttpClient()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _post_multipart(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        wav_bytes: bytes,
        source_language: str,
    ) -> httpx.Response:
        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
        form_data: dict[str, str] = {
            "model": self._model,
            "language": source_language,
            "prompt": self._prompt,
            "temperature": "0.0",
        }
        if self._verbose_json_supported is not False:
            form_data["response_format"] = "verbose_json"
        else:
            form_data["response_format"] = "json"
        resp = await client.post(
            self._endpoint,
            headers=headers,
            files=files,
            data=form_data,
            timeout=self._timeout,
        )
        if resp.status_code == 400 and self._verbose_json_supported is not False:
            self._verbose_json_supported = False
            form_data["response_format"] = "json"
            resp = await client.post(
                self._endpoint,
                headers=headers,
                files=files,
                data=form_data,
                timeout=self._timeout,
            )
        return resp

    async def transcribe(self, audio: bytes, source_language: str = "ar") -> AsrResult:
        if not audio:
            return AsrResult(text="", language=source_language, confidence=1.0)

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
            raise ProviderOutageError(
                OPENROUTER_ASR_PROVIDER_NAME, f"audio packaging error: {exc}"
            ) from exc

        headers: dict[str, str] = {
            "HTTP-Referer": "https://bayaan.local",
            "X-Title": "BAYAAN",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        client = self._http.get()
        try:
            if self._use_multipart:
                resp = await self._post_multipart(
                    client, headers, wav_bytes, source_language
                )
            else:
                b64_audio = base64.b64encode(wav_bytes).decode("ascii")
                json_payload: dict[str, Any] = {
                    "model": self._model,
                    "input_audio": {
                        "data": b64_audio,
                        "format": "wav",
                    },
                    "language": source_language,
                }
                if not self._minimal_json_payload:
                    json_payload["prompt"] = self._prompt
                    json_payload["temperature"] = 0.0
                    if self._verbose_json_supported is not False:
                        json_payload["response_format"] = "verbose_json"
                json_headers = {**headers, "Content-Type": "application/json"}
                resp = await client.post(
                    self._endpoint,
                    headers=json_headers,
                    json=json_payload,
                    timeout=self._timeout,
                )
                # Check multipart fallback FIRST so a 400 mentioning input_audio is
                # never shadowed by the verbose_json retry branch.
                if resp.status_code in (415, 422) or (
                    resp.status_code == 400 and "input_audio" in resp.text
                ):
                    self._use_multipart = True
                    resp = await self._post_multipart(
                        client, headers, wav_bytes, source_language
                    )
                elif resp.status_code == 400 and "response_format" in json_payload and self._verbose_json_supported is not False:
                    self._verbose_json_supported = False
                    json_payload.pop("response_format", None)
                    resp = await client.post(
                        self._endpoint,
                        headers=json_headers,
                        json=json_payload,
                        timeout=self._timeout,
                    )
                if resp.status_code == 400 and not self._minimal_json_payload and not self._use_multipart:
                    self._minimal_json_payload = True
                    minimal_payload: dict[str, Any] = {
                        "model": self._model,
                        "input_audio": {
                            "data": b64_audio,
                            "format": "wav",
                        },
                        "language": source_language,
                    }
                    resp = await client.post(
                        self._endpoint,
                        headers=json_headers,
                        json=minimal_payload,
                        timeout=self._timeout,
                    )
                elif resp.status_code == 200 and "response_format" in json_payload:
                    self._verbose_json_supported = True

            if resp.status_code != 200:
                err_msg = f"HTTP {resp.status_code}: {resp.text[:200]}"
                logger.warning("OpenRouter ASR returned error: %s", err_msg)
                raise ProviderOutageError(OPENROUTER_ASR_PROVIDER_NAME, err_msg)

            body = resp.json()
            text = body.get("text", "").strip()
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
        except httpx.RequestError as exc:
            logger.warning("OpenRouter ASR connection failed: %s", exc)
            raise ProviderOutageError(
                OPENROUTER_ASR_PROVIDER_NAME, f"connection failed: {exc}"
            ) from exc
