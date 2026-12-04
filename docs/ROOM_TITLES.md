# Room titles

A room is identified by its **code** — the 8-character string in every URL
(`/r/ABC12345`), in the QR, and in the room WebSocket (`/ws/rooms/ABC12345`). A
**title** is an optional human-readable name layered on top of it, so the operator
can call the room *"Eid al-Fitr"* without changing anything worshippers scan.

> The title never appears in a URL, never replaces the code, and is never used to
> look a room up. It is display text: the room page, the projector and the
> Telegram mirror show it; the code stays the identifier everywhere.

## Setting a title

**In the cockpit (2026-11-01)**: the *Live Broadcast Cockpit* shows a **"Room title
(optional)"** field beside the language picker while no room is open. Whatever is typed
there is sent as `title` on `POST /api/v1/rooms/start`, and the field is cleared afterwards —
a new room never inherits the previous room's name. The started room's title then appears
beside its code in the cockpit header.

Both create routes also accept the same optional `title` directly:

```jsonc
// POST /api/v1/rooms/start   (the operator's one-click start)
{"title": "Eid al-Fitr", "active_languages": ["it", "en"]}

// POST /api/v1/rooms         (create a room for an existing session)
{"session_id": "…", "title": "Eid al-Fitr"}
```

Omit it and the behaviour is exactly what it was before this feature: a generated
8-character code, no title, and every surface showing the room-code wording.

## The rule (one place: `domain.models.normalise_room_title`)

| # | Rule | Rejection |
|---|---|---|
| 1 | **Trimmed**, inner whitespace **collapsed** — `"  Eid   al-Fitr "` becomes `"Eid al-Fitr"` | — |
| 2 | **Non-empty** when supplied (an omitted title is not an error) | `422` — `rule: empty` |
| 3 | **No control characters and no bidi-override characters** (newline, tab, NUL, U+200B, U+061C, U+200E/F, U+202A–202E, U+2066–2069): the projector badge and the Telegram header are single-line surfaces. **U+200C ZWNJ and U+200D ZWJ are allowed** — ZWNJ is ordinary Persian, Urdu and Bengali orthography and ZWJ joins emoji, so those titles are accepted exactly as the operator spells them | `422` — `rule: characters`, with this exact message: *"a room title may not contain control or bidi-override characters such as newlines, tabs or direction overrides (rule: characters)"* |
| 4 | At most **120 characters** after normalisation | `422` — `rule: length` |

Every rejection is `422` and its message names the rule it broke. Titles **may
repeat** — two rooms can both be called *"Jumuah"* and keep their own codes; the
title is not an identifier and nothing is made unique by it.

## Where it is shown

| Surface | With a title | Without one |
|---|---|---|
| `GET /api/v1/rooms/{code}` (discovery) | `title` field returned | `title: null` |
| `GET /api/v1/sessions/{id}`, `/sessions/active` | `room_title` field returned | `room_title: null` |
| Room page (`frontend/src/App.tsx`) | title, then `Room {code}` beside it | `Room {code}` |
| Projector (`frontend/src/ProjectorView.tsx`) | title tag, then `Room {code}` | `Room {code}` |
| Telegram caption header | `Bayaan · Eid al-Fitr · room ABC12345 · line #12` | `Bayaan · room ABC12345 · line #12` (unchanged) |
| Telegram start announcement | `[BAYAAN] Live Translation Started - Room ABC12345` + `Topic: Eid al-Fitr` | the first line only (unchanged) |
| Telegram end announcement | `[BAYAAN] Live Translation Ended - Room ABC12345` + `Topic: Eid al-Fitr` | the first line only (unchanged) |

## Storage

`rooms.title` — nullable `VARCHAR(128)`, added by a **guarded, additive** DDL step
in `db/engine.py` (the same precedent as `live_segments.asr_scored`). No rebuild,
no backfill: a pre-existing room keeps `NULL`, which every surface reads as "no
title". `init_db` may run any number of times.

Rollback, one line, no data loss:

```sql
ALTER TABLE rooms DROP COLUMN title;
```

## Why the code is untouched (and must stay the only identifier)

Five surfaces agree on the code: discovery, the QR image, the join URL, the
projector and the room WebSocket — and the visitor token is scoped to it. Letting
an operator *choose* the code (an earlier idea, abandoned) meant a second naming
policy, collisions, reserved words and a changed URL. A title avoids all of it:
the URL is stable, the QR on a printed card never breaks, and an operator can
still rename the event by creating a new room when they really mean to.

## Orthography: ZWNJ and ZWJ are accepted (verified 2026-11-01, `t80`)

The first cut refused Unicode category **Cf** wholesale. That also refused
**U+200C ZWNJ** and **U+200D ZWJ**, so a Persian, Urdu or Bengali operator could
not name a room the way the language spells it — and the 422 accused the title of
containing a control character. The rule is now an **explicit code-point list**
(`ROOM_TITLE_BIDI_REJECTED` in `domain/models.py`), not a category:

| | Demonstrated on 2026-11-01 |
|---|---|
| **Accepted** | `خطبه‌ی عید` (Persian, ZWNJ inside `خطبه‌ی`) · `می‌خواهم` · `ক্ষেত্রের অবস্থা‌ন` (Bengali) · `جمعہ کی نماز‌گاہ` (Urdu) · `خانواده 👨‍👩‍👧` (ZWJ family emoji) — all returned unchanged, ZWNJ/ZWJ intact |
| **Refused** | newline, tab, NUL, DEL · U+200B zero-width space · U+061C · U+200E/U+200F · U+202A–U+202E · U+2066–U+2069 — every one with the same message above |
| **Through the API** | `POST /api/v1/rooms/start {"title": "خطبه‌ی عید"}` → **201**, code `F32DA57E`, `title` returned byte-identical by discovery; `{"title": "Eid\u202eFitr"}` → **422** with the message above |

**A restart is part of the patch.** The source change alone left the running server
enforcing the *old* rule — until it was restarted it refused `خطبه‌ی عید` with the
old "bidi-format" wording. A Python rule change needs a server restart exactly as a
CSS change needs `npm run build`; the served bundle is `index-B9VYGjGo.js` +
`index-Bjr0N9F9.css` (built 03:23:22) and `/r/<CODE>` and `/projector/<CODE>` serve
those files.

**Still open for a human:** a browser check of a **Persian or Bengali titled room**
(`/r/<CODE>` and `/projector/<CODE>`), because the point of the patch is that those
titles now render. No agent here has a browser; the evidence stops at the API, the
stored value and the bundle. One residual oddity worth knowing: a title made only of
ZWNJ/ZWJ characters is accepted and renders as blank, because the rule refuses
invisible U+200B but not the two orthographic joiners — if that matters, reject a
title that contains no visible character at all.

**There is deliberately no charset restriction on a title.** It is display
text, not an identifier: restricting it to `A-Z`, `0-9` and hyphen — as an
earlier draft did while the concept was still a custom *code* — would exclude
every Persian, Urdu, Bengali, Arabic and Turkish title, which is the entire
point of having a title. The room **code** keeps that restriction; the title
does not. Recorded after review finding `T80-F1`, which noticed that the old
charset test had disappeared without the decision being written down; the test
is gone because the rule is gone, not because coverage was lost.
