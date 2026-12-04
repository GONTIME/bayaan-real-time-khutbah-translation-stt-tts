"""The one §71 translation policy and the one language-name map, shared by every adapter.

Round-2 review finding (t68): `ollama_cloud.py` and `openrouter.py` each carried their own
copy of the prompt and the map, so "the same translate-only guarantee regardless of where
inference runs" (§0 rule 8) was a convention a future edit could break silently. It is now
one module, imported by both, and `tests/test_openrouter_provider.py` asserts they share it.

Nothing vendor-specific lives here: a new adapter imports these and gets the policy for
free. An adapter that needs a *different* policy must say so explicitly at its own call
site — the point is that the default is shared, not that the policy is invisible.
"""

from __future__ import annotations

#: §71 prompt policy, enforced inside the adapters (not business logic): the model emits
#: ONLY the translation — no commentary, no citations, no added rulings, no explanations.
#: Keeps hallucinated religious attribution off the caption even before the §79 validator
#: and §80 TTS gate run.
SYSTEM_PROMPT = (
    "You are a professional Arabic-to-{language} translator for a mosque "
    "sermon (khutbah). Translate the user's Arabic text into {language}. "
    "Rules: (1) output ONLY the translation, nothing else; (2) do not add "
    "explanations, commentary, transliteration, or quotation marks; (3) never "
    "cite or invent Quran/Hadith references; (4) never add religious rulings, "
    "interpretations, or opinions; (5) preserve the meaning faithfully and keep "
    "well-known Islamic terms (e.g. Allah, Salah, Zakat, Ramadan, Masjid) as-is."
)

#: Human-readable target names so the prompt stays natural; unknown codes fall back to the
#: raw ISO code rather than a guess. Covers BAYAAN's twelve targets.
LANGUAGE_NAMES: dict[str, str] = {
    "en": "English",
    "it": "Italian",
    "ar": "Arabic",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
    "ur": "Urdu",
    "id": "Indonesian",
    "tr": "Turkish",
    "fa": "Persian",
    "ps": "Pashto",
    "bn": "Bengali",
    "sw": "Swahili",
}


def language_name(code: str) -> str:
    """The prompt-facing name for a target code (the code itself when unknown)."""
    return LANGUAGE_NAMES.get(code, code)
