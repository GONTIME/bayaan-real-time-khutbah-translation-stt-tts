"""A-03 / ADR-0022 — the enumerated verification profile.

The contract of this file, in order:

1. the named profile sets the required active-signal count to 2, and the FULL profile keeps 3;
2. the pair is **atomic** — the profile carries the number, and a lone
   ``BAYAAN_SAFETY__MIN_ACTIVE_SIGNALS=2`` is refused;
3. both profiles are exercised on the **same** input, and the decisions differ only where
   the profile is meant to matter;
4. the approved-text exemption is untouched;
5. no weight, floor or threshold moved (the test asserts the shipped values);
6. a refusal under the profile carries ``verification_profile:<name>`` in its reasons, so
   the audit row (which joins ``gate.reasons``) explains itself;
7. the ADR's first line carries the number, the profile name and the expiry condition;
8. the operator's health surface reports the active profile and its number.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

from bayaan_server.config import (
    PROFILE_POLICY,
    SafetySettings,
    Settings,
    VerificationProfile,
)
from bayaan_server.domain.models import ConfidenceBreakdown, SafetyDecision
from bayaan_server.domain.safety import (
    PROFILE_REASON_PREFIX,
    compute_overall_confidence,
    coverage_factor,
    evaluate_safety,
    profile_policy,
    required_active_signals,
)

ADR = Path(__file__).resolve().parents[2] / "docs" / "adr" / "0022-verification-profile.md"

#: The live shape measured on 2026-10-31: cloud ASR ran but declares no confidence, cloud
#: MT declares none, the validator scored the line, no aligner ran.
def _scoreless(validation: float, *, approved: bool = False) -> ConfidenceBreakdown:
    return ConfidenceBreakdown(
        asr_confidence=None,
        asr_ran=True,
        translation_confidence=None,
        alignment_confidence=None,
        validation_score=validation,
        approved_text=approved,
    )


FULL = SafetySettings(verification_profile=VerificationProfile.FULL)
PROFILE = SafetySettings(
    verification_profile=VerificationProfile.GENERAL_SPEECH_WITHOUT_MT_SCORE
)


# --------------------------------------------------------------------------- #
# 1. the number each profile carries
# --------------------------------------------------------------------------- #


def test_the_general_profile_requires_two_signals_and_full_requires_three() -> None:
    assert PROFILE.verification_profile is (
        VerificationProfile.GENERAL_SPEECH_WITHOUT_MT_SCORE
    )
    assert PROFILE.min_active_signals == 2
    assert FULL.min_active_signals == 3
    assert required_active_signals(PROFILE) == 2
    assert required_active_signals(FULL) == 3
    # the coverage convention differs too, and that is what makes the number usable
    assert profile_policy(PROFILE) == (2, True)
    assert profile_policy(FULL) == (3, False)
    assert set(PROFILE_POLICY) == set(VerificationProfile)


def test_the_default_profile_is_full_and_unchanged() -> None:
    default = SafetySettings()
    assert default.verification_profile is VerificationProfile.FULL
    assert default.min_active_signals == 3


# --------------------------------------------------------------------------- #
# 2. atomicity — an environment variable cannot set the number on its own
# --------------------------------------------------------------------------- #


def _settings_with_env(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    for key, value in env.items():
        monkeypatch.setenv(f"BAYAAN_SAFETY__{key}", value)
    # .env must not mask the values under test: clear the cached singleton.
    from bayaan_server.config import get_settings

    get_settings.cache_clear()
    try:
        return Settings()
    finally:
        get_settings.cache_clear()


def test_a_lone_environment_number_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-A03-1: ``MIN_ACTIVE_SIGNALS=2`` alone must not lower the requirement."""
    with pytest.raises(Exception) as excinfo:
        _settings_with_env(monkeypatch, MIN_ACTIVE_SIGNALS="2")
    message = str(excinfo.value)
    assert "move together" in message
    assert "ADR-0022" in message


def test_selecting_the_profile_by_name_carries_its_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings_with_env(
        monkeypatch, VERIFICATION_PROFILE="general_speech_without_mt_score"
    )
    assert settings.safety.verification_profile is (
        VerificationProfile.GENERAL_SPEECH_WITHOUT_MT_SCORE
    )
    assert settings.safety.min_active_signals == 2


def test_a_consistent_pair_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings_with_env(
        monkeypatch,
        VERIFICATION_PROFILE="general_speech_without_mt_score",
        MIN_ACTIVE_SIGNALS="2",
    )
    assert settings.safety.min_active_signals == 2


def test_an_inconsistent_pair_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(Exception):
        _settings_with_env(
            monkeypatch, VERIFICATION_PROFILE="full_verification", MIN_ACTIVE_SIGNALS="2"
        )


def test_the_number_cannot_be_set_by_a_bare_environment_variable() -> None:
    """The same rule without pytest's monkeypatch, at the process level."""
    saved = os.environ.get("BAYAAN_SAFETY__MIN_ACTIVE_SIGNALS")
    os.environ["BAYAAN_SAFETY__MIN_ACTIVE_SIGNALS"] = "2"
    try:
        with pytest.raises(Exception):
            Settings()
    finally:
        if saved is None:
            os.environ.pop("BAYAAN_SAFETY__MIN_ACTIVE_SIGNALS", None)
        else:
            os.environ["BAYAAN_SAFETY__MIN_ACTIVE_SIGNALS"] = saved


# --------------------------------------------------------------------------- #
# 3. both profiles on the same input — the measured before/after
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("validation", "full", "profile"),
    [
        (1.0, SafetyDecision.ALLOW, SafetyDecision.ALLOW),
        (0.9, SafetyDecision.ALLOW, SafetyDecision.ALLOW),
        # the measured live failure: validator MEDIUM (risk 0.2 -> 0.8) was refused
        (0.8, SafetyDecision.FALLBACK, SafetyDecision.ALLOW),
        # a warned line is still refused under both profiles
        (0.7, SafetyDecision.FALLBACK, SafetyDecision.FALLBACK),
    ],
)
def test_the_profile_changes_only_the_mildly_warned_lines(
    validation: float, full: SafetyDecision, profile: SafetyDecision
) -> None:
    breakdown = _scoreless(validation)
    assert evaluate_safety(breakdown, FULL).decision is full
    assert evaluate_safety(breakdown, PROFILE).decision is profile


def test_the_measured_numbers_are_reproduced() -> None:
    """The two composites the ADR quotes, to three decimals."""
    warned = _scoreless(0.8)
    assert round(compute_overall_confidence(warned, FULL), 4) == 0.7400
    assert round(compute_overall_confidence(warned, PROFILE), 4) == 0.8000
    assert round(coverage_factor(warned, FULL), 4) == 0.9250
    assert round(coverage_factor(warned, PROFILE), 4) == 1.0000
    clean = _scoreless(1.0)
    assert round(compute_overall_confidence(clean, FULL), 4) == 0.9250
    assert round(compute_overall_confidence(clean, PROFILE), 4) == 1.0000


def test_a_validator_block_is_a_block_in_both_profiles() -> None:
    """The profile never rescues a genuinely unsafe line."""
    critical = _scoreless(0.2)  # below the validation floor
    assert evaluate_safety(critical, FULL).decision is SafetyDecision.BLOCK
    assert evaluate_safety(critical, PROFILE).decision is SafetyDecision.BLOCK


def test_an_empty_breakdown_still_refuses_in_both_profiles() -> None:
    """No evidence at all is not improved by a lower requirement."""
    empty = ConfidenceBreakdown(
        asr_confidence=None,
        asr_ran=False,
        translation_confidence=None,
        alignment_confidence=None,
        validation_score=None,
    )
    assert evaluate_safety(empty, FULL).decision is not SafetyDecision.ALLOW
    assert evaluate_safety(empty, PROFILE).decision is not SafetyDecision.ALLOW


# --------------------------------------------------------------------------- #
# 4. the approved-text exemption is untouched
# --------------------------------------------------------------------------- #


def test_the_approved_text_exemption_still_skips_the_signal_count_rule() -> None:
    """The exemption covers the *count* rule, not the composite floor — unchanged by A-03.

    A case where the count rule WOULD fire without approval (translation present, ASR did
    not run, two active signals of three required): the unapproved line carries
    ``insufficient verification signals`` in its reasons; the approved one does not.
    """
    breakdown = ConfidenceBreakdown(
        asr_confidence=None,
        asr_ran=False,
        translation_confidence=0.9,
        alignment_confidence=None,
        validation_score=0.7,
    )
    unapproved = evaluate_safety(breakdown, FULL)
    assert any("insufficient verification signals" in r for r in unapproved.reasons), (
        unapproved.reasons
    )
    approved_breakdown = ConfidenceBreakdown(
        asr_confidence=None,
        asr_ran=False,
        translation_confidence=0.9,
        alignment_confidence=None,
        validation_score=0.7,
        approved_text=True,
    )
    approved = evaluate_safety(approved_breakdown, FULL)
    assert not any("insufficient verification signals" in r for r in approved.reasons), (
        approved.reasons
    )
    # ... and the profile does not change how approved text is treated.
    approved_profile = evaluate_safety(approved_breakdown, PROFILE)
    assert not any(
        "insufficient verification signals" in r for r in approved_profile.reasons
    )


# --------------------------------------------------------------------------- #
# 5. nothing else moved
# --------------------------------------------------------------------------- #


def test_no_weight_floor_or_threshold_moved() -> None:
    settings = PROFILE
    assert settings.overall_min_confidence == 0.75
    assert settings.asr_min_confidence == 0.60
    assert settings.alignment_min_confidence == 0.70
    assert settings.translation_min_confidence == 0.70
    assert settings.coverage_factor_floor == 0.85
    assert settings.weights.asr == 0.25
    assert settings.weights.alignment == 0.25
    assert settings.weights.translation == 0.35
    assert settings.weights.validation == 0.15


# --------------------------------------------------------------------------- #
# 6. the audit stamp
# --------------------------------------------------------------------------- #


def test_a_refusal_under_the_profile_names_the_profile() -> None:
    verdict = evaluate_safety(_scoreless(0.7), PROFILE)
    assert verdict.decision is SafetyDecision.FALLBACK
    assert any(
        reason.startswith(f"{PROFILE_REASON_PREFIX}:") for reason in verdict.reasons
    ), verdict.reasons
    assert (
        f"{PROFILE_REASON_PREFIX}:{PROFILE.verification_profile.value}"
        in verdict.reasons
    )
    # the FULL profile does not advertise a profile it is not
    full_verdict = evaluate_safety(_scoreless(0.7), FULL)
    assert not any(
        reason.startswith(PROFILE_REASON_PREFIX) for reason in full_verdict.reasons
    )


def test_the_pipeline_audit_row_would_carry_the_stamp() -> None:
    """The pipeline joins ``gate.reasons`` into the audit row (live_pipeline.py:1502).

    This test pins the contract at the boundary the pipeline reads, so the stamp reaches
    the operator without this change touching the pipeline (which is out of scope).
    """
    verdict = evaluate_safety(_scoreless(0.7), PROFILE)
    audit_reason = "|".join(list(verdict.reasons))
    assert PROFILE.verification_profile.value in audit_reason


# --------------------------------------------------------------------------- #
# 7. the ADR is the audit record
# --------------------------------------------------------------------------- #


def test_the_adr_first_line_states_number_name_and_expiry() -> None:
    first_line = ADR.read_text(encoding="utf-8").splitlines()[0]
    assert "2" in first_line
    assert "general_speech_without_mt_score" in first_line
    assert "expire" in first_line.lower()


def test_the_adr_exists_and_is_the_record_for_the_number() -> None:
    text = ADR.read_text(encoding="utf-8")
    assert "ADR-0022" in text
    assert "coverage" in text.lower()
    assert "real, measured confidence" in text or "real translation confidence" in text


# --------------------------------------------------------------------------- #
# 8. the operator can see which requirement is in force
# --------------------------------------------------------------------------- #


def test_the_preflight_surface_reports_the_profile(tmp_path: Path) -> None:
    """The profile is served from the diagnostics summary (the preflight route is out of scope)."""
    from fastapi.testclient import TestClient

    from bayaan_server.api.app import create_app

    settings = Settings(
        database={"url": f"sqlite+aiosqlite:///{(tmp_path / 'a03.db').as_posix()}"},
        safety={"verification_profile": VerificationProfile.GENERAL_SPEECH_WITHOUT_MT_SCORE},
    )
    from bayaan_server.security import operator_tokens

    token = operator_tokens.issue(settings.auth, "admin")
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.get(
            "/api/v1/diagnostics/system-summary",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text
        block = response.json()["verification_profile"]
        assert block["name"] == "general_speech_without_mt_score"
        assert block["required_active_signals"] == 2
        assert block["coverage_measured_over_required_set"] is True
        assert "ADR-0022" in block["expires_when"]

# --------------------------------------------------------------------------- #
# A-03b — the five review findings, closed
# --------------------------------------------------------------------------- #


def test_zero_is_refused_under_a_named_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """F-A03-03: 0 cannot disable D-5 under a profile; it stays legal under FULL."""
    # (a) the profile path: refused, naming ADR-0022
    with pytest.raises(Exception) as excinfo:
        SafetySettings(
            verification_profile=VerificationProfile.GENERAL_SPEECH_WITHOUT_MT_SCORE,
            min_active_signals=0,
        )
    assert "ADR-0022" in str(excinfo.value)
    # (b) the same value from the environment is refused too
    with pytest.raises(Exception):
        _settings_with_env(
            monkeypatch,
            VERIFICATION_PROFILE="general_speech_without_mt_score",
            MIN_ACTIVE_SIGNALS="0",
        )
    # (c) ... and it stays the documented off switch under the full profile
    full = SafetySettings(verification_profile=VerificationProfile.FULL, min_active_signals=0)
    assert full.min_active_signals == 0
    assert evaluate_safety(_scoreless(1.0), full).decision is SafetyDecision.ALLOW


def test_the_preflight_fails_when_an_adapter_starts_reporting_a_score() -> None:
    """F-A03-04: the expiry is self-enforcing — a FAIL, not a WARN."""
    from bayaan_server.audio.preflight import check_verification_profile

    # the named profile is selected (see the Settings below)
    simulated = check_verification_profile(
        Settings(
            providers={"translation": "ollama_cloud"},
            safety={"verification_profile": VerificationProfile.GENERAL_SPEECH_WITHOUT_MT_SCORE},
        ),
        score_reporting=frozenset({"ollama_cloud"}),  # the day the adapter reports a score
    )
    assert simulated.status == "FAIL"
    assert "ADR-0022" in simulated.detail
    assert "EXPIRED" in simulated.detail


def test_the_preflight_passes_today() -> None:
    """The same component does NOT fail on the shipped adapters, which report no score."""
    from bayaan_server.audio.preflight import check_verification_profile

    today = check_verification_profile(
        Settings(
            providers={"translation": "ollama_cloud"},
            safety={"verification_profile": VerificationProfile.GENERAL_SPEECH_WITHOUT_MT_SCORE},
        )
    )
    assert today.status == "OK", today.detail


def test_the_preflight_warns_on_the_silent_revert() -> None:
    """F-A03-05: full profile + a provider that cannot report a score is a WARN."""
    from bayaan_server.audio.preflight import check_verification_profile

    warn = check_verification_profile(
        Settings(providers={"translation": "ollama_cloud"})  # default profile = full
    )
    assert warn.status == "WARN"
    assert "ADR-0022" in warn.detail
    assert "general_speech_without_mt_score" in warn.detail


def test_the_preflight_is_ok_when_the_adapter_reports_and_no_profile_is_selected() -> None:
    from bayaan_server.audio.preflight import check_verification_profile

    ok = check_verification_profile(Settings(providers={"translation": "mock"}))
    assert ok.status == "OK", ok.detail


def test_the_stamp_is_symmetric_across_both_refusal_branches() -> None:
    """F-A03-02: the count branch and the floor branch stamp identically.

    * count branch: translation present, ASR did not run, two of three required -> the
      profile admits it (2 required), so to see the branch fire under the profile we drop
      ASR *and* keep one signal: only validation.
    * floor branch: the measured live shape (validation 0.7).
    In the FULL profile neither branch carries a stamp; in the PROFILE both do.
    """
    count_under_profile = ConfidenceBreakdown(
        asr_confidence=None,
        asr_ran=False,
        translation_confidence=None,
        alignment_confidence=None,
        validation_score=0.9,
    )
    stamped = evaluate_safety(count_under_profile, PROFILE)
    assert stamped.decision is SafetyDecision.FALLBACK
    assert any("insufficient verification signals" in r for r in stamped.reasons)
    assert any(r.startswith(PROFILE_REASON_PREFIX) for r in stamped.reasons)
    # the same input under FULL: the count branch is skipped (no translation score), so no
    # profile token can appear either way
    full_count = evaluate_safety(count_under_profile, FULL)
    assert not any(r.startswith(PROFILE_REASON_PREFIX) for r in full_count.reasons)
    # the floor branch
    floor_under_profile = evaluate_safety(_scoreless(0.7), PROFILE)
    assert any(r.startswith(PROFILE_REASON_PREFIX) for r in floor_under_profile.reasons)
    floor_full = evaluate_safety(_scoreless(0.7), FULL)
    assert not any(r.startswith(PROFILE_REASON_PREFIX) for r in floor_full.reasons)


def test_a_real_decision_writes_the_stamp_into_the_audit_row(tmp_path: Path) -> None:
    """F-A03-01: the drill, as a regression — a real POST writes the stamp to audit_log.

    Present scores (ASR at its floor, MT just above its own) put the composite below 0.75,
    so BOTH profiles refuse and only the reason differs: the full profile's refusal names
    the signal count, the profile's refusal carries ``verification_profile:<name>``.
    """
    import sqlite3

    from fastapi.testclient import TestClient

    from bayaan_server.api.app import create_app
    from tests.conftest import DEFAULT_AUTH_HEADERS

    line = "الصلاة عماد الدين"
    db = tmp_path / "a03b.db"
    settings = Settings(
        database={"url": f"sqlite+aiosqlite:///{db.as_posix()}"},
        providers={
            "asr": "mock",
            "translation": "mock",
            "mock_asr_text": line,
            "mock_asr_confidence": 0.60,
            "mock_translation_confidence": 0.71,
        },
        safety={
            "verification_profile": VerificationProfile.GENERAL_SPEECH_WITHOUT_MT_SCORE,
            "validation_enabled": False,
        },
    )
    app = create_app(settings)
    with TestClient(app, headers=DEFAULT_AUTH_HEADERS) as client:
        room = client.post("/api/v1/rooms", json={}).json()
        session = client.post(
            "/api/v1/sessions", json={"room_id": room["id"], "active_languages": ["en"]}
        ).json()
        client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "READY"})
        client.post(f"/api/v1/sessions/{session['id']}/status", json={"status": "LIVE"})
        response = client.post(
            f"/api/v1/sessions/{session['id']}/transcript",
            json={"arabic": line, "client_utterance_id": str(uuid.uuid4())},
        )
        assert response.status_code == 200, response.text
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT action, metadata_json FROM audit_log").fetchall()
    finally:
        con.close()
    blocks = [m for a, m in rows if a == "SAFETY_BLOCK"]
    assert blocks, "the drill must produce a refusal audit row"
    assert f"verification_profile:{PROFILE.verification_profile.value}" in blocks[0]
