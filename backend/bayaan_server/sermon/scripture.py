"""Scripture verification (BAYAAN_MASTER_SPEC.md §76, §42.3, §78, §86, §206).

§76 detect_scripture(text): exact -> VERIFIED, strict fuzzy -> VERIFIED_NEAR,
weaker candidate -> MANUAL_REVIEW_REQUIRED, none -> UNKNOWN.

§78/§86 routing policy:
  - QURAN: only an approved reference may be shown. If the live text is Quran
    but no verified reference exists -> BLOCKED. General MT of Quran is never
    permitted (§206: Quran has its own repository/policy).
  - HADITH: an approved reference wins; otherwise fall back to a general
    (non-attributed) translation (§86 general_translation).

§0 rule 8: we never claim a citation we cannot verify. Only VERIFIED and
VERIFIED_NEAR carry an approved reference; REVIEW/UNKNOWN never do.

The verse store is small and provided by the caller (empty by default: no
curated dataset is bundled, so by default every Quran hit is UNKNOWN and
blocks, which is the safe behaviour). Matching is over normalized Arabic and
uses stdlib difflib for the fuzzy tiers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from bayaan_server.config import ScriptureSettings
from bayaan_server.domain.enums import VerificationLevel

# §65 marks a Quran utterance with ornate parentheses (﴾ ﴿). That is a
# transcription convention, not part of the verse: the store keeps the source
# text verbatim (§42.2), so the decoration is stripped before matching.
# Without this, a bracket-marked live line could never exact-match a seeded
# verse and every real Quran recitation would fall through to BLOCKED.
_QURAN_DECORATION = re.compile("[\ufd3e\ufd3f]")


def strip_quran_decoration(text: str) -> str:
    """Remove §65 ornate-parenthesis decoration from already-normalized text.

    Applied symmetrically - when a verse is indexed (§42.2 store) and when a
    live line is matched (§76) - so a decorated transcript still verifies
    against a verbatim stored verse.
    """
    return _QURAN_DECORATION.sub("", text).strip()


# ---------------------------------------------------------------------------
# Store version: §180 governance writes invalidate the §76 live-path cache.
# ---------------------------------------------------------------------------
# The live path caches the approved-reference index for speed (re-reading 6,236
# verses per line per language was pure overhead). A governance write must still
# be reachable immediately, so writers announce themselves here instead of the
# reader relying on a timeout alone.
_STORE_VERSION = 0


def note_store_changed() -> int:
    """Announce that the scripture store changed; returns the new version."""
    global _STORE_VERSION
    _STORE_VERSION += 1
    return _STORE_VERSION


def store_version() -> int:
    """Monotonic counter bumped by every scripture write."""
    return _STORE_VERSION


@dataclass(frozen=True)
class ScriptureReference:
    """An approved scripture entry (§42.2): the source text plus its approved,
    per-language approved translations and an auditable edition/license."""

    key: str                      # stable id, e.g. "2:255" (surah:ayah)
    normalized_arabic: str = ""
    kind: str = "QURAN"           # QURAN | HADITH (§42)
    id: str = ""                  # row id (set by the repository); "" if standalone
    surah: str = ""
    ayah: str = ""
    # approved translations per language code -> approved text
    translations: dict[str, str] | None = None
    approved: bool = True
    edition: str = ""
    license: str = ""
    arabic: str = ""


@dataclass
class ScriptureMatch:
    """§76 outcome: the verification level plus the matched reference (only
    present for VERIFIED / VERIFIED_NEAR)."""

    level: VerificationLevel
    reference: ScriptureReference | None = None
    score: float = 0.0
    # §206 containment: the live line is only PART of ``reference``
    # (``direction="fragment"``) or a complete ayah is quoted inside a longer
    # line of ordinary speech (``direction="line_contains_ayah"``). A partial
    # match is NEVER verified (§0 rule 8): the speaker did not recite the whole
    # ayah, so its approved translation must not be broadcast as if it were.
    partial: bool = False
    direction: str = ""

    @property
    def verified(self) -> bool:
        """§78: only these tiers may surface an approved reference."""
        return self.level in (
            VerificationLevel.VERIFIED,
            VerificationLevel.VERIFIED_NEAR,
        )

    def approved_translation(self, language: str) -> str | None:
        if not self.verified or self.reference is None:
            return None
        return (self.reference.translations or {}).get(language)


def _best_fuzzy(text: str, references: list[ScriptureReference]) -> tuple[ScriptureReference, float]:
    best_ref = references[0]
    best_score = 0.0
    for ref in references:
        score = SequenceMatcher(None, text, ref.normalized_arabic).ratio()
        if score > best_score:
            best_score, best_ref = score, ref
    return best_ref, best_score


#: Words per index gram. Three words identify an ayah span precisely enough
#: while keeping the index small and cheap to build (§149 bounded work).
_GRAM_WORDS = 3


class ScriptureIndex:
    """Lookup structure over APPROVED references (§76, §206).

    The live path must answer "is this line Quran?" for *every* utterance. The
    previous implementation compared the line against all stored ayat with
    ``difflib`` (measured ~2.6 s for one partial line over 6,236 ayat). This
    index answers the same questions in microseconds:

    * :meth:`exact` - O(1) normalized-text lookup (the VERIFIED tier);
    * :meth:`candidates` - references sharing a 3-word span, so the fuzzy tier
      only compares plausible matches;
    * :meth:`containing` - the ayah that contains a recited *fragment* (§206);
    * :meth:`contained` - the longest ayah quoted whole inside a longer line.
    """

    def __init__(self, references: list[ScriptureReference]) -> None:
        self._by_text: dict[str, ScriptureReference] = {}
        self._by_key: dict[str, ScriptureReference] = {}
        self._grams: dict[str, list[ScriptureReference]] = {}
        for reference in references:
            text = (reference.normalized_arabic or "").strip()
            if not text:
                continue
            self._by_text.setdefault(text, reference)
            self._by_key.setdefault(reference.key, reference)
            words = text.split()
            for gram in {
                " ".join(words[i : i + _GRAM_WORDS])
                for i in range(len(words) - _GRAM_WORDS + 1)
            }:
                self._grams.setdefault(gram, []).append(reference)

    def __len__(self) -> int:
        return len(self._by_text)

    def exact(self, text: str) -> ScriptureReference | None:
        """The approved reference whose normalized text IS ``text``."""
        return self._by_text.get(text)

    def _gram_hits(self, text: str) -> dict[str, int]:
        """How many 3-word spans each candidate reference shares with ``text``."""
        hits: dict[str, int] = {}
        words = text.split()
        for i in range(len(words) - _GRAM_WORDS + 1):
            gram = " ".join(words[i : i + _GRAM_WORDS])
            for reference in self._grams.get(gram, ()):
                hits[reference.key] = hits.get(reference.key, 0) + 1
        return hits

    def candidates(self, text: str, limit: int) -> list[ScriptureReference]:
        """Plausible references for ``text``, best span overlap first (bounded).

        Text sharing no 3-word span with any approved ayah has nothing to
        compare against, so the caller can stop instead of scanning the store.
        """
        hits = self._gram_hits(text)
        if not hits:
            return []
        ranked = sorted(hits.items(), key=lambda item: (-item[1], item[0]))
        return [
            self._by_key[key]
            for key, _count in ranked[: max(1, limit)]
            if key in self._by_key
        ]

    def containing(self, text: str) -> ScriptureReference | None:
        """The ayah that contains ``text`` as a whole-word span (§206 partial)."""
        padded = f" {text} "
        for reference in self.candidates(text, limit=32):
            if padded in f" {reference.normalized_arabic} ":
                return reference
        return None

    def contained(self, text: str, limit: int = 8) -> ScriptureReference | None:
        """The longest ayah quoted WHOLE inside the longer ``text`` (§206)."""
        padded = f" {text} "
        best: ScriptureReference | None = None
        for reference in self.candidates(text, limit=limit):
            if f" {reference.normalized_arabic} " in padded:
                if best is None or len(reference.normalized_arabic) > len(
                    best.normalized_arabic
                ):
                    best = reference
        return best


class ScriptureMatcher:
    """§76 scripture_matcher. Thresholds from ``ScriptureSettings`` (§185)."""

    def __init__(
        self, settings: ScriptureSettings, references: list[ScriptureReference] | None = None
    ) -> None:
        self._settings = settings
        self._references = references or []
        self._approved = [r for r in self._references if r.approved]
        self._index = ScriptureIndex(self._approved)

    @property
    def store_size(self) -> int:
        """Approved references behind this matcher (diagnostics)."""
        return len(self._index)

    def detect(self, normalized_text: str) -> ScriptureMatch:
        """§76: exact -> VERIFIED; strict fuzzy -> VERIFIED_NEAR; weaker ->
        MANUAL_REVIEW_REQUIRED; none -> UNKNOWN. Approved references only.

        §206 containment runs as the last step: a line that merely *contains* a
        complete approved ayah is a partial match (never verified), so it is
        held back instead of being machine-translated.
        """
        s = self._settings
        if not self._approved:
            return ScriptureMatch(level=VerificationLevel.UNKNOWN)

        # Compare the verse itself, not the §65 transcription decoration.
        normalized_text = strip_quran_decoration(normalized_text)

        # Exact normalized match -> VERIFIED (O(1) through the index).
        exact = self._index.exact(normalized_text)
        if exact is not None:
            return ScriptureMatch(
                level=VerificationLevel.VERIFIED, reference=exact, score=1.0
            )

        # Fuzzy over index candidates only (§149 bounded work): text sharing no
        # 3-word span with any approved ayah has nothing to compare against.
        candidates = self._index.candidates(normalized_text, s.fuzzy_candidate_limit)
        if not candidates:
            return ScriptureMatch(level=VerificationLevel.UNKNOWN)

        ref, score = _best_fuzzy(normalized_text, candidates)
        if score >= s.near_match_threshold:
            return ScriptureMatch(
                level=VerificationLevel.VERIFIED_NEAR, reference=ref, score=score
            )
        # §206 containment runs BEFORE the weak-fuzzy tier: being a *part* of an
        # approved ayah (or quoting one whole) is stronger evidence than a low
        # similarity ratio, and it must never fall through to machine translation.
        partial = self.detect_partial(normalized_text)
        if partial.reference is not None:
            return partial
        quoted = self._detect_quoted_ayah(normalized_text)
        if quoted is not None:
            return quoted
        if score >= s.review_threshold:
            # A weak candidate is NOT verified: no reference may be claimed.
            return ScriptureMatch(level=VerificationLevel.MANUAL_REVIEW_REQUIRED, score=score)
        return ScriptureMatch(level=VerificationLevel.UNKNOWN, score=score)

    def detect_partial(self, normalized_text: str) -> ScriptureMatch:
        """§206: is this line a *fragment* of a stored, approved ayah?

        A fragment is never VERIFIED (§0 rule 8): the speaker recited only part
        of the ayah, so that ayah's approved translation must not be broadcast
        as if it were what was said. Callers use the reference to explain the
        hold (§168) and to block - never to machine-translate Quran.

        Short common phrases ("الحمد لله") occur inside many ayat, so a fragment
        must be substantial (``partial_min_words`` / ``partial_min_chars``)
        before it counts as scripture; otherwise ordinary speech would be held
        back as unverified Quran.
        """
        s = self._settings
        if not s.partial_match_enabled or not self._approved:
            return ScriptureMatch(level=VerificationLevel.UNKNOWN)
        text = strip_quran_decoration(normalized_text).strip()
        if len(text.split()) < s.partial_min_words or len(text) < s.partial_min_chars:
            return ScriptureMatch(level=VerificationLevel.UNKNOWN)
        if self._index.exact(text) is not None:
            # A whole ayah belongs to detect(), not the partial tier.
            return ScriptureMatch(level=VerificationLevel.UNKNOWN)
        reference = self._index.containing(text)
        if reference is None:
            return ScriptureMatch(level=VerificationLevel.UNKNOWN)
        return ScriptureMatch(
            level=VerificationLevel.MANUAL_REVIEW_REQUIRED,
            reference=reference,
            # Coverage of the containing ayah - explainable to the operator.
            score=round(len(text) / max(len(reference.normalized_arabic), 1), 3),
            partial=True,
            direction="fragment",
        )

    def _detect_quoted_ayah(self, normalized_text: str) -> ScriptureMatch | None:
        """§206: a complete ayah quoted inside a longer line of ordinary speech."""
        s = self._settings
        if not s.partial_match_enabled:
            return None
        if len(normalized_text.split()) <= s.partial_min_words:
            return None
        reference = self._index.contained(normalized_text)
        if reference is None:
            return None
        if len(reference.normalized_arabic.split()) < s.partial_min_words:
            # Too short to be sure it is a recitation rather than a phrase that
            # happens to occur in the Quran.
            return None
        return ScriptureMatch(
            level=VerificationLevel.MANUAL_REVIEW_REQUIRED,
            reference=reference,
            score=round(
                len(reference.normalized_arabic) / max(len(normalized_text), 1), 3
            ),
            partial=True,
            direction="line_contains_ayah",
        )


