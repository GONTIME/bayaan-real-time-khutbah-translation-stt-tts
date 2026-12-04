"""Ollama Cloud adapter — remote LLM translation (spec §63, §69, §71, §186, ADR-0011).

Uses a loop-scoped pooled ``httpx.AsyncClient`` for warm keep-alive reuse and
clean async deadline cancellation (R6).
"""

from __future__ import annotations

from datetime import datetime, timezone

import httpx

from bayaan_server.config import Settings
from bayaan_server.providers.errors import ProviderOutageError

from ._http import LoopScopedHttpClient
from ._prompt import SYSTEM_PROMPT as _SYSTEM_PROMPT
from ._prompt import language_name
from .failover import current_call_budget_ms
from .interfaces import TranslationResult

OLLAMA_CLOUD_PROVIDER_NAME = "ollama_cloud"


class OllamaCloudProvider:
    """Frontier-quality translation over the Ollama Cloud ``/api/chat`` endpoint."""

    def __init__(self, settings: Settings) -> None:
        cfg = settings.providers
        self._endpoint = cfg.ollama_cloud_endpoint.rstrip("/")
        self._model = cfg.ollama_cloud_model
        self._api_key = cfg.ollama_cloud_api_key
        self._timeout = cfg.ollama_cloud_timeout_seconds
        self._prompt_version = cfg.ollama_cloud_prompt_version
        self._temperature = cfg.ollama_cloud_temperature
        self._top_p = cfg.ollama_cloud_top_p
        self._top_k = cfg.ollama_cloud_top_k
        self._thinking = cfg.ollama_cloud_thinking
        self.min_timeout_ms = int(self._timeout * 1000)
        self._http = LoopScopedHttpClient()

    async def aclose(self) -> None:
        await self._http.aclose()

    def _headers(self) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def effective_timeout_seconds(self) -> float:
        """The request timeout this call would use right now (R6)."""
        budget_ms = current_call_budget_ms()
        if budget_ms is None:
            return float(self._timeout)
        return max(0.001, min(float(self._timeout), float(budget_ms) / 1000.0))

    def _build_payload(self, text: str, target_language: str) -> dict:
        language = language_name(target_language)
        return {
            "model": self._model,
            "stream": False,
            "think": self._thinking,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT.format(language=language)},
                {"role": "user", "content": text},
            ],
            "options": {
                "temperature": self._temperature,
                "top_p": self._top_p,
                "top_k": self._top_k,
            },
        }

    async def translate(
        self, text: str, source_language: str, target_language: str
    ) -> TranslationResult:
        payload = self._build_payload(text, target_language)
        headers = self._headers()
        timeout_s = self.effective_timeout_seconds()
        client = self._http.get()

        try:
            resp = await client.post(
                f"{self._endpoint}/api/chat",
                json=payload,
                headers=headers,
                timeout=timeout_s,
            )
            if resp.status_code >= 400:
                reason = resp.reason_phrase or "error"
                raise ProviderOutageError(
                    OLLAMA_CLOUD_PROVIDER_NAME,
                    f"cloud HTTP {resp.status_code}: {reason}",
                )
            data = resp.json()
        except ProviderOutageError:
            raise
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise ProviderOutageError(
                OLLAMA_CLOUD_PROVIDER_NAME,
                f"cloud request failed: {type(exc).__name__}",
            ) from exc

        translated = (data.get("message") or {}).get("content") if isinstance(data, dict) else None
        if not translated or not str(translated).strip():
            raise ProviderOutageError(
                OLLAMA_CLOUD_PROVIDER_NAME, "model returned no translation"
            )

        return TranslationResult(
            text=str(translated).strip(),
            source_language=source_language,
            target_language=target_language,
            confidence=None,
            provider=OLLAMA_CLOUD_PROVIDER_NAME,
            model=self._model,
            prompt_version=self._prompt_version,
            glossary_version="gv0",
            retrieval_version="none",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
