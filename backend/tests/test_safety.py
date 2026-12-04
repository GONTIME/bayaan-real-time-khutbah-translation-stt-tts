"""Safety engine tests (§166, §167, §95, §201).

The §167 example is a permanent regression test:
ASR 0.99 + translation 0.98 + breached safety signal => BLOCK.
"""

from __future__ import annotations

from bayaan_server.config import SafetySettings
from bayaan_server.domain.enums import SafetyDecision
from bayaan_server.domain.models import ConfidenceBreakdown
from bayaan_server.domain.safety import (
    get_public_fallback_message,
    PUBLIC_FALLBACK_MESSAGE,
    can_speak,
    evaluate_safety,
)


def breakdown(asr=0.99, alignment=0.99, translation=0.98, validation=0.99):
    return ConfidenceBreakdown(
        asr_confidence=asr,
        alignment_confidence=alignment,
        translation_confidence=translation,
        validation_score=validation,
    )


def test_spec_167_example_blocks_despite_high_overall() -> None:
    # High scores everywhere, but per-signal thresholds are hard blockers.
    safety = SafetySettings()
    verdict = evaluate_safety(
        breakdown(translation=0.98), safety
    )  # no breached signal in this setup
    assert verdict.decision is SafetyDecision.ALLOW

    # Now breach one signal: overall average must NOT rescue it.
    low_translation = breakdown(translation=0.10)
    verdict = evaluate_safety(low_translation, safety)
    assert verdict.decision is SafetyDecision.BLOCK
    assert any("translation_confidence" in r for r in verdict.reasons)


def test_low_overall_yields_fallback_not_guess() -> None:
    # No single signal breaches its minimum, but the composite is still weak:
    # the result is FALLBACK ("Translation unavailable"), never a guess (§92).
    safety = SafetySettings(
        asr_min_confidence=0.10,
        alignment_min_confidence=0.10,
        translation_min_confidence=0.10,
        overall_min_confidence=0.99,
    )
    verdict = evaluate_safety(breakdown(), safety)
    assert verdict.decision is SafetyDecision.FALLBACK


def test_tts_gate_stricter_than_text_gate() -> None:
    safety = SafetySettings(tts_min_confidence=0.95)
    bd = breakdown(translation=0.92)  # passes text path, fails TTS path
    assert evaluate_safety(bd, safety).decision is SafetyDecision.ALLOW
    assert can_speak(bd, safety) is False


def test_public_message_never_leaks_internal_scores() -> None:
    # §134: the public client sees "Translation unavailable", not risk=0.72.
    assert "risk" not in PUBLIC_FALLBACK_MESSAGE.lower()


def test_weights_must_sum_to_one() -> None:
    from bayaan_server.config import ConfidenceWeights

    import pydantic

    try:
        ConfidenceWeights(asr=0.5, alignment=0.5, translation=0.5, validation=0.5)
    except pydantic.ValidationError:
        pass
    else:
        raise AssertionError("invalid weights must be rejected")


def test_absent_signals_are_excluded_not_faked() -> None:
    """§0 rule 8 + §166: a not-yet-evaluated signal (None) must never count as
    zero quality - the composite renormalizes over the signals that DID run.

    D-5 (Phase 0): renormalizing alone rewarded absence, so the composite is
    also scaled by coverage (how much of the *enabled* verification ran). With
    only ASR and MT present out of four enabled signals the score is still high,
    but it is no longer higher than a fully checked line's.
    """
    safety = SafetySettings()
    bd = ConfidenceBreakdown(
        asr_confidence=0.9,
        translation_confidence=0.95,
        # alignment / validation absent
    )
    verdict = evaluate_safety(bd, safety)
    # (0.25*0.9 + 0.35*0.95) / 0.6 = 0.9292, scaled by coverage 0.925 = 0.8595
    assert 0.80 < verdict.overall_confidence < 0.95
    # Two signals is below the three required while four are enabled: the line
    # is held (FALLBACK), not broadcast on a high average alone.
    assert verdict.decision is SafetyDecision.FALLBACK
    assert any("verification signals" in r for r in verdict.reasons)


def test_coverage_requirement_adapts_to_disabled_engines() -> None:
    """A deployment that runs only ASR + MT requires two signals, not three."""
    safety = SafetySettings(alignment_enabled=False, validation_enabled=False)
    bd = ConfidenceBreakdown(asr_confidence=0.9, translation_confidence=0.95)
    verdict = evaluate_safety(bd, safety)
    assert verdict.decision is SafetyDecision.ALLOW
    # Renormalized (0.9292) with full coverage of the two enabled signals.
    assert verdict.overall_confidence > 0.9


def test_approved_text_is_exempt_from_the_coverage_requirement() -> None:
    """D-5: a human-approved artifact is governed by review, not by machine
    signals, so it is not held for having only two of them."""
    safety = SafetySettings()
    bd = ConfidenceBreakdown(
        asr_confidence=0.99,
        translation_confidence=0.99,
        approved_text=True,
    )
    assert evaluate_safety(bd, safety).decision is SafetyDecision.ALLOW


def test_a_fully_checked_line_is_not_outscored_by_an_unchecked_one() -> None:
    """D-5 closes the inversion the renormalization created.

    The guarantee is at the gate, not in the raw number: the line checked by two
    signals cannot be ALLOWed while a fully checked line is the only one that
    reaches broadcast, and the coverage factor keeps the unchecked composite
    below its old renormalized value (which was the full 0.99).
    """
    safety = SafetySettings()
    checked = ConfidenceBreakdown(
        asr_confidence=0.99,
        alignment_confidence=0.70,
        translation_confidence=0.99,
        validation_score=0.60,
    )
    unchecked = ConfidenceBreakdown(asr_confidence=0.99, translation_confidence=0.99)
    checked_verdict = evaluate_safety(checked, safety)
    unchecked_verdict = evaluate_safety(unchecked, safety)
    assert checked_verdict.decision is SafetyDecision.ALLOW
    assert unchecked_verdict.decision is SafetyDecision.FALLBACK
    # Coverage applies: 0.99 renormalized would have been the full 0.99.
    assert unchecked_verdict.overall_confidence < 0.99


def test_min_active_signals_can_be_disabled() -> None:
    safety = SafetySettings(min_active_signals=0)
    bd = ConfidenceBreakdown(asr_confidence=0.99, translation_confidence=0.99)
    assert evaluate_safety(bd, safety).decision is SafetyDecision.ALLOW


def test_disabled_alignment_signal_is_not_enforced() -> None:
    safety = SafetySettings(alignment_enabled=False, validation_enabled=False)
    bd = ConfidenceBreakdown(asr_confidence=0.99, translation_confidence=0.99)
    # alignment engine absent -> its threshold must not fire
    assert evaluate_safety(bd, safety).decision is SafetyDecision.ALLOW


def test_enabled_alignment_signal_is_enforced() -> None:
    safety = SafetySettings(alignment_enabled=True)
    bd = ConfidenceBreakdown(
        asr_confidence=0.99,
        alignment_confidence=0.1,  # below 0.70 -> hard BLOCK (§167)
        translation_confidence=0.99,
    )
    verdict = evaluate_safety(bd, safety)
    assert verdict.decision is SafetyDecision.BLOCK
    assert any("alignment" in r for r in verdict.reasons)


def test_all_signals_absence_yields_zero_not_allow() -> None:
    safety = SafetySettings()
    empty = ConfidenceBreakdown()
    verdict = evaluate_safety(empty, safety)
    assert verdict.overall_confidence == 0.0
    assert verdict.decision is SafetyDecision.FALLBACK

def test_warning_level_validation_broadcasts() -> None:
    """BUG-003: a WARNING-level validation (risk 0.3, validation_score 0.7)
    must broadcast (ALLOW), matching the golden benchmark — not BLOCK."""
    safety = SafetySettings()
    bd = ConfidenceBreakdown(
        asr_confidence=0.99,
        alignment_confidence=0.99,
        translation_confidence=0.9,
        validation_score=0.7,
    )
    verdict = evaluate_safety(bd, safety)
    assert verdict.decision is SafetyDecision.ALLOW


def test_critical_validation_still_blocks() -> None:
    """BUG-003 guard: genuinely low validation (0.2) still BLOCKs."""
    safety = SafetySettings()
    bd = ConfidenceBreakdown(
        asr_confidence=0.99,
        alignment_confidence=0.99,
        translation_confidence=0.9,
        validation_score=0.2,
    )
    verdict = evaluate_safety(bd, safety)
    assert verdict.decision is SafetyDecision.BLOCK

def test_localized_public_fallback_messages() -> None:
    # GAP-R3: Verify non-English target languages receive localized fallback strings
    assert get_public_fallback_message("ur") == "ترجمہ دستیاب نہیں ہے"
    assert get_public_fallback_message("ar") == "الترجمة غير متوفرة"
    assert get_public_fallback_message("bn") == "অনুবাদ অনুপলব্ধ"
    assert get_public_fallback_message("it") == "Traduzione non disponibile"
    assert get_public_fallback_message("en") == "Translation unavailable"
    assert get_public_fallback_message("unknown_lang") == "Translation unavailable"


def test_every_catalog_language_has_a_localized_fallback() -> None:
    """Every target in the curated catalog must speak its own language (§134).

    A language added to the catalog without a fallback string would silently
    show English to a worshipper who cannot read it (found for Pashto).
    """
    from bayaan_server.domain.languages import LANGUAGE_CATALOG

    missing = [
        entry.code
        for entry in LANGUAGE_CATALOG
        if get_public_fallback_message(entry.code) == PUBLIC_FALLBACK_MESSAGE
        and entry.code != "en"
    ]
    assert missing == [], f"catalog languages without a localized fallback: {missing}"

# --------------------------------------------------------------------------- #
# A-03 / ADR-0022 — the enumerated verification profile
# --------------------------------------------------------------------------- #
# The full profile matrix lives in tests/test_verification_profile.py; these two pin the
# property that matters to the *gate's* own contract: the profile changes the number and
# the coverage denominator, never a weight, a floor or a block.


def test_the_profile_changes_the_signal_requirement_not_the_floor() -> None:
    """A score-less provider's mildly-warned line: refused under FULL, admitted by the profile."""
    from bayaan_server.config import SafetySettings, VerificationProfile

    breakdown = ConfidenceBreakdown(
        asr_confidence=None,
        asr_ran=True,
        translation_confidence=None,
        alignment_confidence=None,
        validation_score=0.8,  # validator MEDIUM: risk 0.2
    )
    full = SafetySettings(verification_profile=VerificationProfile.FULL)
    profile = SafetySettings(
        verification_profile=VerificationProfile.GENERAL_SPEECH_WITHOUT_MT_SCORE
    )
    assert evaluate_safety(breakdown, full).decision is SafetyDecision.FALLBACK
    assert evaluate_safety(breakdown, profile).decision is SafetyDecision.ALLOW
    # the floor itself is untouched in both
    assert full.overall_min_confidence == profile.overall_min_confidence == 0.75
    assert full.coverage_factor_floor == profile.coverage_factor_floor == 0.85


def test_a_critical_validator_line_is_blocked_under_every_profile() -> None:
    from bayaan_server.config import SafetySettings, VerificationProfile

    breakdown = ConfidenceBreakdown(
        asr_confidence=None,
        asr_ran=True,
        translation_confidence=None,
        alignment_confidence=None,
        validation_score=0.2,
    )
    for profile in VerificationProfile:
        settings = SafetySettings(verification_profile=profile)
        assert evaluate_safety(breakdown, settings).decision is SafetyDecision.BLOCK
