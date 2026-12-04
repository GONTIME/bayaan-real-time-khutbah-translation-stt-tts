"""Phase 1 (D-6): the local faster-whisper adapter.

The adapter must be usable when ``faster-whisper`` is installed and must fail
*cleanly* (ProviderUnavailableError, so the failover chain and preflight work)
when it is not - never crash the process at import time.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import types

import pytest

from bayaan_server.config import FailoverSettings, ProviderSettings, Settings
from bayaan_server.providers.errors import ProviderUnavailableError
from bayaan_server.providers.whisper_local import (
    DEFAULT_ARABIC_PROMPT,
    WhisperLocalASRProvider,
)


def _settings(**provider_overrides) -> Settings:
    return Settings(
        providers=ProviderSettings(asr="whisper_local", **provider_overrides)
    )


def test_missing_library_raises_provider_unavailable(monkeypatch) -> None:
    """A clean outage, not an ImportError crash."""
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    provider = WhisperLocalASRProvider(_settings())
    with pytest.raises(ProviderUnavailableError) as exc:
        asyncio.run(provider.transcribe(b"\x00\x00" * 100, "ar"))
    assert "faster-whisper is not installed" in str(exc.value)


def test_is_available_reports_false_without_the_library(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    assert WhisperLocalASRProvider(_settings()).is_available() is False


class _FakeSegment:
    def __init__(self, text: str, avg_logprob: float = -0.2) -> None:
        self.text = text
        self.avg_logprob = avg_logprob
        self.no_speech_prob = 0.01
        self.compression_ratio = 1.2


class _FakeInfo:
    language = "ar"
    language_probability = 0.99


class _FakeModel:
    """Records the decode options so the accuracy settings are verified."""

    def __init__(self, *args, **kwargs) -> None:
        self.init_args = args
        self.init_kwargs = kwargs
        self.decode_kwargs: dict | None = None

    def transcribe(self, audio, **kwargs):
        self.decode_kwargs = kwargs
        return iter([_FakeSegment(" الحمد لله رب العالمين ")]), _FakeInfo()


def _install_fake_faster_whisper(monkeypatch) -> _FakeModel:
    model = _FakeModel()
    module = types.ModuleType("faster_whisper")
    module.WhisperModel = lambda *a, **k: model  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "faster_whisper", module)
    return model


def test_local_decode_uses_the_accuracy_settings(monkeypatch) -> None:
    model = _install_fake_faster_whisper(monkeypatch)
    provider = WhisperLocalASRProvider(
        _settings(whisper_local_model="large-v3-turbo")
    )
    result = asyncio.run(provider.transcribe(b"\x00\x01" * 8000, "ar"))

    assert result.text == "الحمد لله رب العالمين"
    # Never fabricated: the pipeline derives the confidence from the statistics.
    assert result.confidence is None
    assert result.avg_logprob == pytest.approx(-0.2)
    assert result.no_speech_prob == pytest.approx(0.01)

    kwargs = model.decode_kwargs or {}
    assert kwargs["language"] == "ar"
    assert kwargs["condition_on_previous_text"] is False  # the hallucination fix
    assert kwargs["vad_filter"] is True                    # never decode silence
    assert kwargs["temperature"] == 0.0                    # deterministic
    assert kwargs["initial_prompt"] == DEFAULT_ARABIC_PROMPT
    assert kwargs["beam_size"] == 5


def test_prompt_is_configurable(monkeypatch) -> None:
    model = _install_fake_faster_whisper(monkeypatch)
    provider = WhisperLocalASRProvider(
        _settings(whisper_local_prompt="خطبة عن الصبر")
    )
    asyncio.run(provider.transcribe(b"\x00\x01" * 8000, "ar"))
    assert (model.decode_kwargs or {})["initial_prompt"] == "خطبة عن الصبر"


def test_model_is_loaded_once(monkeypatch) -> None:
    calls: list[tuple] = []
    module = types.ModuleType("faster_whisper")

    def _factory(*args, **kwargs):
        calls.append((args, kwargs))
        return _FakeModel()

    module.WhisperModel = _factory  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "faster_whisper", module)

    provider = WhisperLocalASRProvider(_settings())
    asyncio.run(provider.transcribe(b"\x00\x01" * 8000, "ar"))
    asyncio.run(provider.transcribe(b"\x00\x01" * 8000, "ar"))
    assert len(calls) == 1, "the heavy model must not be rebuilt per utterance"


def test_empty_audio_short_circuits(monkeypatch) -> None:
    _install_fake_faster_whisper(monkeypatch)
    provider = WhisperLocalASRProvider(_settings())
    result = asyncio.run(provider.transcribe(b"", "ar"))
    assert result.text == ""


# ---------------------------------------------------------------------------
# R3c — the declared timeout floor
# ---------------------------------------------------------------------------
#
# Before R3c this adapter declared no `min_timeout_ms`, so the failover runner's
# `max(budget, min_timeout_ms)` had nothing to take and the shared ASR budget
# (10 s by default) cancelled a slow-but-working local decode. Measured: `small`
# needed 8.8-14.6 s for a 6.61 s utterance and was cut off with an EMPTY error
# string (an asyncio timeout, not a provider error). These tests pin the floor
# and prove the failover now honours it.


def _asr_runner(
    provider, *, request_timeout_ms: int = 10_000, fallback_timeout_ms: int = 4_000
):
    """A real FailoverRunner for the ASR capability around one route."""
    from bayaan_server.config import FailoverSettings
    from bayaan_server.domain.health import CircuitBreaker
    from bayaan_server.metrics import MetricsRegistry
    from bayaan_server.ops.alerts import AlertBus
    from bayaan_server.providers.failover import FailoverRunner, ProviderRoute

    settings = Settings(
        providers=ProviderSettings(asr="whisper_local"),
        failover=FailoverSettings(
            request_timeout_ms=request_timeout_ms,
            fallback_timeout_ms=fallback_timeout_ms,
        ),
    )
    metrics = MetricsRegistry()
    return FailoverRunner(
        "asr",
        [
            ProviderRoute(
                name="whisper_local",
                provider=provider,
                breaker=CircuitBreaker(3, 1_000),
            )
        ],
        settings,
        AlertBus(settings.alerts, metrics),
        metrics,
    )


def test_declares_a_minimum_timeout_floor_from_its_own_timeout() -> None:
    """The declared floor is `whisper_local_timeout_seconds * 1000`, not a guess."""
    assert WhisperLocalASRProvider(_settings()).min_timeout_ms == 60_000
    assert (
        WhisperLocalASRProvider(
            _settings(whisper_local_timeout_seconds=12.5)
        ).min_timeout_ms
        == 12_500
    )


def test_failover_budget_can_no_longer_undercut_the_declared_floor() -> None:
    """A 1 s ASR budget still yields a 60 s budget for this route (floor wins)."""
    provider = WhisperLocalASRProvider(_settings())
    runner = _asr_runner(provider, request_timeout_ms=1_000, fallback_timeout_ms=500)

    assert runner.effective_budget_ms(provider, attempt=0) == 60_000
    assert runner.effective_budget_ms(provider, attempt=1) == 60_000
    assert runner.effective_budget_ms(provider, attempt=0) > 1_000


def test_a_decode_slower_than_the_default_budget_is_not_cancelled() -> None:
    """The criterion itself, on the shipped defaults: 10 s budget, 60 s floor.

    Before R3c the ASR budget was 10 000 ms for this adapter, so a decode slower
    than 10 s was cancelled at 10 s. Now the route's budget is 60 000 ms; the
    second half shows the behaviour dynamically at a scaled size.
    """
    provider = WhisperLocalASRProvider(_settings())
    runner = _asr_runner(provider)  # default FailoverSettings: 10 000 / 4 000

    budget = runner.effective_budget_ms(provider, attempt=0)
    assert budget == 60_000
    assert budget > 10_000, "the default 10 s budget must no longer govern this route"

    # Dynamic proof, scaled so the suite stays fast: a 1.0 s decode under a
    # 0.6 s ASR budget completes only because the adapter's floor (2 s) is
    # honoured; without it the call would be cancelled at 0.6 s.
    from bayaan_server.providers.interfaces import AsrResult

    scaled = WhisperLocalASRProvider(_settings(whisper_local_timeout_seconds=2.0))
    scaled_runner = _asr_runner(scaled, request_timeout_ms=600)

    async def slow_transcribe(audio, language):
        await asyncio.sleep(1.0)
        return AsrResult(text="بسم الله الرحمن الرحيم", language="ar", confidence=None)

    scaled.transcribe = slow_transcribe  # type: ignore[method-assign]
    result = asyncio.run(scaled_runner.call(lambda p: p.transcribe(b"", "ar")))
    assert result.text == "بسم الله الرحمن الرحيم"


def test_no_other_adapter_gains_or_loses_a_floor() -> None:
    """R3c touches this adapter only: the four that already declared a floor keep
    theirs, and the cloud ASR provider still declares none."""
    from bayaan_server.providers.ollama import OllamaProvider
    from bayaan_server.providers.whisper import WhisperASRProvider

    settings = Settings(providers=ProviderSettings(asr="whisper", translation="ollama"))
    assert OllamaProvider(settings).min_timeout_ms == int(
        settings.providers.ollama_timeout_seconds * 1000
    )
    assert getattr(WhisperASRProvider(settings), "min_timeout_ms", None) is None
    assert WhisperLocalASRProvider(_settings()).min_timeout_ms == 60_000


# ---------------------------------------------------------------------------
# R3d — the startup diagnostic compares the EFFECTIVE budget
# ---------------------------------------------------------------------------
#
# R3b's warning compared failover.request_timeout_ms with the adapter's own
# timeout and cried wolf whenever the budget was the smaller number. After R3c the
# adapter declares min_timeout_ms and the failover takes max(budget, floor), so
# that comparison warned about a cancellation that no longer happens — the
# captain reproduced it with budget 30 000 and floor 60 000 while the effective
# budget was 60 000. These tests pin both branches.


def _config_warnings(caplog) -> list[str]:
    return [
        rec.getMessage()
        for rec in caplog.records
        if rec.name == "bayaan_server.config" and rec.levelno >= logging.WARNING
    ]


def test_no_warning_when_the_declared_floor_protects_the_call(caplog) -> None:
    """A budget below the adapter timeout is HEALTHY now: the floor raises it."""
    with caplog.at_level(logging.DEBUG, logger="bayaan_server.config"):
        Settings(
            providers=ProviderSettings(asr="whisper_local"),
            failover=FailoverSettings(request_timeout_ms=30_000),
        )
    assert _config_warnings(caplog) == [], (
        "a correctly configured local route must not warn; got "
        f"{_config_warnings(caplog)}"
    )
    # ...and the raise is still recorded, so the behaviour is not silent.
    debug = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert any("effective 60000 ms" in m for m in debug), debug


def test_warning_states_the_effective_budget_when_the_adapter_timeout_is_short(
    caplog,
) -> None:
    """The genuine case: the adapter's own wait_for cancels before the budget."""
    with caplog.at_level(logging.WARNING, logger="bayaan_server.config"):
        Settings(
            providers=ProviderSettings(
                asr="whisper_local", whisper_local_timeout_seconds=5.0
            ),
            failover=FailoverSettings(request_timeout_ms=30_000),
        )
    warnings = _config_warnings(caplog)
    assert len(warnings) == 1, warnings
    message = warnings[0]
    assert "effective budget 30000 ms" in message, message
    assert "5000 ms" in message, message
    assert "WHISPER_LOCAL__TIMEOUT_SECONDS" in message, message


def test_matching_values_are_silent(caplog) -> None:
    """Equal budget and adapter timeout: nothing is misconfigured, nothing fires."""
    with caplog.at_level(logging.DEBUG, logger="bayaan_server.config"):
        Settings(
            providers=ProviderSettings(
                asr="whisper_local", whisper_local_timeout_seconds=30.0
            ),
            failover=FailoverSettings(request_timeout_ms=30_000),
        )
    assert _config_warnings(caplog) == []
    assert not [
        r for r in caplog.records if r.name == "bayaan_server.config"
    ], "no diagnostic should fire when the two values agree"


def test_the_diagnostic_is_silent_for_a_non_local_route(caplog) -> None:
    with caplog.at_level(logging.DEBUG, logger="bayaan_server.config"):
        Settings(
            providers=ProviderSettings(asr="mock"),
            failover=FailoverSettings(request_timeout_ms=1_000),
        )
    assert not [r for r in caplog.records if r.name == "bayaan_server.config"]
