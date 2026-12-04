# ADR-0022 — Verification profile `general_speech_without_mt_score` requires **2** active signals instead of 3, and expires the day an adapter reports a real translation confidence

**Status:** accepted (operator decision A-03 = RCR-03a + RCR-03b, atomic) · **Date:** 2026-11-01
**Number it sets:** `min_active_signals = 2` for the profile `general_speech_without_mt_score`; the profile `full_verification` keeps **3**.
**Expiry condition:** this ADR dies — the profile is removed and the number returns to 3 everywhere — **the day any translation or ASR adapter reports a real, measured confidence** on the configured route. That is the condition, not a date. It is recorded in the code (`docs` reference in `safety.py`), in the operator's health surface (`/api/v1/diagnostics/system-summary` → `verification_profile.expires_when`), and here.

---

## 1. The measurement that forced it (live, 2026-10-31)

A real 40-second slice of a published khutbah through the running server, cloud ASR
(`openai/gpt-4o-mini-transcribe`) and cloud MT:

| Observation | Value |
|---|---|
| utterances recognised | **5**, all correct Arabic |
| caption targets | **10** |
| broadcast | **6** |
| refused | **4** |
| audit reason on the refusals | `negation_source_ambiguous \| overall_confidence below 0.75 \| asr_score_unavailable` |
| `asr_provenance` / `asr_scored` | `unknown` / **0** on all 5 segments |
| caption latency | p50 **802.8 ms**, p95 **1817.9 ms** |

**Root cause, measured in the gate (not inferred):** the OpenAI-compatible ASR and MT APIs declare **no
confidence**. With no ASR score and no MT score the composite reduces to `validation × coverage`, and
coverage is measured over *all four enabled signals* — so a line whose validator risk is 0.2
(`validation_score = 0.8`) tops out at **0.7400 < 0.75** and is refused. The signal-count rule could not
help either: it was skipped entirely whenever `translation_confidence is None`
(`safety.py`, the `and breakdown.translation_confidence is not None` guard), which is exactly the
score-less case. **The D-5 rule was unsatisfiable for this provider**, and the only ways to satisfy it
were to fabricate a score (removed by R5) or to run an aligned prepared sermon (no session has one:
all 112 historical sessions carry `sermon_version_id NULL`).

## 2. The decision

Two things change, and only two:

1. **An enumerated profile sets the required number.** `general_speech_without_mt_score` requires **2**
   active signals; `full_verification` requires **3** (unchanged). The pair is bound by a
   `model_validator` in `config.SafetySettings`, so an environment variable cannot set the number
   alone — `BAYAAN_SAFETY__MIN_ACTIVE_SIGNALS=2` is **refused** with a message naming this ADR, and
   selecting the profile by name *carries* its number.
2. **For that profile, coverage is measured over the required set.** "All the verification this
   deployment requires" is two signals, not four, because the aligner and MT score do not exist here.
   The FULL profile keeps the pre-A-03 denominator exactly.

**Nothing else moves.** `coverage_factor_floor` (0.85), the four signal weights (0.25/0.25/0.35/0.15),
`overall_min_confidence` (0.75), `asr_min_confidence` (0.60), the validation floor, and the
approved-text exemption are all untouched. The change is *which set of signals counts as full
coverage* and *which profile is in force*.

## 3. Measured effect on the same input

| Input (`asr=None, asr_ran=True, mt=None, alignment=None`) | `full_verification` | `general_speech_without_mt_score` |
|---|---|---|
| validation 1.0 (clean line) | 0.9250 → **ALLOW** | 1.0000 → **ALLOW** |
| validation 0.8 (validator MEDIUM, e.g. `negation_source_ambiguous`) | 0.7400 → **FALLBACK** | 0.8000 → **ALLOW** |
| validation 0.7 (validator warning) | 0.6475 → **FALLBACK** | 0.7000 → **FALLBACK** |
| validation 0.5 (validator critical) | **BLOCK** | **BLOCK** |

**The profile does not make a bad line pass**: at 0.7 it still refuses, and a validator BLOCK is a BLOCK
in both profiles. What it stops is the *systematic* refusal of lines the validator judged only mildly
risky, which is the whole of the measured failure (4 of 10).

## 4. Why this is safe to ship (and what makes it survivable)

* **The validator still decides.** A critical/high-risk validator outcome is a BLOCK before any profile
  is consulted; the profile only relaxes *how much machine corroboration* a mildly-warned line needs.
* **R5's honesty work stands.** No score is fabricated: `asr_confidence` stays `None`, `asr_scored=0`
  is stored, and the refusal reason still says `asr_score_unavailable` when the gate refuses.
* **A hallucinating model is still refused.** The letter guard (`asr_quality.contains_arabic` +
  `assess_text` → `not_arabic`) rejects a transcript with no Arabic letter regardless of profile. That
  is why a provider that returned `but.` for Arabic (ADR-0022's sibling finding, `r2-19` §11.9) cannot
  reach the room.
* **It is enumerable and auditable.** Two named profiles, a table in code, a stamp in the audit row
  (`verification_profile:<name>`), and this ADR.

## 5. Consequences, stated honestly

1. **A warned line can now broadcast with two signals instead of three.** That is the decision, and its
   cost is real: on a deployment with a score-less provider, a validator-warned line is corroborated by
   *one* engine (the validator) plus the fact that ASR and MT ran. The council accepted this because the
   alternative is refusing the entire sermon.
2. **The expiry condition is the real fix.** When an adapter returns a translation/ASR confidence, the
   full profile becomes satisfiable again and this ADR must be retired — not extended.
3. **The audit row is the operator's proof.** Every refusal under the profile carries
   `verification_profile:general_speech_without_mt_score`, and `/diagnostics/system-summary` reports the
   active name, the number, whether coverage is measured over the required set, and this expiry
   sentence.
4. **Preflight surfacing is one line away.** `api/routes/preflight.py` / `audio/preflight.py` are
   outside this change's scope, so the profile is served from the diagnostics summary (the same
   settings object). Adding it as a `PreflightComponent` is the follow-up for those files' owner.

## 6. Alternatives considered and refused

| Alternative | Why refused |
|---|---|
| Set `MIN_ACTIVE_SIGNALS=2` in `.env` | Ruled inadmissible by the operator: it lowers a safety requirement with no auditable decision. The number must come from the profile (this ADR). |
| Fabricate an ASR/MT confidence | R5 removed exactly that; it is the defect, not the fix. |
| Lower `overall_min_confidence` | A threshold change, wider than the failure: it would relax every line, including the clean ones. |
| Require an aligned prepared sermon for every session | True for a rehearsed khutbah, false for the pilot (112/112 sessions have no sermon version) and impossible for a guest khatib. |
| Do nothing until an adapter reports confidence | The measured consequence is a room that shows the fallback on 40 % of its lines on a working Friday. |

---

*This ADR is the audit record for a number an environment variable is no longer allowed to set. The
number is 2, the profile is `general_speech_without_mt_score`, and it expires when an adapter reports a
real translation confidence.*

---

## 7. A-03b — the review's five loose ends, closed (2026-11-01)

The A-03 review (`docs/remediation/review-A03.md`) passed the profile and named five holes.
Each is closed here, in the item's own words: **the stricter option wherever a choice could
admit more**.

### 7.1 `MIN_ACTIVE_SIGNALS=0` can no longer disable the rule under a profile (F-A03-03)

**Decision: refuse it.** `0` is now legal **only under `full_verification`** — where it is a
deliberate, visible "run with D-5 off" for a deployment that has already chosen maximum
verification — and is **refused with a message naming this ADR** under any named profile.
The reason is the profile's purpose: it exists to *replace* the requirement with an audited
smaller one, not to delete it, and a single environment variable must not delete the rule
that the profile was audited for. Both directions are tested
(`test_zero_is_refused_under_a_named_profile`), including the environment path.

### 7.2 The expiry is self-enforcing (F-A03-04)

The preflight now carries a `verification_profile` component:

| condition | status | why |
|---|---|---|
| a named profile is selected **and** the translation adapter reports a real confidence | **FAIL**, naming this ADR ("ADR-0022 has EXPIRED … retire it") | the premise is gone; the relaxation must not survive silently |
| `full_verification` is selected **and** the adapter cannot report a score | **WARN**, naming this ADR | the D-5 rule is unreachable on that deployment — the failure measured on 2026-10-31 — so it must be loud *before* Go-LIVE |
| otherwise | OK | states the profile, its number and whether the adapter reports |

Which adapters report today is an explicit table in `audio/preflight.py`
(`_TRANSLATION_SCORE_ADAPTERS`): `mock`/`mock-failing` report; `libre`, `ollama`,
`ollama_cloud` and **`openrouter`** (ADR-0024) do not (`ollama_cloud.py:204-212` says so in the code); **an unknown adapter is
treated as not reporting** (it can never manufacture a FAIL). A new adapter that reports a
score must be added there — and then this ADR is retired. The unit tests prove the FAIL fires
on a simulated reporting adapter and does not fire on the shipped ones.

### 7.3 The silent revert is loud (F-A03-05)

A deployment that omits the `.env` line gets `full_verification` from the code default, which
on a score-less provider recreates the every-line-refused failure. That combination is now the
**WARN** in §7.2 — visible in the same report that gates Go-LIVE, before the khutbah rather
than during it.

### 7.4 The stamp appears in a real decision (F-A03-01) — the drill, quoted

Executed through the real route (`POST /api/v1/sessions/{id}/transcript` → live pipeline →
validator → gate → `_blocked_caption` → `audit_log`) against a throwaway database, with
present scores chosen so that **both** profiles refuse and only the reason differs:

```
BEFORE (full_verification), new audit row:
  action = SAFETY_BLOCK
  reason = "insufficient verification signals: 2 of 3 required|asr_score_unavailable"

AFTER  (general_speech_without_mt_score), new audit row:
  action = SAFETY_BLOCK
  reason = "overall_confidence below 0.75|verification_profile:general_speech_without_mt_score|asr_score_unavailable"
```

The drill is pinned as a regression test (`test_a_real_decision_writes_the_stamp_into_the_audit_row`),
so a future refactor that drops the stamp fails a test rather than an investigation. The
production store carried **zero** such rows before this (no refusal had yet happened under a
profile); after the operator's next profile-refused line it will carry one.

### 7.5 The stamp is symmetric (F-A03-02)

Before A-03b the *count* branch stamped `verification_profile:full_verification` even when no
profile exception existed, while the *floor* branch stamped only under a named profile. Both
branches now use one rule: **the token marks a profile exception**, so it appears only when a
named profile is in force. Tested in both directions and visible in §7.4's two rows (the full
profile's refusal carries no token at all).

### 7.6 The five findings, each closed or deferred — none dropped

| Finding | Severity | Status |
|---|---|---|
| **F-A03-03** zero disables D-5 under any profile | medium | **CLOSED** — refused under a named profile, still legal under FULL (§7.1) |
| **F-A03-04** expiry not self-enforcing | medium | **CLOSED** — preflight FAIL + capability table + simulation test (§7.2) |
| **F-A03-05** silent revert to three signals | low | **CLOSED** — preflight WARN naming this ADR (§7.3) |
| **F-A03-01** stamp never exercised in production | low | **CLOSED** — drill executed, rows quoted, regression test (§7.4) |
| **F-A03-02** stamp asymmetric between branches | low | **CLOSED** — one rule, both branches, tested (§7.5) |

**Nothing in this section moves a weight, a floor or a threshold.** `overall_min_confidence`
0.75, `coverage_factor_floor` 0.85, `asr_min_confidence` 0.60, `translation_min_confidence` 0.70
and the four weights are unchanged, and the zero-refusal *narrows* what the gate admits rather
than widening it.
