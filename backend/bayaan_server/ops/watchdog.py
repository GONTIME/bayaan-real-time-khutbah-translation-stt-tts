"""§111 watchdog: measure EXPECTED work, not call recency.

The defect (live session, 2026-11-01): a khutbah pause of ~20 s produced

    00:55:52 WARNING alert service_degraded: service degraded: watchdog_translation_heartbeat
    00:55:52 WARNING alert watchdog_stale_heartbeat: translation heartbeat stale (19964ms > 15000ms);
             provider circuits reset (§111); operator notified

on a healthy system — because "a provider call happened recently" is not a heartbeat: calls
only happen when audio arrives and passes the VAD, so *silence of any origin* looked identical
to a dead provider. A khutbah is full of pauses longer than 15 s, so the cockpit would show
DEGRADED through much of the sermon and cold-probe the chains exactly when the imam resumes.

The fix in one sentence: **a chain is stale only when work is expected and no call completes.**
"Work is expected" is read from the audio actually reaching the pipeline
(`bayaan_audio_frames_total`), which the ingest path only increments for a LIVE session — so a
quiet imam cannot starve the check, because the moment audio stops, the watchdog stops calling
silence a fault; and a hung provider is still caught, because the audio keeps arriving while its
call never completes.

Silence also **releases** a trip (it is not evidence of a hang) and **never resets a circuit**:
§111's soft reboot still happens for a genuine hang, which is the only case where the chain is
provably stuck.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from bayaan_server.config import Settings
from bayaan_server.logging_setup import get_logger
from bayaan_server.metrics import MetricsRegistry
from .alerts import AlertBus
from .health import ServiceHealth

logger = get_logger(__name__)

#: The counter the ingest path increments per audio frame (pipeline/live_pipeline.py).
#: It is the watchdog's *work-expectation* signal, not a provider signal: frames only
#: reach the counter while a session is LIVE and capture is producing audio.
AUDIO_FRAMES_COUNTER = "bayaan_audio_frames_total"


class WatchdogService:
    def __init__(
        self,
        settings: Settings,
        health: ServiceHealth,
        alerts: AlertBus,
        runners: dict[str, object],
        metrics: MetricsRegistry,
        *,
        now_ms: Callable[[], float] | None = None,
    ) -> None:
        self._settings = settings
        self._health = health
        self._alerts = alerts
        self._runners = runners  # capability -> FailoverRunner
        self._metrics = metrics
        self._now_ms = now_ms or (lambda: time.monotonic() * 1000.0)
        self._interval_s = settings.failover.watchdog_interval_ms / 1000.0
        self._timeout_ms = settings.failover.heartbeat_timeout_ms
        self._activity_grace_ms = self._resolve_activity_grace_ms()
        self._tripped: set[str] = set()
        self._task: asyncio.Task | None = None
        self._closed = False
        # work-expectation bookkeeping
        self._last_frames: float | None = None
        self._last_audio_ms: float | None = None
        self._work_expected: bool = False

    # ------------------------------------------------------------------ setup
    def _resolve_activity_grace_ms(self) -> int:
        """How long after the last audio frame work stays "expected".

        Documented derivation, never a magic number:

            grace = live_transcript.line_deadline_ms + failover.watchdog_interval_ms

        Two terms, each with a reason. **The line deadline** is how long the pipeline may
        legitimately still be working on the last audio it received (a line in flight is
        cut there). **One poll interval** covers the audio that reached the counter between
        two watchdog passes. Together they are the longest stretch during which "no call
        completed" says nothing about the provider.

        The grace must stay **below** ``heartbeat_timeout_ms`` or a pause could never be
        distinguished from a hang; if an operator configures them so that it is not, the
        watchdog clamps the grace to one millisecond under the threshold and says so in
        the log rather than silently disabling either rule.

        It is deliberately **not** a new setting: the line deadline and the poll cadence
        are already operator-owned and moving either moves the grace. An explicit override
        would be a fourth knob to explain and would need a Control Panel description entry
        owned by another task; recorded as a follow-up rather than smuggled in.
        """
        timeout = int(self._settings.failover.heartbeat_timeout_ms)
        derived = int(
            self._settings.live_transcript.line_deadline_ms
            + self._settings.failover.watchdog_interval_ms
        )
        if derived >= timeout:
            logger.warning(
                "watchdog activity grace (%d ms) is not below the staleness threshold "
                "(%d ms): clamping to %d ms so a pause can still be told apart from a "
                "hang (line_deadline_ms + watchdog_interval_ms must stay smaller)",
                derived,
                timeout,
                timeout - 1,
            )
            return max(1, timeout - 1)
        return derived

    @property
    def tripped(self) -> set[str]:
        """Capabilities currently under a watchdog trip (test/ops observability)."""
        return set(self._tripped)

    @property
    def activity_grace_ms(self) -> int:
        return self._activity_grace_ms

    @property
    def work_expected(self) -> bool:
        """Whether the last tick saw audio, or audio recent enough to still count."""
        return self._work_expected

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._task is None and not self._closed:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        while not self._closed:
            await asyncio.sleep(self._interval_s)
            self.tick()

    # ------------------------------------------------------------------ work
    def _audio_frames(self) -> float | None:
        """The audio-frame counter, or ``None`` when this deployment never emitted it.

        ``None`` is **not** zero: a metrics registry with no audio counter cannot
        express silence, so the watchdog must not read it as "the room is quiet". The
        absence of the signal falls back to the pre-fix behaviour (a stale chain trips),
        which is the fail-safe direction — removing a false alarm must never also remove
        the protection on a deployment that does not count frames.
        """
        counters = self._metrics.snapshot().get("counters", {})
        if AUDIO_FRAMES_COUNTER not in counters:
            return None
        value = counters[AUDIO_FRAMES_COUNTER]
        return float(value) if isinstance(value, (int, float)) else None

    def _note_audio(self) -> None:
        """Update the work-expectation state from the audio counter."""
        now = self._now_ms()
        frames = self._audio_frames()
        if frames is None:
            # No audio counter in this deployment: silence cannot be distinguished from
            # a hang, so keep the original behaviour (work assumed expected).
            self._work_expected = True
            return
        if self._last_frames is None:
            # First tick: adopt the current value as the baseline. Audio already in
            # flight before the watchdog started still counts as recent activity.
            self._last_frames = frames
            if frames > 0 and self._last_audio_ms is None:
                self._last_audio_ms = now
        elif frames > self._last_frames:
            self._last_frames = frames
            self._last_audio_ms = now
        elif frames < self._last_frames:
            # counter reset (process restart of the metrics registry): adopt it
            self._last_frames = frames
        if self._last_audio_ms is None:
            self._work_expected = False
            return
        self._work_expected = (now - self._last_audio_ms) <= self._activity_grace_ms

    # ------------------------------------------------------------------- tick
    def tick(self) -> None:
        """One watchdog pass. Public + synchronous so tests drive it directly."""
        self._metrics.incr("bayaan_watchdog_checks_total")
        self._note_audio()
        for capability in ("asr", "translation", "tts"):
            stale_ms = self._health.stale_ms(capability)
            if stale_ms is None:
                continue  # never used yet -> nothing to watch (§110)
            if stale_ms <= self._timeout_ms:
                self._recover(capability, reason="fresh")
            elif self._work_expected:
                # Work is arriving and this chain's call has not completed: a genuine
                # hang. §111 soft-reboot applies.
                self._trip(capability, stale_ms)
            elif capability in self._tripped:
                # Silence is not evidence of a hang: release the trip, and do NOT
                # touch the circuits. This is the false alarm the defect produced.
                self._release(capability, stale_ms)

    def _trip(self, capability: str, stale_ms: float) -> None:
        if capability in self._tripped:
            return
        self._tripped.add(capability)
        self._metrics.incr("bayaan_watchdog_trips_total")
        reason = f"watchdog_{capability}_heartbeat"
        self._health.set_degraded(reason)
        # §111 "restart the (provider) service": close every circuit so the next
        # request probes again. Bounded - never touches sessions. Reached ONLY when
        # audio is arriving, i.e. when the chain is provably not answering work.
        runner = self._runners.get(capability)
        if runner is not None:
            runner.reset()
        self._alerts.emit(
            "watchdog_stale_heartbeat",
            "warning",
            f"{capability} heartbeat stale ({stale_ms:.0f}ms > {self._timeout_ms}ms) "
            f"while audio is flowing; provider circuits reset (§111); operator notified",
            capability=capability,
            stale_ms=int(stale_ms),
            threshold_ms=self._timeout_ms,
            work_expected=True,
            idle_grace_ms=self._activity_grace_ms,
        )

    def _release(self, capability: str, stale_ms: float) -> None:
        """Drop a trip because the room went quiet — no circuit reset, no alarm."""
        self._tripped.discard(capability)
        self._health.clear_reason(f"watchdog_{capability}_heartbeat")
        self._metrics.incr("bayaan_watchdog_idle_releases_total")
        self._alerts.emit(
            "watchdog_idle_released",
            "info",
            f"{capability} watchdog released on silence ({stale_ms:.0f}ms since the last "
            f"call, no audio for more than {self._activity_grace_ms}ms); circuits untouched",
            capability=capability,
            stale_ms=int(stale_ms),
            idle_grace_ms=self._activity_grace_ms,
        )

    def _recover(self, capability: str, *, reason: str) -> None:
        if capability not in self._tripped:
            return
        self._tripped.discard(capability)
        self._health.clear_reason(f"watchdog_{capability}_heartbeat")
        self._alerts.emit(
            "watchdog_recovered",
            "info",
            f"{capability} heartbeat is fresh again (§111 recovery)",
            capability=capability,
            recovery=reason,
        )
