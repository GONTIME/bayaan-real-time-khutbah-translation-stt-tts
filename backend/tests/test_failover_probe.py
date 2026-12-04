"""§54/§87 failover hygiene: a cancelled probe must not wedge a provider.

BUG-MT-1: a HALF_OPEN probe that is cancelled (session end, aborted client
request) used to leave ``_probe_in_use`` set forever, so ``begin_attempt``
refused every later call and the capability reported "no provider available"
until the process restarted - even though the provider was healthy. That is the
signature the dev DB showed 163 times before this fix.
"""

from __future__ import annotations

import asyncio

import pytest

from bayaan_server.config import Settings
from bayaan_server.domain.health import CircuitBreaker, CircuitState
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.ops.alerts import AlertBus
from bayaan_server.providers.failover import FailoverRunner, ProviderRoute



class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_cancelled_half_open_probe_releases_the_circuit() -> None:
    clock = _FakeClock()
    breaker = CircuitBreaker(1, 1000, now_ms=clock)
    assert breaker.begin_attempt() is True
    breaker.record_failure()  # OPEN
    assert breaker.state is CircuitState.OPEN

    clock.now = 2000.0  # cool-down elapsed -> HALF_OPEN
    assert breaker.state is CircuitState.HALF_OPEN
    assert breaker.begin_attempt() is True  # the single probe is claimed
    assert breaker.begin_attempt() is False  # ...and no second one is allowed

    breaker.cancel_attempt()  # the call was cancelled, not failed
    assert breaker.begin_attempt() is True, "a cancelled probe must be released"


class _CancellingProvider:
    async def transcribe(self, audio: bytes, source_language: str):
        raise asyncio.CancelledError()


class _HealthyProvider:
    def __init__(self) -> None:
        self.calls = 0

    async def transcribe(self, audio: bytes, source_language: str):
        self.calls += 1
        raise AssertionError("must not be called")


def _runner(provider, clock: _FakeClock) -> tuple[FailoverRunner, CircuitBreaker]:
    settings = Settings()
    metrics = MetricsRegistry()
    alerts = AlertBus(settings.alerts, metrics)
    breaker = CircuitBreaker(1, 1000, now_ms=clock)
    runner = FailoverRunner(
        "asr",
        [ProviderRoute(name="flaky", provider=provider, breaker=breaker)],
        settings,
        alerts,
        metrics,
    )
    return runner, breaker


def test_runner_releases_the_probe_when_the_call_is_cancelled() -> None:
    clock = _FakeClock()
    provider = _CancellingProvider()
    runner, breaker = _runner(provider, clock)

    async def call() -> None:
        with pytest.raises(asyncio.CancelledError):
            await runner.call(lambda p: p.transcribe(b"", "ar"))

    asyncio.run(call())
    # The provider never answered, so the breaker is untouched...
    assert breaker.consecutive_failures == 0
    # ...and the route can be attempted again immediately.
    assert breaker.begin_attempt() is True
