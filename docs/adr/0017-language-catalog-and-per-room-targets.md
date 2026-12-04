# ADR-0017 — Curated language catalog and real per-room target languages

**Status:** Accepted (2026-10-24) · **Supersedes:** the implicit "it + en only"
assumption spread across the API, pipeline and UI · **Related:** ADR-0012
(operator start-room), §63, §184, §195, §188

**Context.** The project shipped Arabic → Italian + English. When an operator
configured more targets, the system failed in several *unrelated* places:

| Symptom | Cause |
|---|---|
| Dashboard translation test → `422` | `TestTranslationRequest.target_language: Literal["en","it"]` |
| Start Room → `422 unknown target language(s)` | `Dashboard.handleStartRoom` always sent `["it","en"]`, ignoring config |
| Room page showed a bare code (`ur`) | endonym labels hard-coded for it/en |
| Telegram lines showed a bare code | the mirror kept its own partial label map |
| A room configured for one language still translated all of them | the caption pipeline iterated the **global** config list |

None of these were the safety gate: a cloud provider's absent confidence is
*excluded* from the §167 composite (§0 rule 8), so ordinary translations pass.

**Decision.**

1. **One curated catalog** — `bayaan_server/domain/languages.py` holds the
   supported languages (`ar` source; `it en fr ur id bn fa ps tr sw de es`
   targets) with their endonyms. Adding a language is one line there.
2. **Configuration is validated at startup** — `LanguageSettings` refuses an
   unknown code, a duplicate, an empty target set, or `ar` as a target, and the
   error **lists the supported codes** (§184: fail where the admin can fix it).
3. **Every surface follows the config** — `test-translation` accepts any
   configured target (and defaults to the first), `system-summary` publishes
   `languages {source, targets, catalog}` so UIs never hard-code codes, the
   Telegram mirror and SRT export label languages from the same catalog.
4. **Per-room targets are real** — `live_pipeline` resolves each session's
   `active_languages` (cached per session, like the room code) and translates
   exactly those; an empty list falls back to config. The room WebSocket's
   allowed set and `hello.languages`, and room discovery, report the room's own
   languages. `POST /rooms/start` already accepted `active_languages` (ADR-0012).
5. **The admin picks from a list** — the Control Panel renders the catalog as a
   checkbox list (still stored as a JSON list in `.env`), the Dashboard's Start
   Room has a per-room language picker defaulting to every configured target,
   and the diagnostics playground offers one button per configured target.

**Consequences.**

- The safety gate is **untouched** (§78/§79/§95/§134): no threshold, no fallback
  message and no public/operator split changed. This ADR is about *which*
  languages are configured, never about *what* may be published.
- Spoken audio remains voice-bound: Piper voices exist for `ar/it/en`, so other
  languages get text captions with `speak=false` (text-first, §201). A missing
  voice degrades to text, never to a crash or silence-by-accident.
- A typo'd code now fails at startup instead of silently producing a room nobody
  can read.
- Per-room narrowing reduces provider cost: a room for Urdu no longer pays for
  Italian and English translations it will not show.
