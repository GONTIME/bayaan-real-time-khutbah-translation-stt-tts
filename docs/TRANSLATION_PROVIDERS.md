# Translation providers — choosing a vendor and a model by configuration

BAYAAN's translation is a **port**, not a vendor: `TranslationProvider.translate(text, source,
target) -> TranslationResult` (`backend/bayaan_server/providers/interfaces.py`). Everything
behind it — retries, breaker, failover, the per-line budget — is BAYAAN's, and every adapter sits
behind the same §87 failover chain and the same §79 validator / §80 TTS gate. This document
covers the two cloud vendors and how to switch between them.

| Provider name | Adapter | Wire format | Reports a translation confidence? |
|---|---|---|---|
| `mock` / `mock-failing` | `providers/mock.py` | none | **yes** (`mock_translation_confidence`) — simulation only |
| `libre` | `providers/libre.py` | LibreTranslate `/translate` | no |
| `ollama` | `providers/ollama.py` | local Ollama `/api/chat` | no |
| `ollama_cloud` | `providers/ollama_cloud.py` | Ollama Cloud `/api/chat` | no |
| **`openrouter`** | **`providers/openrouter.py`** | **OpenAI-compatible `/chat/completions`** | no |

"Reports a confidence?" matters beyond curiosity: with a score-less provider the D-5 coverage
rule is unreachable at three signals, which is why ADR-0022's profile exists and why the
preflight checks this table (`audio/preflight.py`, `_TRANSLATION_SCORE_ADAPTERS`).

---

## 1. Selecting OpenRouter

```powershell
# backend/.env  (never commit a key)
# Local first is the shipped recommendation, and the fallback is whatever the
# operator wants — a second cloud vendor is simply a configuration choice here.
BAYAAN_PROVIDERS__TRANSLATION=ollama_cloud            # or: openrouter
BAYAAN_PROVIDERS__TRANSLATION_FALLBACK=openrouter     # any permitted provider, or empty
BAYAAN_PROVIDERS__OPENROUTER_API_KEY=sk-or-v1-…       # only needed when openrouter is selected
```

There is no "deviation" to document when both ends are cloud: this deployment is cloud by
design (ADR-0023, stated there in one line), so `ollama_cloud` → `openrouter` is an ordinary
pair; the adoption record for the new processor is **ADR-0024**.

| Setting | Default | Meaning |
|---|---|---|
| `openrouter_endpoint` | `https://openrouter.ai/api/v1` | OpenAI-compatible base; the adapter appends `/chat/completions` |
| `openrouter_model` | `openai/gpt-4o-mini` | see §2 |
| `openrouter_api_key` | *(empty)* | sent as `Authorization: Bearer …`; empty ⇒ the server's typed 401 is surfaced, never a fabricated translation |
| `openrouter_timeout_seconds` | `45` | adapter socket timeout; R6 caps it at the line's remaining budget |
| `openrouter_prompt_version` | `openrouter-v1` | §69 provenance, carried on every result |
| `openrouter_temperature` | `0.2` | low, because this is a constrained translation task |
| `openrouter_top_p` | `0.95` | sampling |

**A missing key is a loud failure, not a silent mock.** The adapter sends no `Authorization`
header when the key is empty, the endpoint answers 401, and the adapter raises
`ProviderOutageError` → the failover chain moves to the fallback → the caption gets the §134
fallback. Nothing is invented (§0 rule 8).

**The §71 prompt policy lives in the adapter**, identical to the `ollama_cloud` and local
`ollama` adapters: translate only, no commentary, no transliteration, no invented citations, no
added rulings, and well-known Islamic terms kept as-is. That keeps hallucinated religious
attribution off the caption *before* the validator and the gate even run.

---

## 2. The default model, and why

**`openai/gpt-4o-mini`** — chosen on three grounds, in this order, and all three are
**[HYPOTHESIS]** until a quality number exists (see the end of this section):

1. **Instruction adherence.** The §71 constraint ("output ONLY the translation; never add
   rulings or citations") is what keeps a sermon transcript safe to broadcast. A model that
   explains, or that answers the text instead of translating it, produces captions that must be
   refused — the worst outcome for a Friday. gpt-4o-mini follows the constraint reliably,
   including the "keep Allah/Salah/Zakat as-is" rule.
2. **Multilingual depth for the twelve targets.** It is a strong Arabic→{en, it, fr, de, es,
   ur, id, tr, fa, bn, sw} model; the weak-but-cheap tier (8B-class) degrades noticeably on Urdu,
   Bengali and Swahili, which are exactly the languages a mosque with ten-by-twelve targets
   needs.
3. **Cost per khutbah is cents** (§3) — cheap enough for twelve targets per line.

**No quality number has been measured for OpenRouter yet.** The instrument is the 24-language
package in `docs/14480407_PovertyIsNotADisgrace/` (human translations of one sermon, recorded in
`docs/council/r2-19-measurement-programme.md` §11.5): it can score translation quality and
cross-language consistency, which the auto-caption corpus cannot. Its limitation is coverage —
it holds **10 of BAYAAN's 12 targets** (`it` and `de` are missing), so a quality run on it scores
10/12 and must say so.

The vendor *and* the model are exchangeable in `.env`: `openrouter_model` accepts any OpenRouter
id (e.g. `google/gemini-2.5-flash`, `meta-llama/llama-3.3-70b-instruct`, `mistralai/mistral-small-3.2-24b-instruct`).
Changing them is configuration, never code — which is the point of the port.

---

## 3. Measured cost and latency (live, 2026-11-01)

One real khutbah sentence, translated twice **through `OpenRouterProvider`** (the adapter, not a
raw request — `usage` is captured by wrapping `urlopen` for the duration of the call) with the
operator's key: «أيها الإخوة الكرام، إن الصبر مفتاح الفرج، ومن صبر ظفر.»

| Target | Output | Tokens (prompt / completion) | Cost (OpenRouter's own `usage.cost`) | Latency (adapter) |
|---|---|---|---|---|
| Italian | *O fratelli cari, la pazienza è la chiave della liberazione, e chi ha pazienza ottiene successo.* | 148 / 25 | **$0.0000372** | **1 395 ms** |
| English | *O dear brothers, patience is the key to relief, and whoever is patient will succeed.* | 147 / 18 | **$0.0000329** | **1 098 ms** |

`confidence` came back **`null`** on both (the provider reports no score — recorded, never
fabricated); `provider=openrouter`, `model=openai/gpt-4o-mini`, `prompt_version=openrouter-v1`
were carried on both results.

**Derived cost envelope** (the sentence above is 56 characters, so per-character figures are
conservative — the ~110-token system prompt is a fixed overhead that amortises over long lines):

* **≈ $0.0006 per 1 000 characters, per target language.**
* **≈ $0.0075 per 1 000 characters across twelve targets.**
* **≈ $0.09 per 25-minute khutbah** (≈12 000 characters, twelve targets, ≈214 lines).

For comparison, the same account's ASR route costs ≈ $0.0016 per minute of audio (≈ $0.04 per
khutbah). Translation is the cheaper half of the cloud bill.

**Latency:** ≈ 1.1–1.8 s per line per language, wall-clock sequential. Twelve targets are
requested concurrently by the pipeline (`_effective_translation_concurrency`), so a line's
translation wall time is roughly one round-trip plus queue, not twelve.

---

## 4. What leaves the machine

**Text and voice are sent to the configured cloud provider(s).** That is the whole policy.

Facts an operator should know:

* **Translation** sends the recognised Arabic *text* of each line to the selected provider —
  `openrouter` (OpenRouter, `https://openrouter.ai/api/v1`) or `ollama_cloud` (Ollama Cloud).
* **Recognition** already sends *audio*: this deployment's ASR route is OpenRouter's
  `/audio/transcriptions` (`BAYAAN_PROVIDERS__WHISPER_*`, model `openai/gpt-4o-mini-transcribe`).
  In other words, the audio of the khutbah has been leaving the machine since the cloud ASR
  route was chosen; adding translation only adds the recognised text.
* The key is never logged, never placed in a URL, and never returned: it appears only in the
  `Authorization` header. Tests assert it is absent from exception messages, log records and
  results.
* `libre` (self-hosted) and `ollama` (local) remain available if the operator ever wants the
  text to stay on the mosque PC; that is a configuration choice, not a requirement this
  document imposes.

**Key handling.** Any `.env` audit must grep **key names only** — a pattern that cannot match
a value, e.g. `^\s*#?\s*BAYAAN_[A-Z_]*(KEY|TOKEN|SECRET|ENDPOINT|MODEL)\s*=`. That is how the
audit for this document was performed, and it is the method any future review should state.
**Operator action required:** the OpenRouter key was pasted into a tool transcript during the
review that produced this repair; rotate it in the OpenRouter console and update
`BAYAAN_PROVIDERS__WHISPER_API_KEY` (and `BAYAAN_PROVIDERS__OPENROUTER_API_KEY` if it is used).
No code change is needed for the rotation.

**The ASR pair is an OpenRouter route, and the name does not say so.** In the pilot's `.env`,
`BAYAAN_PROVIDERS__WHISPER_ENDPOINT` points at `https://openrouter.ai/api/v1/audio/transcriptions`
and `BAYAAN_PROVIDERS__WHISPER_MODEL` is `openai/gpt-4o-mini-transcribe`; the vendor only appears
in the endpoint value. The translation side is explicit (`OPENROUTER_*`); the ASR side keeps its
generic `WHISPER_*` names because the adapter is OpenAI-compatible by design. When the
`.env.example` is next touched, state the endpoint's vendor in the comment beside the pair.

## 5. For the captain — two artefacts this task cannot declare

**(a) `backend/.env.example`** (out of scope for every task in this batch). Insert after the
`ollama_cloud_*` block:

```
# --- OpenRouter translation (Feature 2; OpenAI-compatible /chat/completions) ---
#BAYAAN_PROVIDERS__OPENROUTER_ENDPOINT=https://openrouter.ai/api/v1
#BAYAAN_PROVIDERS__OPENROUTER_MODEL=openai/gpt-4o-mini
#BAYAAN_PROVIDERS__OPENROUTER_API_KEY=            # never committed; a missing key = 401 -> failover
#BAYAAN_PROVIDERS__OPENROUTER_TIMEOUT_SECONDS=45
#BAYAAN_PROVIDERS__OPENROUTER_PROMPT_VERSION=openrouter-v1
#BAYAAN_PROVIDERS__OPENROUTER_TEMPERATURE=0.2
#BAYAAN_PROVIDERS__OPENROUTER_TOP_P=0.95
# Privacy: selecting this sends the Arabic khutbah TEXT to OpenRouter. Local `ollama` keeps it here.
```

**(b) `backend/tools/control_panel.py`** — the Control Panel requires a description for every
setting from its static `OPTION_DESCRIPTIONS` dict, so these seven lines must be added or
`tests/test_control_panel.py` fails (frozen file, out of this task's scope). Add next to the
`BAYAAN_PROVIDERS__OLLAMA_CLOUD_*` entries:

```python
OPTION_DESCRIPTIONS["BAYAAN_PROVIDERS__OPENROUTER_ENDPOINT"] = (
    "OpenRouter API base (OpenAI-compatible). The adapter appends /chat/completions."
)
OPTION_DESCRIPTIONS["BAYAAN_PROVIDERS__OPENROUTER_MODEL"] = (
    "OpenRouter model id for translation (default openai/gpt-4o-mini: strong multilingual, "
    "§71-adherent, ~$0.09 per 12-language khutbah)."
)
OPTION_DESCRIPTIONS["BAYAAN_PROVIDERS__OPENROUTER_API_KEY"] = (
    "OpenRouter API key. Never committed; a missing key yields a typed 401 that routes to the "
    "failover chain instead of a fabricated translation."
)
OPTION_DESCRIPTIONS["BAYAAN_PROVIDERS__OPENROUTER_TIMEOUT_SECONDS"] = (
    "Socket timeout for one OpenRouter call; the per-line budget caps it (R6)."
)
OPTION_DESCRIPTIONS["BAYAAN_PROVIDERS__OPENROUTER_PROMPT_VERSION"] = (
    "Provenance label carried on every result (§69); bump when the §71 prompt changes."
)
OPTION_DESCRIPTIONS["BAYAAN_PROVIDERS__OPENROUTER_TEMPERATURE"] = (
    "Sampling temperature for translation (low by default: this is a constrained task)."
)
OPTION_DESCRIPTIONS["BAYAAN_PROVIDERS__OPENROUTER_TOP_P"] = "Nucleus sampling top_p for translation."
```

---

## 6. Failure behaviour (what the failover chain sees)

Every transport failure is a `ProviderOutageError`, so `providers/failover.py` moves on:

| Failure | What the operator sees | Adapter message |
|---|---|---|
| 401 / 403 | failover; if the fallback is also dead, the §134 fallback caption | `openrouter HTTP 401: Unauthorized` |
| 402 (no credit) / 429 (rate limit) | the same | `openrouter HTTP 402/429: …` |
| 404 (unknown model id) | the same | `openrouter HTTP 404: …` |
| 5xx | the same | `openrouter HTTP 500: …` |
| socket timeout | the same | `openrouter request failed: …` |
| body is not JSON | the same | `openrouter request failed: …` |
| `choices: []`, missing `choices`, whitespace-only content | the same | `model returned no translation` |

The suite (`tests/test_openrouter_provider.py`, 20 tests) covers each row with a **mocked
transport**: no test touches the network, and the key-redaction tests force an error and assert
the key is absent from the exception message, the logs and the returned value.
