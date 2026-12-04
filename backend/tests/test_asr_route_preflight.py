"""R3 — the server-side ASR route must be *probed*, must FAIL when it cannot run,
and must never fabricate a transcript when no route is runnable.

Why this file exists (frozen contract `docs/remediation/00-requirements.md` §4):

* The pilot selected ``whisper_local`` while ``faster-whisper`` was not
  installed, so the single-route chain raised for every utterance and every line
  became the §134 public fallback — invisibly, because the old check only looked
  at the provider *name* and downgraded a missing library to ``WARN`` in
  development (``audio/preflight.py:187-197`` before R3).
* ``check_resilience`` then returned ``OK`` for that one-link unloadable chain,
  so the overall report was YELLOW, which does not gate Go-Live.

Each test below names the exact regression it detects, mirroring
`00-requirements.md` §4.6. The probe must stay **cheap**: an import of
``faster_whisper`` costs seconds and may need the network, which would make
preflight the new failure mode (AC-R3-5).

Scope note (AC-R3-12/AC-R3-13, `06-devils-advocate` D-01): these tests cover the
**server-side** ingest route's ASR configuration. The operator text paths
(``POST …/transcript``, ``POST …/demo-line``) do not call the ASR provider and
are **not** fixed here — their fabricated ``asr_confidence=0.99`` is R5's.
"""

from __future__ import annotations

import asyncio
import sys
import time

from bayaan_server.audio import preflight as preflight_module
from bayaan_server.audio.preflight import (
    check_providers,
    check_resilience,
    probe_asr_chain,
    probe_asr_route,
    run_preflight,
)
from bayaan_server.config import (
    DatabaseSettings,
    ProviderSettings,
    SecuritySettings,
    Settings,
)
from bayaan_server.domain.safety import get_public_fallback_message


def _settings(tmp_path, **providers) -> Settings:
    """A hermetic Settings: no ``.env`` (only ``get_settings()`` loads it)."""
    return Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/r3.db"),
        providers=ProviderSettings(**providers),
    )


def _prod_settings(tmp_path, **providers) -> Settings:
    return Settings(
        environment="production",
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/r3-prod.db"),
        security=SecuritySettings(
            visitor_token_secret="a-real-prod-secret-long-enough-for-r3"
        ),
        providers=ProviderSettings(**providers),
    )


def _no_modules(monkeypatch) -> None:
    """Simulate a recognizer whose runtime dependency is not importable."""
    monkeypatch.setattr(preflight_module, "_module_present", lambda name: False)


# --------------------------------------------------------------------------- #
# AC-R3-1 — a recognizer that cannot run is a FAIL in EVERY environment
# --------------------------------------------------------------------------- #


def test_missing_asr_library_fails_in_development(tmp_path, monkeypatch) -> None:
    """Detects: the development-only downgrade survives, so the pilot still shows
    WARN and Go-Live is not blocked (E-R3-3, AC-R3-1)."""
    _no_modules(monkeypatch)
    settings = _settings(tmp_path, asr="whisper_local")
    assert settings.environment != "production"

    component = check_providers(settings)

    assert component.status == "FAIL", component.detail
    assert "faster_whisper" in component.detail  # the missing package is named
    assert "asr_local" in component.detail  # and the remedy is named


def test_missing_asr_library_fails_in_production(tmp_path, monkeypatch) -> None:
    """Detects: the production branch regressed while fixing development (AC-R3-1)."""
    _no_modules(monkeypatch)
    settings = _prod_settings(tmp_path, asr="whisper_local")

    component = check_providers(settings)

    assert component.status == "FAIL", component.detail
    assert "faster_whisper" in component.detail


def test_runnable_asr_provider_reports_ok(tmp_path, monkeypatch) -> None:
    """Detects: the rule is so blunt that a correctly installed recognizer is
    refused — the fix breaks working deployments (AC-R3-1)."""
    monkeypatch.setattr(preflight_module, "_module_present", lambda name: True)
    # translation="ollama" keeps the *mock-translation* WARN out of the picture so
    # this test measures the ASR rule only.
    settings = _settings(
        tmp_path, asr="whisper_local", asr_fallback="whisper", translation="ollama"
    )

    component = check_providers(settings)

    assert component.status == "OK", component.detail
    assert component.asr_routes is not None
    assert [r.runnable for r in component.asr_routes] == [True, True]


def test_installed_whisper_local_is_runnable_in_this_environment(tmp_path) -> None:
    """AC-R3-4: after the authorised ``asr_local`` install the selected provider
    passes the *real* probe (no monkeypatching), which is the operator-visible
    proof that the configured route can run."""
    settings = _settings(tmp_path, asr="whisper_local")
    probe = probe_asr_route(settings, "whisper_local", "primary")

    assert probe.probed == ["module:faster_whisper", "module:ctranslate2"]
    assert probe.runnable is True, probe.missing
    assert probe.missing == []


# --------------------------------------------------------------------------- #
# AC-R3-2 — the fallback route is probed too
# --------------------------------------------------------------------------- #


def test_asr_fallback_that_is_not_runnable_is_reported(tmp_path, monkeypatch) -> None:
    """Detects: a non-runnable fallback is silently treated as a working second
    route (AC-R3-2)."""
    # Primary fine, fallback broken: the fake only fails for whisper_local.
    monkeypatch.setattr(
        preflight_module,
        "_module_present",
        lambda name: name not in ("faster_whisper", "ctranslate2"),
    )
    settings = _settings(tmp_path, asr="whisper", asr_fallback="whisper_local")

    component = check_providers(settings)

    assert component.status == "WARN", component.detail
    assert "fallback" in component.detail.lower()
    assert "whisper_local" in component.detail
    roles = {r.role: r for r in component.asr_routes or []}
    assert roles["primary"].runnable is True
    assert roles["fallback"].runnable is False


def test_single_route_chain_is_named_not_silent(tmp_path, monkeypatch) -> None:
    """Detects: a runnable but single-route ASR chain passes as GREEN/silent.
    It must be WARN and name the missing fallback (AC-R3-4)."""
    monkeypatch.setattr(preflight_module, "_module_present", lambda name: True)
    settings = _settings(tmp_path, asr="whisper_local")  # no fallback

    component = check_providers(settings)

    assert component.status == "WARN", component.detail
    assert "ASR_FALLBACK" in component.detail
    roles = {r.role: r for r in component.asr_routes or []}
    assert roles["primary"].runnable is True
    assert roles["fallback"].configured is False


# --------------------------------------------------------------------------- #
# AC-R3-3 — resilience means a *runnable* route
# --------------------------------------------------------------------------- #


def test_resilience_fails_when_no_asr_route_is_runnable(tmp_path, monkeypatch) -> None:
    """Detects: check_resilience still returns OK for a one-link unloadable chain
    (E-R3-5, AC-R3-3)."""
    _no_modules(monkeypatch)
    settings = _settings(tmp_path, asr="whisper_local")

    component = check_resilience(settings)

    assert component.status == "FAIL", component.detail
    assert "no runnable ASR route" in component.detail
    assert "module:faster_whisper" in component.detail  # what was probed


def test_resilience_still_passes_when_a_runnable_route_exists(tmp_path, monkeypatch) -> None:
    """Detects: the resilience check is over-tightened and fails a working chain
    (AC-R3-3)."""
    monkeypatch.setattr(preflight_module, "_module_present", lambda name: True)
    settings = _settings(tmp_path, asr="whisper_local", asr_fallback="whisper")

    component = check_resilience(settings)

    assert component.status == "OK", component.detail
    assert "runnable" in component.detail


def test_resilience_passes_for_a_mock_chain(tmp_path) -> None:
    """A mock chain is runnable by construction; whether it is *allowed* is the
    mock-in-production rule (SI-4), not runnability. This keeps the frozen
    ``test_metrics_preflight.py`` expectations intact."""
    settings = _settings(tmp_path, asr="mock", translation="mock")
    assert check_resilience(settings).status == "OK"


# --------------------------------------------------------------------------- #
# AC-R3-5 — the probe is cheap and side-effect-free
# --------------------------------------------------------------------------- #


def test_asr_probe_does_not_import_or_load_a_model(tmp_path, monkeypatch) -> None:
    """Detects: the probe downloads or loads a model at preflight, making startup
    slow or network-dependent (AC-R3-5).

    Two independent assertions: the library is *not* imported by the probe, and
    the probe returns in well under the "few hundred milliseconds" budget. The
    measured cost of importing ``faster_whisper`` on the reference box is ~4.4 s,
    so an import-based probe would fail the timing assertion by an order of
    magnitude.
    """
    for module in ("faster_whisper", "ctranslate2"):
        monkeypatch.delitem(sys.modules, module, raising=False)
    settings = _settings(tmp_path, asr="whisper_local")

    started = time.perf_counter()
    probe = probe_asr_route(settings, "whisper_local", "primary")
    elapsed = time.perf_counter() - started

    assert probe.runnable is True, probe.missing
    assert elapsed < 0.5, f"probe took {elapsed * 1000:.0f} ms"
    assert "faster_whisper" not in sys.modules, "the probe imported the library"
    assert "ctranslate2" not in sys.modules, "the probe imported ctranslate2"


# --------------------------------------------------------------------------- #
# AC-R3-11 / SI-7 — no fabricated transcript when nothing can run
# --------------------------------------------------------------------------- #


def test_no_runnable_asr_route_still_emits_the_public_fallback() -> None:
    """Detects: the fix makes the pipeline invent a transcript or a confidence
    instead of falling back (E-R3-7, AC-R3-11, SI-7).

    The §134 fallback is the *contract*: unbound call, no state required.
    """
    from bayaan_server.pipeline.live_pipeline import LiveIngestService

    event = LiveIngestService._unavailable_event(None, 7, "اختبار صوتي", ["it", "en"])  # type: ignore[arg-type]

    assert event["type"] == "caption"
    for lang in ("it", "en"):
        target = event["targets"][lang]
        assert target["text"] == get_public_fallback_message(lang)
        assert target["state"] == "unavailable"
        assert target["speak"] is False
    # Never the mock scripted text, and never an Arabic-looking fabrication.
    assert "الحمد لله" not in event["targets"]["it"]["text"]
    assert event["arabic"] == "اختبار صوتي"  # the source line is preserved


# --------------------------------------------------------------------------- #
# The Go-Live gate: RED in every environment, and the demo override is not a
# licence to run a dead recognizer.
# --------------------------------------------------------------------------- #


def test_go_live_report_is_red_when_the_asr_chain_cannot_run(tmp_path, monkeypatch) -> None:
    """Detects: the operator can Go LIVE on a deployment that cannot listen —
    the report must be RED (a FAIL exists), which is what the console gates on."""
    _no_modules(monkeypatch)
    settings = _settings(tmp_path, asr="whisper_local")

    report = asyncio.run(run_preflight(settings))

    assert report.status == "RED", [c.name for c in report.components if c.status != "OK"]
    providers = next(c for c in report.components if c.name == "providers")
    resilience = next(c for c in report.components if c.name == "resilience")
    assert providers.status == "FAIL"
    assert resilience.status == "FAIL"


def test_demo_override_does_not_excuse_a_dead_real_recognizer(tmp_path, monkeypatch) -> None:
    """Detects: ``allow_mock_in_production`` (the existing demo override) is
    misread as a general "run anyway" switch. It only licenses *mock* providers;
    a real recognizer that cannot run stays FAIL in production."""
    _no_modules(monkeypatch)
    settings = _prod_settings(
        tmp_path, asr="whisper_local", allow_mock_in_production=True
    )

    component = check_providers(settings)

    assert component.status == "FAIL", component.detail
    assert "CANNOT RUN" in component.detail


def test_unknown_asr_provider_is_not_runnable(tmp_path) -> None:
    """Detects: an unmodelled provider name is treated as fine because the table
    has no entry for it."""
    settings = _settings(tmp_path, asr="whisper_local")
    probe = probe_asr_route(settings, "not-a-provider", "primary")

    assert probe.runnable is False
    assert "not-a-provider" in " ".join(probe.missing)


def test_cloud_route_requires_an_endpoint(tmp_path) -> None:
    """Detects: ``asr=whisper`` passes the probe with no usable endpoint, so the
    "cloud route" failover is a name without a destination (AC-R3-2)."""
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/r3-cloud.db"),
        providers=ProviderSettings(asr="whisper", whisper_endpoint=""),
    )

    probe = probe_asr_route(settings, "whisper", "primary")

    assert probe.runnable is False
    assert "whisper_endpoint" in probe.missing
    assert "WHISPER_ENDPOINT" in probe.remedy


def test_probe_reports_both_routes_for_the_operator(tmp_path, monkeypatch) -> None:
    """AC-R3-4: the probe outcome is a typed field on the operator-facing report,
    not only prose inside ``detail``."""
    monkeypatch.setattr(preflight_module, "_module_present", lambda name: True)
    settings = _settings(tmp_path, asr="whisper_local", asr_fallback="whisper")

    primary, fallback = probe_asr_chain(settings)

    assert (primary.role, fallback.role) == ("primary", "fallback")
    assert primary.runnable and fallback.runnable
    component = check_providers(settings)
    assert component.asr_routes is not None
    assert {r.provider for r in component.asr_routes} == {"whisper_local", "whisper"}
