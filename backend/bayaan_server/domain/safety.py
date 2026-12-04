"""Composite confidence + safety gating (BAYAAN_MASTER_SPEC.md §166-§168).

Hard rules:
- Safety blockers are NEVER overridden by an overall average (§167).
- Signals whose engines have not run yet are excluded (config flags), never
  faked with zero scores.
- Block reasons are explainable to the operator without leaking prompts (§168).
- The public client never sees internal diagnostics (§134).
"""

from __future__ import annotations


from bayaan_server.config import (
    PROFILE_POLICY,
    SafetySettings,
    VerificationProfile,
)
from .models import ConfidenceBreakdown, SafetyVerdict
from .enums import SafetyDecision

# Public-facing message (§134 Screen Safety) - never internal scores.
PUBLIC_FALLBACK_MESSAGE = "Translation unavailable"

# Localized public fallbacks per target language (GAP-R3 / ADD-8)
PUBLIC_FALLBACK_MESSAGES: dict[str, str] = {
    "en": "Translation unavailable",
    "ar": "الترجمة غير متوفرة",
    "it": "Traduzione non disponibile",
    "ur": "ترجمہ دستیاب نہیں ہے",
    "bn": "অনুবাদ অনুপলব্ধ",
    "fr": "Traduction non disponible",
    "de": "Übersetzung nicht verfügbar",
    "tr": "Çeviri mevcut değil",
    "id": "Terjemahan tidak tersedia",
    "ms": "Terjemahan tidak tersedia",
    "fa": "ترجمه در دسترس نیست",
    "ps": "ژباړه نشته",
    "sw": "Tafsiri haipatikani",
    "ru": "Перевод недоступен",
    "es": "Traducción no disponible",
    "bs": "Prijevod nije dostupan",
    "ha": "Fassarar ba ta samuwa",
    "so": "Turjumaad lama heli karo",
    "nl": "Vertaling niet beschikbaar",
    "sq": "Përkthimi nuk është i disponueshëm",
}


def get_public_fallback_message(target_lang: str | None = None) -> str:
    """Return language-specific fallback message, defaulting to English."""
    if not target_lang:
        return PUBLIC_FALLBACK_MESSAGE
    norm = target_lang.lower().split("-")[0]
    return PUBLIC_FALLBACK_MESSAGES.get(norm, PUBLIC_FALLBACK_MESSAGE)


#: The audit-row token a profile-caused decision carries (AC-A03-5).
PROFILE_REASON_PREFIX = "verification_profile"


def required_active_signals(safety: SafetySettings) -> int:
    """The number of active signals the selected profile requires (A-03)."""
    return profile_policy(safety)[0]


def profile_policy(safety: SafetySettings) -> tuple[int, bool]:
    """(required_active_signals, coverage_over_the_required_set) for the active profile."""
    return PROFILE_POLICY[safety.verification_profile]


def _active_weights(breakdown: ConfidenceBreakdown, safety: SafetySettings) -> dict[str, float]:
    """Weights of signals that are both enabled and present, renormalized
    to sum to 1.0 over the active set (§167 weighted function)."""
    w = safety.weights
    candidates = {
        "asr": (breakdown.asr_confidence, w.asr),
        "alignment": (breakdown.alignment_confidence, w.alignment),
        "translation": (breakdown.translation_confidence, w.translation),
        "validation": (breakdown.validation_score, w.validation),
    }
    enabled = {
        "asr": True,
        "alignment": safety.alignment_enabled,
        "translation": True,
        "validation": safety.validation_enabled,
    }
    active = {
        name: weight
        for name, (value, weight) in candidates.items()
        if value is not None and enabled[name]
    }
    total = sum(active.values())
    if total <= 0:
        return {}
    return {name: weight / total for name, weight in active.items()}


def _enabled_signals(safety: SafetySettings) -> set[str]:
    """Signals whose engines are switched on (the ones a line could provide)."""
    enabled = {"asr", "translation"}
    if safety.alignment_enabled:
        enabled.add("alignment")
    if safety.validation_enabled:
        enabled.add("validation")
    return enabled


def _active_signals(
    breakdown: ConfidenceBreakdown, safety: SafetySettings
) -> set[str]:
    """Signals that are enabled and whose engine actually ran.

    ASR is special-cased: a provider that returns a transcript but no score has
    still *run*, so it counts for coverage (``asr_ran``) while contributing no
    value to the weighted mean and triggering no floor check (§166: absent is
    not zero, and "ran without a score" is not "did not run").
    """
    ran = {
        "asr": breakdown.asr_confidence is not None or breakdown.asr_ran,
        "alignment": breakdown.alignment_confidence is not None,
        "translation": breakdown.translation_confidence is not None,
        "validation": breakdown.validation_score is not None,
    }
    return {name for name in _enabled_signals(safety) if ran[name]}


def coverage_factor(
    breakdown: ConfidenceBreakdown, safety: SafetySettings
) -> float:
    """D-5 (Phase 0): how much of the enabled verification actually ran.

    Renormalizing over the active signals alone is honest about "absent is not
    zero" but it *rewards* absence: a line checked by two signals could outscore
    a fully checked line with one mediocre signal, and a line with no aligner at
    all could never be blocked for bad alignment. This factor keeps the honest
    semantics and stops rewarding them: it scales the composite by how much of
    the enabled verification was present, from ``coverage_factor_floor`` (one
    signal) to 1.0 (all of them). ``1.0`` when no signal is active at all, so
    the empty case still resolves through the ordinary floor check.
    """
    enabled = _enabled_signals(safety)
    if not enabled:
        return 1.0
    active = _active_signals(breakdown, safety)
    if not active:
        return 1.0
    floor = safety.coverage_factor_floor
    required, coverage_over_required = profile_policy(safety)
    # A-03: under a profile whose whole point is that some engines do not exist for this
    # deployment, "all the verification this profile requires" is the denominator - not
    # "all four signals the code could theoretically enable". The FULL profile keeps the
    # pre-A-03 denominator exactly (``coverage_over_required`` is False for it).
    denominator = (
        min(len(enabled), required) if coverage_over_required else len(enabled)
    )
    covered = min(len(active), denominator)
    return floor + (1.0 - floor) * (covered / denominator)


def compute_overall_confidence(
    breakdown: ConfidenceBreakdown, safety: SafetySettings
) -> float:
    """§167 weighted composite over active signals, scaled by coverage (D-5)."""
    weights = _active_weights(breakdown, safety)
    if not weights:
        return 0.0
    values = {
        "asr": breakdown.asr_confidence,
        "alignment": breakdown.alignment_confidence,
        "translation": breakdown.translation_confidence,
        "validation": breakdown.validation_score,
    }
    weighted = sum(
        weights[name] * val
        for name in weights
        if (val := values[name]) is not None
    )
    return weighted * coverage_factor(breakdown, safety)


def evaluate_safety(
    breakdown: ConfidenceBreakdown, safety: SafetySettings
) -> SafetyVerdict:
    """Decide ALLOW / FALLBACK / BLOCK for one candidate output.

    Per-signal thresholds are hard blockers enforced only for signals whose
    engines are enabled; the weighted average can never rescue a breached
    signal (§167 example: ASR 0.99 + translation 0.98 + negation mismatch
    => BLOCK).
    """
    reasons: list[str] = []

    if breakdown.asr_confidence is not None and (
        breakdown.asr_confidence < safety.asr_min_confidence
    ):
        reasons.append(f"asr_confidence below {safety.asr_min_confidence}")
    if safety.alignment_enabled and breakdown.alignment_confidence is not None and (
        breakdown.alignment_confidence < safety.alignment_min_confidence
    ):
        reasons.append(
            f"alignment_confidence below {safety.alignment_min_confidence}"
        )
    if breakdown.translation_confidence is not None and (
        breakdown.translation_confidence < safety.translation_min_confidence
    ):
        reasons.append(
            f"translation_confidence below {safety.translation_min_confidence}"
        )
    # BUG-003: the validation *signal* floor must not reuse the composite
    # confidence floor. Validation warnings already BLOCK via the validator
    # verdict path (critical -> BLOCK, high-risk -> DISPLAY_ONLY handled by
    # callers); here only an explicitly low validation *score* blocks, using
    # the caller's configured floor. A WARNING-level outcome (risk 0.3,
    # validation_score 0.7) must broadcast per the golden benchmark, so the
    # default validation floor is 0.5, not overall_min_confidence (0.75).
    _validation_floor = min(0.5, safety.overall_min_confidence)
    if safety.validation_enabled and breakdown.validation_score is not None and (
        breakdown.validation_score < _validation_floor
    ):
        reasons.append(f"validation_score below {_validation_floor}")

    overall = compute_overall_confidence(breakdown, safety)

    if reasons:
        return SafetyVerdict(
            decision=SafetyDecision.BLOCK,
            overall_confidence=overall,
            reasons=reasons,
        )

    # D-5 (Phase 0): a line must carry enough verification, not merely a high
    # average. Renormalization meant a machine-translated line checked by ASR and
    # MT alone could outscore a fully checked one, and could never be blocked for
    # the signal it never ran. The requirement adapts to what is enabled (a
    # deployment that turns validation off requires two signals, not three) and
    # does not apply to human-approved artifacts, which are governed by review
    # rather than by these machine signals.
    _required, _coverage_over_required = profile_policy(safety)
    if (
        safety.min_active_signals > 0
        and not breakdown.approved_text
        # A-03: a profile that exists *because* the provider declares no score must not be
        # gated by `translation_confidence is not None` — that guard is what made the D-5
        # rule unreachable on the measured live run. The FULL profile keeps it.
        and (
            breakdown.translation_confidence is not None
            or _coverage_over_required
        )
    ):
        active = _active_signals(breakdown, safety)
        required = min(safety.min_active_signals, len(_enabled_signals(safety)))
        if len(active) < required:
            count_reasons = [
                "insufficient verification signals: "
                f"{len(active)} of {required} required"
            ]
            # A-03b (F-A03-02): the same rule as the composite-floor branch below — the
            # stamp marks a *profile exception*, so it appears only when a non-FULL profile
            # is in force. Before this, the count branch stamped "verification_profile:
            # full_verification", which told the operator a profile had admitted a line
            # when none had.
            if safety.verification_profile is not VerificationProfile.FULL:
                count_reasons.append(
                    f"{PROFILE_REASON_PREFIX}:{safety.verification_profile.value}"
                )
            return SafetyVerdict(
                decision=SafetyDecision.FALLBACK,
                overall_confidence=overall,
                reasons=count_reasons,
            )

    if overall < safety.overall_min_confidence:
        reasons_out = [f"overall_confidence below {safety.overall_min_confidence}"]
        if safety.verification_profile is not VerificationProfile.FULL:
            # AC-A03-5: a refusal under a profile must say which requirement was in force,
            # so the operator can tell "the profile admitted this class but not this line"
            # from "no profile is active". The pipeline joins gate.reasons into the audit row
            # (live_pipeline.py: `list(gate.reasons)`), so this stamp reaches the operator
            # without touching the pipeline.
            reasons_out.append(
                f"{PROFILE_REASON_PREFIX}:{safety.verification_profile.value}"
            )
        return SafetyVerdict(
            decision=SafetyDecision.FALLBACK,
            overall_confidence=overall,
            reasons=reasons_out,
        )

    return SafetyVerdict(decision=SafetyDecision.ALLOW, overall_confidence=overall)


def can_speak(breakdown: ConfidenceBreakdown, safety: SafetySettings) -> bool:
    """TTS gate (§66, §95, §201): TTS is a strictly stricter path than text."""
    if breakdown.translation_confidence is None:
        return False
    verdict = evaluate_safety(breakdown, safety)
    if verdict.decision is not SafetyDecision.ALLOW:
        return False
    return breakdown.translation_confidence >= safety.tts_min_confidence