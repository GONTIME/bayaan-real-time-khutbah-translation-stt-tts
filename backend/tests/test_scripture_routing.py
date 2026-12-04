"""Scripture verification + translation routing tests (§76, §78, §86, §206).

Quran is NEVER machine-translated: with no approved reference it is BLOCKED.
Hadith falls back to a general (non-attributed) translation when unverified.
Only VERIFIED / VERIFIED_NEAR carry an approved reference (§0 rule 8).
"""

from __future__ import annotations

from bayaan_server.config import ScriptureSettings
from bayaan_server.domain.enums import VerificationLevel
from bayaan_server.sermon.scripture import ScriptureMatcher, ScriptureReference
from bayaan_server.pipeline.translation_router import TranslationRouter


AYAH = "ان مع العسر يسرا"


def _ref(key="94:6", arabic=AYAH, translations=None):
    return ScriptureReference(
        key=key,
        normalized_arabic=arabic,
        kind="QURAN",
        translations=translations or {"en": "with hardship comes ease", "it": "con la difficolta viene la facilita"},
        approved=True,
    )


class _MT:
    async def translate(self, text, source, target):
        class R:
            pass
        r = R()
        r.text = f"[MT:{target}] {text}"
        return r


def _matcher(refs=None):
    return ScriptureMatcher(ScriptureSettings(), refs if refs is not None else [_ref()])


def test_exact_match_is_verified() -> None:
    match = _matcher().detect(AYAH)
    assert match.level is VerificationLevel.VERIFIED
    assert match.verified
    assert match.reference is not None
    assert match.approved_translation("en") == "with hardship comes ease"


def test_quran_decoration_does_not_break_an_exact_match() -> None:
    """§65 marks Quran with ornate parentheses; the store keeps the verse
    verbatim (§42.2), so a decorated live line must still verify."""
    decorated = f"\ufd3f{AYAH}\ufd3e"
    match = _matcher().detect(decorated)
    assert match.level is VerificationLevel.VERIFIED
    assert match.score == 1.0
    assert match.reference is not None
    assert match.reference.key == "94:6"


def test_decoration_is_not_confused_with_content() -> None:
    """Stripping the marker must not make unrelated text match."""
    match = _matcher().detect("\ufd3f\ufd3e كلام عام لا علاقة له بالاية")
    assert not match.verified
    assert match.reference is None


def test_near_match_is_verified_near() -> None:
    # One extra word: below exact, above near threshold (0.85).
    match = _matcher().detect(AYAH + " حقا")
    assert match.level in (VerificationLevel.VERIFIED_NEAR, VerificationLevel.MANUAL_REVIEW_REQUIRED)


def test_weak_match_never_claims_a_reference() -> None:
    match = _matcher().detect("كلام عام لا علاقة له بالاية")
    assert not match.verified
    assert match.reference is None


def test_empty_store_means_every_hit_is_unknown() -> None:
    # No curated dataset -> UNKNOWN -> nothing may be cited (§0 rule 8).
    match = _matcher([]).detect(AYAH)
    assert match.level is VerificationLevel.UNKNOWN
    assert not match.verified


async def test_quran_without_reference_is_blocked() -> None:
    router = TranslationRouter(_matcher([]), ScriptureSettings())
    decision = await router.route_quran(AYAH, "en")
    assert decision.blocked
    assert decision.text == ""
    assert decision.content_type.value == "QURAN"


async def test_quran_with_reference_uses_approved_translation() -> None:
    router = TranslationRouter(_matcher(), ScriptureSettings())
    decision = await router.route_quran(AYAH, "en")
    assert not decision.blocked
    assert decision.text == "with hardship comes ease"
    assert decision.approved_reference == "94:6"


async def test_hadith_unverified_falls_back_to_general_mt() -> None:
    # §86: hadith with no approved reference -> general translation, no claim.
    router = TranslationRouter(_matcher([]), ScriptureSettings())
    decision = await router.route_hadith("قال رسول الله انما الاعمال بالنيات", "en", _MT())
    assert not decision.blocked
    assert decision.route == "hadith_general_mt"
    assert decision.approved_reference is None
    assert decision.text.startswith("[MT:en]")


async def test_hadith_strict_policy_blocks_without_reference() -> None:
    router = TranslationRouter(
        _matcher([]),
        ScriptureSettings(hadith_fallback_general=False),
    )
    decision = await router.route_hadith("قال رسول الله شيئا", "en", _MT())
    assert decision.blocked


# --- §206 containment: unmarked recitation and PARTIAL recitation -------------

#: A long, ayah-like line so a fragment of it is still substantial.
LONG_AYAH = (
    "ان مع العسر يسرا فان مع العسر يسرا واعلموا ان الله مع الصابرين "
    "وانه هو السميع العليم"
)


def _long_matcher(settings: ScriptureSettings | None = None) -> ScriptureMatcher:
    return ScriptureMatcher(
        settings or ScriptureSettings(),
        [_ref("94:6", LONG_AYAH)],
    )


def test_fragment_of_an_ayah_is_partial_and_never_verified() -> None:
    """A recited *part* of an ayah: recognised, but no citation may be claimed."""
    fragment = " ".join(LONG_AYAH.split()[:6])
    match = _long_matcher().detect_partial(fragment)
    assert match.partial is True
    assert match.direction == "fragment"
    assert not match.verified
    assert match.reference is not None and match.reference.key == "94:6"
    # §0 rule 8: the approved translation of the WHOLE ayah must not be broadcast.
    assert match.approved_translation("en") is None


def test_detect_flags_a_fragment_instead_of_falling_through() -> None:
    """detect() itself must catch the fragment (it is the pipeline's entry)."""
    fragment = " ".join(LONG_AYAH.split()[:6])
    match = _long_matcher().detect(fragment)
    assert match.partial is True
    assert match.direction == "fragment"
    assert not match.verified


def test_line_quoting_a_whole_ayah_is_partial_not_verified() -> None:
    """A line that MIXES ordinary speech with a complete ayah is held back.

    (A line that is *mostly* the ayah stays VERIFIED_NEAR and shows the approved
    translation - §76. This is the mixed case, where the surrounding speech is
    substantial, so the ayah's approved text would not be what was said.)
    """
    line = (
        "وقال الله سبحانه وتعالى في كتابه الكريم العزيز " + LONG_AYAH
        + " فافهموا ذلك واعملوا به رحمكم الله ان الله يحب الصالحين"
    )
    match = _long_matcher().detect(line)
    assert match.partial is True
    assert match.direction == "line_contains_ayah"
    assert not match.verified
    assert match.reference is not None and match.reference.key == "94:6"


def test_short_common_phrase_is_not_treated_as_scripture() -> None:
    """'الحمد لله' occurs inside many ayat - ordinary speech must not be held."""
    matcher = ScriptureMatcher(
        ScriptureSettings(), [_ref("1:2", "الحمد لله رب العالمين")]
    )
    match = matcher.detect_partial("الحمد لله")
    assert match.partial is False
    assert match.level is VerificationLevel.UNKNOWN


def test_partial_detection_respects_the_config_switch() -> None:
    fragment = " ".join(LONG_AYAH.split()[:6])
    matcher = _long_matcher(ScriptureSettings(partial_match_enabled=False))
    assert matcher.detect_partial(fragment).reference is None
    assert matcher.detect(fragment).partial is False


def test_unrelated_speech_stays_unknown_with_the_index() -> None:
    """The index must not turn ordinary speech into scripture."""
    match = _long_matcher().detect("اليوم نتحدث عن الصبر واثره في حياة المسلم")
    assert not match.verified
    assert match.reference is None
    assert match.partial is False


def test_index_answers_scale_without_scanning_the_store() -> None:
    """§149: 2,000 references must not be compared one by one per line."""
    import time

    references = [
        _ref(
            f"{surah}:1",
            " ".join([f"كلمة{surah}"] * 8),
            translations={"en": f"verse {surah}"},
        )
        for surah in range(1, 2001)
    ]
    matcher = ScriptureMatcher(ScriptureSettings(), references)
    assert matcher.store_size == 2000
    started = time.perf_counter()
    for _ in range(50):
        match = matcher.detect("نص لا علاقة له بالقران الكريم اصلا ولا يشبهه")
    elapsed = (time.perf_counter() - started) / 50
    assert not match.verified
    # Bounded work: unrelated text finds no candidates, so it cannot cost the
    # ~2.6 s full scan the old implementation paid over 6,236 ayat.
    assert elapsed < 0.05, f"detect() took {elapsed * 1000:.1f} ms per line"
