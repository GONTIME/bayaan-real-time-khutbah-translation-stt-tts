"""LibreTranslate adapter tests (§63/§69/§186: a real, provider-neutral MT
adapter). Network is stubbed so no server is required (§186 isolation)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from bayaan_server.config import ProviderSettings, Settings
from bayaan_server.providers.errors import ProviderOutageError
from bayaan_server.providers.interfaces import TranslationProvider
from bayaan_server.providers.libre import LibreTranslateProvider


def _patch_httpx(monkeypatch, handler) -> None:
    real_cls = httpx.AsyncClient

    def _factory(*args, **kwargs):
        kwargs.pop("limits", None)
        return real_cls(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _factory)


def test_libre_satisfies_translation_contract() -> None:
    provider = LibreTranslateProvider(Settings())
    assert isinstance(provider, TranslationProvider)


def test_libre_translate_carries_provenance(monkeypatch) -> None:
    seen: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"translatedText": "ciao mondo"})

    _patch_httpx(monkeypatch, _handler)
    provider = LibreTranslateProvider(
        Settings(providers=ProviderSettings(libre_endpoint="http://lt"))
    )
    result = asyncio.run(provider.translate("مرحبا بالعالم", "ar", "it"))

    assert result.text == "ciao mondo"
    assert result.provider == "libre"
    assert result.target_language == "it"
    assert result.prompt_version == "libre-v1"
    assert result.created_at
    # §186: the adapter posts a LibreTranslate-compatible payload.
    assert seen["url"] == "http://lt/translate"
    assert seen["body"]["q"] == "مرحبا بالعالم"
    assert seen["body"]["source"] == "ar"
    assert seen["body"]["target"] == "it"


def test_libre_outage_is_typed(monkeypatch) -> None:
    def _boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _patch_httpx(monkeypatch, _boom)
    provider = LibreTranslateProvider(Settings())
    # §0 rule 8 / §87: a failed call raises the typed outage, never a guess.
    with pytest.raises(ProviderOutageError):
        asyncio.run(provider.translate("x", "ar", "en"))


def test_libre_empty_result_is_typed(monkeypatch) -> None:
    _patch_httpx(
        monkeypatch,
        lambda request: httpx.Response(200, json={"translatedText": ""}),
    )
    provider = LibreTranslateProvider(Settings())
    with pytest.raises(ProviderOutageError):
        asyncio.run(provider.translate("x", "ar", "en"))
