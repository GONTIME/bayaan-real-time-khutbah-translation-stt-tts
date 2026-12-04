"""Ollama adapter — local LLM translation (BAYAAN_MASTER_SPEC.md §63, §69, §71, §186).

Shares the §71 prompt and 12-language map from ``providers._prompt``, honours
the R6 per-line call budget, and uses a loop-scoped pooled ``httpx.AsyncClient``.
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

OLLAMA_PROVIDER_NAME = "ollama"


def _parse_keep_alive(raw: str) -> int | str:
    """§185: ``keep_alive`` accepts ``-1`` (pin forever) or a Go duration."""
    text = (raw or "").strip()
    if not text:
        return -1
    try:
        return int(text)
    except ValueError:
        return text


class OllamaProvider:
    """Real LLM translation over an Ollama-compatible ``POST /api/chat`` endpoint."""

    def __init__(self, settings: Settings) -> None:
        cfg = settings.providers
        self._endpoint = cfg.ollama_endpoint.rstrip("/")
        self._model = cfg.ollama_model
        self._timeout = cfg.ollama_timeout_seconds
        self._temperature = cfg.ollama_temperature
        self._prompt_version = cfg.ollama_prompt_version
        self._keep_alive = _parse_keep_alive(cfg.ollama_keep_alive)
        self._num_ctx = cfg.ollama_num_ctx
        self._num_thread = cfg.ollama_num_thread
        self._num_batch = cfg.ollama_num_batch
        self.min_timeout_ms = int(self._timeout * 1000)
        self._http = LoopScopedHttpClient()

    async def aclose(self) -> None:
        await self._http.aclose()

    def effective_timeout_seconds(self) -> float:
        budget_ms = current_call_budget_ms()
        if budget_ms is None:
            return float(self._timeout)
        return max(0.001, min(float(self._timeout), float(budget_ms) / 1000.0))

    def _build_payload(self, text: str, target_language: str) -> dict:
        language = language_name(target_language)
        options: dict = {"temperature": self._temperature}
        if self._num_ctx:
            options["num_ctx"] = self._num_ctx
        if self._num_thread:
            options["num_thread"] = self._num_thread
        if self._num_batch:
            options["num_batch"] = self._num_batch
        return {
            "model": self._model,
            "stream": False,
            "keep_alive": self._keep_alive,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT.format(language=language)},
                {"role": "user", "content": text},
            ],
            "options": options,
        }

    async def translate(
        self, text: str, source_language: str, target_language: str
    ) -> TranslationResult:
        payload = self._build_payload(text, target_language)
        timeout_s = self.effective_timeout_seconds()
        client = self._http.get()

        try:
            resp = await client.post(
                f"{self._endpoint}/api/chat",
                json=payload,
                headers={"content-type": "application/json"},
                timeout=timeout_s,
            )
            if resp.status_code >= 400:
                reason = resp.reason_phrase or "error"
                raise ProviderOutageError(
                    OLLAMA_PROVIDER_NAME,
                    f"translation HTTP {resp.status_code}: {reason}",
                )
            data = resp.json()
        except ProviderOutageError:
            raise
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise ProviderOutageError(
                OLLAMA_PROVIDER_NAME, f"translation request failed: {exc}"
            ) from exc

        translated = (data.get("message") or {}).get("content") if isinstance(data, dict) else None
        if not translated or not str(translated).strip():
            raise ProviderOutageError(
                OLLAMA_PROVIDER_NAME, "model returned no translation"
            )

        return TranslationResult(
            text=str(translated).strip(),
            source_language=source_language,
            target_language=target_language,
            confidence=None,
            provider=OLLAMA_PROVIDER_NAME,
            model=self._model,
            prompt_version=self._prompt_version,
            glossary_version="gv0",
            retrieval_version="none",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
