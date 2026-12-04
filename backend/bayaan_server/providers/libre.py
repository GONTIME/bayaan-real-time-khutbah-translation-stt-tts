"""LibreTranslate adapter (BAYAAN_MASTER_SPEC.md §63, §69, §186).

Uses a loop-scoped pooled ``httpx.AsyncClient`` and honours the R6 call budget.
"""

from __future__ import annotations

from datetime import datetime, timezone

import httpx

from bayaan_server.config import Settings
from bayaan_server.providers.errors import ProviderOutageError

from ._http import LoopScopedHttpClient
from .failover import current_call_budget_ms
from .interfaces import TranslationResult

LIBRE_PROVIDER_NAME = "libre"


class LibreTranslateProvider:
    """Real MT over a LibreTranslate-compatible ``POST /translate`` endpoint."""

    def __init__(self, settings: Settings) -> None:
        cfg = settings.providers
        self._endpoint = cfg.libre_endpoint.rstrip("/")
        self._timeout = cfg.libre_timeout_seconds
        self._api_key = cfg.libre_api_key
        self._prompt_version = cfg.libre_prompt_version
        self.min_timeout_ms = int(self._timeout * 1000)
        self._http = LoopScopedHttpClient()

    async def aclose(self) -> None:
        await self._http.aclose()

    def effective_timeout_seconds(self) -> float:
        budget_ms = current_call_budget_ms()
        if budget_ms is None:
            return float(self._timeout)
        return max(0.001, min(float(self._timeout), float(budget_ms) / 1000.0))

    async def translate(
        self, text: str, source_language: str, target_language: str
    ) -> TranslationResult:
        payload: dict[str, str] = {
            "q": text,
            "source": source_language,
            "target": target_language,
            "format": "text",
        }
        if self._api_key:
            payload["api_key"] = self._api_key
        timeout_s = self.effective_timeout_seconds()
        client = self._http.get()

        try:
            resp = await client.post(
                f"{self._endpoint}/translate",
                json=payload,
                headers={"content-type": "application/json"},
                timeout=timeout_s,
            )
            if resp.status_code >= 400:
                reason = resp.reason_phrase or "error"
                raise ProviderOutageError(
                    LIBRE_PROVIDER_NAME,
                    f"translation HTTP {resp.status_code}: {reason}",
                )
            data = resp.json()
        except ProviderOutageError:
            raise
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise ProviderOutageError(
                LIBRE_PROVIDER_NAME, f"translation request failed: {exc}"
            ) from exc

        translated = data.get("translatedText") if isinstance(data, dict) else None
        if not translated:
            raise ProviderOutageError(
                LIBRE_PROVIDER_NAME, "endpoint returned no translated text"
            )

        return TranslationResult(
            text=str(translated),
            source_language=source_language,
            target_language=target_language,
            confidence=None,
            provider=LIBRE_PROVIDER_NAME,
            model=self._endpoint,
            prompt_version=self._prompt_version,
            glossary_version="gv0",
            retrieval_version="none",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
