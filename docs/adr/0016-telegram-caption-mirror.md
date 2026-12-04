# ADR-0016: Telegram caption mirror

**Date:** 2026-10-23
**Status:** Accepted
**Relates to:** BAYAAN_MASTER_SPEC.md §0 rule 5 (no weaker path), §58 (privacy),
§98/§134 (public vs operator text), §107 (non-blocking), §149 (bounded
resources), §184 (no silent assumptions), §186 (network I/O isolated), §195
(alerts stay separate), ADR-0007 (alerts webhook placeholder).

## Context

Operators wanted the khutbah translation to be readable outside the room - on a
mosque Telegram channel - so people who cannot attend still receive the spoken
source line and every translated language.

Two designs were possible:

1. A second publication path that reads the transcript and posts it.
2. A mirror that reports what the room already published.

Design 1 is a safety regression. The §78 router, §79 validator and §95/§167 gate
exist precisely so unsafe output never reaches the public (§134); a parallel path
could publish text the room suppressed.

## Decision

### 1. The mirror receives the post-gate event, verbatim

`TelegramNotifier.enqueue_caption(event, room_code)` is called from
`LiveIngestService._emit_transcript` immediately after
`broker.publish_caption(...)` - the same event dict the room WebSocket got.
Blocked targets therefore travel as the public fallback message
(`PUBLIC_FALLBACK_MESSAGE`, state `unavailable`), never as an operator-facing
reason (those stay in the audit log, §98/§168). Outage notices
(`_unavailable_event`) are deliberately NOT mirrored: they are degraded-state
signals for the operator (§195), not translated lines.

### 2. Message format

```
Bayaan · room ABC12345 · line #12
ar (العربية): <source line>
it (Italiano): <translated line>
en (English): <translated line>
```

One line per language, ISO code first so it stays machine-parseable, endonym in
parentheses because the audience reads it. Configured order
(`languages.target_languages`) is preserved, then any extra key the event carries
- a language is never dropped silently. Deliberately no flag emoji: ISO
*language* codes are not country codes ("ar" would render the Argentine flag),
and a wrong flag is worse than none.

### 3. Delivery: bounded, ordered, non-blocking

Same shape as the TTS worker (§194/§201): `enqueue_*` only appends to a bounded
`deque` (§149) and a single asyncio worker drains it in order, started/stopped by
the lifespan. One deliberate difference:

| | TTS queue | Telegram queue |
|---|---|---|
| overflow | drops the NEWEST (never stall the imam audio) | drops the OLDEST (a live mirror must keep the newest line) |

- A failed send is retried `max_attempts` times (HTTP 429 honours `retry_after`,
  capped at 5 s) and then counted + logged, never raised into the caption path.
- Plain text by default: Arabic carrying `<`, `&` or `*` cannot break a message
  when no `parse_mode` is set. `HTML`/`MarkdownV2` are opt-in and escape the text.
- A message over Telegram's 4096-char limit is split at line boundaries, never
  truncated.
- Network I/O is stdlib `urllib.request` in an executor (the
  `providers/ollama.py` choice), so the feature adds no runtime dependency.

### 4. Configuration (§184: off by default)

`TelegramSettings` (`BAYAAN_TELEGRAM__*`, documented in `backend/.env.example`):
`ENABLED=false`, `BOT_TOKEN`, `CHAT_ID` (bot DM, `@channelname`, or `-100...`),
plus `SEND_CAPTIONS`, queue/throttle/timeout/attempt bounds, `INCLUDE_SOURCE`,
`INCLUDE_ROOM_CODE`, `SKIP_UNAVAILABLE`, `API_BASE_URL`, `PARSE_MODE`. The mirror
is inert unless `ENABLED` is true AND both token and chat id are set - a
half-configured mirror never half-works.

`include_room_code` needs the room code, which the ingest callers do not carry
(they hold a session id). It is resolved from the room once per session, cached
in `_room_codes` and dropped by the existing `release_session` hook (BUG-016
pattern) - never a DB read per caption line.

### 5. The bot token is a secret

Never logged, scrubbed from every error string inside the notifier (`***`), never
returned by the diagnostics API, and treated as a secret by the control panel
(`is_secret_key` now flags a bare `*_TOKEN`).

### 6. Operator verification

`POST /api/v1/diagnostics/test-telegram` (admin-gated) sends one message
immediately rather than queueing it, because "queued" would prove nothing about
the token, the chat id, or whether the bot is an admin in the target channel.
`GET /api/v1/diagnostics/system-summary` reports token-free mirror status.

## Consequences

- A mosque can run a read-only Telegram channel of the khutbah translation with
  two environment variables; room/projector behaviour is unchanged.
- Metrics: `bayaan_telegram_sent_total`, `bayaan_telegram_failed_total`,
  `bayaan_telegram_dropped_total`, `bayaan_telegram_latency_ms`,
  `bayaan_telegram_queue_depth`.
- Not in scope (documented follow-ups): alerts → Telegram, a Dashboard "send test
  message" button, and a per-session opt-in flag.

### Tests

`backend/tests/test_telegram_notifier.py` (19 tests): off-by-default inertness,
half-configuration, message content/order, blocked target → public fallback,
toggles, plain-text safety vs opt-in escaping, overflow dropping the oldest with
a counter, ordered worker delivery, bounded 429 retries, failure isolation with
token scrubbing, `send_now` behaviour, 4096-char splitting, the pipeline
integration (the mirrored event IS the broadcast event; the room code is resolved
from the room), the disabled-mirror regression, and the endpoint (401 without
admin, token never in the body, typed failure when unconfigured).
`test_control_panel.py` covers the new options and the new secret flag.
