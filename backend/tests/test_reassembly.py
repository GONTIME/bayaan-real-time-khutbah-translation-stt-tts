"""D-1 (Phase 0): cross-chunk reassembly of capped utterances.

When the VAD cap cuts continuous speech, the next transcript repeats the words
at the boundary. These tests pin the pure de-duplication rules.
"""

from __future__ import annotations

from bayaan_server.pipeline.reassembler import (
    looks_cut_mid_sentence,
    overlap_word_count,
    strip_duplicated_overlap,
    tail,
)


def test_overlap_word_count_finds_the_repeated_run() -> None:
    previous = "إن الله يأمر بالعدل"
    current = "بالعدل والإحسان وإيتاء ذي القربى"
    assert overlap_word_count(previous, current) == 1


def test_overlap_word_count_handles_multiple_words() -> None:
    previous = "قال رسول الله صلى الله عليه وسلم"
    current = "صلى الله عليه وسلم إنما الأعمال بالنيات"
    # "صلى الله عليه وسلم" is four words.
    assert overlap_word_count(previous, current) == 4


def test_overlap_ignores_diacritics_and_punctuation() -> None:
    previous = "الحمد لله،"
    current = "الحمدُ لِلهِ رب العالمين"
    # The first two words repeat once diacritics/punctuation are folded.
    assert overlap_word_count(previous, current) == 2


def test_strip_duplicated_overlap_removes_the_repeat() -> None:
    previous = "وما أرسلناك إلا رحمة"
    current = "رحمة للعالمين"
    assert strip_duplicated_overlap(previous, current) == "للعالمين"


def test_strip_duplicated_overlap_leaves_a_clean_boundary_alone() -> None:
    previous = "ثم قال بعد ذلك"
    current = "والصلاة والسلام على نبينا"
    assert strip_duplicated_overlap(previous, current) == current


def test_strip_duplicated_overlap_returns_empty_for_a_pure_repeat() -> None:
    previous = "سبحان الله وبحمده"
    current = "سبحان الله وبحمده"
    assert strip_duplicated_overlap(previous, current) == ""


def test_overlap_is_bounded_so_a_repeated_phrase_is_not_eaten() -> None:
    previous = "الله الله الله الله الله الله الله الله الله الله"
    current = "الله الله الله الله الله الله الله الله الله الله زاد"
    # The default bound is 8 words, so at most 8 are removed.
    assert overlap_word_count(previous, current) == 8
    assert strip_duplicated_overlap(previous, current) == "الله الله زاد"


def test_tail_returns_the_last_words() -> None:
    assert tail("a b c d e", words=3) == "c d e"
    assert tail("one", words=5) == "one"


def test_looks_cut_mid_sentence() -> None:
    assert looks_cut_mid_sentence("وقال إن الله") is True
    assert looks_cut_mid_sentence("وقال إن الله.") is False
    assert looks_cut_mid_sentence("and then he said؟") is False
    assert looks_cut_mid_sentence("") is False
