"""§111 watchdog vs an ordinary khutbah pause (defect 2026-11-01).

The defect, from the live log: a healthy system declared itself DEGRADED, switched the reported
mode to ``arabic_only``, alerted the operator and reset the provider circuits because nothing had
been translated for ~20 s during a pause in the sermon.

The measured evidence being reproduced:

    00:55:52 WARNING alert service_degraded: service degraded: watchdog_translation_heartbeat (mode=arabic_only)
    00:55:52 WARNING alert watchdog_stale_heartbeat: translation heartbeat stale (19964ms > 15000ms);
             provider circuits reset (§111); operator notified

These tests drive the watchdog's clock and the audio-frame counter directly: silence is expressed
by *not* advancing the counter, work by advancing it. No test needs a server, a socket or sleep.
"""

from __future__ import annotations

import pytest

from bayaan_server.config import (
    AlertsSettings,
    FailoverSettings,
    LiveTranscriptSettings,
    Settings,
)
from bayaan_server.domain.health import CircuitBreaker, CircuitState
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.ops.alerts import AlertBus
from bayaan_server.ops.health import ServiceHealth
from bayaan_server.ops.watchdog import AUDIO_FRAMES_COUNTER, WatchdogService

#: The defect's own numbers: a 19 964 ms gap against a 15 000 ms threshold.
DEFECT_GAP_MS = 19_964


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, ms: float) -> None:
        self.now += ms


class RecordingRunner:
    """A stand-in for a FailoverRunner: counts soft reboots, keeps a real breaker."""

    def __init__(self) -> None:
        self.resets = 0
        self.breaker = CircuitBreaker(failure_threshold=3, cooldown_ms=30_000)

    def reset(self) -> None:
        self.resets += 1
        self.breaker.reset()

    @property
    def state(self) -> CircuitState:
        return self.breaker.state


def _settings(
    *,
    heartbeat_timeout_ms: int = 15_000,
    watchdog_interval_ms: int = 5_000,
    line_deadline_ms: int = 6_000,
) -> Settings:
    return Settings(
        # info-level alerts (`watchdog_idle_released`, `watchdog_recovered`) must reach
        # the test handler: the default min_severity is "warning".
        alerts=AlertsSettings(enabled=True, min_severity="info"),
        failover=FailoverSettings(
            heartbeat_timeout_ms=heartbeat_timeout_ms,
            watchdog_interval_ms=watchdog_interval_ms,
        ),
        live_transcript=LiveTranscriptSettings(line_deadline_ms=line_deadline_ms),
    )


def _make(settings: Settings, clock: FakeClock, capabilities=("asr", "translation", "tts")):
    metrics = MetricsRegistry()
    alerts = AlertBus(settings.alerts, metrics)
    emitted: list[tuple[str, dict]] = []
    alerts.add_handler(
        lambda code, sev, msg, data: emitted.append((code, dict(data or {})))
    )
    health = ServiceHealth(settings, alerts=alerts, metrics=metrics, now_ms=clock)
    runners = {cap: RecordingRunner() for cap in capabilities}
    watchdog = WatchdogService(
        settings, health, alerts, runners, metrics, now_ms=clock
    )
    return watchdog, health, metrics, emitted, runners


def _audio(metrics: MetricsRegistry, frames: int) -> None:
    """Express 'audio is arriving' the way the pipeline does: advance the counter."""
    metrics.incr(AUDIO_FRAMES_COUNTER, float(frames))


# --------------------------------------------------------------------------- #
# 1. the defect, reproduced: ordinary silence is not a fault
# --------------------------------------------------------------------------- #


def test_a_twenty_second_pause_does_not_degrade_the_service() -> None:
    """The exact false alarm: audio stops, 19 964 ms pass, nothing is wrong."""
    clock = FakeClock()
    settings = _settings()
    watchdog, health, metrics, emitted, runners = _make(settings, clock)

    # Speech is flowing and the chain answers.
    _audio(metrics, 50)
    health.heartbeat("translation")
    watchdog.tick()
    assert watchdog.work_expected is True

    # The imam pauses. No audio frames, no provider call.
    clock.advance(DEFECT_GAP_MS)
    watchdog.tick()

    assert watchdog.tripped == set(), "silence must not be read as a fault"
    assert health.mode.value == "full", "the reported mode must stay normal"
    assert metrics.snapshot()["counters"].get("bayaan_watchdog_trips_total", 0) == 0
    assert [code for code, _ in emitted] == [], "no operator alert for a pause"


def test_silence_leaves_the_circuits_and_the_breakers_untouched() -> None:
    """No reset, no cold probe: the next call after the pause starts warm."""
    clock = FakeClock()
    settings = _settings()
    watchdog, health, metrics, _, runners = _make(settings, clock)
    _audio(metrics, 10)
    health.heartbeat("translation")
    watchdog.tick()

    clock.advance(DEFECT_GAP_MS)
    watchdog.tick()
    clock.advance(5_000)
    watchdog.tick()

    for cap, runner in runners.items():
        assert runner.resets == 0, f"{cap} was soft-rebooted during silence"
        assert runner.state is CircuitState.CLOSED
        assert runner.breaker.consecutive_failures == 0
        # the first call after the gap is admitted without a forced probe
        assert runner.breaker.begin_attempt() is True
        runner.breaker.record_success()
    counters = metrics.snapshot()["counters"]
    assert counters.get("bayaan_circuit_open_total", 0) == 0
    assert counters.get("bayaan_watchdog_trips_total", 0) == 0


def test_the_idle_grace_is_derived_from_the_line_deadline_and_the_poll_interval() -> None:
    """Documented derivation, not a magic number: 6 000 + 5 000 = 11 000 ms."""
    clock = FakeClock()
    watchdog, _, _, _, _ = _make(_settings(), clock)
    assert watchdog.activity_grace_ms == 6_000 + 5_000

    other = _settings(heartbeat_timeout_ms=10_000, line_deadline_ms=4_000)
    w2, _, _, _, _ = _make(other, clock)
    assert w2.activity_grace_ms == 4_000 + 5_000


def test_the_grace_is_clamped_below_the_staleness_threshold() -> None:
    """A config where the grace would swallow the threshold is clamped, not honoured."""
    clock = FakeClock()
    settings = _settings(heartbeat_timeout_ms=8_000, line_deadline_ms=6_000)
    watchdog, _, _, _, _ = _make(settings, clock)
    assert watchdog.activity_grace_ms == 7_999


def test_silence_just_after_the_last_audio_is_still_excused_within_the_grace() -> None:
    """A pause shorter than the grace leaves work 'expected' — but a fresh heartbeat
    means nothing trips anyway; the point is that the grace is not what saves it."""
    clock = FakeClock()
    settings = _settings()
    watchdog, health, metrics, emitted, _ = _make(settings, clock)
    _audio(metrics, 5)
    health.heartbeat("translation")
    watchdog.tick()
    clock.advance(watchdog.activity_grace_ms - 1)
    watchdog.tick()
    assert watchdog.work_expected is True
    assert watchdog.tripped == set()


# --------------------------------------------------------------------------- #
# 2. the protection is preserved: a real hang still trips and still reboots
# --------------------------------------------------------------------------- #


def test_a_hung_chain_still_trips_while_audio_is_flowing() -> None:
    clock = FakeClock()
    settings = _settings()
    watchdog, health, metrics, emitted, runners = _make(settings, clock)

    _audio(metrics, 20)
    health.heartbeat("translation")
    watchdog.tick()

    # audio keeps arriving, the provider never answers
    clock.advance(19_964)
    _audio(metrics, 20)
    watchdog.tick()

    assert watchdog.tripped == {"translation"}
    assert health.mode.value == "arabic_only"  # §57: translation outage
    assert "watchdog_translation_heartbeat" in (health.degraded_reason or "")
    codes = [code for code, _ in emitted]
    assert "watchdog_stale_heartbeat" in codes
    payload = next(data for code, data in emitted if code == "watchdog_stale_heartbeat")
    assert payload["work_expected"] is True
    assert payload["stale_ms"] >= 15_000
    assert runners["translation"].resets == 1, "§111 soft reboot must still happen"
    assert runners["asr"].resets == 0


def test_a_hang_is_detected_even_when_the_audio_arrives_in_bursts() -> None:
    """Audio in one window, a long call that never completes, audio again."""
    clock = FakeClock()
    settings = _settings()
    watchdog, health, metrics, _, runners = _make(settings, clock)
    _audio(metrics, 4)
    health.heartbeat("asr")
    watchdog.tick()
    for _ in range(4):
        clock.advance(5_000)
        _audio(metrics, 1)  # the room keeps talking
        watchdog.tick()
    assert watchdog.tripped == {"asr"}
    assert runners["asr"].resets == 1


# --------------------------------------------------------------------------- #
# 3. and the trip itself is released by silence — without resetting anything
# --------------------------------------------------------------------------- #


def test_a_trip_is_released_when_the_room_goes_quiet() -> None:
    clock = FakeClock()
    settings = _settings()
    watchdog, health, metrics, emitted, runners = _make(settings, clock)
    _audio(metrics, 10)
    health.heartbeat("tts")
    watchdog.tick()
    clock.advance(20_000)
    _audio(metrics, 10)  # the room is still talking; only the chain is silent
    watchdog.tick()
    assert watchdog.tripped == {"tts"}
    resets_after_trip = runners["tts"].resets
    assert resets_after_trip == 1

    # the room falls silent past the grace -> the trip is not evidence any more
    clock.advance(watchdog.activity_grace_ms + 1)
    watchdog.tick()
    assert watchdog.tripped == set()
    assert "watchdog_tts_heartbeat" not in (health.degraded_reason or "")
    assert runners["tts"].resets == resets_after_trip, "silence must not reboot again"
    codes = [code for code, _ in emitted]
    assert "watchdog_idle_released" in codes
    assert metrics.snapshot()["counters"].get("bayaan_watchdog_idle_releases_total", 0) == 1


# --------------------------------------------------------------------------- #
# 4. what must NOT change
# --------------------------------------------------------------------------- #


def test_a_capability_that_never_produced_a_heartbeat_is_not_watched() -> None:
    """§110: boot != live. Audio arriving does not make an unused chain watched."""
    clock = FakeClock()
    settings = _settings()
    watchdog, health, metrics, emitted, runners = _make(settings, clock)
    _audio(metrics, 30)
    watchdog.tick()
    clock.advance(30_000)
    _audio(metrics, 30)
    watchdog.tick()
    assert watchdog.tripped == set()
    assert health.mode.value == "full"
    assert emitted == []
    assert all(r.resets == 0 for r in runners.values())


def test_the_grace_is_not_consulted_when_there_is_no_fresh_heartbeat_left() -> None:
    """A chain that recovers before the threshold clears its trip on the fresh path."""
    clock = FakeClock()
    settings = _settings()
    watchdog, health, metrics, emitted, runners = _make(settings, clock)
    _audio(metrics, 10)
    health.heartbeat("translation")
    watchdog.tick()
    clock.advance(20_000)
    _audio(metrics, 10)
    watchdog.tick()
    assert "translation" in watchdog.tripped
    health.heartbeat("translation")  # the provider answers again
    watchdog.tick()
    assert watchdog.tripped == set()
    assert "watchdog_recovered" in [code for code, _ in emitted]


def test_a_deployment_without_the_audio_counter_keeps_the_old_behaviour() -> None:
    """Fail-safe: if silence cannot be expressed, the protection is not weakened."""
    clock = FakeClock()
    settings = _settings()
    watchdog, health, _, emitted, runners = _make(settings, clock)
    health.heartbeat("asr")
    watchdog.tick()
    clock.advance(20_000)
    watchdog.tick()  # no audio counter at all -> work assumed expected
    assert watchdog.tripped == {"asr"}
    assert runners["asr"].resets == 1
    assert "watchdog_stale_heartbeat" in [code for code, _ in emitted]


@pytest.mark.parametrize("capability", ["asr", "translation", "tts"])
def test_every_capability_obeys_the_same_rule(capability: str) -> None:
    clock = FakeClock()
    settings = _settings()
    watchdog, health, metrics, _, runners = _make(settings, clock)
    _audio(metrics, 3)
    health.heartbeat(capability)
    watchdog.tick()
    # silence: quiet
    clock.advance(20_000)
    watchdog.tick()
    assert watchdog.tripped == set()
    # audio returns but the chain does not answer: trip
    _audio(metrics, 3)
    watchdog.tick()
    assert watchdog.tripped == {capability}
