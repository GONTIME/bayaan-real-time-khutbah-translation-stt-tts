"""Preflight checks (BAYAAN_MASTER_SPEC.md §184, §199).

Every external dependency is verified explicitly. A missing audio device is
a hard failure in production, a warning in development (file ingest still
works there). Nothing is assumed.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from bayaan_server.config import Settings


class AsrRouteProbe(BaseModel):
    """Typed outcome of one ASR route's runnability probe (R3).

    Exposed on the operator-facing preflight report so the answer to "can this
    deployment actually listen?" is a field, not a log line (AC-R3-1…AC-R3-4).
    """

    provider: str
    role: Literal["primary", "fallback"]
    #: False when no fallback is configured at all — distinct from "configured
    #: but broken", which is the case that used to pass silently (AC-R3-2).
    configured: bool = True
    runnable: bool = False
    #: Package names / endpoints that are missing. Named, never vague.
    missing: list[str] = []
    remedy: str = ""
    #: Exactly what the probe looked at, so a reviewer can re-run it by hand.
    probed: list[str] = []


class PreflightComponent(BaseModel):
    name: str
    status: Literal["OK", "WARN", "FAIL"]
    detail: str
    #: R3: present on ``providers`` and ``resilience`` so the ASR route state is
    #: machine-readable rather than buried in ``detail``.
    asr_routes: list[AsrRouteProbe] | None = None


class PreflightReport(BaseModel):
    status: Literal["GREEN", "YELLOW", "RED"]
    environment: str
    components: list[PreflightComponent]


def _redacted_db_url(url: str) -> str:
    """BUG-005: strip any user:password from a DB URL for display."""
    from urllib.parse import urlsplit, urlunsplit
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.port:
            host += f":{parts.port}"
        return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))
    except Exception:  # noqa: BLE001
        return "database configured"


async def check_database(settings: Settings, engine=None) -> PreflightComponent:
    from sqlalchemy import text

    from bayaan_server.db.engine import create_engine

    owns_engine = engine is None
    if engine is None:
        engine = create_engine(settings)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("SELECT 1"))
        return PreflightComponent(
            name="database", status="OK", detail=_redacted_db_url(settings.database.url)
        )
    except Exception as exc:  # noqa: BLE001
        # The raw exception may embed the full URL (incl. credentials).
        # Report the error class only — never the message or the URL.
        return PreflightComponent(
            name="database", status="FAIL", detail=f"connection failed: {type(exc).__name__}"
        )
    finally:
        if owns_engine:
            await engine.dispose()


async def check_audio_device(settings: Settings) -> PreflightComponent:
    """§184: verify the configured device identifier exists.

    Mode-aware: the server device is only required when ``server_device``
    capture is actually configured. A ``browser`` or disabled deployment must
    NOT fail production preflight merely because ``sounddevice`` is absent.
    """
    audio = settings.audio
    if not audio.capture_enabled:
        return PreflightComponent(
            name="audio_device",
            status="OK",
            detail="server audio capture disabled; file/mixer ingest only",
        )
    if audio.capture_mode == "browser":
        return PreflightComponent(
            name="audio_device",
            status="OK",
            detail=(
                "browser capture mode; the operator PC microphone is used "
                "(no server audio device required)"
            ),
        )

    try:
        import sounddevice as sd
    except ImportError:
        detail = (
            "sounddevice not installed but capture_mode=server_device; "
            "install the audio extra (pip install '.[audio]')"
        )
        if settings.environment == "production":
            return PreflightComponent(name="audio_device", status="FAIL", detail=detail)
        return PreflightComponent(name="audio_device", status="WARN", detail=detail)

    try:
        device_id = settings.audio.input_device
        if device_id == "default":
            _, input_id = sd.default.device
            if input_id == -1:
                raise RuntimeError("no default input device")
        else:
            names = [d["name"] for d in sd.query_devices() if d["max_input_channels"] > 0]
            if device_id not in names:
                raise RuntimeError(
                    f"configured input device '{device_id}' not found; "
                    f"available: {names}"
                )
        return PreflightComponent(
            name="audio_device", status="OK", detail=f"device '{device_id}' present"
        )
    except Exception as exc:  # noqa: BLE001
        status = "FAIL" if settings.environment == "production" else "WARN"
        return PreflightComponent(name="audio_device", status=status, detail=str(exc))


def _tts_languages_without_a_voice(settings: Settings) -> set[str]:
    """D-3: configured target languages that no configured TTS route can speak.

    Walks ``tts``, ``tts_fallback``, and ``tts_secondary_fallback`` so hybrid
    chains (e.g. edge_tts -> kokoro -> piper, or kokoro -> piper) accurately
    report only languages left uncovered across the full chain.
    """
    from bayaan_server.providers.piper import SUPPORTED_LANGUAGES as PIPER_LANGS

    chain = [
        name
        for name in (
            settings.providers.tts,
            settings.providers.tts_fallback,
            settings.providers.tts_secondary_fallback,
        )
        if name and name != "disabled"
    ]
    if not chain:
        return set()

    # Providers with universal or dynamic target-language coverage:
    for provider in chain:
        if provider in ("edge_tts", "mock"):
            return set()

    covered: set[str] = set()
    for provider in chain:
        if provider == "piper":
            covered |= set(PIPER_LANGS)
        elif provider == "kokoro":
            covered |= {"it", "en", "es", "fr"}
    return set(settings.languages.target_languages) - covered


#: Runtime modules each real ASR provider needs before it can transcribe a line.
#: ``mock*`` providers need nothing: they fabricate text by design (§0 rule 8),
#: and whether a mock may run is the mock-in-production rule, not runnability.
#: R3: this table is the difference between "a provider name is configured" and
#: "the provider can actually run" — the pilot's defect was the former being
#: mistaken for the latter (`06-devils-advocate` D-01, `RULES_AUDIT` F-27).
_ASR_RUNTIME_MODULES: dict[str, tuple[str, ...]] = {
    "whisper_local": ("faster_whisper", "ctranslate2"),
    "whisper": ("httpx",),
    "openrouter": ("httpx",),
}


def _module_present(name: str) -> bool:
    """Whether ``name`` can be imported, **without importing it** (AC-R3-5).

    ``find_spec`` reads loader metadata only. This is not a micro-optimisation:
    the measured import of ``faster_whisper`` on the reference box costs ~4.4 s
    (ctranslate2 + native libraries), which would make preflight the slowest
    thing in startup and would need the network on a cold cache.
    """
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, AttributeError):
        # A broken parent package raises rather than returning None; treat any
        # failure to locate the module as "not runnable", never as "fine".
        return False


def _asr_remedy(provider: str, missing: list[str]) -> str:
    """The operator-facing remedy for a route that cannot run (MS-L3702)."""
    if "whisper_endpoint" in missing:
        return (
            "set BAYAAN_PROVIDERS__WHISPER_ENDPOINT to a reachable "
            "transcription endpoint (cloud route: audio is sent to the configured "
            "cloud provider, ADR-0023)"
        )
    if "openrouter_asr_endpoint" in missing:
        return (
            "set BAYAAN_PROVIDERS__OPENROUTER_ASR_ENDPOINT (or "
            "BAYAAN_PROVIDERS__OPENROUTER_ENDPOINT) to a reachable transcription "
            "endpoint (cloud route: audio is sent to the configured cloud "
            "provider, ADR-0023)"
        )
    if provider == "whisper_local":
        if "faster_whisper" in missing or "ctranslate2" in missing:
            return (
                "install the declared extra: cd backend; "
                ".\\.venv\\Scripts\\python.exe -m pip install -e \".[asr_local]\" "
                "(or select a runnable fallback route)"
            )
    return "install the missing package or select a runnable provider"


def probe_asr_route(settings: Settings, provider: str, role: str) -> AsrRouteProbe:
    """Probe one ASR route cheaply and side-effect-free (AC-R3-1, AC-R3-5)."""
    name = (provider or "").strip()
    probe = AsrRouteProbe(provider=name, role=role)  # type: ignore[arg-type]
    if name in ("", "disabled"):
        probe.configured = False
        probe.missing = [f"{role} ASR provider is not configured"]
        probe.remedy = (
            "set BAYAAN_PROVIDERS__ASR, and optionally BAYAAN_PROVIDERS__ASR_FALLBACK "
            "so one outage cannot silence the room"
        )
        return probe
    if name.startswith("mock"):
        # A mock runs by construction. Its *legitimacy* is decided by the
        # mock-in-production rule in ``check_providers`` (SI-4), not here.
        probe.runnable = True
        probe.probed = ["mock"]
        return probe
    modules = _ASR_RUNTIME_MODULES.get(name)
    if modules is None:
        probe.missing = [f"unknown ASR provider '{name}'"]
        probe.remedy = (
            "use one of: "
            + ", ".join(sorted(list(_ASR_RUNTIME_MODULES) + ["mock", "mock-failing"]))
        )
        return probe
    for module in modules:
        probe.probed.append(f"module:{module}")
        if not _module_present(module):
            probe.missing.append(module)
    if name == "whisper":
        probe.probed.append("endpoint")
        endpoint = (settings.providers.whisper_endpoint or "").strip().lower()
        if not endpoint.startswith(("http://", "https://")):
            probe.missing.append("whisper_endpoint")
    elif name == "openrouter":
        probe.probed.append("endpoint")
        endpoint = (
            settings.providers.openrouter_asr_endpoint
            or settings.providers.openrouter_endpoint
            or ""
        ).strip().lower()
        if not endpoint.startswith(("http://", "https://")):
            probe.missing.append("openrouter_asr_endpoint")
    if probe.missing:
        probe.remedy = _asr_remedy(name, probe.missing)
        return probe
    probe.runnable = True
    return probe


def probe_asr_chain(settings: Settings) -> tuple[AsrRouteProbe, AsrRouteProbe]:
    """Probe the configured primary and fallback ASR routes (AC-R3-2)."""
    return (
        probe_asr_route(settings, settings.providers.asr, "primary"),
        probe_asr_route(settings, settings.providers.asr_fallback, "fallback"),
    )


def _describe_route(probe: AsrRouteProbe) -> str:
    """One-line description of a probe, used in the detail strings."""
    if not probe.configured:
        return f"{probe.role}=none"
    if probe.runnable:
        return f"{probe.role}={probe.provider}(runnable)"
    return f"{probe.role}={probe.provider}(NOT runnable: {', '.join(probe.missing)})"


def check_providers(settings: Settings) -> PreflightComponent:
    is_prod = settings.environment == "production"
    providers = settings.providers
    uses_mock_asr = providers.asr == "mock"
    uses_mock_trans = providers.translation == "mock"
    status: Literal["OK", "WARN", "FAIL"] = "OK"
    notes: list[str] = []
    if is_prod and (uses_mock_asr or uses_mock_trans):
        # §0 rule 8 / §184: mock providers produce fabricated text. In production
        # that is a hard preflight failure unless the operator explicitly opted
        # into a demo deployment - "Go LIVE" is gated on a non-RED report.
        status = "OK" if providers.allow_mock_in_production else "FAIL"
        if uses_mock_asr:
            notes.append("mock ASR active in production")
        if uses_mock_trans:
            notes.append("mock translation active in production")
        if providers.allow_mock_in_production:
            notes.append("allowed by providers.allow_mock_in_production (demo only)")
        else:
            notes.append(
                "set providers.allow_mock_in_production=true only for a demo"
            )
    elif uses_mock_asr or uses_mock_trans:
        # D-0 (Phase 0): outside production a mock provider is a WARNING, not a
        # failure - the dev/test suite and the pilot depend on it - but it is
        # always named in the report so the operator console can show a
        # persistent "this deployment does not really listen" banner. A mock
        # that looks like a working pipeline is the single most misleading
        # state this system can be in.
        status = "WARN"
        if uses_mock_asr:
            notes.append("mock ASR active: every utterance returns the scripted text")
        if uses_mock_trans:
            notes.append("mock translation active: captions are fabricated")

    # D-3 (Phase 0): TTS coverage interlock. Audio can only be spoken for
    # languages that have a voice; every other target silently falls back to
    # text. Enabling audio for more languages than there are voices is a
    # configuration mistake worth a loud warning, not a silent partial silence.
    if settings.safety.tts_enabled:
        missing = _tts_languages_without_a_voice(settings)
        if missing:
            if status == "OK":
                status = "WARN"
            notes.append(
                "TTS is enabled but has no voice for: "
                + ", ".join(sorted(missing))
                + " (those languages fall back to text)"
            )

    # R3 (AC-R3-1/2/4): runnability, not a name check. A selected recognizer
    # that cannot run is a FAIL in EVERY environment: the development-only
    # downgrade that let the pilot run a dead ASR route (PRE-09) is deliberately
    # gone. The probe is importability + endpoint validation only, so it costs
    # microseconds and never downloads or loads a model (AC-R3-5).
    primary, fallback = probe_asr_chain(settings)
    if not primary.runnable:
        status = "FAIL"
        notes.append(
            f"ASR primary '{primary.provider}' CANNOT RUN: missing "
            f"{', '.join(primary.missing)}. {primary.remedy}"
        )
    elif fallback.configured and not fallback.runnable:
        if status == "OK":
            status = "WARN"
        notes.append(
            f"ASR fallback '{fallback.provider}' is configured but cannot run "
            f"(missing {', '.join(fallback.missing)}); the chain has one usable route"
        )
    elif not fallback.configured and not primary.provider.startswith("mock"):
        # One real route is one outage away from silence. The route works, so
        # this is not a FAIL — but it must never be silent (AC-R3-4).
        if status == "OK":
            status = "WARN"
        notes.append(
            "single-route ASR chain: BAYAAN_PROVIDERS__ASR_FALLBACK is not set, so "
            "one provider outage silences the room (see backend/.env.example)"
        )

    if (
        providers.asr == "whisper"
        and "openrouter.ai" in (providers.whisper_endpoint or "").lower()
    ):
        if status == "OK":
            status = "WARN"
        notes.append(
            "asr=whisper points at openrouter.ai (auto-adapting to JSON input_audio; "
            "set BAYAAN_PROVIDERS__ASR=openrouter for native routing)"
        )

    if (
        providers.asr == "whisper_local"
        and providers.whisper_local_model == "small"
        and providers.whisper_local_device == "cpu"
        and providers.whisper_local_beam_size >= 5
    ):
        if status == "OK":
            status = "WARN"
        notes.append(
            "whisper_local 'small' on CPU with beam_size>=5 runs slower than real time "
            "(consider cloud ASR or beam_size=1)"
        )

    note_str = f" [{'; '.join(notes)}]" if notes else ""
    return PreflightComponent(
        name="providers",
        status=status,
        detail=f"asr={settings.providers.asr}(fb={settings.providers.asr_fallback or '-'}), "
        f"translation={settings.providers.translation}"
        f"(fb={settings.providers.translation_fallback or '-'}), "
        f"tts={settings.providers.tts}(fb={settings.providers.tts_fallback or '-'})"
        + note_str,
        asr_routes=[primary, fallback],
    )


def check_resilience(settings: Settings) -> PreflightComponent:
    """§54/§87/§111 Phase 6 + R3 (AC-R3-3): ASR and translation must each have at
    least one **runnable** route; TTS is optional (§201 text-first, locked).

    R3 tightens the ASR half from "a provider name is configured" to "a provider
    can actually run". A name is not a route: the pilot's ``whisper_local`` with
    the library absent satisfied the old check and produced the §134 fallback for
    every line, invisibly (``RULES_AUDIT`` F-27).
    """
    missing = [
        cap
        for cap, primary_name, fallback_name in (
            ("asr", settings.providers.asr, settings.providers.asr_fallback),
            ("translation", settings.providers.translation, settings.providers.translation_fallback),
        )
        if (not primary_name or primary_name == "disabled") and not fallback_name
    ]
    fs = settings.failover
    if missing:
        return PreflightComponent(
            name="resilience",
            status="FAIL",
            detail=f"capabilities with no provider route: {missing}",
        )
    asr_primary, asr_fallback = probe_asr_chain(settings)
    asr_routes = [asr_primary, asr_fallback]
    asr_usable = asr_primary.runnable or (asr_fallback.configured and asr_fallback.runnable)
    if not asr_usable:
        probed = ", ".join(
            route
            for probe in asr_routes
            for route in (probe.probed or ["(nothing configured)"])
        )
        return PreflightComponent(
            name="resilience",
            status="FAIL",
            detail=(
                "no runnable ASR route: "
                + " | ".join(_describe_route(p) for p in asr_routes)
                + f"; probed: {probed}; {asr_primary.remedy}"
            ),
            asr_routes=asr_routes,
        )
    fallback_note = "" if asr_fallback.configured else (
        "; ASR fallback not configured (single route)"
    )
    return PreflightComponent(
        name="resilience",
        status="OK",
        detail=f"failover chains loaded; ASR route {_describe_route(asr_primary)}"
        f"{fallback_note}; circuit: "
        f"threshold={fs.failure_threshold}, cooldown_ms={fs.cooldown_ms}; "
        f"watchdog every {fs.watchdog_interval_ms}ms, "
        f"heartbeat >{fs.heartbeat_timeout_ms}ms trips (§111)",
        asr_routes=asr_routes,
    )


def check_security(settings: Settings) -> PreflightComponent:
    """§184/§116: production must not run with development defaults.

    Covers the visitor secret, the operator token secret, and the admin
    password (BUG-002). Never echoes secret values (BUG-005 redaction).
    """
    problems: list[str] = []
    if settings.security.visitor_secret_is_dev_default:
        problems.append("visitor_token_secret is still the development default; set BAYAAN_SECURITY__VISITOR_TOKEN_SECRET")
    if settings.auth.operator_secret_is_dev_default:
        problems.append("operator_token_secret is still the development default; set BAYAAN_AUTH__OPERATOR_TOKEN_SECRET")
    if settings.auth.password == "admin" or settings.auth.username == "admin":
        problems.append("default admin credentials are in use; set BAYAAN_AUTH__USERNAME and BAYAAN_AUTH__PASSWORD")
    if problems:
        if settings.environment == "production":
            return PreflightComponent(name="security", status="FAIL", detail="; ".join(problems))
        return PreflightComponent(name="security", status="WARN", detail="; ".join(problems))
    return PreflightComponent(name="security", status="OK", detail="secrets configured")


#: Which translation adapters can report a *real* translation confidence today.
#:
#: ``providers/interfaces.py:36-48`` documents the contract: ``TranslationResult.confidence``
#: is the provider's own score when it reports one, else ``None`` — and the shipped adapters
#: leave it ``None`` (``ollama_cloud.py:204-212`` says it explicitly: "Cloud emits no
#: confidence"). ``mock`` is the exception: it carries ``mock_translation_confidence`` so a
#: simulated deployment can exercise the scored path.
#:
#: This table is the expiry sensor for ADR-0022. **A new adapter that reports a score must be
#: added here** — and the moment one of these is selected while the profile is in force,
#: ``check_verification_profile`` FAILs and the ADR must be retired.
_TRANSLATION_SCORE_ADAPTERS: dict[str, bool] = {
    "mock": True,
    "mock-failing": True,
    "libre": False,
    "ollama": False,
    "ollama_cloud": False,
    # Feature 2 (ADR-0024): the OpenRouter adapter reports no translation confidence, so
    # ADR-0022's profile is required on that route exactly as it is for ollama_cloud.
    "openrouter": False,
}


def translation_score_reporting_providers(settings: Settings) -> frozenset[str]:
    """The selected translation adapters that would report a real confidence.

    An unknown adapter is treated as **not** reporting (the conservative direction for a
    WARN, and it can never manufacture a FAIL).
    """
    provider = settings.providers.translation
    if not _TRANSLATION_SCORE_ADAPTERS.get(provider, False):
        return frozenset()
    return frozenset({provider})


def check_verification_profile(
    settings: Settings,
    *,
    score_reporting: frozenset[str] | None = None,
) -> PreflightComponent:
    """A-03b: make ADR-0022's expiry self-enforcing, and the silent revert loud.

    Two conditions, deliberately asymmetric in severity:

    * **FAIL** — a *named* profile is selected **and** the translation adapter reports a real
      confidence. That is the day the profile's premise ("the provider declares no score")
      is no longer true, so the relaxation has to be retired rather than silently kept. A
      FAIL is right because the operator must act before Go-LIVE (ADR-0022 §7.2).
    * **WARN** — the **full** profile is selected on a deployment whose adapter cannot
      report a score. Nothing is broken yet, but the D-5 rule is unreachable on that
      deployment and every line will be refused (the failure measured on 2026-10-31). Loud
      before the khutbah, not after (ADR-0022 §7.3).

    ``score_reporting`` exists so a test can simulate an adapter that starts reporting; in
    production it defaults to the settings-derived set above.
    """
    from bayaan_server.config import VerificationProfile

    reporting = (
        score_reporting
        if score_reporting is not None
        else translation_score_reporting_providers(settings)
    )
    profile = settings.safety.verification_profile
    provider = settings.providers.translation
    reports = provider in reporting

    if profile is not VerificationProfile.FULL and reports:
        return PreflightComponent(
            name="verification_profile",
            status="FAIL",
            detail=(
                f"ADR-0022 has EXPIRED: profile '{profile.value}' is selected but the "
                f"translation adapter '{provider}' now reports a real confidence. The "
                "profile exists only because no adapter did; retire it "
                "(BAYAAN_SAFETY__VERIFICATION_PROFILE=full_verification) and re-run the "
                "three-model comparison before Go-LIVE (ADR-0022 §7.2)."
            ),
        )
    if profile is VerificationProfile.FULL and not reports:
        return PreflightComponent(
            name="verification_profile",
            status="WARN",
            detail=(
                "profile 'full_verification' is in force but the translation adapter "
                f"'{provider}' declares no confidence: the D-5 requirement of 3 active "
                "signals is unreachable, so every line will be refused (measured "
                "2026-10-31: 4 of 10 caption targets). If the provider cannot report a "
                "score, select BAYAAN_SAFETY__VERIFICATION_PROFILE="
                "general_speech_without_mt_score (ADR-0022 §7.3)."
            ),
        )
    return PreflightComponent(
        name="verification_profile",
        status="OK",
        detail=(
            f"profile '{profile.value}', required_active_signals="
            f"{settings.safety.min_active_signals}; translation adapter "
            f"'{provider}' reports a confidence: {reports}"
        ),
    )


def check_safety_policy(settings: Settings) -> PreflightComponent:
    tts_state = "enabled" if settings.safety.tts_enabled else "locked"
    # §80/§166: show whether the TTS confidence floor is enforced or waived for
    # providers that report no confidence (operator opt-in, ADR: trust-the-chain).
    conf = (
        "floor-enforced"
        if settings.tts.require_translation_confidence
        else "waived-for-providers-without-a-score"
    )
    # ADR-0023 (operator decision 2026-11-01): the egress policy is stated where the
    # operator looks, not only in an ADR. No residency is enforced; the disclosure is
    # the operator's act. This is wording only — the component's status is unchanged.
    egress = (
        "text and voice are sent to the configured cloud provider(s) (ADR-0023)"
    )
    return PreflightComponent(
        name="safety_policy",
        status="OK",
        detail=f"tts={tts_state}, text-first (§201); tts_confidence={conf}; egress: {egress}",
    )


def check_tts_engine(settings: Settings) -> PreflightComponent:
    """§201/§194: TTS is optional. Probe the active TTS chain cleanly so missing
    binaries, packages or voice files warn upfront without blocking captions."""
    from bayaan_server.providers.edge_tts import library_available as edge_available
    from bayaan_server.providers.kokoro_tts import (
        KokoroTTSProvider,
        library_available as kokoro_available,
    )
    from bayaan_server.providers.piper import PiperTTSProvider

    providers = settings.providers
    if not settings.safety.tts_enabled:
        return PreflightComponent(
            name="tts_engine", status="OK", detail="TTS locked (§201); engine not probed"
        )
    if providers.tts in ("mock", "disabled", ""):
        return PreflightComponent(
            name="tts_engine",
            status="OK",
            detail=f"tts provider '{providers.tts}' in use",
        )

    if providers.tts == "edge_tts":
        if not edge_available():
            return PreflightComponent(
                name="tts_engine",
                status="WARN",
                detail="edge-tts package is missing (pip install edge-tts)",
            )
        chain = " -> ".join(
            p
            for p in (
                providers.tts,
                providers.tts_fallback,
                providers.tts_secondary_fallback,
            )
            if p and p != "disabled"
        )
        return PreflightComponent(
            name="tts_engine",
            status="OK",
            detail=f"edge_tts ready (chain: {chain})",
        )

    if providers.tts == "kokoro":
        if not kokoro_available():
            return PreflightComponent(
                name="tts_engine",
                status="WARN",
                detail="kokoro-onnx package is missing (pip install kokoro-onnx)",
            )
        model_path, voices_path = KokoroTTSProvider(settings).resolve_paths()
        if not model_path.is_file() or not voices_path.is_file():
            return PreflightComponent(
                name="tts_engine",
                status="WARN",
                detail=f"kokoro model files missing: {model_path} / {voices_path}",
            )
        return PreflightComponent(
            name="tts_engine",
            status="OK",
            detail=f"kokoro ready ({model_path.name})",
        )

    if providers.tts != "piper":
        return PreflightComponent(
            name="tts_engine",
            status="OK",
            detail=f"tts provider '{providers.tts}' in use",
        )
    engine = PiperTTSProvider(settings)
    import shutil

    exec_path = providers.piper_exec
    resolved = exec_path if Path(exec_path).is_file() else shutil.which(exec_path)
    problems: list[str] = []
    if not resolved:
        problems.append(
            f"piper binary not found: '{exec_path}' (set BAYAAN_PROVIDERS__PIPER_EXEC)"
        )
    for lang in settings.languages.target_languages:
        voice = engine.voice_for(lang)
        if not voice:
            problems.append(f"no piper voice configured for language '{lang}'")
            continue
        model, _ = engine.resolve_paths(voice)
        if not model.is_file():
            problems.append(f"piper voice '{voice}' missing: {model}")
    if problems:
        return PreflightComponent(name="tts_engine", status="WARN", detail="; ".join(problems))
    voices = ", ".join(
        f"{lang}={engine.voice_for(lang)}" for lang in settings.languages.target_languages
    )
    return PreflightComponent(
        name="tts_engine", status="OK", detail=f"piper ready ({resolved}); voices: {voices}"
    )


async def run_preflight(settings: Settings, *, engine=None) -> PreflightReport:
    components = [
        await check_database(settings, engine=engine),
        await check_audio_device(settings),
        check_providers(settings),
        check_resilience(settings),
        check_safety_policy(settings),
        check_verification_profile(settings),
        check_tts_engine(settings),
        check_security(settings),
    ]
    if any(c.status == "FAIL" for c in components):
        overall = "RED"
    elif any(c.status == "WARN" for c in components):
        overall = "YELLOW"
    else:
        overall = "GREEN"
    return PreflightReport(
        status=overall, environment=settings.environment, components=components
    )