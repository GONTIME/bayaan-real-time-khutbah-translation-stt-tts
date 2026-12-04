"""OpenRouter translation adapter — the port, the §71 policy, §69 provenance, failure paths.

Every test uses a **mocked transport**: no test in this file touches the network. The live
endpoint is exercised once, by hand, in the task's evidence (docs/TRANSLATION_PROVIDERS.md
§4), never from the suite.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from bayaan_server.config import ProviderSettings, Settings
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.ops.alerts import AlertBus
from bayaan_server.providers.errors import ProviderOutageError
from bayaan_server.providers.openrouter import (
    OPENROUTER_PROVIDER_NAME,
    OpenRouterProvider,
)
from bayaan_server.providers.registry import build_providers

KEY = "sk-or-v1-THIS-IS-A-TEST-KEY-0123456789abcdef"
SENTENCE = "أيها الإخوة الكرام، إن الصبر مفتاح الفرج."


def _settings(**overrides) -> Settings:
    providers = ProviderSettings(
        translation="openrouter",
        translation_fallback="openrouter",
        openrouter_api_key=KEY,
    )
    return Settings(providers=providers, **overrides)


def _openai_body(content: str) -> bytes:
    return json.dumps(
        {
            "id": "gen-1",
            "model": "openai/gpt-4o-mini",
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": content}}
            ],
            "usage": {"prompt_tokens": 71, "completion_tokens": 18, "total_tokens": 89},
        }
    ).encode("utf-8")


def _patch_transport(monkeypatch, outcome, *, status_code: int = 200) -> list[tuple[httpx.Request, float | None]]:
    """Patch ``httpx.AsyncClient`` with an ``httpx.MockTransport`` and record requests."""
    seen: list[tuple[httpx.Request, float | None]] = []
    real_cls = httpx.AsyncClient

    def _handler(request: httpx.Request) -> httpx.Response:
        timeout_ext = request.extensions.get("timeout") or {}
        read_timeout = timeout_ext.get("read") if isinstance(timeout_ext, dict) else None
        seen.append((request, read_timeout))
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, httpx.Response):
            return outcome
        return httpx.Response(status_code, content=outcome)

    def _factory(*args, **kwargs):
        kwargs.pop("limits", None)
        return real_cls(transport=httpx.MockTransport(_handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _factory)
    return seen


# --------------------------------------------------------------------------- #
# 1. the port, the wire format, the §71 policy
# --------------------------------------------------------------------------- #


def test_translates_through_the_chat_completions_endpoint(monkeypatch) -> None:
    seen = _patch_transport(monkeypatch, _openai_body("Fratelli, la pazienza è la chiave."))
    provider = OpenRouterProvider(_settings())

    result = asyncio.run(provider.translate(SENTENCE, "ar", "it"))

    assert result.text == "Fratelli, la pazienza è la chiave."
    # §69 provenance on every result
    assert result.provider == OPENROUTER_PROVIDER_NAME == "openrouter"
    assert result.model == "openai/gpt-4o-mini"
    assert result.prompt_version == "openrouter-v1"
    assert result.confidence is None, "the provider reports no score: never fabricate"
    assert result.source_language == "ar" and result.target_language == "it"

    request, timeout = seen[0]
    assert str(request.url) == "https://openrouter.ai/api/v1/chat/completions"
    assert request.headers.get("Authorization") == f"Bearer {KEY}"
    payload = json.loads(request.content.decode("utf-8"))
    assert payload["model"] == "openai/gpt-4o-mini"
    assert payload["stream"] is False
    assert payload["temperature"] == 0.2 and payload["top_p"] == 0.95
    assert [m["role"] for m in payload["messages"]] == ["system", "user"]
    system = payload["messages"][0]["content"]
    # §71: translate only — no commentary, no added rulings, no invented citations
    assert "ONLY the translation" in system
    assert "never add religious rulings" in system
    assert "Italian" in system
    assert payload["messages"][1]["content"] == SENTENCE
    assert timeout == pytest.approx(45.0)


def test_the_language_name_comes_from_the_target_code(monkeypatch) -> None:
    seen = _patch_transport(monkeypatch, _openai_body("O believers, patience is the key."))
    provider = OpenRouterProvider(_settings())
    asyncio.run(provider.translate(SENTENCE, "ar", "en"))
    system = json.loads(seen[0][0].content.decode("utf-8"))["messages"][0]["content"]
    assert "English" in system


def test_an_unknown_language_code_falls_back_to_the_code(monkeypatch) -> None:
    seen = _patch_transport(monkeypatch, _openai_body("…"))
    provider = OpenRouterProvider(_settings())
    asyncio.run(provider.translate(SENTENCE, "ar", "xx"))
    system = json.loads(seen[0][0].content.decode("utf-8"))["messages"][0]["content"]
    assert "xx" in system


# --------------------------------------------------------------------------- #
# 2. every transport failure is an outage for the failover chain (§87)
# --------------------------------------------------------------------------- #


def test_http_401_is_an_outage(monkeypatch) -> None:
    _patch_transport(monkeypatch, b"Unauthorized", status_code=401)
    with pytest.raises(ProviderOutageError) as excinfo:
        asyncio.run(OpenRouterProvider(_settings()).translate(SENTENCE, "ar", "it"))
    assert "HTTP 401" in str(excinfo.value)


def test_http_500_is_an_outage(monkeypatch) -> None:
    _patch_transport(monkeypatch, b"Internal Server Error", status_code=500)
    with pytest.raises(ProviderOutageError) as excinfo:
        asyncio.run(OpenRouterProvider(_settings()).translate(SENTENCE, "ar", "it"))
    assert "HTTP 500" in str(excinfo.value)


def test_a_socket_timeout_is_an_outage(monkeypatch) -> None:
    _patch_transport(monkeypatch, httpx.ReadTimeout("timed out"))
    with pytest.raises(ProviderOutageError) as excinfo:
        asyncio.run(OpenRouterProvider(_settings()).translate(SENTENCE, "ar", "it"))
    assert "openrouter request failed" in str(excinfo.value)


def test_a_url_error_is_an_outage(monkeypatch) -> None:
    _patch_transport(monkeypatch, httpx.ConnectError("dns failure"))
    with pytest.raises(ProviderOutageError):
        asyncio.run(OpenRouterProvider(_settings()).translate(SENTENCE, "ar", "it"))


def test_malformed_json_is_an_outage(monkeypatch) -> None:
    _patch_transport(monkeypatch, b"<html>not json</html>")
    with pytest.raises(ProviderOutageError) as excinfo:
        asyncio.run(OpenRouterProvider(_settings()).translate(SENTENCE, "ar", "it"))
    assert "no translation" in str(excinfo.value) or "request failed" in str(excinfo.value)


def test_empty_choices_is_an_outage(monkeypatch) -> None:
    _patch_transport(monkeypatch, json.dumps({"choices": []}).encode())
    with pytest.raises(ProviderOutageError) as excinfo:
        asyncio.run(OpenRouterProvider(_settings()).translate(SENTENCE, "ar", "it"))
    assert "no translation" in str(excinfo.value)


def test_missing_choices_is_an_outage(monkeypatch) -> None:
    _patch_transport(monkeypatch, json.dumps({"id": "x"}).encode())
    with pytest.raises(ProviderOutageError):
        asyncio.run(OpenRouterProvider(_settings()).translate(SENTENCE, "ar", "it"))


def test_whitespace_only_content_is_an_outage(monkeypatch) -> None:
    _patch_transport(monkeypatch, _openai_body("   \n  "))
    with pytest.raises(ProviderOutageError) as excinfo:
        asyncio.run(OpenRouterProvider(_settings()).translate(SENTENCE, "ar", "it"))
    assert "no translation" in str(excinfo.value)


def test_a_non_object_body_is_an_outage(monkeypatch) -> None:
    _patch_transport(monkeypatch, json.dumps(["not", "an", "object"]).encode())
    with pytest.raises(ProviderOutageError):
        asyncio.run(OpenRouterProvider(_settings()).translate(SENTENCE, "ar", "it"))


# --------------------------------------------------------------------------- #
# 3. the key never leaks
# --------------------------------------------------------------------------- #


def test_the_api_key_never_appears_in_an_error(monkeypatch) -> None:
    _patch_transport(monkeypatch, b"Unauthorized", status_code=401)
    with pytest.raises(ProviderOutageError) as excinfo:
        asyncio.run(OpenRouterProvider(_settings()).translate(SENTENCE, "ar", "it"))
    rendered = f"{excinfo.value} {excinfo.value!r} {excinfo.value.args}"
    assert KEY not in rendered
    assert "sk-or-v1" not in rendered


def test_the_api_key_never_appears_in_a_log(monkeypatch, caplog) -> None:
    import logging

    _patch_transport(monkeypatch, httpx.ConnectError("boom"))
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ProviderOutageError):
        asyncio.run(OpenRouterProvider(_settings()).translate(SENTENCE, "ar", "it"))
    captured = "\n".join(record.getMessage() for record in caplog.records)
    assert KEY not in captured


def test_the_api_key_never_appears_in_a_returned_value(monkeypatch) -> None:
    _patch_transport(monkeypatch, _openai_body("Fratelli, la pazienza è la chiave."))
    result = asyncio.run(OpenRouterProvider(_settings()).translate(SENTENCE, "ar", "it"))
    assert KEY not in str(result)
    assert KEY not in repr(result)


# --------------------------------------------------------------------------- #
# 4. configuration, registry and the timeout budget
# --------------------------------------------------------------------------- #


def test_the_vendor_and_model_are_configuration() -> None:
    settings = Settings(
        providers=ProviderSettings(
            translation="openrouter",
            openrouter_endpoint="https://example.test/v1/",
            openrouter_model="meta-llama/llama-3.3-70b-instruct",
            openrouter_api_key=KEY,
            openrouter_prompt_version="openrouter-test",
            openrouter_temperature=0.7,
            openrouter_top_p=0.5,
        )
    )
    provider = OpenRouterProvider(settings)
    payload = provider._build_payload("نص", "it")
    assert payload["model"] == "meta-llama/llama-3.3-70b-instruct"
    assert payload["temperature"] == 0.7 and payload["top_p"] == 0.5
    assert provider._endpoint == "https://example.test/v1"


def test_openrouter_is_a_permitted_translation_and_fallback() -> None:
    settings = Settings(
        providers=ProviderSettings(
            translation="openrouter", translation_fallback="openrouter"
        )
    )
    assert settings.providers.translation == "openrouter"
    assert settings.providers.translation_fallback == "openrouter"
    providers = build_providers(
        settings, AlertBus(settings.alerts, MetricsRegistry()), MetricsRegistry()
    )
    # the failover wrapper exposes the chain through its runner's snapshot
    snapshot = providers.translation._runner.snapshot()
    assert [entry["provider"] for entry in snapshot] == ["openrouter", "openrouter"]


def test_an_unknown_translation_provider_still_fails_loudly() -> None:
    with pytest.raises(Exception):
        ProviderSettings(translation="not-a-provider")


def test_the_socket_timeout_is_capped_by_the_line_budget() -> None:
    from bayaan_server.providers.failover import call_budget

    provider = OpenRouterProvider(_settings())
    assert provider.effective_timeout_seconds() == pytest.approx(45.0)
    with call_budget(400):
        assert provider.effective_timeout_seconds() == pytest.approx(0.4)
    assert provider.min_timeout_ms == 45_000


def test_a_missing_key_is_sent_as_no_header_so_the_server_returns_401(monkeypatch) -> None:
    seen = _patch_transport(monkeypatch, _openai_body("ok"))
    settings = Settings(
        providers=ProviderSettings(translation="openrouter", openrouter_api_key="")
    )
    asyncio.run(OpenRouterProvider(settings).translate(SENTENCE, "ar", "it"))
    request = seen[0][0]
    assert request.headers.get("Authorization") is None


# --------------------------------------------------------------------------- #
# 5. round-2 review findings (t68)
# --------------------------------------------------------------------------- #


def test_the_capability_table_covers_every_permitted_translation_provider() -> None:
    """F-A03 capability table completeness: a new provider must not be silently missing."""
    from typing import get_args

    from bayaan_server.audio.preflight import _TRANSLATION_SCORE_ADAPTERS

    literal = get_args(ProviderSettings.model_fields["translation"].annotation)
    missing = [name for name in literal if name not in _TRANSLATION_SCORE_ADAPTERS]
    assert not missing, f"providers missing from _TRANSLATION_SCORE_ADAPTERS: {missing}"
    # the OpenRouter adapter itself reports no score (confidence is always None)
    assert _TRANSLATION_SCORE_ADAPTERS["openrouter"] is False


def test_the_prompt_and_language_map_are_one_shared_module() -> None:
    """One §71 policy, one language map (t68): both adapters import the same objects."""
    from bayaan_server.providers import _prompt, ollama, ollama_cloud, openrouter

    assert openrouter._SYSTEM_PROMPT is _prompt.SYSTEM_PROMPT
    assert ollama_cloud._SYSTEM_PROMPT is _prompt.SYSTEM_PROMPT
    assert ollama._SYSTEM_PROMPT is _prompt.SYSTEM_PROMPT
    assert openrouter.language_name is _prompt.language_name
    assert ollama_cloud.language_name is _prompt.language_name
    assert ollama.language_name is _prompt.language_name
    # and the map covers every target BAYAAN ships (including Pashto)
    assert set(_prompt.LANGUAGE_NAMES) >= {"en", "it", "ur", "fa", "bn", "sw", "ps"}
