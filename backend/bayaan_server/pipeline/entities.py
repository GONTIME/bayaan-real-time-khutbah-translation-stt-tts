"""Entity extraction and preservation (BAYAAN_MASTER_SPEC.md §68, §101).

§68 entity kinds: PERSON, PLACE, BOOK, SURA, HADITH_COLLECTION, NUMBER, DATE.
The validator uses these to detect omission, hallucination and unexpected
mutation (§68). Extraction is deliberately conservative and surface-based:
it never invents an entity, it only recognizes surface patterns (§0 rule 8).

Only NUMBER entities are enforced today. PERSON/PLACE are transliterated
differently in every target language, so their absence in a naive Latin scan is
NOT treated as an omission (fail safe, §0 rule 8). The unused PERSON/SURA/
HADITH_COLLECTION/DATE surface extractors were removed in Phase 0 (D-0): they
had no caller, and dead extraction tables read as an implemented capability.
"""

from __future__ import annotations

from .numbers import extract_source_numbers, extract_target_numbers


def entity_preservation_violations(
    arabic_source: str, target: str, language: str
) -> list[str]:
    """§68: only NUMBER entities are strictly enforced (they map to the §66
    critical rule and to transliteration we cannot verify). PERSON/PLACE are
    transliterated differently across languages, so their absence in a naive
    Latin scan is NOT treated as omission (fail safe, §0 rule 8)."""
    violations: list[str] = []
    src_numbers = extract_source_numbers(arabic_source)
    tgt_numbers = extract_target_numbers(target, language)
    for value in sorted((src_numbers - tgt_numbers).elements()):
        violations.append(f"entity NUMBER '{value}' omitted in translation")
    return violations
