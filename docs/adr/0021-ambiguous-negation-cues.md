# ADR-0021 — Ambiguous Arabic negation cues are a MEDIUM warning, not a CRITICAL block

- **Status:** Accepted (2026-10-31)
- **Context:** `backend/bayaan_server/pipeline/negation.py` (all 376 lines),
  `backend/bayaan_server/pipeline/validators.py`, `backend/bayaan_server/domain/safety.py`
  (**unchanged by this decision**), `backend/bayaan_server/eval/golden.py`,
  `backend/tests/test_negation_languages.py`
- **Related:** §0 rule 2 (no requirement is removed before the exclusion is documented — this ADR is that
  document), §0 rule 8 (safe failure beats guessing), §67, §101, §166;
  `RULES_INVENTORY.md` §18.1 (`NEG-01…NEG-06`), `RULES_AUDIT.md` §10.2 (`F-26`);
  contract `remediation/00-requirements.md` §5 (`AC-R4-1…AC-R4-10`);
  reviews `remediation/review-R4.md` (§4 the ruling) and `remediation/review-R4-round2.md`
  (§4 the re-confirmation, §6 `F-R4-07`)
- **Supersedes nothing wholesale.** It qualifies `AC-R4-2`, withdraws one council recommendation
  (`RCR-01`), and replaces one behaviour (`NEG-03`). Each is named in Decision **D3-D4**.

> **This ADR records a decision that is already implemented and reviewed.** The three-way verdict, the
> two MEDIUM codes and the import-time catalogue/table parity shipped in the R4 implementation (`t23`)
> and its repair (`t40`); the ruling was given in `review-R4.md` §4 and re-confirmed in
> `review-R4-round2.md` §4, and the item passed review (`t41`). Nothing here re-opens it. The in-code
> reasoning lives in the `negation.py` module docstring (`:12-40`, `:129-182`) and is **referenced, not
> duplicated**.

---

## Problem 1 — the detector answered "affirmative" when it had no table

Until R4, `negation.py` held marker tables for **two** of the twelve configured targets (`en`, `it`)
and returned *not negated* for every other language. Combined with "the Arabic source contains a
negation particle", that made **any** negated sentence a guaranteed CRITICAL for the ten table-less
targets — a structural false positive, not a detection.

Measured before the change: **222 `negation_flip` events**, of which **193 (86.9 %)** were in the ten
uncovered languages, in a flat 18–20 band per language (`ur 20, id 20, fr 20, fa 20, bn 20, tr 19,
sw 19, ps 19, es 18, de 18`) against **14–15** for the two covered ones. That flat band is the signature
of a per-language table effect, not of translation quality (`RULES_AUDIT.md` §10.2).

## Problem 2 — ما and إلا are not reliably negation

Of the **34 distinct real source lines** behind those events, **17 carried an unambiguous cue**
(لا لم لن ليس ليست لست لسنا لستم غير بدون دون بلا), **15 carried only ما or إلا**, and 2 carried none.
`ما` is a relative pronoun in ordinary khutbah Arabic (`ما هي الصيغة الأفضل` — "what is the best
formulation"), an interrogative, and only sometimes the negative `ما النافية`; `إلا` is exceptive
(`لا إله إلا الله`). Treating "the target is affirmative" as evidence of a dropped negation in those
lines was **a guess dressed as a detection**.

## Problem 3 — the two directions have opposite costs, and only one of them is recoverable

| Direction | What happens | Cost |
|---|---|---|
| **False block** (the target's negation is expressed in a form the table does not know) | a correct line shows the §134 public fallback | a worshipper loses one line; **safe** |
| **False release** (an affirmative target contains a marker by coincidence, e.g. the Swahili possessive `la` in `jina la Mungu`) | the flip is **not** reported and the line broadcasts | a doctrinal inversion reaches the room; **unrecoverable** |

R4's repair closed a false-release (the `la` case, measured at 4 of 5 ordinary Swahili sentences —
`review-R4.md` §3.4) and left one known false-block class open (`F-R4-07`, Decision **D9**). The rule
this ADR adopts for future table work: **when a marker is both a negation and an ordinary word, exclude
it and pay a false block; never keep it and risk a false release.**

## Problem 4 — the decision had no durable record

The safety ruling existed only in a review document and a module docstring. The contract's review
recorded the missing ADR as condition **C2 — partial** (`review-R4-round2.md` §4.5). Under §0 rule 2 and
`R-002`, a deliberate exclusion must be documented as an exclusion decision. This ADR is that artefact.

---

## Decision

### D1 — The target verdict is three-way, not two

`target_negation()` returns **`negative`** (a marker of that language matched), **`affirmative`** (the
language has a table and no marker matched), or **`unsupported`** (no table for that language). A missing
table can no longer masquerade as an affirmative target. Twelve tables are present (`en it fr de es id
tr ur fa ps bn sw`); `NEGATION_BY_LANG` is the registry.

### D2 — The frozen mechanism

| Source side | Target side | Code emitted | Severity / weight | Consequence |
|---|---|---|---|---|
| strong cue | affirmative | `negation_flip` | **CRITICAL / 1.0** | **BLOCK** — the §134 fallback is shown, no audio |
| strong cue | negative | — | — | passes |
| **ambiguous-only cue** (ما / إلا) | affirmative | **`negation_source_ambiguous`** | **MEDIUM / 0.2** | **broadcasts**, warning counted and visible |
| any cue | **unsupported** | **`negation_language_unsupported`** | **MEDIUM / 0.2** | **broadcasts**, coverage gap counted and visible |
| none | any | — | — | nothing to say |

"Strong wins": a sentence containing both kinds of cue is classified by the strong one (`source_negation_strength`).
`negation_mismatch()` keeps its old signature and returns flips only, so no caller silently gains a new
block. `domain/safety.py` is untouched: the composite, the floors and the coverage factor are unchanged.

### D3 — The ruling, and what it replaces or qualifies

| Ruling | Disposition | Where it was recorded |
|---|---|---|
| **`NEG-03`** — an unknown language is reported as *not negated*, i.e. the absence of a table produces a CRITICAL | **REPLACED** by the three-way verdict (D1) | `RULES_INVENTORY.md` §18.1; `RULES_AUDIT.md` §10.2 |
| **`RCR-01`** (round-1 council recommendation: *keep the CRITICAL for the uncovered language and add a warning*) | **WITHDRAWN** in favour of the frozen `AC-R4-2` (MEDIUM) | `review-R4.md` §4.3 |
| **`AC-R4-2`** (an uncovered language is a MEDIUM, never a CRITICAL) | **QUALIFIED** — lawful **only because** a catalogue↔table parity assertion makes the case unreachable at runtime (D6) | contract §5.3 |
| §67's fail-quiet doctrine ("on doubt we stay quiet") | **IMPLEMENTED** — the module's docstring is now true of its code | `negation.py:6-10` |

**The ambiguous-cue demotion (ما / إلا: CRITICAL → MEDIUM) is RATIFIED.** Its reasons: §67/§101 reserve
CRITICAL for a *detected* inversion, and an ambiguous cue is not one; the module's doctrine is
fail-quiet; the measured cost of the alternative was 15 of 34 source lines behind the false blocks; the
MEDIUM is **not silence** (it is counted per code and reaches the operator reasons); and the change is
reversible in one line (D4).

### D4 — The one-line reversal, and its measured cost

Moving `ما|إلا` from `_AR_NEGATION_AMBIGUOUS` into `_AR_NEGATION_STRONG` in `pipeline/negation.py`
restores the stricter rule. **Measured cost of the safer alternative: 15 source lines × 10 target
languages return to blocking — approximately 150 `negation_flip` events per corpus of the size the pilot
produced**, on translations whose only sin was citing `ما` as a relative pronoun. Anyone who prefers the
safer exposure should take that trade deliberately, in a new ADR, not by editing a regex.

### D5 — The `R-002` documented-exclusion form

This ADR **is** the exclusion decision required by §0 rule 2 and `R-002`:

* **Requirement excluded:** CRITICAL treatment of a source whose only negation cue is ambiguous
  (`ما` / `إلا`), and CRITICAL treatment of an uncovered target language.
* **What is kept:** those lines are still *evaluated*; they still emit a registered, counted, visible
  warning; and a strong cue with an affirmative target still blocks in all twelve languages.
* **Why the exclusion is safe enough:** the excluded cases are not detections (§67), the exposure is
  measured and counted, and a golden case freezes the decision (D7).
* **Who may reverse it:** the operator, by a superseding ADR — not by a code change.

### D6 — Startup parity is a precondition of the MEDIUM-for-uncovered rule

A MEDIUM that nobody can see is a silent gap. `assert_catalogue_parity()` therefore runs **at import**
and raises `RuntimeError` unless every code in `domain.languages.TARGET_LANGUAGE_CODES` has a table (and
every table has a catalogue entry). A language added without a table fails to boot; the runtime MEDIUM
is then a tripwire that a shipped configuration should never see. This is what makes D3's qualification
of `AC-R4-2` honest.

### D7 — The decision is frozen by a golden case

`eval/golden.py` case **`negation-ambiguous-ma-only`** (source `ما ينبغي للمؤمن أن يترك الصلاة`,
category `negation_ambiguous`, expected decision **ALLOW**) fails if the ambiguity is ever re-promoted
to CRITICAL. The golden test compares expected to actual decision, so the freeze is executable rather
than documentary. **A change that turns this case into BLOCK is a change to this ADR and needs a
superseding ADR.**

### D8 — Review / expiry condition

This ADR is reviewed — and if necessary superseded — at whichever comes first:

1. **A `negation_source_ambiguous` line is observed to have contained a genuine negation** in a real
   run (the audit trail carries the code; the operator can report it). That is the falsifier, and it is
   the only observation that argues for D4's reversal.
2. **A target language gains a reliable disambiguator** for `ما` (e.g. a scored MT signal, or an Arabic
   parser), which would let the cue be classified instead of demoted.
3. **The next ADR sweep after 2027-04-30**, so the decision cannot become folklore by default.

### D9 — `F-R4-07` is open, in the safe direction, with a named regression set

The repair did **not** close the false-block class; it removed the dangerous one. Open (safe direction —
a correct line is refused, never a flip released):

| Language | Missed negative | Why |
|---|---|---|
| Turkish | `yapılmaz`, `gitmez`, `yapılmayacak` — zero-ending aorist/future | the suffix rule requires a personal ending, because a bare `-maz` matches the noun **`namaz`** (prayer) |
| Swahili | `hapana` (the word for "no"); `hairuhusiwi`, `sikufanya`, `hatuwezi` | the prefix rule allows no **subject concord** between prefix and tense, and `hapana` is not in the word list |
| Turkish | uppercase `DEĞİL` | `.lower()` is used where the docstring says "case-fold"; `İ`.lower() is `i` + U+0307 |

**The fix is not a simple suffix rule, and that is the point.** `namaz` (prayer), `kelime` (word) and
`yapmam` ("I must do" as a possessive) are ordinary Turkish words that end in a negative suffix; matching
the bare suffix would re-create the Swahili `la` defect in Turkish — the false-release direction, which
is the unrecoverable one. Any future fix must keep those three excluded and must run against the
**14-decoy regression set** recorded in `review-R4-round2.md` §3.4 (`habari`, `hatari`, `hawa`, `hapa`,
`haki`, `namaz`, `kelime`, `sema`, `yapmam`, Italian and French article `la`, `keinerlei`, Persian
`نور`, and a plain affirmative): every decoy must stay **affirmative**.

### D10 — Two contract corrections ratified with this ADR

Recorded here so the contract's next revision can be applied against an authoritative decision. **This
ADR does not edit the contract** (documentation-only artefact, single-file scope).

**Status when recorded (2026-10-31): neither correction is applied yet.** The contract still carries
**five** references to the non-existent R5 test file (`:153, 1549, 1681, 1715, 2236`) and **two**
occurrences of the stale `46 passed` (`:374`, `:2214`). Both were re-measured immediately before this
ADR was written.

| # | Correction | Evidence |
|---|---|---|
| **C-1** | **R5's test-file name is wrong.** `V-R5-1` and four companion references name `backend/tests/test_asr_confidence_honesty.py`, **which does not exist**; the real file is `backend/tests/test_honest_confidence.py`. The **five** references to re-point are `00-requirements.md:153, 1549, 1681, 1715, 2236` (measured: 5 matches; the old path is absent, the new path exists and collects **20** tests, so the criterion "≥ 12 passed" remains satisfiable). | grep of the contract + `pytest --collect-only` |
| **C-2** | **R1's `V-R1-2` expected count is stale.** It expects `46 passed` (`23 + 23`); the measured split is `test_control_panel.py` **23** + `test_control_panel_process.py` **25** = **48**, because R2's two backup tests landed in the **process** file, not in `test_control_panel.py`. **The durable form of the expectation must not be a bare total**: express it as `test_control_panel.py == 23` (frozen, R1's own file) and `test_control_panel_process.py ≥ 25` (R2's growth surface). Measured again on 2026-10-31: 23 + **27** = **50** — the process file has grown by two more tests since the correction was ratified, which is exactly why a fixed sum keeps going stale. | `pytest --collect-only` (both files) |

---

## Consequences

**Positive.**

* The single largest genuine block bucket is gone without weakening a real flip: **0 CRITICAL on the 340
  reconstructed pilot pairs** (the implementation's own replay, `t23`/`t40`; the reviews re-derived the
  12-language flip result and the decoy set, not the 340-pair replay), and a genuine flip still blocks
  in **12/12** languages (`review-R4-round2.md` §3.5, my own test).
* A coverage gap is now a *counted, visible warning* rather than a fabricated CRITICAL, and a language
  added without a table **fails at startup** instead of warning forever.
* The decision is reversible in one line and frozen by an executable test — the two properties that make
  a safety judgement reviewable rather than a matter of taste.
* The dangerous direction is closed and pinned by 14 decoys; `la`, `habari`, `hatari`, `namaz`, `kelime`
  and `yapmam` cannot silently return.

**Negative, accepted.**

* **A genuine `ما`-negation whose target drops the negation now broadcasts with a MEDIUM warning**
  instead of being blocked. That is the deliberate exclusion (D5), and it is the reason D8's first
  review trigger exists.
* **Turkish and Swahili still false-block** on the forms named in D9. The operator will occasionally see
  the §134 fallback on a correct line in those languages; the operator guide should say so.
* The MEDIUM-for-uncovered rule is safe only while D6 holds. If the parity assertion is ever removed,
  the uncovered case silently returns — and with a *weaker* outcome than before.

**What this ADR does not do.** It does not touch `domain/safety.py`, any severity, weight or floor
(`negation_flip` remains CRITICAL / 1.0); it does not change the number-checking gap in
`pipeline/numbers.py` (`F-R4-04`, declared there as `NUMBER_CHECKED_LANGUAGES = {ar, en, it}`); and it
does not edit the frozen contract — D10 records the corrections for the contract's next revision.

---

## References

* `backend/bayaan_server/pipeline/negation.py` — the module docstring (`:12-40`, `:129-182`) carries the
  in-code reasoning this ADR records; the tables and the parity helpers live there.
* `backend/bayaan_server/pipeline/validators.py` — `_SEVERITY` / `_RISK_WEIGHT` registrations for the two
  MEDIUM codes (`:19-53`); `check_negation` routing (`:70-82`).
* `backend/bayaan_server/eval/golden.py` — the freeze case `negation-ambiguous-ma-only` (`:167-182`).
* `backend/tests/test_negation_languages.py` — 112 tests: per-language tables, flips, affix cases, the
  decoy set, multi-word cases and the parity tests.
* `docs/remediation/review-R4.md` §3–§4 — the round-1 evidence and the ruling.
* `docs/remediation/review-R4-round2.md` §3–§4, §6 — the re-confirmation, the decoy results and
  `F-R4-07`.
* `docs/rules/RULES_INVENTORY.md` §18.1 (`NEG-01…NEG-06`); `docs/rules/RULES_AUDIT.md` §10.2 (`F-26`);
  `docs/BAYAAN_MASTER_SPEC.md` §67, §101, §166.
