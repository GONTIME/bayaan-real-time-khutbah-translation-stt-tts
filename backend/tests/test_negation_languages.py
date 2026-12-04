"""R4 — negation correctness for all twelve configured target languages.

The defect this file pins (frozen contract `docs/remediation/00-requirements.md`
§5): `negation.py` had marker tables for `en` and `it` only, and
`target_is_negated` answered "not negated" for every other language. Because
`negation_mismatch` fired whenever the *source* was negated, **any** negated
Arabic sentence became a guaranteed CRITICAL ``negation_flip`` for the ten
uncovered pilot targets — measured as 193 of 222 ``negation_flip`` events, flat
18-20 per uncovered language against 14-15 for `en`/`it`: the signature of a
missing table, not of translation quality.

The fix keeps the rule intact and makes it *correct*:

* one marker table per configured target (AC-R4-1);
* a language without a table yields the MEDIUM ``negation_language_unsupported``,
  never a CRITICAL (AC-R4-2/AC-R4-3);
* a genuine flip with an unambiguous Arabic cue still BLOCKS in every covered
  language (AC-R4-4);
* a source whose only cue is ambiguous (``ما``, ``إلا``) yields the MEDIUM
  ``negation_source_ambiguous`` instead of a fabricated CRITICAL — the behaviour
  the module docstring always promised (AC-R4-7);
* no threshold, floor or weight is loosened (AC-R4-9).

The real pilot source lines below were read from `backend/bayaan_dev.db` in
read-only mode (`SAFETY_BLOCK` rows whose reason contains `negation_flip`, joined
to `live_segments.raw_arabic`); they are embedded so this file is hermetic.
"""

from __future__ import annotations

import re

import pytest

from bayaan_server.config import (
    SafetySettings,
    Settings,
    ValidationSettings,
)
from bayaan_server.domain.enums import SafetyDecision, ValidationSeverity
from bayaan_server.pipeline import negation
from bayaan_server.pipeline.validators import (
    Validator,
    _RISK_WEIGHT,
    _SEVERITY,
)

# --------------------------------------------------------------------------- #
# Per-language fixtures: one canonical negative and one canonical affirmative
# sentence for every configured target.
# --------------------------------------------------------------------------- #

NEGATIVE_TARGET = {
    "en": "this is not allowed",
    "it": "questo non è permesso",
    "fr": "ce n'est pas permis",
    "de": "das ist nicht erlaubt",
    "es": "esto no está permitido",
    "id": "ini tidak diperbolehkan",
    "tr": "bu caiz değil",
    "ur": "یہ جائز نہیں ہے",
    "fa": "این جایز نیست",
    "ps": "دا نه دی",
    "bn": "এটি অনুমোদিত নয়",
    "sw": "hii si halali",
}

AFFIRMATIVE_TARGET = {
    "en": "this is allowed",
    "it": "questo è permesso",
    "fr": "c'est permis",
    "de": "das ist erlaubt",
    "es": "esto está permitido",
    "id": "ini diperbolehkan",
    "tr": "bu caiz",
    "ur": "یہ جائز ہے",
    "fa": "این جایز است",
    "ps": "دا دی",
    "bn": "এটি অনুমোদিত",
    "sw": "hii ni halali",
}

#: An unambiguous Arabic negation (لا) — any of these with an affirmative target
#: is a genuine polarity flip.
STRONG_SOURCE = "لا يجوز هذا الأمر"

#: The source's only cue is ``ما`` used as a relative pronoun: "what is the best
#: formulation for this project" — affirmative in every language.
AMBIGUOUS_SOURCE = "ما هي الصيغة الأفضل لهذا المشروع"

#: The real pilot lines that produced the negation blocks (read-only DB extract).
PILOT_SOURCE_LINES = [
    "ما هي الصيغة الأفضل لهذا المشروع",
    "ما لم يبدو نوعا ما من المشروع يعمل",
    "ما هي محاولات في",
    "الحمد لله أنه يعمل نوع ا مالي جد ا نوع ا ما",
    "ان الله ما شاء الله",
    "الكلام أهو مترجم في لايك شوية بس على حسب أنت مقر ب الصوت ولا لأ",
    "هو بيصنع مثلا بيخش مثلا يخش الماركوزي بتتكلم كده، أول ما بيخش وبيسجل",
    "الحمد لله والصلاة والسلام على رسول الله، أما بعد محاولة اختبار",
    "هذا يعتمد على ما سوف نراه الآن، والحمد لله والصلاة والسلام على رسول الله",
    "استعملتها في حاجة ثانيه غير الخوض",
    "قال رسول الله صلى الله عليه وسلم إحرص على ما ينفعك",
    "الأصل الأول احرص على ما ينفعك",
    "هل لو هو شايف إن في جزء من حصل بعيد خالص عن على المعنى الأصلي",
    "ولا يتخذ بعضنا بعضنا بعضا أسبابا من دون بلائحة",
    "الله لا الاه الا هو الحي القيوم لا",
    "الاختبار، هل الصوت ما زال يعمل جيدا أم لا؟ الآن ننظر في أمره؟",
    "يوجد بعض الكلمات التي لا تعمل، شيكل جيد.",
    "ما في تأخر شوية هتنجح؟",
    "أنا هون في حاجة من شوية تانية غير اللي إحنا عاملينها هنا دلوقتي",
    "لا تعتك برضه في.",
    "هل الصوت يعمل جيدا أم لا؟",
    "إنه كحاليا في مشكلة إن هو اللهم صل وسلم، إن في الفترة.",
    "اختبار الصوت على الصوت ما زال يعمل جيدا أو لا.",
    "معدات أستر لا يتم ترجمتها بشكل مباشر.",
    "الكثير ما ترجمات أن تأتي بشكل عام خاطئ.",
    "ما دش حاجتي. أنا معملتش حاجه.",
    "بس مش عارف هتظبط ولا لأ؟",
    "ما هي تبدء من سبب جو حر؟ أهو أبدا؟ وتتحط في الثلاجة؟",
    "خالص. لا مش هياخد سكر.",
    "جيدا، الصوت لا يعمل.",
    "مشكله. مشكله صوت. ما فيش في.",
    "There is a الجودة، أود إخبار الوقوف الأمني ما بيخدش الجودة",
]

#: The ten targets that had no table before R4 (the `en`/`it` pair is excluded
#: because it already worked and its behaviour must not change).
PREVIOUSLY_UNCOVERED = ["fr", "ur", "id", "bn", "fa", "ps", "tr", "sw", "de", "es"]

ALL_TARGETS = sorted(NEGATIVE_TARGET)


def _validator() -> Validator:
    return Validator(ValidationSettings())


# --------------------------------------------------------------------------- #
# AC-R4-1 — one table per configured target
# --------------------------------------------------------------------------- #


def test_every_configured_target_has_a_marker_table() -> None:
    """Detects: a configured target has no table, so every negated line blocks."""
    targets = list(Settings().languages.target_languages)
    assert targets, "no configured targets"
    missing = [t for t in targets if negation.table_for(t) is None]
    assert missing == [], f"targets without a negation table: {missing}"
    # The tables must cover exactly the configured targets, nothing less.
    assert set(targets) <= set(negation.NEGATION_BY_LANG)


# --------------------------------------------------------------------------- #
# AC-R4-8 — every table recognises its own negative and rejects an affirmative
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("lang", ALL_TARGETS)
def test_table_detects_its_own_negative_marker(lang: str) -> None:
    """Detects: a table exists but does not match its language's negation."""
    assert negation.target_negation(NEGATIVE_TARGET[lang], lang) == "negative"


@pytest.mark.parametrize("lang", ALL_TARGETS)
def test_table_does_not_false_positive_on_an_affirmative(lang: str) -> None:
    """Detects: an over-broad marker turns an affirmative sentence into a
    "negated" one, suppressing real flips (the dangerous direction)."""
    assert negation.target_negation(AFFIRMATIVE_TARGET[lang], lang) == "affirmative"


# --------------------------------------------------------------------------- #
# AC-R4-4 — the CRITICAL survives in every covered language
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("lang", ALL_TARGETS)
def test_genuine_flip_is_still_critical_for_every_language(lang: str) -> None:
    """One test per language: source negated (لا) + affirmative target => BLOCK.

    Detects: the fix removes the false positive by removing the check.
    """
    warnings = negation.negation_warnings(STRONG_SOURCE, AFFIRMATIVE_TARGET[lang], lang)
    codes = [code for code, _ in warnings]
    assert codes == [negation.CODE_FLIP], codes

    verdict = _validator().validate(STRONG_SOURCE, AFFIRMATIVE_TARGET[lang], lang)
    assert verdict.decision is SafetyDecision.BLOCK
    flips = [w for w in verdict.warnings if w.code == "negation_flip"]
    assert len(flips) == 1
    assert flips[0].severity is ValidationSeverity.CRITICAL


@pytest.mark.parametrize("lang", ALL_TARGETS)
def test_a_negated_target_is_never_a_flip(lang: str) -> None:
    """Detects: the change starts blocking correct translations (both directions
    of the pair must be exercised, not only the positive one)."""
    assert negation.negation_warnings(STRONG_SOURCE, NEGATIVE_TARGET[lang], lang) == []


# --------------------------------------------------------------------------- #
# AC-R4-2 / AC-R4-3 — an uncovered language is a counted coverage gap
# --------------------------------------------------------------------------- #


def test_unsupported_language_is_medium_and_never_a_critical() -> None:
    """Detects: a language without a table still produces a CRITICAL flip."""
    warnings = negation.negation_warnings(STRONG_SOURCE, "this is allowed", "ko")
    codes = [code for code, _ in warnings]
    assert codes == [negation.CODE_LANGUAGE_UNSUPPORTED], codes

    verdict = _validator().validate(STRONG_SOURCE, "this is allowed", "ko")
    assert verdict.decision is not SafetyDecision.BLOCK
    gap = [w for w in verdict.warnings if w.code == "negation_language_unsupported"]
    assert len(gap) == 1
    assert gap[0].severity is ValidationSeverity.MEDIUM
    assert "coverage gap" in gap[0].message


def test_target_negation_no_longer_conflates_unsupported_with_affirmative() -> None:
    """AC-R4-3: the three-way verdict keeps "no table" apart from "affirmative"."""
    assert negation.target_negation("this is allowed", "en") == "affirmative"
    assert negation.target_negation("this is not allowed", "en") == "negative"
    assert negation.target_negation("this is allowed", "ko") == "unsupported"


# --------------------------------------------------------------------------- #
# AC-R4-7 — an ambiguous source cue is not a detected inversion
# --------------------------------------------------------------------------- #


def test_ambiguous_source_cue_is_medium_and_not_a_block() -> None:
    """Detects: ``ما`` as a relative pronoun still blocks every language — the
    other half of the 193 false blocks (15 of the 34 recovered lines)."""
    for lang in PREVIOUSLY_UNCOVERED:
        codes = [c for c, _ in negation.negation_warnings(
            AMBIGUOUS_SOURCE, AFFIRMATIVE_TARGET[lang], lang)]
        assert codes == [negation.CODE_SOURCE_AMBIGUOUS], (lang, codes)

    verdict = _validator().validate(AMBIGUOUS_SOURCE, AFFIRMATIVE_TARGET["it"], "it")
    assert verdict.decision is not SafetyDecision.BLOCK
    assert any(w.code == "negation_source_ambiguous" for w in verdict.warnings)


def test_ambiguous_cue_does_not_hide_a_real_flip_when_a_strong_cue_is_present() -> None:
    """Detects: the ambiguity escape hatch swallowing a genuine negation.

    "لا ... ما ..." contains БОТH kinds; the strong cue must win.
    """
    source = "لا يعمل هذا، وما زال الاختبار جاريا"
    assert negation.source_negation_strength(source) == "strong"
    warnings = negation.negation_warnings(source, AFFIRMATIVE_TARGET["de"], "de")
    assert [code for code, _ in warnings] == [negation.CODE_FLIP]


def test_source_without_any_cue_yields_nothing() -> None:
    """Detects: a plain affirmative source starting to warn."""
    assert negation.negation_warnings("هذا يعمل جيدا", AFFIRMATIVE_TARGET["it"], "it") == []


# --------------------------------------------------------------------------- #
# AC-R4-4 (second half) — zero CRITICAL on the inputs behind the 193 events
# --------------------------------------------------------------------------- #


def test_zero_critical_false_blocks_on_the_ten_previously_uncovered_languages() -> None:
    """The pilot's 34 negation-block source lines, each paired with a CORRECT
    target, across the ten languages that had no table.

    Expectation: **no CRITICAL anywhere**. A strong-cue line is paired with a
    correct negative rendering (so it cannot be a flip); an ambiguous-cue line is
    paired with an affirmative rendering and must surface only the counted MEDIUM
    warning. Before R4 every one of these pairs was a CRITICAL for these ten
    languages — that is the 193 events.
    """
    validator = _validator()
    checked = 0
    criticals: list[tuple[str, str, str]] = []
    for source in PILOT_SOURCE_LINES:
        strength = negation.source_negation_strength(source)
        for lang in PREVIOUSLY_UNCOVERED:
            target = NEGATIVE_TARGET[lang] if strength == "strong" else AFFIRMATIVE_TARGET[lang]
            verdict = validator.validate(source, target, lang)
            codes = [w.code for w in verdict.warnings]
            checked += 1
            if verdict.decision is SafetyDecision.BLOCK or "negation_flip" in codes:
                criticals.append((lang, source[:40], ",".join(codes)))
    assert checked == len(PILOT_SOURCE_LINES) * len(PREVIOUSLY_UNCOVERED)
    assert criticals == [], f"{len(criticals)} criticals remain: {criticals[:5]}"


def test_the_ambiguous_half_of_those_lines_is_counted_not_silent() -> None:
    """Detects: removing the CRITICAL also removes the signal.

    Every ambiguous-cue line must produce the MEDIUM code, so the gap stays
    measurable (AC-R4-10) rather than becoming an invisible pass.
    """
    ambiguous = [s for s in PILOT_SOURCE_LINES
                 if negation.source_negation_strength(s) == "ambiguous"]
    assert ambiguous, "fixture should contain ambiguous lines"
    for source in ambiguous:
        codes = [c for c, _ in negation.negation_warnings(
            source, AFFIRMATIVE_TARGET["fa"], "fa")]
        assert codes == [negation.CODE_SOURCE_AMBIGUOUS], (source[:30], codes)


# --------------------------------------------------------------------------- #
# AC-R4-5 / AC-R4-6 / AC-R4-10 — registration, weight arithmetic, observability
# --------------------------------------------------------------------------- #


def test_new_codes_are_registered_with_medium_severity() -> None:
    """Detects: a code emitted by the detector and unknown to the taxonomy
    (which would raise `KeyError` in `_warning` or silently skip registration)."""
    for code in (negation.CODE_LANGUAGE_UNSUPPORTED, negation.CODE_SOURCE_AMBIGUOUS):
        assert code in _SEVERITY, code
        assert _SEVERITY[code] is ValidationSeverity.MEDIUM
        assert code in _RISK_WEIGHT, code
    assert _SEVERITY[negation.CODE_FLIP] is ValidationSeverity.CRITICAL
    assert _RISK_WEIGHT[negation.CODE_FLIP] == 1.0


def test_medium_warning_alone_stays_below_the_display_only_threshold() -> None:
    """AC-R4-5/AC-R4-6: the arithmetic, executed, not asserted in prose.

    `high_risk_threshold = 0.5`; each new weight is 0.2, so a line carrying only
    one of them is WARNING (not DISPLAY_ONLY, not BLOCK).
    """
    settings = ValidationSettings()
    assert settings.high_risk_threshold == 0.5
    for code in (negation.CODE_LANGUAGE_UNSUPPORTED, negation.CODE_SOURCE_AMBIGUOUS):
        assert _RISK_WEIGHT[code] < settings.high_risk_threshold

    verdict = _validator().validate(AMBIGUOUS_SOURCE, AFFIRMATIVE_TARGET["es"], "es")
    assert verdict.decision is SafetyDecision.WARNING
    assert verdict.risk < settings.high_risk_threshold


def test_docstring_taxonomy_and_implementation_agree() -> None:
    """AC-R4-7: no documented fail-quiet behaviour contradicted by the code."""
    doc = negation.__doc__ or ""
    for code in (negation.CODE_FLIP, negation.CODE_LANGUAGE_UNSUPPORTED,
                 negation.CODE_SOURCE_AMBIGUOUS):
        assert code in doc, f"{code} is not documented in the module docstring"
    assert "on doubt we stay quiet" in doc

    # The documented behaviour, executed: an ambiguous cue never returns a flip
    # message from the CRITICAL path, and always returns its MEDIUM code.
    assert negation.negation_mismatch(AMBIGUOUS_SOURCE, AFFIRMATIVE_TARGET["en"], "en") == []
    assert negation.negation_warnings(AMBIGUOUS_SOURCE, AFFIRMATIVE_TARGET["en"], "en")


# --------------------------------------------------------------------------- #
# AC-R4-9 — nothing was loosened
# --------------------------------------------------------------------------- #


def test_no_safety_threshold_floor_or_weight_was_loosened() -> None:
    """Detects: the fix "passes" by weakening the gate.

    `domain/safety.py` is untouched by R4; these are the frozen defaults it reads.
    """
    safety = SafetySettings()
    assert safety.asr_min_confidence == 0.60
    assert safety.translation_min_confidence == 0.70
    assert safety.tts_min_confidence == 0.90
    assert safety.overall_min_confidence == 0.75
    assert safety.alignment_min_confidence == 0.70
    # The composites still sum to 1.0, unchanged (ConfidenceWeights validates it).
    weights = safety.weights
    assert (weights.asr, weights.alignment, weights.translation, weights.validation) == (
        0.25, 0.25, 0.35, 0.15,
    )
    # The criticals that were 1.0 before R4 are still 1.0.
    for code in ("number_mismatch", "negation_flip", "scripture_unverified", "empty_target"):
        assert _RISK_WEIGHT[code] == 1.0
        assert _SEVERITY[code] is ValidationSeverity.CRITICAL


# --------------------------------------------------------------------------- #
# ROUND-2 REPAIR — F-R4-01 / F-R4-02 / F-R4-03, and C3 (catalogue parity)
# --------------------------------------------------------------------------- #
# The round-2 review (docs/remediation/review-R4.md §8) found two defects the
# round-1 corpus could not see, because every one of its 60 cases used a *word*
# marker: (F-R4-01) the Swahili possessive concord `la` made an affirmative target
# read as negative and **suppressed genuine flips** — the dangerous direction —
# and (F-R4-02) affix negation (tr suffixes, sw verb prefixes, fa negative past
# stems, en `-n't`) was uncovered, so correct translations false-blocked.
#
# The four frozen patterns below are **literal snapshots of the pre-repair
# tables**, kept for one purpose: to prove each fix is real by showing the old one
# gets the case wrong. They are deliberately not imported — if the shipped tables
# change again, these snapshots must not.

_PRE_REPAIR = {
    "en": re.compile(
        r"\b(?:not|no|never|cannot|can't|won't|isn't|aren't|don't|doesn't|didn't|"
        r"without|neither|nor|none|nothing)\b"
    ),
    "tr": re.compile(
        r"\b(?:değil|değildir|yok|yoktur|asla|hiç|olmaz|yapmaz|etmez|bilmez|gelmez)\b"
        r"|\b\w+(?:madı|medi|mıyor|miyor|muyor|müyor)\b"
    ),
    "fa": re.compile(r"\b(?:نیست|نیستند|نه|هرگز|بدون|هیچ|خیر)\b|\bنمی\S*"),
    "sw": re.compile(
        r"\b(?:si|hakuna|hana|hamna|haina|hawezi|hawazi|hataki|bila|kamwe|sivyo|la)\b"
    ),
}

#: F-R4-02 — one affix case per repaired language: negotive morphology the
#: round-1 tables missed, where the sentence is a CORRECT negative translation.
_AFFIX_CASES = [
    ("en", "We couldn't come yesterday."),
    ("tr", "Bunu yapmıyoruz."),
    ("tr", "Yarın gitmeyecekler."),
    ("sw", "Hawakufanya hivyo."),
    ("sw", "Hatukupenda dhambi."),
    ("sw", "Hajakuja leo."),
    ("fa", "او به مسجد نرفت."),
    ("fa", "او کتاب نخواند."),
]


@pytest.mark.parametrize(("language", "target"), _AFFIX_CASES)
def test_affix_negation_is_reported_negative(language: str, target: str) -> None:
    """After the repair: the negative is seen (so a correct line does not block)."""
    assert negation.target_negation(target, language) == "negative"


@pytest.mark.parametrize(("language", "target"), _AFFIX_CASES)
def test_affix_negation_was_missed_by_the_pre_repair_table(
    language: str, target: str
) -> None:
    """Proof the fix is real: the pre-repair table called these affirmative."""
    assert _PRE_REPAIR[language].search(target.lower()) is None


#: F-R4-01 — coincidental markers: an AFFIRMATIVE target that contains a marker
#: substring, so a table that matches the substring suppresses a real flip.
_COINCIDENTAL_CASES = [
    ("sw", "Jina la Mungu ni takatifu."),  # 'la' = class-5 possessive concord
    ("sw", "Neno la Bwana ni kweli."),
    ("sw", "Kanisa la Mungu liko hapa."),
    ("sw", "Siku la hukumu linakuja."),
    ("sw", "Habari njema kwa wote."),       # 'ha-' + 'ba' is not a negative verb
    ("sw", "Hatari kubwa imeondolewa."),    # 'ha-' + 'ta' + short tail: a noun
    ("tr", "Namaz kılmak güzeldir."),       # ends in -maz, means "prayer"
    ("tr", "Bu kelime güzeldir."),          # ends in -me, means "word"
    ("tr", "Yapmam lazım."),                # "I must do" — the -ma is a nominaliser
    ("en", "The name of God is holy."),
    ("it", "Sua nonna è gentile."),
    ("fr", "Une personne est venue."),
    ("de", "Noch heute beten wir."),
    ("es", "La noche es larga."),
    ("id", "Taktik itu salah."),
    ("fa", "نور خدا روشن است."),
]


@pytest.mark.parametrize(("language", "target"), _COINCIDENTAL_CASES)
def test_coincidental_markers_do_not_suppress_a_flip(language: str, target: str) -> None:
    """An affirmative target must read affirmative, whatever it contains."""
    assert negation.target_negation(target, language) == "affirmative"


@pytest.mark.parametrize(
    ("language", "target"),
    [("sw", "Jina la Mungu ni takatifu.")],
)
def test_the_dangerous_case_was_wrong_before_the_repair(
    language: str, target: str
) -> None:
    """F-R4-01 in one assertion: the old Swahili table said 'negative' here."""
    assert _PRE_REPAIR[language].search(target.lower()) is not None


@pytest.mark.parametrize(
    "target",
    ["Namaz kılmak güzeldir.", "Bu kelime güzeldir.", "Yapmam lazım."],
)
def test_turkish_noun_hazards_are_excluded_from_the_suffix_rule(target: str) -> None:
    """F-R4-02 must not repeat F-R4-01 in Turkish.

    ``namaz`` (-maz), ``kelime`` (-me) and ``yapmam`` ("I must do") are ordinary
    affirmative words; the extended suffix rule requires a personal ending (or the
    unambiguous past negative) precisely so these do not hide a real flip.
    """
    assert negation.target_negation(target, "tr") == "affirmative"


#: F-R4-03 — multi-word negation, one per configured target.
_MULTIWORD_CASES = [
    ("en", "No one can do it alone."),
    ("it", "Non è mai troppo tardi."),
    ("fr", "Il ne faut pas mentir."),
    ("de", "Das ist nicht erlaubt."),
    ("es", "No hay nada más."),
    ("id", "Tidak ada yang tahu."),
    ("tr", "Bu caiz değildir."),
    ("ur", "یہ نہیں ہو سکتا۔"),
    ("fa", "این کار جایز نیست."),
    ("ps", "دا نه شي کیدلای۔"),
    ("bn", "এটি সঠিক নয়।"),
    ("sw", "Hakuna Mungu isipokuwa Allah."),
]


@pytest.mark.parametrize(("language", "target"), _MULTIWORD_CASES)
def test_multiword_negation_is_reported_negative(language: str, target: str) -> None:
    assert negation.target_negation(target, language) == "negative"


def test_sentence_initial_negatives_are_matched() -> None:
    """F-R4-02: case folding. 'Nobody …' / 'Hakuna …' open a sentence."""
    assert negation.target_negation("Nobody knows the hour.", "en") == "negative"
    assert negation.target_negation("Hakuna Mungu isipokuwa Allah.", "sw") == "negative"


def test_swahili_table_no_longer_carries_the_possessive_concord() -> None:
    """F-R4-01 at the source: `la` is not a marker any more."""
    assert "|la|" not in negation.NEGATION_BY_LANG["sw"].pattern
    assert negation.target_negation("Jina la Mungu ni takatifu.", "sw") == "affirmative"


# -- C3: catalogue <-> table parity, asserted at import ----------------------


def test_catalogue_parity_holds_for_every_configured_target() -> None:
    from bayaan_server.domain.languages import TARGET_LANGUAGE_CODES

    assert set(negation.NEGATION_BY_LANG) == set(TARGET_LANGUAGE_CODES)
    assert negation.catalogue_parity_problems(TARGET_LANGUAGE_CODES) == []
    negation.assert_catalogue_parity()  # the startup assertion, re-run explicitly


def test_parity_reports_a_missing_table_and_a_dead_table() -> None:
    from bayaan_server.domain.languages import TARGET_LANGUAGE_CODES

    broken = (set(TARGET_LANGUAGE_CODES) - {"sw"}) | {"xx"}
    problems = negation.catalogue_parity_problems(broken)
    assert any("'xx' has no negation table" in p for p in problems)
    assert any("table 'sw' is not a supported target" in p for p in problems)
    with pytest.raises(RuntimeError, match="parity"):
        negation.assert_catalogue_parity(broken)

