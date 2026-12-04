"""Negation safety detector (BAYAAN_MASTER_SPEC.md §67, §101).

§67: detect negation particles and compare against the target-language
equivalents. A polarity flip is a CRITICAL error -> BLOCK (§101 "تغيير النفي").

§67 is explicit that this is a *safety signal, not proof of translation quality*:
we only fire on a clear source-negative / target-positive mismatch (affirmative
in the target with no negation marker), never on the ambiguous
target-negative / source-positive case. Fail safe: on doubt we stay quiet and let
the higher-level validator decide.

R4 — THREE OUTCOMES, NOT TWO, AND THE DOCSTRING ABOVE IS NOW TRUE.
The previous implementation had a marker table for `en` and `it` only, and
answered "not negated" for every other language. Combined with "the source is
negated", that made *any* negated Arabic sentence a guaranteed CRITICAL for the
ten pilot targets without a table: a structural false positive, not a detection
(measured: 193 of 222 ``negation_flip`` events, flat 18-20 per uncovered language
versus 14-15 for `en`/`it`). This module now keeps three things apart:

1. **negative** — the target carries one of *its own* language's negation markers;
2. **affirmative** — the language has a table and no marker matched;
3. **unsupported** — the language has **no** table. That is a *coverage gap*, not
   a detection: it is reported as the MEDIUM warning
   ``negation_language_unsupported`` so the gap stays countable, and it never
   becomes ``negation_flip`` (§101 reserves CRITICAL for a detected inversion).

The *source* side gets the same honesty. Arabic negation particles are not equally
reliable:

* ``لا لم لن ليس ليست لست لسنا لستم غير بدون دون بلا`` are unambiguous negation;
* ``ما`` and ``إلا`` are **ambiguous** — ``ما`` is also a relative pronoun
  ("ما هي الصيغة الأفضل" = "what is the best formulation") and ``إلا`` is
  exceptive ("لا إله إلا الله"). When the only cue is ambiguous, an affirmative
  target is reported as the MEDIUM warning ``negation_source_ambiguous`` and the
  higher-level validator decides — which is exactly the "on doubt we stay quiet"
  that this docstring has always promised, and never a fabricated CRITICAL.

Fail-safe direction (unchanged): the reverse (source affirmative, target negative)
is never reported, because negation can legitimately be added for target grammar.

R4-REPAIR (round 2) — ADR RECORD FOR THE AMBIGUOUS-CUE DEMOTION (C2, R-002).
The council's rules review ratified the demotion above (``review-R4.md`` §4.2: the
``ما``-only / ``إلا``-only cue is a MEDIUM, never a fabricated CRITICAL) and attached
two conditions this module now carries:

* the ruling is *deliberate under-blocking* of a doctrinal risk, so it is recorded
  here until the ADR is filed under ``docs/ADR/`` — the body is
  "Arabic ambiguous negation cues are reported, counted and operator-visible, but
  they do not block; a genuine ``ما``-negation with an affirmative target
  broadcasts", with the measured cost (§4.4 of the review) and the reversal
  condition ("a target-side coverage gap must never again be reported as a flip");
* the tables are a *maintenance surface*, so the catalogue and the tables are
  compared at import (``assert_catalogue_parity`` below): a language added to the
  catalogue without a table, or a table without a catalogue entry, is a startup
  error rather than a silent MEDIUM at runtime.

F-R4-01/F-R4-02 (round-2 repair): the Swahili possessive concord ``la`` was
removed from the table — it made an *affirmative* Swahili target read as negative
(``jina la Mungu`` = "the name of God"), which suppressed genuine flips, the
dangerous direction. Turkish, Swahili, Persian and English gained their affix
forms (verb-suffix negation, negative verb prefixes, negative past stems,
``-n't``). A missing marker now costs a false block; a coincidental one no longer
hides a real flip.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Literal

from bayaan_server.domain.languages import TARGET_LANGUAGE_CODES

# --------------------------------------------------------------------------- #
# The source side: Arabic negation particles, split by reliability (§67)
# --------------------------------------------------------------------------- #

#: Unambiguous Arabic negation: any of these with an affirmative target is a flip.
_AR_NEGATION_STRONG = re.compile(
    r"\b(?:لا|لم|لن|ليس|ليست|لست|لسنا|لستم|غير|بدون|دون|بلا)\b"
)

#: Ambiguous cues: ``ما`` is also a relative pronoun, ``إلا`` is exceptive.
_AR_NEGATION_AMBIGUOUS = re.compile(r"\b(?:ما|إلا)\b")

#: The union, kept for callers that only ask "is there any negation cue at all".
_AR_NEGATION = re.compile(
    r"\b(?:لا|لم|لن|ليس|ليست|لست|لسنا|لستم|غير|بدون|دون|بلا|ما|إلا)\b"
)

SourceStrength = Literal["none", "ambiguous", "strong"]


# --------------------------------------------------------------------------- #
# The target side: one marker table per configured target language (R4)
# --------------------------------------------------------------------------- #
#
# Every pattern is matched case-insensitively against the target text with a
# word-boundary anchor, so "no" does not match "nothing" twice and "non" does not
# match "nonsense". Deliberately EXCLUDED markers are noted next to their table:
# a too-broad marker is worse than a missing one, because it turns a real flip
# into a suppressed one (a false negative — the dangerous direction).

_EN_NEGATION = re.compile(
    r"\b(?:not|no|never|cannot|without|neither|nor|none|nothing|nobody|nowhere)\b"
    r"|\bno\s+one\b"
    # F-R4-02: English negation is far more often a clitic than a word.
    r"|\b\w+n't\b"
)
_IT_NEGATION = re.compile(
    r"\b(?:non|no|mai|senza|niente|nulla|nessuno|nessuna|né|nemmeno|neanche)\b"
)
#: French ``personne``/``rien`` are excluded: they are ordinary nouns in an
#: affirmative sentence ("une personne"), and a false negative is worse.
_FR_NEGATION = re.compile(
    r"\b(?:ne|n'|pas|jamais|aucun|aucune|ni|non|sans|guère|nul|nulle)\b"
)
#: German ``noch`` is excluded: it means "still" in an affirmative sentence.
_DE_NEGATION = re.compile(
    r"\b(?:nicht|kein|keine|keinen|keinem|keiner|keines|nie|niemals|nichts|"
    r"ohne|weder|kaum)\b"
)
_ES_NEGATION = re.compile(
    r"\b(?:no|nunca|jamás|nada|nadie|ninguno|ninguna|ningún|ni|sin|tampoco)\b"
)
_ID_NEGATION = re.compile(
    r"\b(?:tidak|bukan|belum|jangan|tanpa|tak|nggak|gak|tiada|bukanlah|tidaklah)\b"
)
#: Turkish negation is a verb suffix. F-R4-02: the unambiguous negative forms are
#: matched with the personal ending that follows them ("yapmıyoruz",
#: "gitmeyecekler", "yapmazsınız"); the past negative ("yapmadı") stands alone.
#: Three lexeme classes are deliberately excluded, each measured: ``namaz``
#: (prayer) ends in ``-maz``; ``kelime`` (word) and ``sema`` (sky) end in ``-me``;
#: and ``yapmam`` is ambiguous ("I do not do" vs "my doing", as in "yapmam lazım" =
#: "I must do"). Matching any of them as negation would suppress a real flip — the
#: dangerous direction — so a bare ``-maz``/``-ma``/``-me`` without an ending is
#: left unmatched and costs a false block instead (the safe direction).
_TR_PERSONAL = (
    r"(?:dır|dir|dur|dür|dı|di|du|dü|lar|ler|ım|im|um|üm|sın|sin|sun|sün|"
    r"ız|iz|uz|üz|sınız|siniz|sunuz|sünüz|nız|niz|nuz|nüz|m|z)"
)
_TR_NEGATION = re.compile(
    r"\b(?:değil|değildir|yok|yoktur|asla|hiç|"
    r"olmaz|yapmaz|etmez|bilmez|gelmez|vermez|istemez|olmuyor)\b"
    # Past negative is unambiguous on its own ("yapmadı", "gelmediler").
    r"|\b\w+(?:madı|medi)\w*\b"
    # Aorist/future/progressive negations need their personal ending, which is
    # what separates them from nouns that merely end in -maz (``namaz`` = prayer).
    r"|\b\w+(?:maz|mez|mayacak|meyecek|mıyor|miyor|muyor|müyor)" + _TR_PERSONAL + r"\b"
)
_UR_NEGATION = re.compile(r"\b(?:نہیں|نہ|مت|بغیر|کوئی نہیں|کبھی نہیں|نا)\b")
#: Persian negates a verb with the ``نمی`` prefix (present) and, in the past, with
#: a bare ``ن`` on the stem (``نشد`` = "did not become", ``نرفت`` = "did not go").
#: F-R4-02: the past stems are enumerated rather than matched as ``\bن\S*``,
#: because that would also match ``نور`` (light) and suppress a real flip.
_FA_NEGATION = re.compile(
    r"\b(?:نیست|نیستند|نه|هرگز|بدون|هیچ|خیر)\b|\bنمی\S*"
    r"|\bن(?:شد|شدند|رفت|رفتند|کرد|کردند|گفت|گفتند|داد|دادند|آمد|آمدند|"
    r"دید|دیدم|خواست|دانست|توانست|بود|بودم|دارد|دارم|خواند|نوشت|گرفت|شنید|"
    r"نشست|ماند|فرستاد|گذاشت|آورد|برد|خورد|پرسید|فهمید|یافت)\w*\b"
)
_PS_NEGATION = re.compile(r"\b(?:نه|نشته|نلري|هیڅ|هېڅ|پرته|نشي|بې)\b")
#: Bengali negation is also a suffix (করবে না). The marker is matched as a
#: standalone token, which is how it is written after the verb.
_BN_NEGATION = re.compile(r"(?:^|\s)(?:না|নেই|নয়|কখনো|ছাড়া|নাই)(?=\s|$|[।,!?؛])")
#: Swahili negates with a verb prefix (``ha-``, ``si-``, ``hatu-``, ``haku-``,
#: ``hawa-``) and with the particles below.
#: F-R4-01: the possessive concord ``la`` was **removed**. ``jina la Mungu``
#: ("the name of God") and ``neno la Bwana`` are ordinary affirmative Swahili, so
#: ``la`` classified them as negative and *suppressed* genuine flips — the
#: dangerous direction (measured: 4 of 5 ordinary sentences). A bare ``la`` is
#: never a cue here; a register that needs it must match it as a stand-alone
#: utterance, which this table deliberately does not do.
#: F-R4-02: the prefixes are matched as prefix + tense marker + a stem of at least
#: three letters, which keeps ``habari`` (news: ``ha`` + ``ba``, not a tense) and
#: ``hatari`` (danger: ``ha`` + ``ta`` + a two-letter tail) out, while matching
#: ``hawakufanya`` / ``hatukupenda`` / ``hajakuja``.
_SW_NEGATION = re.compile(
    r"\b(?:si|hakuna|hana|hamna|haina|hawezi|hawazi|hataki|bila|kamwe|sivyo)\b"
    r"|\b(?:ha|hatu|haku|hawa|ham|haw|hapa|haki|havi|hau|hai|hazi|hali|hay)"
    r"(?:ku|ta|na|li|me|ki|ka|ja|nge|ngali)\w{3,}\b"
)

#: One table per configured target (AC-R4-1). The keys are the ISO-639-1 codes
#: used by ``LanguageSettings.target_languages``.
NEGATION_BY_LANG: dict[str, re.Pattern[str]] = {
    "en": _EN_NEGATION,
    "it": _IT_NEGATION,
    "fr": _FR_NEGATION,
    "de": _DE_NEGATION,
    "es": _ES_NEGATION,
    "id": _ID_NEGATION,
    "tr": _TR_NEGATION,
    "ur": _UR_NEGATION,
    "fa": _FA_NEGATION,
    "ps": _PS_NEGATION,
    "bn": _BN_NEGATION,
    "sw": _SW_NEGATION,
}

#: Backwards-compatible alias (older call sites and tests import the private name).
_NEGATION_BY_LANG = NEGATION_BY_LANG


# --------------------------------------------------------------------------- #
# C3 (round-2 condition): catalogue <-> table parity, asserted at startup
# --------------------------------------------------------------------------- #
#
# ``domain/languages.py`` is the single source of truth for the supported targets
# (``CFG-V3`` validates a configured language against it). The marker tables are a
# maintenance surface: a language added to the catalogue without a table would
# surface only as a runtime ``negation_language_unsupported`` MEDIUM, i.e. exactly
# the "silent coverage gap" the round-2 review ruled out. Importing this module is
# part of every startup path, so the comparison is made here and a divergence is a
# hard error rather than a warning nobody reads.


def catalogue_parity_problems(configured: Iterable[str]) -> list[str]:
    """Return the catalogue/table mismatches for ``configured`` (empty = parity).

    ``configured`` is any iterable of ISO-639-1 target codes — the catalogue
    itself at startup, or a deployment's ``target_languages`` in a test.
    """
    wanted = {str(code).strip().lower() for code in configured if str(code).strip()}
    tables = set(NEGATION_BY_LANG)
    problems: list[str] = []
    for code in sorted(wanted - tables):
        problems.append(f"target '{code}' has no negation table (would be a silent gap)")
    for code in sorted(tables - wanted):
        problems.append(f"negation table '{code}' is not a supported target (dead table)")
    return problems


def assert_catalogue_parity(configured: Iterable[str] | None = None) -> None:
    """Raise ``RuntimeError`` unless every configured target has a table (C3)."""
    problems = catalogue_parity_problems(
        TARGET_LANGUAGE_CODES if configured is None else configured
    )
    if problems:
        raise RuntimeError(
            "negation catalogue/table parity broken (§67 CFG-V3): " + "; ".join(problems)
        )


assert_catalogue_parity(TARGET_LANGUAGE_CODES)

#: Warning codes this module can emit. They are registered with their severity and
#: risk weight in ``pipeline/validators.py`` so they are counted like every other
#: code (AC-R4-2, AC-R4-10).
CODE_FLIP = "negation_flip"
CODE_LANGUAGE_UNSUPPORTED = "negation_language_unsupported"
CODE_SOURCE_AMBIGUOUS = "negation_source_ambiguous"

TargetVerdict = Literal["negative", "affirmative", "unsupported"]


# --------------------------------------------------------------------------- #
# Source side
# --------------------------------------------------------------------------- #


def source_negation_strength(arabic_source: str) -> SourceStrength:
    """Classify the source's negation cue: ``strong``, ``ambiguous`` or ``none``.

    ``strong`` wins when both kinds are present (a sentence with ``لا`` is
    unambiguous even if it also contains ``ما``).
    """
    text = arabic_source or ""
    if _AR_NEGATION_STRONG.search(text):
        return "strong"
    if _AR_NEGATION_AMBIGUOUS.search(text):
        return "ambiguous"
    return "none"


def source_is_negated(arabic_source: str) -> bool:
    """Whether the source carries any negation cue (strong or ambiguous)."""
    return source_negation_strength(arabic_source) != "none"


# --------------------------------------------------------------------------- #
# Target side
# --------------------------------------------------------------------------- #


def table_for(language: str) -> re.Pattern[str] | None:
    """The marker table for ``language``, or ``None`` when it is uncovered."""
    return NEGATION_BY_LANG.get((language or "").lower()[:2])


def target_negation(target: str, language: str) -> TargetVerdict:
    """Three-way target verdict: ``negative``, ``affirmative`` or ``unsupported``.

    The text is case-folded before matching (F-R4-02): a sentence-initial negative
    ("Nobody knows the hour", "Hakuna Mungu isipokuwa Allah") is the common form,
    and a case-sensitive table silently missed it. Folding is a no-op for Arabic,
    Persian, Urdu, Pashto and Bengali, and it makes every table case-insensitive.
    """
    marker = table_for(language)
    if marker is None:
        return "unsupported"
    return "negative" if marker.search((target or "").lower()) else "affirmative"


def target_is_negated(target: str, language: str) -> bool:
    """Whether the target carries a negation marker for its own language.

    Kept for callers that only need the boolean. It answers ``False`` both for
    "affirmative" and for "unsupported", so **do not** use it to decide a flip;
    use :func:`target_negation` or :func:`negation_warnings`, which keep the two
    cases apart (AC-R4-3).
    """
    return target_negation(target, language) == "negative"


# --------------------------------------------------------------------------- #
# The decision
# --------------------------------------------------------------------------- #


def negation_warnings(
    arabic_source: str, target: str, language: str
) -> list[tuple[str, str]]:
    """Every negation outcome for one (source, target, language) triple.

    Returns ``(code, message)`` pairs so the validator can register each code with
    its own severity. An empty list means "nothing to say": either the source is
    not negated, or the target negates too.
    """
    strength = source_negation_strength(arabic_source)
    if strength == "none":
        return []
    verdict = target_negation(target, language)
    if verdict == "negative":
        return []
    if verdict == "unsupported":
        return [
            (
                CODE_LANGUAGE_UNSUPPORTED,
                f"no negation marker table for language '{language}'; this line's "
                "polarity could not be verified (coverage gap, not a detected flip)",
            )
        ]
    if strength == "strong":
        return [
            (
                CODE_FLIP,
                f"negation present in source is absent in translation ({language})",
            )
        ]
    return [
        (
            CODE_SOURCE_AMBIGUOUS,
            "the source's only negation cue is ambiguous (ما/إلا); an affirmative "
            "target is not treated as a flip",
        )
    ]


def negation_mismatch(arabic_source: str, target: str, language: str) -> list[str]:
    """§67 flip messages only (the CRITICAL path).

    A source-negative -> target-affirmative flip with a **strong** Arabic cue is
    reported. The reverse (source affirmative, target negative) is intentionally
    NOT reported: negation can legitimately be added for target grammar, so
    treating it as critical would produce false BLOCKs (§101 critical is reserved
    for meaning-changing flips).

    Ambiguous-only sources and uncovered target languages are *not* returned here
    — they are the MEDIUM warnings in :func:`negation_warnings`.
    """
    return [
        message
        for code, message in negation_warnings(arabic_source, target, language)
        if code == CODE_FLIP
    ]
