# ADR-0019 — Scripture detection must not depend on ornate brackets

- **Status:** Accepted (2026-10-25)
- **Context:** `pipeline/classifier.py`, `pipeline/live_pipeline.py`,
  `sermon/scripture.py`, `config.py` (`ScriptureSettings`)
- **Related:** §0 rule 5 (no weaker path), §0 rule 8 (never claim what we cannot
  verify), §65, §76, §78, §79, §134, §149, §166–168, §185, §206, ADR-0010,
  ADR-0011

## Problem 1 — unmarked Quran reached machine translation

`RuleContentDetector` is the only thing that decides whether a live line is
QURAN, and it recognises Quran **only** by the ornate brackets `﴾ ﴿` (§65) plus a
few explicit hadith markers. Those brackets are a *transcription* convention:
a speaker never says them and an ASR backend never emits them. The consequence
in `_caption_for_language` was that the scripture store was consulted only for
lines the detector had already marked QURAN:

- a plainly recited ayah was classified GENERAL and went to **general machine
  translation** — precisely what §206 forbids;
- the 6,236 approved references (with their per-language translations) were
  effectively unreachable in real operation, so worshippers saw machine text for
  Quran instead of the approved text the store already held.

## Problem 2 — a recited *part* of an ayah was not recognised

`ScriptureMatcher.detect` compared the line against the whole store with
`difflib.SequenceMatcher`. A fragment of an ayah scores roughly
`len(fragment)/len(ayah)`, so it fell below `review_threshold` and returned
UNKNOWN: no reference, no hold reason, and (per Problem 1) often an MT.

## Problem 3 — the matching cost was unbounded

Measured on the pilot store (6,236 approved ayat):

| Path | Cost |
|---|---|
| fuzzy scan of one partial line | **~2.6 s per language** |
| re-reading the approved store per line per language | **~50 ms × N languages** |

A 12-language room therefore paid seconds of pure CPU per Quran line, and the
store reload ran on the caption path.

## Decision

1. **The store is authoritative for every line.** After the cheap §65 rule
   detector returns GENERAL, the pipeline consults the approved store *before*
   any machine translation (`_general_scripture_decision`). A verified ayah
   broadcasts its approved translation per language (§78); a verified ayah with
   no approved translation for that language is held back (§134), never MT'd.
2. **Containment is a partial match, never a citation.** `ScriptureIndex` adds
   whole-word containment in both directions:
   - `fragment` — the line is part of an approved ayah;
   - `line_contains_ayah` — a complete ayah sits inside a longer line of speech.

   Both return `partial=True` with a reference but **never** `verified`, so no
   approved translation is presented as if it were what the speaker said (§0
   rule 8). The line is held back as the §134 public fallback and the operator
   sees the reason (`quran_partial_unverified` / `quran_quoted_ayah_unverified`)
   with the matched key (§168). An opt-in
   (`scripture.partial_show_containing_reference`, default **off**) can show the
   containing ayah's approved translation for a fragment; it stays off because
   it adds words the imam did not recite.
3. **Short phrases are not scripture.** A fragment must be substantial
   (`partial_min_words` 5, `partial_min_chars` 20) before it counts, because
   phrases like "الحمد لله" occur inside many ayat — holding ordinary speech back
   as unverified Quran would be worse than useless.
4. **Bounded, cached matching (§149).** `ScriptureIndex` provides an O(1) exact
   map plus a 3-word-gram index; the fuzzy tier compares only candidates sharing
   a 3-word span, and the matcher is cached in the pipeline. Governance writes
   (upsert/approve/approve_all) bump a store version so an approval is visible on
   the very next line; the TTL (`index_ttl_seconds`, default 30 s) is the
   backstop.

Measured after the change: exact match **0.59 ms**, unrelated text finds no
candidates (no scan), containment lookup **~0.02 ms**, and the per-line store
reload is gone.

## Consequences

- Quran can no longer be machine-translated by an unmarked recitation, and the
  seeded approved translations are actually reachable — the reason the store
  exists.
- More lines are held back than before (fragments, mixed lines). That is the
  intended direction: the room shows "Translation unavailable" instead of text
  the imam did not say, and the operator can see exactly why.
- The safety gate, thresholds and §134 fallback are unchanged; nothing here
  loosens a rule. `partial_match_enabled=false` restores the old (unsafe)
  behaviour for a deployment that wants it, and is documented as such.
- Seeding every target language (see HOW_TO_RUN §5c) is what makes an approved
  ayah broadcast in all languages instead of the fallback.
