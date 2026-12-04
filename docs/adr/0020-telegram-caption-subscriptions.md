# ADR-0020 — Per-worshipper Telegram caption subscriptions

- **Status:** Accepted (2026-10-25)
- **Context:** `notify/telegram.py` (mirror), `notify/telegram_bot.py` (new),
  `db/orm.py` (`telegram_subscribers`), `db/repository.py`, `api/app.py`,
  `config.py` (`TelegramSettings`)
- **Related:** §0 rule 5 (no weaker path), §58 (secrets), §98/§134/§168 (public
  vs operator text), §107 (non-blocking), §149 (bounded resources), §184 (no
  silent assumptions), §186 (network I/O isolated), §201 (off by default),
  ADR-0016 (channel mirror), ADR-0017 (language catalog)

## Problem

ADR-0016 mirrors every caption to **one** chat/channel as one message containing
the source line plus every translated language. A channel post is
one-size-fits-all: a worshipper who reads only Urdu still receives all twelve
languages, and Telegram offers no way to filter a channel per reader. Operators
asked for the obvious thing — *let each worshipper pick the languages they want,
including whether to see the spoken Arabic.*

## Decision

Add **subscriptions** alongside the channel mirror, as an explicitly opt-in
feature (`telegram.subscriptions_enabled`, default **false**):

1. **A per-chat subscription, stored in `telegram_subscribers`** (chat id,
   language list, `include_source`, `active`). Stored rather than in-memory so a
   restart does not lose a worshipper's choice and `/stop` can opt out without
   deleting it.
2. **The bot polls; there is no webhook.** A webhook needs a public HTTPS
   endpoint, and the mosque PC is a LAN box (§186 keeps network I/O explicit and
   inbound-free). Long polling needs no port forwarding and no certificate. A
   bot token can be polled by exactly one consumer, so this service owns it while
   running — the operator must not run a second poller on the same bot.
3. **The picker is an inline keyboard** built from the curated catalog's
   ENDONYMS (ADR-0017), so a worshipper sees the same names as on the room page
   and the channel. `/start` (or any message) creates the subscription and shows
   the keyboard; a tap toggles a language; `Done ✓` confirms; `/stop` opts out.
4. **Delivery is the SAME post-gate event** the room and the channel receive
   (§0 rule 5). Subscriber messages are rendered from that event with the
   subscriber's own language list; a blocked target travels as the public §134
   text, and operator reasons never leave the audit log (§98/§168). There is no
   second pipeline, no second safety path, and no way for a subscription to show
   text the room suppressed.
5. **Bounded and non-blocking (§107/§149).** Polling and every send run in an
   executor; caption delivery reuses the mirror's bounded queue, retry budget and
   throttle, so a slow Telegram can never stall captions. Fan-out is capped by
   `subscribers_max` (default 500) and exceeding it is logged, never silent.
6. **The caption path stays database-free.** The bot service owns the store and
   pushes the active list into the notifier (`set_subscribers`), refreshed on a
   TTL (`subscriber_refresh_seconds`, default 30 s) or immediately after a change.
7. **Secrets stay secret (§58).** The bot token is never logged and every error
   string is scrubbed before it leaves the module; diagnostics report a
   subscriber COUNT, never chat ids.

## Consequences

- A mosque can serve a multi-language congregation with one bot: worshippers get
  their own language(s) and the Arabic source if they want it, while the channel
  remains the "everything" feed for overflow halls and remote followers.
- Subscriptions require the mirror's bot token and chat id; a bot-only deployment
  without a channel is not supported by this ADR (the mirror gate is shared, so
  the behaviour stays predictable — §184).
- Telegram's per-chat rate limit (about one message per second) is naturally
  respected: a subscriber receives one message per caption line, and the single
  worker sends sequentially.
- The feature is off by default, so the shipped deployment is unchanged until an
  operator turns it on.
