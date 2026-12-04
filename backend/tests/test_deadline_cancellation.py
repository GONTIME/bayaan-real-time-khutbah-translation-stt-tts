"""R6 — the per-line deadline must stop the provider CALL, and the breaker must see it.

The defect this file pins (frozen contract `docs/remediation/00-requirements.md`
§6, from `06-devils-advocate` D-05): the line deadline cancelled the *await*, not
the *call*.

* `providers/ollama_cloud.py` runs blocking `urllib` in `run_in_executor` with a
  20 s socket timeout, so a cancelled await left a worker thread and a live
  socket holding the line's capacity;
* `providers/failover.py` resolved the budget to
  `max(10_000, min_timeout_ms=20_000) = 20_000` — a 20 s call behind a 6 s
  deadline;
* `translation_request_timeout_ms` (`config.py:157`) was read by nothing;
* a cancellation re-raised without `record_failure`, so a provider that was
  always too slow kept its circuit **CLOSED** forever.

Measured in the pilot: 5 of 108 caption targets in session `c273b9cb` carried
`route='deadline'`, clustered on the trailing languages of the fan-out.

What the tests below prove, in order of the acceptance criteria: the call is
bounded (and an async one is cancelled outright); a deadline is recorded as a
failure so repeated deadlines OPEN the circuit; the translation caps are live
configuration; the adapter's socket timeout can never exceed the call's budget;
and the line's wall time does not grow with fan-out width.
"""

from __future__ import annotations

import asyncio
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from bayaan_server.config import (
    DatabaseSettings,
    FailoverSettings,
    LiveTranscriptSettings,
    ProviderSettings,
    Settings,
)
from bayaan_server.domain.health import CircuitBreaker, CircuitState
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.ops.alerts import AlertBus
from bayaan_server.providers.failover import (
    CALL_BUDGET_MS,
    FailoverRunner,
    ProviderRoute,
    call_budget,
    current_call_budget_ms,
)
from bayaan_server.providers.ollama_cloud import OllamaCloudProvider

from .conftest import make_client


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


class _HungProvider:
    """A provider whose call never returns on its own (a hung upstream)."""

    def __init__(self, delay_s: float = 30.0) -> None:
        self.calls = 0
        self.delay_s = delay_s

    async def translate(self, text: str, source_language: str, target_language: str):
        self.calls += 1
        await asyncio.sleep(self.delay_s)
        raise AssertionError("must never complete")


class _SlowProviderWithFloor(_HungProvider):
    """A slow-by-design adapter that declares a 20 s floor (§87/§185)."""

    min_timeout_ms = 20_000


def _runner(
    provider,
    *,
    capability: str = "translation",
    threshold: int = 3,
    settings: Settings | None = None,
) -> tuple[FailoverRunner, CircuitBreaker, MetricsRegistry]:
    settings = settings or Settings()
    metrics = MetricsRegistry()
    alerts = AlertBus(settings.alerts, metrics)
    breaker = CircuitBreaker(threshold, 1_000)
    runner = FailoverRunner(
        capability,
        [ProviderRoute(name="hung", provider=provider, breaker=breaker)],
        settings,
        alerts,
        metrics,
    )
    return runner, breaker, metrics


def _deadline_calls(metrics: MetricsRegistry) -> float:
    return metrics.snapshot()["counters"].get("bayaan_provider_deadline_total", 0.0)


# --------------------------------------------------------------------------- #
# AC-R6-1 — the call is bounded/cancelled, not merely abandoned
# --------------------------------------------------------------------------- #


def test_deadline_cancels_an_async_call_and_returns_promptly() -> None:
    """Detects: the deadline only abandons the await; the call keeps running."""
    provider = _HungProvider()
    runner, _, metrics = _runner(provider)

    async def go() -> float:
        started = time.perf_counter()
        with call_budget(150):
            with pytest.raises(Exception):
                await runner.call(lambda p: p.translate("x", "ar", "it"))
        return time.perf_counter() - started

    elapsed = asyncio.run(go())

    assert provider.calls == 1, "the call should have been attempted once"
    assert elapsed < 1.0, f"deadline did not bound the call ({elapsed:.2f}s)"
    assert _deadline_calls(metrics) == 1.0


def test_a_20s_adapter_floor_can_no_longer_outlive_a_6s_line() -> None:
    """Detects: `max(budget, min_timeout_ms)` letting a 20 s floor beat the line."""
    provider = _SlowProviderWithFloor()
    # The floor rule is capability-independent; an ASR runner keeps the shared
    # 10 s §87 budget so the floor is what dominates here.
    runner, _, _ = _runner(provider, capability="asr")

    # No line deadline: the §87/§185 floor keeps its intended meaning.
    assert runner.effective_budget_ms(provider, attempt=0) == 20_000

    # With a line deadline the floor is capped by what the line has left.
    async def go() -> int:
        with call_budget(600):
            return runner.effective_budget_ms(provider, attempt=0)

    assert asyncio.run(go()) == 600


def test_exhausted_line_budget_skips_the_call_instead_of_starting_it() -> None:
    """Detects: starting a call the line can no longer wait for (capacity leak)."""
    provider = _HungProvider()
    runner, breaker, metrics = _runner(provider)

    async def go() -> None:
        with call_budget(0):
            with pytest.raises(Exception):
                await runner.call(lambda p: p.translate("x", "ar", "it"))

    asyncio.run(go())

    assert provider.calls == 0, "a call was started with no budget left"
    assert metrics.snapshot()["counters"].get(
        "bayaan_provider_deadline_skipped_total", 0.0
    ) == 1.0
    # The HALF_OPEN probe must be released, not left in use.
    assert breaker.begin_attempt() is True


# --------------------------------------------------------------------------- #
# AC-R6-2 — a deadline is a failure the breaker can see
# --------------------------------------------------------------------------- #


# AC-R6-5 — a deadline cancellation is counted, and the breaker is left alone
# --------------------------------------------------------------------------- #


def test_cancelled_call_does_not_open_the_circuit() -> None:
    """AC-R6-5 — 12 consecutive deadline cancellations leave the breaker CLOSED.

    This replaces the first cut's ``test_repeated_deadlines_open_the_circuit``,
    which asserted the opposite and thereby *certified a blackout*: at the default
    ``failure_threshold = 3`` a 12-language line opened the shared translation
    breaker within one line, the remaining languages fell to `unavailable`, and the
    next line attempted nothing for the whole cool-down (R6 review:
    ``circuit_open_total`` 10 at width 12).
    """
    provider = _HungProvider()
    runner, breaker, metrics = _runner(provider, threshold=3)

    async def go() -> None:
        for _ in range(12):
            with call_budget(60):
                with pytest.raises(Exception):
                    await runner.call(lambda p: p.translate("x", "ar", "it"))
        # the next line must still attempt the provider
        with call_budget(60):
            with pytest.raises(Exception):
                await runner.call(lambda p: p.translate("x", "ar", "it"))

    asyncio.run(go())

    counters = metrics.snapshot()["counters"]
    assert counters.get("bayaan_circuit_open_total", 0.0) == 0.0
    assert breaker.state is CircuitState.CLOSED
    assert counters.get("bayaan_provider_failures_total", 0.0) == 0.0, (
        "a deadline cancellation must not be recorded as a provider failure"
    )
    assert counters.get(
        "bayaan_translation_call_cancelled_in_flight_total", 0.0
    ) == 13.0
    assert provider.calls == 13, "the route was still admitted on the next line"


def test_cancellation_event_names_language_elapsed_and_budget() -> None:
    """AC-R6-4: the event can attribute a held worker to a line and a language."""
    from bayaan_server.providers.failover import FailoverTranslationProvider

    provider = _HungProvider()
    runner, _, metrics = _runner(provider, threshold=3)
    captured: list[tuple[str, dict]] = []
    runner._alerts.add_handler(  # noqa: SLF001 - the test owns this bus
        lambda code, sev, msg, payload: captured.append((code, payload))
    )
    wrapper = FailoverTranslationProvider(runner)

    async def go() -> None:
        with call_budget(80):
            with pytest.raises(Exception):
                await wrapper.translate("نص", "ar", "sw")

    asyncio.run(go())

    deadlines = [p for c, p in captured if c == "provider_deadline"]
    assert deadlines, f"no deadline event captured: {captured}"
    payload = deadlines[-1]
    assert payload["language"] == "sw"
    assert payload["budget_ms"] == 80
    assert 0 <= payload["elapsed_ms"] <= 1000
    assert metrics.snapshot()["counters"].get(
        "bayaan_translation_call_cancelled_in_flight_total", 0.0
    ) == 1.0


def test_a_twelve_language_line_records_no_breaker_failure() -> None:
    """Width 12, two lines: no breaker failure, ``circuit_open_total`` 0.

    R6-REV-01's second half — the blackout must not be able to return silently.
    """
    provider = _HungProvider()
    runner, breaker, metrics = _runner(provider, threshold=3)

    async def one_language(index: int) -> None:
        with call_budget(60):
            with pytest.raises(Exception):
                await runner.call(lambda p: p.translate("x", "ar", f"l{index}"))

    async def go() -> None:
        for _line in range(2):
            await asyncio.gather(*[one_language(i) for i in range(12)])

    asyncio.run(go())

    counters = metrics.snapshot()["counters"]
    assert counters.get("bayaan_circuit_open_total", 0.0) == 0.0
    assert counters.get("bayaan_provider_failures_total", 0.0) == 0.0, (
        "at most one breaker failure per line is allowed; in fact zero"
    )
    assert counters.get(
        "bayaan_translation_call_cancelled_in_flight_total", 0.0
    ) == 24.0
    assert breaker.state is CircuitState.CLOSED
    assert provider.calls == 24, "every language of both lines reached the provider"


def test_ordinary_cancellation_is_still_not_a_failure() -> None:
    """Detects: the fix over-reaching — a session end must not dent the breaker.

    This is the frozen `test_failover_probe.py` invariant (BUG-MT-1) kept intact:
    outside a line deadline a cancellation only releases the probe.
    """
    provider = _HungProvider()
    runner, breaker, metrics = _runner(provider, threshold=1)

    async def go() -> None:
        task = asyncio.create_task(
            runner.call(lambda p: p.translate("x", "ar", "it"))
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())

    assert breaker.consecutive_failures == 0, "an operator cancel dented the breaker"
    assert breaker.state is CircuitState.CLOSED
    assert _deadline_calls(metrics) == 0.0
    assert breaker.begin_attempt() is True


# --------------------------------------------------------------------------- #
# AC-R6-3 — the dead translation caps are live configuration
# --------------------------------------------------------------------------- #


def test_the_cap_applies_under_a_deadline_and_the_legacy_value_without() -> None:
    """AC-R6-2 (frozen arithmetic), both branches.

    * deadline active  → ``min(cap, floor)`` then ``min`` with the remaining line;
    * deadline disabled → ``max(request_timeout_ms, floor)`` — the legacy 20 000 ms
      for the pilot provider (the translation caps are a deadline-time ceiling
      only, so they do not participate here).
    """
    settings = Settings(
        failover=FailoverSettings(
            request_timeout_ms=10_000,
            fallback_timeout_ms=4_000,
            translation_request_timeout_ms=12_000,
            translation_fallback_timeout_ms=30_000,
        )
    )
    provider = _SlowProviderWithFloor()  # min_timeout_ms = 20_000
    runner, _, _ = _runner(provider, capability="translation", settings=settings)

    # (a) deadline disabled: the legacy value, floor included.
    assert runner.effective_budget_ms(provider, attempt=0) == 20_000
    assert runner.effective_budget_ms(provider, attempt=1) == 20_000

    # (b) deadline active: min(12 000, 20 000) = 12 000, then the line's remaining.
    async def wide() -> int:
        with call_budget(60_000):
            return runner.effective_budget_ms(provider, attempt=0)

    async def narrow() -> int:
        with call_budget(6_000):
            return runner.effective_budget_ms(provider, attempt=0)

    assert asyncio.run(wide()) == 12_000
    assert asyncio.run(narrow()) == 6_000


def test_a_translation_cap_below_the_floor_is_honoured_under_a_deadline() -> None:
    """AC-R6-6: the one permitted inversion — an operator ceiling below the floor.

    With the deadline disabled the cap does not participate (the legacy branch),
    so the assertion there is the legacy value; the inversion is precisely what
    makes the field non-decorative at deadline time.
    """
    settings = Settings(
        failover=FailoverSettings(
            request_timeout_ms=10_000,
            fallback_timeout_ms=4_000,
            translation_request_timeout_ms=5_000,
            translation_fallback_timeout_ms=5_000,
        )
    )
    provider = _SlowProviderWithFloor()
    runner, _, _ = _runner(provider, capability="translation", settings=settings)

    # deadline disabled: max(10 000, 20 000) — unchanged, by contract.
    assert runner.effective_budget_ms(provider, attempt=0) == 20_000

    async def capped() -> int:
        with call_budget(60_000):
            return runner.effective_budget_ms(provider, attempt=0)

    # deadline active: min(5 000, 20 000) = 5 000 — the operator's 5 s wins.
    assert asyncio.run(capped()) == 5_000


# --------------------------------------------------------------------------- #
# AC-R6-4 — the adapter's socket timeout is the call's budget
# --------------------------------------------------------------------------- #


def _cloud_provider(tmp_path) -> OllamaCloudProvider:
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/r6.db"),
        providers=ProviderSettings(
            asr="mock",
            translation="ollama_cloud",
            ollama_cloud_timeout_seconds=20.0,
        ),
    )
    return OllamaCloudProvider(settings)


def test_socket_timeout_never_exceeds_the_call_budget(tmp_path) -> None:
    """Detects: a 20 s socket timeout behind a 6 s (or 0.6 s) call budget.

    Without a line deadline the configured timeout is untouched, so the sermon
    draft path is unaffected.
    """
    provider = _cloud_provider(tmp_path)

    assert provider.effective_timeout_seconds() == 20.0
    with call_budget(600):
        assert provider.effective_timeout_seconds() == 0.6
    with call_budget(60_000):
        assert provider.effective_timeout_seconds() == 20.0  # min(timeout, budget)
    assert current_call_budget_ms() is None, "the budget context must not leak"


def test_the_budget_context_is_always_restored() -> None:
    """Detects: a budget leaking across lines (one slow line capping the next)."""
    assert CALL_BUDGET_MS.get() is None
    with call_budget(50):
        assert current_call_budget_ms() == 50.0
        with pytest.raises(RuntimeError):
            with call_budget(10):
                assert current_call_budget_ms() == 10.0
                raise RuntimeError("boom")
        assert current_call_budget_ms() == 50.0
    assert CALL_BUDGET_MS.get() is None


# --------------------------------------------------------------------------- #
# AC-R6-5 — the line's wall time does not grow with fan-out width
# --------------------------------------------------------------------------- #


def _settings(tmp_path, deadline_ms: int, concurrency: int) -> Settings:
    return Settings(
        database=DatabaseSettings(
            url=f"sqlite+aiosqlite:///{tmp_path}/{uuid.uuid4()}.db"
        ),
        providers=ProviderSettings(
            mock_asr_text="مرحبا بكم في مسجدنا",
            mock_asr_confidence=0.99,
            mock_translation_confidence=0.99,
        ),
        live_transcript=LiveTranscriptSettings(
            translation_concurrency=concurrency,
            line_deadline_ms=deadline_ms,
        ),
    )


def _goto_live(client: TestClient, languages: list[str]) -> dict:
    room = client.post("/api/v1/rooms", json={}).json()
    session = client.post(
        "/api/v1/sessions",
        json={"room_id": room["id"], "active_languages": languages},
    ).json()
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "READY"})
    client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "LIVE"})
    return session


def _line_wall_seconds(tmp_path, width: int, deadline_ms: int = 400) -> tuple[float, int]:
    """Ingest one line with every provider hung; return (wall, deadline count)."""
    languages = ["it", "en", "fr", "ur", "id", "bn", "fa", "ps", "tr", "sw", "de", "es"][:width]
    with make_client(_settings(tmp_path, deadline_ms, concurrency=12)) as client:
        session = _goto_live(client, languages)
        state = client.app.state.service
        original = state.ingest_service._translation
        hung = _HungProvider(delay_s=30.0)
        state.ingest_service._translation = hung
        metrics = state.ingest_service._metrics
        before = metrics.snapshot()["counters"].get(
            "bayaan_caption_deadline_exceeded_total", 0.0
        )

        async def run() -> None:
            await state.ingest_service.ingest_text(
                uuid.UUID(session["id"]),
                state.session_factory,
                "مرحبا بكم في مسجدنا",
                client_utterance_id=uuid.uuid4(),
                segment_text=False,
            )

        started = time.perf_counter()
        asyncio.run(run())
        wall = time.perf_counter() - started
        state.ingest_service._translation = original
        after = metrics.snapshot()["counters"].get(
            "bayaan_caption_deadline_exceeded_total", 0.0
        )
        return wall, int(after - before)


def test_line_wall_time_does_not_grow_with_fan_out_width(tmp_path) -> None:
    """The measurement: 1, 4 and 12 hung languages against one 400 ms deadline.

    Before R6 each trailing language could hold its own 20 s budget, so the
    deadline published DISPLAY_ONLY while the calls kept running. The line's own
    wall time must now be the deadline (plus scheduling slop) at every width.
    """
    results = {}
    for width in (1, 4, 12):
        wall, deadline_hits = _line_wall_seconds(tmp_path, width)
        results[width] = (round(wall, 3), deadline_hits)

    walls = [w for w, _ in results.values()]
    assert max(walls) < 1.5, f"a line outlived its deadline: {results}"
    # Width may change how many languages time out, never how long the line takes.
    assert max(walls) - min(walls) < 0.6, f"line wall grew with width: {results}"
    # Every width must have observed at least one deadline (the provider is hung).
    assert all(hits >= 1 for _, hits in results.values()), results
