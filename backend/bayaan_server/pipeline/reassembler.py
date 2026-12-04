"""Cross-chunk reassembly for capped utterances (D-1, Phase 0).

When continuous speech exceeds the VAD cap (``vad.max_utterance_ms``), the audio
is cut in the middle of a phrase and the same words appear at the end of one
chunk and the start of the next (the VAD carries a small overlap so the boundary
word is complete in both). ASR therefore returns the boundary words twice, and
the second caption would begin with a repeat of the end of the first.

This module removes that duplication. It is deliberately small and pure: two
texts in, one text out, no providers, no I/O, no session state. The caller owns
the "which chunk was cut" bookkeeping.

The functions never invent text. If no overlap is found the input is returned
unchanged, which is the correct behaviour for a genuine sentence boundary.
"""

from __future__ import annotations

import re
import unicodedata

#: Arabic diacritics (harakat) and the superscript alef: present in fully
#: vocalised text, absent from most ASR output, so they must not decide equality.
_DIACRITICS = re.compile(r"[\u064B-\u0652\u0670\u0640]")

#: Terminal punctuation in Arabic and Latin scripts. A chunk that ends with one
#: of these is a genuine boundary and should not be merged or de-duplicated
#: against the next chunk.
_SENTENCE_END = tuple(".!?؟۔:؛;…")

#: How many boundary words may be de-duplicated. 300 ms of overlap is normally
#: one or two words; the bound stops a repeated phrase from being eaten.
DEFAULT_MAX_OVERLAP_WORDS = 8


def _comparable(word: str) -> str:
    """Fold a word to the form used for overlap comparison.

    Strips Arabic diacritics, removes punctuation/ornamentation, normalises the
    Unicode form, and lowercases, so ``"اللَّه،"`` and ``"الله"`` compare equal.
    """
    stripped = _DIACRITICS.sub("", unicodedata.normalize("NFKC", word))
    stripped = "".join(ch for ch in stripped if ch.isalnum())
    return stripped.casefold()


def _words(text: str) -> list[str]:
    return text.split()


def looks_cut_mid_sentence(text: str) -> bool:
    """Whether ``text`` ends without terminal punctuation.

    Only a hint (ASR output is not punctuated reliably); used for metrics and
    tests, never to decide that text is wrong.
    """
    stripped = text.strip()
    if not stripped:
        return False
    return not stripped.endswith(_SENTENCE_END)


def overlap_word_count(
    previous: str,
    current: str,
    *,
    max_words: int = DEFAULT_MAX_OVERLAP_WORDS,
) -> int:
    """Length of the largest word run ending ``previous`` that starts ``current``.

    ``0`` when there is no overlap. Comparison ignores diacritics, punctuation
    and case (see :func:`_comparable`).
    """
    prev_words = _words(previous)
    curr_words = _words(current)
    limit = min(max_words, len(prev_words), len(curr_words))
    for size in range(limit, 0, -1):
        tail = [_comparable(w) for w in prev_words[-size:]]
        head = [_comparable(w) for w in curr_words[:size]]
        if tail and all(tail) and tail == head:
            return size
    return 0


def strip_duplicated_overlap(
    previous: str,
    current: str,
    *,
    max_words: int = DEFAULT_MAX_OVERLAP_WORDS,
) -> str:
    """Drop the words ``current`` repeats from the end of ``previous``.

    Returns ``current`` unchanged when there is no overlap, and ``""`` when the
    whole chunk was a repeat (the caller should then publish nothing rather than
    an empty caption).
    """
    size = overlap_word_count(previous, current, max_words=max_words)
    if size == 0:
        return current
    remaining = _words(current)[size:]
    return " ".join(remaining)


def tail(text: str, words: int = DEFAULT_MAX_OVERLAP_WORDS) -> str:
    """The last ``words`` words of ``text`` (what the next chunk may repeat)."""
    return " ".join(_words(text)[-words:])
