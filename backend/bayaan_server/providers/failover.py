"""§87 provider failover + §54 circuit-breaker orchestration.

Implements the §87 pseudocode: the primary provider gets the full time budget,
each fallback gets a short one; a failing provider is marked unhealthy in its
circuit breaker, a successful fallback emits PROVIDER_SWITCHED, and only when
every provider in the chain is exhausted does the runner raise
``ProviderUnavailableError`` (SAFE_UNAVAILABLE). Circuits are per provider
(§54) so a broken primary is never hammered across requests.

Business logic depends only on the provider protocols (§183/§186); concrete
providers are injected by the registry (``providers/mock.build_providers``).

R6 — THE BUDGET BELONGS TO THE LINE; A DEADLINE IS A COUNTED CANCELLATION, NOT A
BREAKER FAILURE.
Three defects made the per-line deadline cosmetic:

* the budget ignored the caller's remaining line time, so a 20 s adapter floor
  ran behind a 6 s deadline (``max(10_000, min_timeout_ms=20_000)``);
* a cancelled call re-raised without any trace, so nobody could tell a held worker
  from a dead provider;
* the adapter's socket timeout stayed at its own 20 s, so the cancelled await
  left a blocked worker holding the line's capacity.

The runner now: (a) reads the remaining line budget from
:data:`CALL_BUDGET_MS` — set by the pipeline, which is the only component that
knows the deadline — and lets it cap every route, floors included; (b) treats a
**deadline cancellation as a distinct, counted event** —
``bayaan_translation_call_cancelled_in_flight_total`` plus an event carrying the
language, the elapsed time and the budget — and **leaves the §54 breaker alone**
(AC-R6-5, contract §7.8-2: at ``failure_threshold = 3`` a 12-language line would
otherwise open the shared translation breaker *within one line* and turn the fix
into a total outage); real provider errors, and a call that exceeds the
*configured* budget (no line deadline active), still record a failure; (c) exposes
the budget to the adapter so its socket timeout can never exceed the call it is
inside.

The item's report — measurements, the D-05 deviation (O-17) and the
"bounded, not aborted" caveat — is ``docs/remediation/R6-deadline-semantics.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import re
import time
from contextvars import ContextVar
from typing import Any, Callable, Iterator

from bayaan_server.config import Settings
from bayaan_server.domain.health import CircuitBreaker, CircuitState, NowMs
from bayaan_server.logging_setup import get_logger
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.ops.alerts import AlertBus
from bayaan_server.providers.errors import (
    ProviderLanguageUnsupportedError,
    ProviderUnavailableError,
)
from bayaan_server.providers.interfaces import ASRProvider, TTSProvider, TranslationProvider

logger = get_logger(__name__)

STATE_GAUGE = {
    CircuitState.CLOSED: 0.0,
    CircuitState.HALF_OPEN: 1.0,
    CircuitState.OPEN: 2.0,
}

#: The remaining per-line budget, in milliseconds, for the call currently in
#: flight (R6). ``None`` means "no line deadline": the configured §87 budgets
#: apply unchanged, which is the behaviour every non-live caller keeps.
#:
#: A context variable rather than a protocol argument on purpose: the provider
#: port (``interfaces.TranslationProvider``) is shared by three capabilities and
#: is not this item's to change, and the budget is genuinely call-context, not
#: per-provider state.
CALL_BUDGET_MS: ContextVar[float | None] = ContextVar(
    "bayaan_call_budget_ms", default=None
)

#: The point in time (``time.monotonic()``) at which that budget expires. Used to
#: decide whether a cancellation was *deadline-driven* (a distinct
#: cancelled-in-flight event) or an ordinary outer cancel (session end / shutdown —
#: release the probe, stay quiet).
CALL_DEADLINE_AT: ContextVar[float | None] = ContextVar(
    "bayaan_call_deadline_at", default=None
)

#: The target language of the call in flight, so a deadline event can name the
#: language whose worker was held (AC-R6-4). ``FailoverTranslationProvider`` sets
#: it around the call; the runner only reads it.
CALL_LANGUAGE: ContextVar[str | None] = ContextVar("bayaan_call_language", default=None)


def current_call_language() -> str | None:
    """The target language of the call in flight, or ``None`` when unknown."""
    return CALL_LANGUAGE.get()


def current_call_budget_ms() -> float | None:
    """The line budget visible to an adapter, or ``None`` when unbounded."""
    return CALL_BUDGET_MS.get()


@contextlib.contextmanager
def call_budget(remaining_ms: float | None) -> Iterator[None]:
    """Scope one provider call to the line's remaining budget (R6).

    ``remaining_ms`` may be ``None`` (no deadline) or negative (already expired:
    the runner will skip the call instead of starting one it cannot finish).
    """
    if remaining_ms is None:
        yield
        return
    budget_token = CALL_BUDGET_MS.set(max(0.0, float(remaining_ms)))
    deadline_token = CALL_DEADLINE_AT.set(
        time.monotonic() + max(0.0, float(remaining_ms)) / 1000.0
    )
    try:
        yield
    finally:
        CALL_DEADLINE_AT.reset(deadline_token)
        CALL_BUDGET_MS.reset(budget_token)


def _deadline_expired(grace_ratio: float = 0.9) -> bool:
    """Whether the current call looks deadline-driven rather than cancelled.

    A cancel that arrives after ~90 % of the budget was spent is the deadline
    firing (the pipeline's outer ``wait_for`` races the runner's inner one by
    construction); a cancel earlier than that is an operator/session action.
    """
    deadline_at = CALL_DEADLINE_AT.get()
    if deadline_at is None:
        return False
    budget_ms = CALL_BUDGET_MS.get() or 0.0
    elapsed_ms = budget_ms - (deadline_at - time.monotonic()) * 1000.0
    return elapsed_ms >= budget_ms * grace_ratio


def _metric_safe(name: str) -> str:
    """Prometheus metric names only allow [A-Za-z0-9_]; a route named
    'mock-failing' must not break the /metrics exposition."""
    return re.sub(r"[^0-9a-zA-Z_]", "_", name)


@dataclasses.dataclass
class ProviderRoute:
    """One provider in a chain, guarded by its own §54 circuit breaker."""

    name: str
    provider: Any
    breaker: CircuitBreaker


class FailoverRunner:
    """Runs one capability's calls across its provider chain (§87)."""

    def __init__(
        self,
        capability: str,
        routes: list[ProviderRoute],
        settings: Settings,
        alerts: AlertBus,
        metrics: MetricsRegistry,
    ) -> None:
        self._capability = capability
        self._routes = routes
        self._settings = settings
        self._alerts = alerts
        self._metrics = metrics

    @property
    def routes(self) -> list[ProviderRoute]:
        return self._routes

    def reset(self) -> None:
        """§111 soft-reboot: close every circuit so the next request probes."""
        for route in self._routes:
            route.breaker.reset()

    def snapshot(self) -> list[dict]:
        return [
            {"provider": route.name, "state": route.breaker.state.value}
            for route in self._routes
        ]

    def _capability_caps_ms(self) -> tuple[int, int]:
        """(primary cap, fallback cap) in ms for this capability (R6).

        Translation has its own pair — ``translation_request_timeout_ms`` /
        ``translation_fallback_timeout_ms`` — which were dead configuration before
        R6: declared, documented, and read by nothing. They are wired here as the
        translation chain's ceiling; the per-line budget still caps them.
        """
        fs = self._settings.failover
        if self._capability == "translation":
            return fs.translation_request_timeout_ms, fs.translation_fallback_timeout_ms
        return fs.request_timeout_ms, fs.fallback_timeout_ms

    def _resolve_budget_ms(self, attempt: int, timeout_ms: int | None) -> int:
        """The §87 budget for one attempt, before the adapter floor and the line
        budget are applied."""
        if timeout_ms is not None:
            return int(timeout_ms)
        primary_cap, fallback_cap = self._capability_caps_ms()
        return primary_cap if attempt == 0 else fallback_cap

    def effective_budget_ms(
        self, provider: Any, attempt: int = 0, timeout_ms: int | None = None
    ) -> int:
        """The budget a call to ``provider`` would receive right now (R6).

        The frozen arithmetic (contract §7.3 AC-R6-2 and the amendment in §7.8):

        * **deadline active** (``call_budget(...)``): ``min(cap, floor)`` — the
          operator's translation ceiling may lower the call below the adapter
          floor (the one permitted inversion of "the floor only extends") — then
          ``min`` with the line's remaining time;
        * **deadline disabled**: ``max(request_timeout_ms, floor)``, i.e. the
          legacy behaviour (20 000 ms for the pilot provider: the floor still
          extends so a cold local model is not misreported as an outage). The
          translation caps are a *deadline-time ceiling only* and do not apply
          here;
        * an explicit ``timeout_ms`` is the caller's own declaration: the floor
          may extend it, and the line may still cap it.
        """
        floor_ms = int(getattr(provider, "min_timeout_ms", 0) or 0)
        line_budget = CALL_BUDGET_MS.get()

        if timeout_ms is not None:
            budget = int(timeout_ms)
            if floor_ms:
                budget = max(budget, floor_ms)
            if line_budget is not None:
                budget = min(budget, int(line_budget))
            return max(0, budget)

        cap = self._resolve_budget_ms(attempt, None)
        if line_budget is not None:
            budget = min(cap, floor_ms) if floor_ms else cap
            return max(0, min(budget, int(line_budget)))

        generic = self._settings.failover.request_timeout_ms
        if attempt > 0:
            generic = self._settings.failover.fallback_timeout_ms
        if floor_ms:
            generic = max(int(generic), floor_ms)
        return max(0, int(generic))

    def _note_cancelled(
        self, route: ProviderRoute, budget_ms: int, elapsed_ms: float
    ) -> None:
        """Record a **deadline cancellation** — and leave the breaker alone.

        AC-R6-5 / contract §7.8-2: a cancelled call must not, by itself, trip the
        §54 breaker. Taken literally, `06` D-05's "record_failure on the
        cancellation path" turns a 6 s line deadline into repeated failures on a
        provider that is merely slow: at ``failure_threshold = 3`` a 12-language
        line opens the shared translation breaker *within one line*, every
        remaining language falls to `unavailable`, and the fix becomes a total
        outage (measured by the R6 review: ``circuit_open_total`` 10 at width 12).

        So the cancellation is a **distinct, counted event** — the contract's own
        counter — carrying the language, the elapsed time and the budget, and the
        breaker keeps its pre-existing state (a HALF_OPEN probe is released, never
        failed). Real provider errors and configured-budget overruns still call
        :meth:`_note_failure` and still open the circuit.
        """
        safe_name = _metric_safe(route.name)
        language = current_call_language() or "unknown"
        # BUG-MT-1 / N3: release any HALF_OPEN probe acquired by begin_attempt()
        # so a deadline cancellation can never permanently wedge _probe_in_use=True.
        route.breaker.cancel_attempt()
        # The contract's counter (AC-R6-4) is the translation one; other
        # capabilities get their own name so one event is counted once.
        self._metrics.incr("bayaan_translation_call_cancelled_in_flight_total")
        if self._capability != "translation":
            self._metrics.incr(
                f"bayaan_{self._capability}_call_cancelled_in_flight_total"
            )
        # Visibility counters kept from the first R6 cut; they no longer imply a
        # breaker failure.
        self._metrics.incr("bayaan_provider_deadline_total")
        self._metrics.incr(f"bayaan_provider_deadline_{self._capability}_total")
        self._metrics.set_gauge(
            f"bayaan_provider_state_{self._capability}_{safe_name}",
            STATE_GAUGE[route.breaker.state],
        )
        self._alerts.emit(
            "provider_deadline",
            "warning",
            (
                f"{self._capability} provider '{route.name}' call for '{language}' "
                f"was cancelled in flight after {elapsed_ms:.0f} ms of a "
                f"{budget_ms} ms budget (breaker untouched, AC-R6-5)"
            ),
            capability=self._capability,
            provider=route.name,
            language=language,
            elapsed_ms=round(elapsed_ms, 1),
            budget_ms=budget_ms,
            counted_in="bayaan_translation_call_cancelled_in_flight_total",
        )

    def _note_failure(
        self, route: ProviderRoute, exc: BaseException, *, deadline: bool
    ) -> None:
        """Record one provider failure — including a deadline (R6, §54).

        Before R6 a cancelled call only released the HALF_OPEN probe, so a
        provider that never finished in time kept its circuit CLOSED forever and
        kept receiving work it could not complete.
        """
        route.breaker.record_failure()
        safe_name = _metric_safe(route.name)
        self._metrics.incr(
            f"bayaan_provider_failure_{self._capability}_{safe_name}_total"
        )
        self._metrics.incr("bayaan_provider_failures_total")
        if deadline:
            self._metrics.incr("bayaan_provider_deadline_total")
            self._metrics.incr(f"bayaan_provider_deadline_{self._capability}_total")
        state = route.breaker.state
        self._metrics.set_gauge(
            f"bayaan_provider_state_{self._capability}_{safe_name}",
            STATE_GAUGE[state],
        )
        self._alerts.emit(
            "provider_deadline" if deadline else "provider_failure",
            "warning",
            (
                f"{self._capability} provider '{route.name}' exceeded its deadline"
                if deadline
                else f"{self._capability} provider '{route.name}' call failed"
            ),
            capability=self._capability,
            provider=route.name,
            error=str(exc)[:300],
        )
        if state is CircuitState.OPEN:
            self._metrics.incr("bayaan_circuit_open_total")
            self._alerts.emit(
                "circuit_open",
                "warning",
                f"{self._capability} circuit for '{route.name}' is OPEN (§54)",
                capability=self._capability,
                provider=route.name,
            )

    async def call(self, invoke: Callable[[Any], Any], timeout_ms: int | None = None) -> Any:
        """§87: primary (full budget) then fallbacks (short budget) in order.

        ``invoke(provider)`` must return an awaitable. The first route whose
        circuit admits the attempt and whose call succeeds wins; otherwise
        SAFE_UNAVAILABLE (``ProviderUnavailableError``) is raised.

        ``timeout_ms`` overrides the settings budget for this call (§185: slow
        adapters such as a local LLM declare their own timeout in provider
        settings; the runner must not cut them off with the fast MT default).
        When omitted, the capability cap applies, and — R6 — the **per-line
        remaining budget** (``CALL_BUDGET_MS``) caps everything after that.
        """
        last_error: Exception | None = None
        attempt = 0
        for route in self._routes:
            if not route.breaker.begin_attempt():
                continue  # OPEN (in cool-down) or probe already in flight
            # §87/§185: a slow-by-design adapter declares its own floor
            # (``min_timeout_ms``) so a cold local model is not misreported as an
            # outage. R6: the floor may NEVER exceed the line's remaining budget —
            # a 20 s floor behind a 6 s deadline was the capacity leak this fixes.
            budget_ms = self.effective_budget_ms(route.provider, attempt, timeout_ms)
            attempt += 1
            if budget_ms <= 0:
                # The line is already out of time: do not start a call we cannot
                # finish. Release the probe we just took and count the skip.
                route.breaker.cancel_attempt()
                self._metrics.incr("bayaan_provider_deadline_skipped_total")
                last_error = TimeoutError(
                    f"line budget exhausted before calling '{route.name}'"
                )
                break
            started = time.monotonic()
            try:
                result = await asyncio.wait_for(
                    invoke(route.provider), budget_ms / 1000.0
                )
            except asyncio.TimeoutError:
                elapsed_ms = (time.monotonic() - started) * 1000.0
                last_error = TimeoutError(
                    f"{self._capability} provider '{route.name}' exceeded its "
                    f"{budget_ms} ms budget"
                )
                if CALL_BUDGET_MS.get() is not None:
                    # The budget came from the LINE's deadline, so this is a
                    # cancelled call, not a provider outage: count it distinctly
                    # and leave the §54 breaker alone (AC-R6-5, contract §7.8-2).
                    self._note_cancelled(route, budget_ms, elapsed_ms)
                else:
                    # The configured §87 budget was exceeded: that IS a provider
                    # failure and the breaker must see it.
                    self._note_failure(route, last_error, deadline=False)
                continue
            except asyncio.CancelledError:
                # Two different events arrive as CancelledError: an outer cancel
                # (session end, shutdown) and the line deadline racing our own
                # wait_for. Only the second is a deadline cancellation.
                if _deadline_expired():
                    self._note_cancelled(
                        route,
                        budget_ms,
                        (time.monotonic() - started) * 1000.0,
                    )
                else:
                    # BUG-MT-1: release the HALF_OPEN probe instead of leaving it
                    # "in use" forever (which would pin this route to
                    # SAFE_UNAVAILABLE for the life of the process).
                    route.breaker.cancel_attempt()
                raise
            except ProviderLanguageUnsupportedError as exc:
                # Healthy provider simply lacks a voice/model for this language:
                # release the attempt cleanly without poisoning its breaker.
                route.breaker.cancel_attempt()
                last_error = exc
                continue
            except Exception as exc:  # noqa: BLE001 - provider errors are arbitrary
                last_error = exc
                self._note_failure(route, exc, deadline=False)
                continue

            # Success - the provider answered.
            was_broken = route.breaker.state is not CircuitState.CLOSED
            route.breaker.record_success()
            safe_name = _metric_safe(route.name)
            self._metrics.incr(
                f"bayaan_provider_success_{self._capability}_{safe_name}_total"
            )
            self._metrics.set_gauge(
                f"bayaan_provider_state_{self._capability}_{safe_name}", 0.0
            )
            if attempt > 1:
                self._metrics.incr("bayaan_provider_switch_total")
                self._alerts.emit(
                    "provider_switched",
                    "warning",
                    f"{self._capability} served by fallback '{route.name}' (§87 PROVIDER_SWITCHED)",
                    capability=self._capability,
                    provider=route.name,
                )
            if was_broken:
                self._alerts.emit(
                    "provider_recovered",
                    "info",
                    f"{self._capability} provider '{route.name}' recovered (CLOSED)",
                    capability=self._capability,
                    provider=route.name,
                )
            return result

        # §87: SAFE_UNAVAILABLE - nothing in the chain could serve the call.
        self._metrics.incr("bayaan_provider_unavailable_total")
        self._alerts.emit(
            "provider_unavailable",
            "error",
            f"{self._capability} unavailable: every provider in the chain failed (§87)",
            capability=self._capability,
            last_error=str(last_error)[:300] if last_error else None,
        )
        raise ProviderUnavailableError(self._capability, last_error)


class FailoverASRProvider:
    """§87-protected ASR provider (same port as any ASR adapter)."""

    def __init__(self, runner: FailoverRunner) -> None:
        self._runner = runner

    async def transcribe(self, audio: bytes, source_language: str):
        return await self._runner.call(
            lambda provider: provider.transcribe(audio, source_language)
        )


class FailoverTranslationProvider:
    """§87-protected translation provider (same port as any MT adapter)."""

    def __init__(self, runner: FailoverRunner) -> None:
        self._runner = runner

    async def translate(self, text: str, source_language: str, target_language: str):
        # AC-R6-4: name the language on a deadline event so a reviewer can tie a
        # held worker to one line and one language.
        token = CALL_LANGUAGE.set(target_language)
        try:
            return await self._runner.call(
                lambda provider: provider.translate(
                    text, source_language, target_language
                )
            )
        finally:
            CALL_LANGUAGE.reset(token)


class FailoverTTSProvider:
    """§87-protected TTS provider (same port as any TTS adapter)."""

    def __init__(self, runner: FailoverRunner) -> None:
        self._runner = runner

    async def synthesize(self, text: str, target_language: str):
        return await self._runner.call(
            lambda provider: provider.synthesize(text, target_language)
        )


def build_failover_runners(
    settings: Settings,
    alerts: AlertBus,
    metrics: MetricsRegistry,
    factories: dict[str, dict[str, Callable[[Settings], Any]]],
    now_ms: NowMs | None = None,
) -> dict[str, FailoverRunner]:
    """Build one failover runner per capability from the provider registry.

    ``factories`` maps capability -> provider name -> factory(settings) and is
    supplied by ``providers/mock.build_providers`` (no coupling here). The
    configured chain (primary + fallback, §188) selects the factories; an
    empty/'disabled' entry selects no provider.
    """
    cfg = settings.providers
    tts_chain = [
        name
        for name in (cfg.tts, cfg.tts_fallback, cfg.tts_secondary_fallback)
        if name and name != "disabled"
    ]
    chains: dict[str, tuple[str, ...]] = {
        "asr": (cfg.asr, cfg.asr_fallback),
        "translation": (cfg.translation, cfg.translation_fallback),
        "tts": tuple(dict.fromkeys(tts_chain)),
    }
    runners: dict[str, FailoverRunner] = {}
    for capability, chain_names in chains.items():
        names = [name for name in chain_names if name and name != "disabled"]
        routes: list[ProviderRoute] = []
        for name in names:
            factory = factories.get(capability, {}).get(name)
            if factory is None:
                raise ValueError(f"unknown {capability} provider '{name}'")
            routes.append(
                ProviderRoute(
                    name=name,
                    provider=factory(settings),
                    breaker=CircuitBreaker(
                        settings.failover.failure_threshold,
                        settings.failover.cooldown_ms,
                        now_ms=now_ms,
                    ),
                )
            )
        runners[capability] = FailoverRunner(capability, routes, settings, alerts, metrics)
    return runners


@dataclasses.dataclass
class ProviderSet:
    """§63 provider registry: the ports the app depends on + the runners it reports."""

    asr: ASRProvider
    translation: TranslationProvider
    tts: TTSProvider
    runners: dict[str, FailoverRunner]