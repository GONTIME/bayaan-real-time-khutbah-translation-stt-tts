"""Phase 1 (D-6): provider-agnostic ASR output quality.

The same audio used to broadcast with the mock provider (which fabricates 0.90)
and silently degrade with Whisper (which honestly reports no score at all), and
no provider's hallucinations were filtered. These tests pin both behaviours.
"""

from __future__ import annotations

import math

import pytest

from bayaan_server.config import AsrQualitySettings
from bayaan_server.domain.models import ConfidenceBreakdown
from bayaan_server.domain.enums import SafetyDecision
from bayaan_server.domain.safety import (
    _active_signals,
    evaluate_safety,
)
from bayaan_server.config import SafetySettings
from bayaan_server.pipeline.asr_quality import (
    NO_ARABIC_REASON,
    assess,
    assess_text,
    estimate_confidence,
    phrase_list,
    repeated_ngram_ratio,
)

SETTINGS = AsrQualitySettings()


def _assess(text: str, duration_ms: int = 3000, **kwargs):
    return assess(text, duration_ms=duration_ms, settings=SETTINGS, **kwargs)


# --------------------------------------------------------------------------- #
# Hallucination guards
# --------------------------------------------------------------------------- #


def test_subscribe_boilerplate_is_rejected() -> None:
    result = _assess("اشترك في القناة")
    assert result.usable is False
    assert result.reason == "hallucination_boilerplate"


def test_english_boilerplate_is_rejected() -> None:
    result = _assess("Thanks for watching!")
    assert result.usable is False
    assert result.reason == "hallucination_boilerplate"


def test_boilerplate_with_diacritics_and_punctuation_still_matches() -> None:
    result = _assess("شُكراً على المشاهدة،")
    assert result.usable is False


def test_a_real_khutbah_line_passes() -> None:
    result = _assess(
        "الحمد لله رب العالمين والصلاة والسلام على نبينا محمد وعلى آله وصحبه أجمعين"
    )
    assert result.usable is True
    assert result.reason is None


def test_a_line_that_merely_contains_a_banned_phrase_passes() -> None:
    """Only the WHOLE transcript is matched, so ordinary speech is safe."""
    result = _assess(
        "قال الشيخ إن من الناس من يتابعونا على غير بصيرة والله المستعان"
    )
    assert result.usable is True


def test_repetition_loop_is_rejected() -> None:
    looped = " ".join(["وقال إن الله"] * 12)
    result = _assess(looped)
    assert result.usable is False
    assert result.reason == "repetition_loop"


def test_repeated_ngram_ratio_is_zero_for_varied_text() -> None:
    assert repeated_ngram_ratio("one two three four five six seven") == 0.0


def test_long_audio_with_one_word_is_rejected() -> None:
    result = _assess("الله", duration_ms=8000)
    assert result.usable is False
    assert result.reason == "tiny_output_for_long_audio"


def test_short_audio_with_one_word_is_fine() -> None:
    result = _assess("الله", duration_ms=600)
    assert result.usable is True


def test_empty_transcript_is_not_usable_but_not_a_hallucination() -> None:
    result = _assess("   ")
    assert result.usable is False
    assert result.reason == "empty"


def test_adapter_markers_are_never_treated_as_hallucinations() -> None:
    result = _assess("[MOCK-ASR-UNAVAILABLE]")
    assert result.usable is True


# --------------------------------------------------------------------------- #
# Derived confidence (what the OpenAI-compatible API never returns)
# --------------------------------------------------------------------------- #


def test_confidence_is_derived_from_the_decode_logprob() -> None:
    # exp(-0.2) = 0.819
    assert math.isclose(estimate_confidence(-0.2), 0.8187, abs_tol=0.01)
    assert estimate_confidence(None) is None


def test_no_speech_probability_lowers_the_derived_confidence() -> None:
    confident = estimate_confidence(-0.2, no_speech_prob=0.0)
    suspicious = estimate_confidence(-0.2, no_speech_prob=0.8)
    assert suspicious < confident


def test_degenerate_compression_ratio_lowers_the_derived_confidence() -> None:
    assert estimate_confidence(-0.2, compression_ratio=3.0) < estimate_confidence(-0.2)


def test_hopeless_derived_confidence_is_refused() -> None:
    result = _assess("شيء ما", avg_logprob=-4.0)
    assert result.usable is False
    assert result.reason == "low_confidence"


def test_provider_confidence_wins_over_derived() -> None:
    result = _assess("الحمد لله رب العالمين", provider_confidence=0.9, avg_logprob=-4.0)
    assert result.usable is True
    assert result.confidence == 0.9


def test_guards_can_be_switched_off() -> None:
    off = AsrQualitySettings(enabled=False)
    result = assess(
        "اشترك في القناة", duration_ms=3000, settings=off
    )
    assert result.usable is True


# --------------------------------------------------------------------------- #
# The gate: an honest "no score" must not penalise the line
# --------------------------------------------------------------------------- #


def test_unscored_asr_still_counts_for_coverage() -> None:
    """Whisper returns text but no score; the line must not fall back for it."""
    safety = SafetySettings()
    breakdown = ConfidenceBreakdown(
        asr_confidence=None,          # the API reports nothing
        asr_ran=True,                 # but ASR did run
        translation_confidence=0.99,
        validation_score=0.9,
        # alignment absent: no prepared sermon
    )
    assert "asr" in _active_signals(breakdown, safety)
    assert evaluate_safety(breakdown, safety).decision is SafetyDecision.ALLOW


def test_asr_that_did_not_run_does_not_count() -> None:
    safety = SafetySettings()
    breakdown = ConfidenceBreakdown(
        asr_confidence=None,
        asr_ran=False,
        translation_confidence=0.99,
        validation_score=0.9,
    )
    verdict = evaluate_safety(breakdown, safety)
    assert verdict.decision is SafetyDecision.FALLBACK
    assert any("verification signals" in r for r in verdict.reasons)


# --------------------------------------------------------------------------- #
# Audio-path Arabic-presence guard (operator defect, live run 2026-10-31)
#
# Measured on the pilot: `whisper-large-v3-turbo` returned "but." for Arabic
# audio and `whisper-1` returned "you" for two seconds of silence. The AUDIO path
# had no Arabic-presence rule (only the text path did), so `assess()` accepted
# them, they were translated and shown. These tests pin the closed defect.
# --------------------------------------------------------------------------- #

#: The exact strings the live recognisers produced, plus the class Whisper emits
#: on noise. All are whole transcripts: a khatib quoting one mid-line is a
#: different transcript and is covered by the containment test below.
_SILENCE_HALLUCINATIONS = (
    "but.",
    "you",
    "Thank you.",
    "Thanks for watching",
    "subscribe to the channel",
)

_INTERJECTION_CLASS = (
    "but",
    "you",
    "your",
    "thank you",
    "thanks",
    "okay",
    "ok",
    "bye",
    "alright",
    "uh",
    "um",
    "hmm",
    "mm",
    "subscribe to the channel",
    "like and subscribe",
)


@pytest.mark.parametrize("text", _SILENCE_HALLUCINATIONS)
def test_silence_hallucinations_are_refused_on_the_audio_path(text: str) -> None:
    """The five strings the operator saw: caption before, documented refusal now."""
    result = _assess(text, duration_ms=3000)
    assert result.usable is False
    assert result.reason == "hallucination_boilerplate"


@pytest.mark.parametrize("text", _INTERJECTION_CLASS)
def test_english_interjections_are_refused_as_a_class(text: str) -> None:
    result = _assess(text, duration_ms=3000)
    assert result.usable is False
    assert result.reason == "hallucination_boilerplate"


@pytest.mark.parametrize("text", _INTERJECTION_CLASS)
def test_the_interjection_class_is_pinned_in_the_phrase_list(text: str) -> None:
    """A list entry may not be removed without a failing test."""
    assert text in tuple(phrase_list())


def test_a_no_arabic_sentence_gets_the_distinguishing_reason() -> None:
    """An invented English sentence is not boilerplate — it is not Arabic at all."""
    result = _assess("In the name of God the most merciful", duration_ms=3000)
    assert result.usable is False
    assert result.reason == NO_ARABIC_REASON
    assert result.reason != "hallucination_boilerplate"


def test_arabic_with_a_latin_quotation_still_passes() -> None:
    """False refusals matter as much as false accepts: code-switching is speech."""
    result = _assess("قال إن الصبر patience مفتاح", duration_ms=3000)
    assert result.usable is True
    assert result.reason is None


def test_a_single_arabic_letter_is_enough() -> None:
    result = _assess("ok لكن", duration_ms=3000)
    assert result.usable is True


def test_the_arabic_rule_is_whole_transcript_not_substring() -> None:
    """An Arabic line quoting "but" and "you" is a different transcript."""
    result = _assess(
        "قال الشيخ إن كلمة patience تعني الصبر ولكن لا يجوز أن نقول you أو but",
        duration_ms=3000,
    )
    assert result.usable is True


def test_adapter_markers_are_still_accepted_after_the_new_rule() -> None:
    """Markers are adapter statements, not model output (TST-30)."""
    assert _assess("[MOCK-ASR-UNAVAILABLE]").usable is True
    assert _assess("(silence)").usable is True


@pytest.mark.parametrize("duration_ms", (600, 2000, 6000, 12000))
def test_the_guard_does_not_depend_on_the_duration_check(duration_ms: int) -> None:
    """Composition with the near-silence sibling task: that task removes the
    OPPORTUNITY (the chunk never reaches the recogniser); this guard removes the
    CONSEQUENCE when a hallucination reaches it anyway. It must therefore fire at
    every duration, including the short ones where the tiny-output guard cannot."""
    result = _assess("you", duration_ms=duration_ms)
    assert result.usable is False
    assert result.reason == "hallucination_boilerplate"


def test_the_two_ingest_paths_apply_the_same_arabic_rule() -> None:
    """One rule, both paths: same verdict and same reason for the same text."""
    for text in _SILENCE_HALLUCINATIONS + ("In the name of God", "no cap"):
        audio = _assess(text, duration_ms=0)          # duration 0 == the text path
        typed = assess_text(text, settings=SETTINGS)
        assert audio.usable is typed.usable is False
        assert audio.reason == typed.reason == NO_ARABIC_REASON or (
            audio.reason == typed.reason == "hallucination_boilerplate"
        )
    for text in ("الحمد لله", "قال إن الصبر patience مفتاح", "[MOCK-ASR-UNAVAILABLE]"):
        assert _assess(text, duration_ms=0).usable is True
        assert assess_text(text, settings=SETTINGS).usable is True


def test_the_guards_still_switch_off_together() -> None:
    """An operator-disabled guard does not refuse anything, including this rule."""
    off = AsrQualitySettings(enabled=False)
    result = assess("you", duration_ms=3000, settings=off)
    assert result.usable is True


def test_the_refusal_reason_is_the_documented_constant() -> None:
    """The audit row carries this string; a rename must fail here first."""
    assert NO_ARABIC_REASON == "not_arabic"
    assert _assess("no cap").reason == NO_ARABIC_REASON
