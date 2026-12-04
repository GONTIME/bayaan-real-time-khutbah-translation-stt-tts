"""Provider-agnostic ASR output quality (D-6/Phase 1).

Every ASR provider has the same two failure modes, and neither is the other
provider's problem:

1. **Hallucination on non-speech.** Whisper-family models are trained mostly on
   subtitles, so on silence, noise, music or a very short clip they emit
   boilerplate ("اشترك في القناة", "شكراً على المشاهدة", "Thanks for watching")
   or a repeated phrase. Feeding that into the safety pipeline produces a
   confident-looking caption that was never said.
2. **No confidence at all.** The OpenAI-compatible transcription API returns no
   score, so the adapter reported ``confidence=None``. That is honest, but the
   safety gate then saw fewer *scored* signals and held the line - which is why
   the same audio "worked" with the mock provider (which fabricates 0.90) and
   silently degraded with Whisper.
3. **A Latin word where Arabic speech was.** On noise or near-silence the same
   models answer with a short English interjection ("but.", "you", "Thank you.")
   or an invented English sentence. The audio path had no Arabic-presence rule,
   so that text was translated and displayed in the room until real Arabic
   resumed. Measured on the pilot run: ``whisper-large-v3-turbo`` returned "but."
   for Arabic audio and ``whisper-1`` returned "you" for two seconds of silence.

This module fixes all three in one place, for every provider:

* :func:`assess` decides whether a transcript is usable at all (hallucination /
  repetition / tiny-output / **Arabic-presence** guards) and returns a *derived*
  confidence when the provider supplied log-probabilities.
* **The Arabic-presence rule is the same rule on both ingest paths.** The
  configured source language is Arabic (§0, §13), so a transcript with no Arabic
  letter at all is not khutbah speech whatever produced it. It lives in
  :func:`assess` so the audio path is guarded identically to the text path
  (:func:`assess_text` delegates to it), and both emit the one reason
  :data:`NO_ARABIC_REASON`. The rule is *whole-transcript*: one Arabic letter
  anywhere accepts the line, so a khatib quoting a Latin term inside an Arabic
  sentence is unaffected.
* The pipeline applies it to mock, cloud Whisper, local Whisper and the browser
  transcript endpoint alike, so no provider can put boilerplate in front of the
  congregation and no provider is penalised for being honest about its score.

Nothing here invents text: a rejected transcript becomes the ordinary §134
public fallback, exactly like a provider outage.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable

from bayaan_server.config import AsrQualitySettings

#: The reason a transcript is refused because it carries no Arabic letter at all.
#: One constant for both ingest paths: the *rule* is identical on the audio path and
#: the text path (the configured source language is Arabic), and an operator reading
#: an audit row should not have to know which path produced it to understand "this
#: was not khutbah speech".
NO_ARABIC_REASON = "not_arabic"

#: Boilerplate the Whisper family emits on non-speech. Matched against the WHOLE
#: normalized transcript, so a khatib who genuinely says one of these mid-line is
#: unaffected. Kept short and unambiguous on purpose: a long list of Arabic
#: phrases would start rejecting real khutbah content.
_HALLUCINATION_PHRASES: tuple[str, ...] = (
    # Arabic
    "اشترك في القناة",
    "اشتركوا في القناة",
    "لا تنسى الاشتراك في القناة",
    "لا تنسوا الاشتراك",
    "شكرا على المشاهدة",
    "شكرا لمشاهدتكم",
    "شكرا لكم على المشاهدة",
    "ترجمة ناصر القطامي",
    "الترجمة من موقع",
    "المزيد من الفيديوهات",
    "من فضلك اشترك",
    "تابعونا على",
    "اهلا بكم في قناتي",
    "قناة الشيخ",
    # English / platform boilerplate
    "thanks for watching",
    "thank you for watching",
    "please subscribe",
    "subscribe to my channel",
    # Short English interjections and filler: what Whisper answers *silence* or
    # noise with. Measured on the pilot run (2026-10-31): `whisper-large-v3-turbo`
    # returned "but." for Arabic audio and `whisper-1` returned "you" for two
    # seconds of silence; each became a translated English caption in the room.
    # Whole-transcript matching is what makes the class safe: a khatib who quotes
    # "but" inside an Arabic sentence produces a *different* normalized
    # transcript, so the quotation is never discarded (see the same reasoning in
    # `RULES_AUDIT` TST-30 for adapter markers).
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
    "subtitles by",
    "amaraorg",
    "www",
)

#: Latin-only artefacts that indicate the model drifted away from Arabic audio.
_LATIN_BOILERPLATE = ("amaraorg", "www", "subtitles by")

_DIACRITICS = re.compile(r"[\u064B-\u0652\u0670\u0640]")
_NON_WORD = re.compile(r"[^\w\s]", flags=re.UNICODE)
_WS = re.compile(r"\s+")

#: Bracketed markers such as ``[MOCK-ASR-UNAVAILABLE]`` are explicit statements
#: by an adapter, not model output; they are never treated as hallucinations.
_MARKER = re.compile(r"^[\[(<].*[\])>]$")


def _normalize(text: str) -> str:
    """Fold a transcript for comparison: no diacritics, no punctuation, collapsed."""
    folded = _DIACRITICS.sub("", unicodedata.normalize("NFKC", text))
    folded = _NON_WORD.sub(" ", folded)
    return _WS.sub(" ", folded).strip().casefold()


#: Pre-normalized built-in boilerplate set so every live transcript does O(1) lookup.
_NORMALIZED_HALLUCINATION_PHRASES: frozenset[str] = frozenset(
    _normalize(p) for p in _HALLUCINATION_PHRASES
)


def _word_count(text: str) -> int:
    return len([w for w in text.split() if w.strip()])


def _is_marker(text: str) -> bool:
    return bool(_MARKER.match(text.strip()))


def repeated_ngram_ratio(text: str, n: int = 3) -> float:
    """Fraction of ``n``-gram occurrences that are duplicates (0.0 - 1.0).

    Whisper loops show up here long before they are visible as "the same
    sentence twice": a degenerate decode repeats a trigram many times.
    """
    words = _normalize(text).split()
    if len(words) < n + 1:
        return 0.0
    grams = [tuple(words[i : i + n]) for i in range(len(words) - n + 1)]
    if not grams:
        return 0.0
    unique = len(set(grams))
    return 1.0 - (unique / len(grams))


_LEGACY_WHISPER_PROMPT_TOKENS = frozenset({
    "خطبه", "جمعه", "باللغه", "العربيه", "الفصحى", "تحتوي", "على", "ايات",
    "قرانيه", "واحاديث", "نبويه", "شريفه", "وعبارات", "مثل", "الحمد", "لله",
    "صلى", "الله", "عليه", "وسلم", "رضي", "عنه", "اما", "بعد", "عباد",
    "بسم", "الرحمن", "الرحيم", "خطبة", "باللغة", "العربية", "آيات", "قرآنية",
    "وأحاديث", "نبوية", "شريفة", "أما",
})


def _looks_like_prompt_echo(normalized: str, prompt: str | None) -> bool:
    """Detect transcripts that merely echo the Whisper conditioning prompt."""
    words = normalized.split()
    if len(words) < 4:
        return False
    prompt_tokens = set(_LEGACY_WHISPER_PROMPT_TOKENS)
    if prompt:
        prompt_tokens.update(_normalize(prompt).split())
    hits = sum(1 for w in words if w in prompt_tokens)
    overlap = hits / len(words)
    # Require high overlap across repeated/multi-word honorific strings; real
    # opening khutbah speech ("الحمد لله نحمده ونستعينه...") introduces novel words.
    return overlap >= 0.85 and len(words) <= 18


def estimate_confidence(
    avg_logprob: float | None,
    no_speech_prob: float | None = None,
    compression_ratio: float | None = None,
) -> float | None:
    """Derive a [0,1] ASR confidence from Whisper's own decode statistics.

    ``avg_logprob`` is the mean token log-probability (typically -1.0 to 0.0);
    ``exp`` maps it to a probability-like score. Arabic BPE speech normally
    exhibits ``no_speech_prob`` in 0.15-0.40, so the penalty only ramps in
    above ``0.45`` instead of crushing valid speech below ``0.60``. Returns
    ``None`` when nothing was supplied (§166: absent is not zero).
    """
    if avg_logprob is None:
        return None
    try:
        score = math.exp(max(-5.0, min(0.0, float(avg_logprob))))
    except (TypeError, ValueError):
        return None
    if no_speech_prob is not None:
        try:
            nsp = max(0.0, min(1.0, float(no_speech_prob)))
            if nsp > 0.45:
                score *= max(0.0, 1.0 - (nsp - 0.45) / 0.55)
        except (TypeError, ValueError):
            pass
    if compression_ratio is not None:
        try:
            ratio = float(compression_ratio)
            # §Whisper: > 2.4 means the decode is degenerate (repetition).
            if ratio > 2.4:
                score *= 0.5
        except (TypeError, ValueError):
            pass
    return max(0.0, min(1.0, score))


@dataclass(frozen=True)
class AsrQuality:
    """Outcome of assessing one transcript."""

    text: str
    usable: bool
    reason: str | None = None
    confidence: float | None = None


def assess(
    text: str,
    *,
    duration_ms: int,
    settings: AsrQualitySettings,
    provider_confidence: float | None = None,
    avg_logprob: float | None = None,
    no_speech_prob: float | None = None,
    compression_ratio: float | None = None,
    prompt: str | None = None,
) -> AsrQuality:
    """Decide whether one ASR transcript may enter the pipeline.

    Order matters: a provider score is preferred, a derived score is next, and
    ``None`` (no score) is preserved rather than invented.
    """
    confidence = provider_confidence
    if confidence is None:
        confidence = estimate_confidence(
            avg_logprob, no_speech_prob, compression_ratio
        )

    if not settings.enabled:
        return AsrQuality(text=text, usable=True, confidence=confidence)

    stripped = text.strip()
    if not stripped:
        # Empty output is not a hallucination, it is no speech. The caller
        # decides what an empty transcript means (it currently publishes the
        # public fallback rather than an empty caption).
        return AsrQuality(text=stripped, usable=False, reason="empty", confidence=confidence)

    if _is_marker(stripped):
        return AsrQuality(text=stripped, usable=True, confidence=confidence)

    normalized = _normalize(stripped)

    # 1. Whole-transcript boilerplate. A khatib does not say "subscribe".
    if normalized in _NORMALIZED_HALLUCINATION_PHRASES or (
        settings.extra_hallucination_phrases
        and any(normalized == _normalize(p) for p in settings.extra_hallucination_phrases)
    ):
        return AsrQuality(
            text=stripped,
            usable=False,
            reason="hallucination_boilerplate",
            confidence=confidence,
        )

    # 2. Latin boilerplate inside Arabic audio (model drift).
    if any(artifact in normalized for artifact in _LATIN_BOILERPLATE):
        return AsrQuality(
            text=stripped,
            usable=False,
            reason="hallucination_latin_boilerplate",
            confidence=confidence,
        )

    # 2b. Prompt-echo hallucination (Whisper copying the domain conditioning prompt).
    if duration_ms > 0 and _looks_like_prompt_echo(normalized, prompt):
        return AsrQuality(
            text=stripped,
            usable=False,
            reason="hallucination_prompt_echo",
            confidence=confidence,
        )

    # 3. Degenerate repetition loops.
    ratio = repeated_ngram_ratio(stripped, n=settings.repetition_ngram)
    if (
        _word_count(stripped) >= settings.repetition_min_words
        and ratio >= settings.repetition_max_ratio
    ):
        return AsrQuality(
            text=stripped,
            usable=False,
            reason="repetition_loop",
            confidence=confidence,
        )

    # 4. Long audio, almost no text: the utterance was mostly noise, or the
    # model dropped the speech. Either way it is not a trustworthy caption.
    if (
        settings.tiny_output_ms > 0
        and duration_ms >= settings.tiny_output_ms
        and _word_count(stripped) <= settings.tiny_output_max_words
    ):
        return AsrQuality(
            text=stripped,
            usable=False,
            reason="tiny_output_for_long_audio",
            confidence=confidence,
        )

    # 5. A derived score that is hopelessly low is a refusal, not a caption.
    if (
        confidence is not None
        and confidence < settings.min_confidence
    ):
        return AsrQuality(
            text=stripped,
            usable=False,
            reason="low_confidence",
            confidence=confidence,
        )

    # 6. Arabic presence — the same rule the text path has always had, now applied
    #    to the audio path too. The configured source language is Arabic (§0, §13),
    #    so a transcript with no Arabic letter at all cannot be khutbah speech: it
    #    is the recogniser answering noise or near-silence with a Latin word
    #    ("but.", "you", "Thank you.") or inventing an English sentence, which then
    #    used to be translated and shown. Whole-transcript semantics: ONE Arabic
    #    letter anywhere accepts the line, so an Arabic sentence quoting a Latin
    #    term is not discarded. Markers were accepted above (they are adapter
    #    statements, not model output), and an operator-disabled guard skips this
    #    with every other check.
    if not contains_arabic(stripped):
        return AsrQuality(
            text=stripped,
            usable=False,
            reason=NO_ARABIC_REASON,
            confidence=confidence,
        )

    return AsrQuality(text=stripped, usable=True, confidence=confidence)


def phrase_list() -> Iterable[str]:
    """The built-in boilerplate list (used by tests and the operator docs)."""
    return _HALLUCINATION_PHRASES


# ---------------------------------------------------------------------------
# R5 — provenance of an ASR confidence, and the text-only quality equivalent
# ---------------------------------------------------------------------------
#
# Three ingest paths reach the same safety gate, and only two of them can produce
# a score:
#
# * ``derived``           — an audio recogniser returned decode statistics and
#                           ``estimate_confidence`` turned them into a number.
# * ``provider_declared`` — a provider returned its own confidence (the mock does;
#                           the OpenAI-compatible API does not).
# * ``unknown``           — no recogniser ran on this line at all (the operator
#                           text path: ``POST /transcript`` and ``/demo-line``).
#
# "unknown" is a *provenance*, not a score of zero: the gate receives ``None``
# with ``asr_ran=True`` so the signal is excluded from the composite, counted for
# coverage, and never persisted as a measured value (§166 "absent is not zero",
# R5 AC-R5-1…AC-R5-5).
ASR_PROVENANCE_DERIVED = "derived"
ASR_PROVENANCE_PROVIDER = "provider_declared"
ASR_PROVENANCE_UNKNOWN = "unknown"

ASR_PROVENANCES = frozenset(
    {ASR_PROVENANCE_DERIVED, ASR_PROVENANCE_PROVIDER, ASR_PROVENANCE_UNKNOWN}
)

#: Arabic **letters** (not the whole block). R5 repair (F5): the block also holds
#: marks, digits and Quranic annotation signs, so a text made only of those
#: (e.g. "\u0670\u06F1\u06F2" — dagger alef plus Arabic-Indic digits) is not a
#: khutbah line. The class below covers the basic letters (0621-064A), the
#: extended forms (066E-06D3) and the presentation/looped forms (06FA-06FF).
_ARABIC_LETTER = re.compile(r"[\u0621-\u064A\u066E-\u06D3\u06FA-\u06FF]")


@dataclass(frozen=True)
class TextAssessment:
    """Outcome of assessing operator/browser text that never met a recogniser."""

    text: str
    usable: bool
    reason: str | None = None
    provenance: str = ASR_PROVENANCE_UNKNOWN


def scored_from_provenance(provenance: str) -> bool | None:
    """Whether a line's confidence is a measurement, for persistence (AC-R5-3).

    ``True`` means a score exists, ``False`` means "ASR ran or was not needed but
    no score exists", and ``None`` is reserved for legacy rows whose provenance
    cannot be recovered — never backfilled, never guessed.
    """
    if provenance == ASR_PROVENANCE_UNKNOWN:
        return False
    if provenance in (ASR_PROVENANCE_DERIVED, ASR_PROVENANCE_PROVIDER):
        return True
    return None


def contains_arabic(text: str) -> bool:
    return bool(_ARABIC_LETTER.search(text or ""))


def assess_text(
    text: str,
    *,
    settings: AsrQualitySettings,
    provenance: str = ASR_PROVENANCE_UNKNOWN,
) -> TextAssessment:
    """The text-path equivalent of :func:`assess` (R5, D-01).

    Before R5 the operator/browser paths ran **no** quality assessment at all,
    so the stored English-drift transcripts that reached the room on the browser
    path were never examined (§0 rule 5 "no weaker path" was asserted, not true).
    This reuses the provider-agnostic guards with ``duration_ms=0`` — which
    disables the two checks that need an audio duration, because there is no
    audio. The Arabic-presence rule that used to live only here now lives in
    :func:`assess`, because it is the same rule on both ingest paths (the source
    language is Arabic); this wrapper is therefore a pure delegation, and it still
    emits the same :data:`NO_ARABIC_REASON` it always did.

    No confidence is ever invented here: a text line has no score, so the caller
    must pass ``None`` to the gate (AC-R5-2).
    """
    if provenance not in ASR_PROVENANCES:
        provenance = ASR_PROVENANCE_UNKNOWN
    base = assess(text, duration_ms=0, settings=settings)
    return TextAssessment(
        text=base.text,
        usable=base.usable,
        reason=base.reason,
        provenance=provenance,
    )
