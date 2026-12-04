# ADR-0024 — OpenRouter as a translation processor

**Status:** accepted (operator decision, 2026-11-01) · **Record type:** adoption
**Egress statement:** owned by **ADR-0023** (cloud data policy) — this ADR does not restate it.

---

## 1. What this records

OpenRouter is available as a translation vendor behind the existing `TranslationProvider`
port (`backend/bayaan_server/providers/openrouter.py`), selectable by configuration:

```ini
BAYAAN_PROVIDERS__TRANSLATION=openrouter
BAYAAN_PROVIDERS__OPENROUTER_API_KEY=…
BAYAAN_PROVIDERS__OPENROUTER_MODEL=openai/gpt-4o-mini     # any OpenRouter id
```

The vendor and the model are configuration, never code. Every failure raises
`ProviderOutageError`, so the existing failover chain, breaker and per-line budget behave
exactly as they do for any other adapter.

The egress position is the one line **ADR-0023** owns: *this deployment is cloud by design;
text and voice are sent to the configured cloud provider(s)*. Selecting a translation vendor
is ordinary configuration under that decision.

## 2. It deepens one vendor rather than adding a second

This is the fact that shapes the record: **OpenRouter already receives the imam's audio** for
recognition — the pilot's `.env` points `BAYAAN_PROVIDERS__WHISPER_ENDPOINT` at
`https://openrouter.ai/api/v1/audio/transcriptions` with `openai/gpt-4o-mini-transcribe`.
Adding OpenRouter as the translation vendor means the recognised **text** also goes to the vendor
that already has the audio. It is not a new third party; it is one vendor doing more of the work.

`ollama_cloud` remains an equally ordinary choice (`BAYAAN_PROVIDERS__TRANSLATION=ollama_cloud`),
and the two can be paired in either order via `TRANSLATION_FALLBACK`; ADR-0023 withdrew the rule
that made a cloud→cloud pair special.

## 3. Measured cost (through the adapter)

One real khutbah sentence, translated **through `OpenRouterProvider`** on 2026-11-01
(`openai/gpt-4o-mini`, `usage` captured around the adapter's own request):

| Target | Text | Tokens (prompt / completion) | Cost | Latency |
|---|---|---|---|---|
| Italian | *O fratelli cari, la pazienza è la chiave della liberazione, e chi ha pazienza ottiene successo.* | 148 / 25 | $0.0000372 | 1 395 ms |
| English | *O dear brothers, patience is the key to relief, and whoever is patient will succeed.* | 147 / 18 | $0.0000329 | 1 098 ms |

Both returned `confidence=null` (the provider reports no score, so ADR-0022's profile governs
this route), `provider=openrouter`, `prompt_version=openrouter-v1`. Derived envelope:
≈ $0.0006 per 1 000 characters per language, ≈ **$0.09 per 25-minute khutbah** across twelve
targets (`docs/TRANSLATION_PROVIDERS.md` §3).

## 4. What is not known

**Translation quality is unmeasured.** The instrument is the 24-language package in
`docs/14480407_PovertyIsNotADisgrace/` (human translations of one sermon; `r2-19` §11.5), which
covers 10 of BAYAAN's 12 targets — it cannot score `it` or `de`. Until a quality run lands, the
model choice is a reasoned guess, not a measured one.

## 5. Review

Re-measure cost and the model choice when the model id changes or when a quality run lands on
the 24-language package. Nothing in the software enforces this; it is a line in the operator's
checklist.
