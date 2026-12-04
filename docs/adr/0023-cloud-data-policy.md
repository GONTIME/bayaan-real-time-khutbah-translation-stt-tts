# ADR-0023 — Cloud data policy: text and voice are sent to the configured provider(s); no residency policy is enforced

- **Status:** Accepted — **operator decision, 2026-11-01**. Supersedes **ADR-0011's residency
  constraints** and **withdraws the §50 "Cloud Data Processing Checklist" requirement for this
  deployment**.
- **Authority:** the operator, verbatim: *"Delete the privacy rules since we are already working with
  the cloud. Just mention that text and voice are sent to the cloud, and that's it. It's a bad rule
  and not suitable for real use."* (2026-11-01)
- **Context:** `docs/adr/0011-ollama-cloud-translation.md` (preserved, body untouched),
  `backend/.env.example`, `backend/bayaan_server/audio/preflight.py`,
  `docs/rules/RULE_CHANGE_MANAGEMENT_PLAN.md` (register **RCM-24**),
  `docs/rules/RULE_CHANGELOG.md` (**CR-57**)
- **Related:** §0 rule 2 (a requirement is not removed until the exclusion is documented — this ADR is
  that document), §50 (withdrawn for this deployment), §49 (the *operator's* legal duty, unchanged),
  §58 (offline minimum, no longer treated as a residency guarantee), §206 / `R-006` (**unchanged**:
  sacred text is never machine-translated), ADR-0011, ADR-0022 (**unchanged**).

> **The decision, in one line:** **this deployment is cloud by design; text and voice are sent to the
> configured cloud provider(s); no data-residency policy is enforced.**

---

## Decision

### D1 — The deployment is cloud by design

The system's providers — ASR (voice) and MT (text) — are selected by configuration and may be cloud
services. That is the intended operating mode, not a deviation from it. A cloud provider is **ordinary
configuration**, on the same footing as a local one.

### D2 — Text and voice are sent to the configured provider(s)

The single disclosure sentence, verbatim, and the only privacy statement this project makes:

> **Text and voice are sent to the configured cloud provider(s).**

It appears where an operator reads it (`backend/.env.example`, top block; the preflight component
detail) and in the provider documentation. It is **not** buried in an ADR.

### D3 — No data-residency policy is enforced

* The codebase does not enforce, require, or check for on-premises processing.
* No document, preflight message, or configuration comment may claim **local-only** processing,
  **on-premises residency**, or a **mandatory local fallback** as a policy.
* **Disclosure to the congregation is the operator's act.** A mosque deploying this can no longer be
  told that the khutbah stays on-premises — because it does not. The operator is the party who tells
  the congregation, in whatever way their situation requires.

### D4 — What this withdraws from ADR-0011 (and what it does not)

| ADR-0011 statement | Disposition |
|---|---|
| "it is the one MT option that **deviates from §58**" (`:19-20`) | **WITHDRAWN** — cloud MT is ordinary configuration |
| "it must be an **opt-in adapter with a local fallback**, not the default provider and not the only option" (`:27-28`) | **WITHDRAWN** — no local fallback is required; any runnable provider chain satisfies resilience (the *resilience* rule stays, the *residency* constraint goes) |
| "Operators must supply an API key and **consciously accept the §58 deviation**" (`:92`) | **WITHDRAWN** — an API key is required; the "deviation" acknowledgement is not |
| "The **privacy deviation** is therefore bounded to *general* sermon speech" (`:78-79`) | **the privacy rationale is WITHDRAWN**; the sentence's *content* rule — Quran is never machine-translated (§206 / `R-006`) — **stands unchanged on its own rule** |
| The §50 **Cloud Data Processing Checklist** requirement (a per-provider artefact before enabling any cloud provider) | **WITHDRAWN for this deployment.** No checklist is produced or checked. §49's legal review remains the **operator's** duty, not the software's. |
| Bearer auth, provenance fields, secret handling, timeout floors, thinking-off, sacred-text routing | **UNCHANGED** — none of these is a residency rule |

ADR-0011 is **not deleted and not rewritten**. It keeps a `superseded-by` header naming this ADR and
the operator's authority; its reasoning stays readable so the decision remains auditable (this is
`RULE_CHANGE_MANAGEMENT_PLAN` §4 "strike, never delete").

### D5 — Nothing operational changes

No safety gate, capture path, provider adapter, threshold or measurement moves. The preflight
**resilience** warnings (single-route chain, fallback configured but not runnable) are **resilience**,
not residency, and stay exactly as they are. The ADR-0022 verification profile is untouched. This ADR
changes **policy and documentation only**: what the project *claims*, not what it *does*.

---

## Problem — why the old policy is withdrawn

ADR-0011 treated cloud MT as a bounded deviation: opt-in, with a local-first fallback, plus a §50
checklist before any cloud provider could be enabled. In practice the deployment **already runs on
cloud providers** (translation via `ollama_cloud`, voice via the browser's cloud recogniser), so the
policy was describing a system that no longer existed while every operator-facing surface still said
"text never leaves the mosque". Three harms followed:

1. **A false claim in the operator's own documentation.** `.env.example` called the cloud option a
   "§58 deviation" and the local option "no audio leaves the mosque" — accurate for the option,
   misleading for the deployment.
2. **A checklist nobody could complete.** The §50 artefact was never produced, so the rule was inert
   and unenforceable — the class of defect this council keeps finding (`F-27`, `CR-53`).
3. **An archival obligation with no owner.** ADR-0011's opening question — "is the cloud privacy
   deviation acceptable for the pilot?" — was answered by the operator: *it is not a deviation.*

The operator's instruction is the authority for this change. It is recorded here once and implemented
without re-arguing: the honest statement replaces the unfulfillable rule.

---

## Consequences

**What we gain:** one true sentence instead of a policy nobody followed; no operator-facing document
claims residency the system does not provide; and the audit trail keeps the old rule readable next to
the decision that retired it.

**What we give up, stated once and honestly:** a deploying mosque can no longer be *told* — by this
repository, its documentation, or its preflight — that the khutbah stays on-premises. Text and voice go
to the configured provider(s). **The disclosure to the congregation is the operator's act**, and the
operator carries whatever legal review their jurisdiction requires (§49 is a duty on the deploying
institution; this ADR neither performs nor waives it).

**What is deliberately unchanged:** sacred-text handling (§206 / `R-006`: Quran is never
machine-translated, unverified sacred text is blocked), provenance, secret handling, the safety gate,
and every threshold. Withdrawing a residency policy is not withdrawing a safety rule.

**Review:** this ADR is superseded only by a later operator decision. There is no expiry condition,
because "cloud by design" does not become false on its own — the *opposite* decision would need a new
ADR.

---

## The egress inventory (searchable evidence)

The searches and every hit are recorded in the change register (**RCM-24**) and the changelog
(**CR-57**), with `file:line`. Surfaces updated by this decision: `backend/.env.example` (the
disclosure sentence + the provider comments), `backend/bayaan_server/audio/preflight.py` (one remedy
string), `docs/adr/0011-…md` (header only). Surfaces **reported but not editable from this task's
inScope**, each with its owner's follow-up: `providers/ollama_cloud.py:15`, `config.py:838`,
`tests/test_ollama_cloud_provider.py:4,93`, `docs/adr/0014-pc-audio-input.md:110`, `0readme.md`,
`README.md`, `docs/TRANSLATION_PROVIDERS.md` (being rewritten concurrently),
`docs/rules/RULES_INVENTORY.md` / `RULES_AUDIT.md` (the historical rule records — they are audit
history, and their supersession is recorded in RCM-24), and the `docs/council/*` round records (frozen
history; never rewritten).

---

## References

* `docs/adr/0011-ollama-cloud-translation.md` — the superseded residency reasoning (body preserved).
* `backend/.env.example` — the disclosure sentence and the restated provider comments.
* `backend/bayaan_server/audio/preflight.py` — the neutral remedy string.
* `docs/rules/RULE_CHANGE_MANAGEMENT_PLAN.md` §8.1 — register **RCM-24** (old text preserved, new rule
  stated, approval quoted, consequence written).
* `docs/rules/RULE_CHANGELOG.md` — append-only entry **CR-57**.
* `docs/rules/RULES_INVENTORY.md` §2 (the §50 requirement this ADR withdraws for this deployment),
  `RULES_AUDIT.md` `C-06` (the §58 paraphrase), `RULES_INVENTORY.md` §2.3 / `ADR-0011:22-23`.

**Precedence.** When an accepted ADR and `docs/BAYAAN_MASTER_SPEC.md` disagree, the ADR
governs the deployment it names, and the specification is amended in place with a dated
marker citing that ADR; for every requirement no ADR has amended, the specification
remains the source of truth. This line exists because nothing declared that order before:
the change-management plan forbids reorganising rule files until a precedence order is
declared and enforced, and the spec carries its own amendment log at section 0 pointing
at each marker. Recorded here, on the ADR that first needed it.
