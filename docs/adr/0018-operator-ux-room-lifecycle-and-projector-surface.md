# ADR-0018 — Operator UX: room lifecycle reset and a projector surface that matches the phones

- **Status:** Accepted (2026-10)
- **Context:** operator cockpit (`frontend/src/Dashboard.tsx`) + projector screen
  (`frontend/src/ProjectorView.tsx`, `styles.css` §5)
- **Related:** ADR-0015 (projector video feed), §184 (no silent assumptions)

## Problem 1 — a closed room left the cockpit with no usable button

Reported as *"need to refresh page after closing room to be able to click open
new one"*.

`handleEndSession` moved the room to `ENDED` but kept the room object in React
state (`setRoom({ ...room, status: "ENDED" })`). The cockpit header renders its
buttons from that status:

| Button | Condition |
|---|---|
| Start New Live Room | `!room && !activeSession` |
| Go LIVE | `room.status` READY / CREATED |
| End Broadcast | `room.status` LIVE |

An `ENDED` room satisfies **none** of them, so after closing a room the operator
had no way to start the next one until a page reload cleared component state.
The per-room language picker was hidden by the same `!room` condition, and the
closed room's QR/join URL stayed on screen.

### Decision

`resetRoomState()` — one function that clears every piece of state tied to a
closed room — runs on a successful ENDED transition:

- `room`, `activeSession` → `null` (cockpit returns to IDLE, header offers
  **Start New Live Room** again),
- `liveFeed` (the closed room's captions are not the next room's),
- `roomLangs` → `null` (the picker returns to "all configured targets"),
- video-feed fields → defaults,
- `speechText`, and the SRT clock (`sessionStartTimeRef`).

The operator socket closes through the existing room effect cleanup (keyed on
`room?.code`), so no new connection handling was needed. The flash message now
names the room that was closed: *"Room 09015DA9 closed. You can start a new room
now."*

## Problem 2 — the projector was a dark island

Reported as *"in projector mode background color is in dark mode change it to be
same as mobile mode"*.

The projector had its own hard-coded dark palette (`#0a0c0a` background,
`#f4f6f1` text, gold Arabic, dark controls), while the worshipper page sits on
the light `body` surface (`#f4f4ee` / `#1c1f19`). The congregation reads the wall
and the phones at the same time, so the wall must not flip to a theme of its own.

### Decision

The projector now uses the room-page surface and tokens:

| Element | Before (dark) | After (matches `/r/<CODE>`) |
|---|---|---|
| `.projector-screen` | `#0a0c0a` / `#f4f6f1` | `#f4f4ee` / `#1c1f19` |
| header rule | `#1e241c` | `#e3e4da` |
| caption block | plain | white card, `#e7e8de` border, brand-green top accent (`#0b3d2e`), mobile `.current` shadow |
| Arabic | gold `#f2c94c` | `#2e332c` (as mobile `.arabic`) |
| translation | `#fff` | `#1c1f19` |
| language pills | dark, gold active | white, brand-green active (as mobile `.lang`) |
| `.btn-icon` | dark chip, gold hover | white chip, brand-green hover |
| history | `#dcd0b8` / `#a7aea4` | `#5a6156` / `#6d7368` |
| room-code pill | translucent white | `#e7e9e1` / `#4d534a` (as mobile `.badge.gray`) |
| video letterbox | `#000` | `#0b0d0b` (same as mobile `.room-video`) |

`.btn-icon` is used only by the projector, so the change carries no risk to the
dashboard, which keeps its own light/dark AV toggle.

## Verification (real browser, live backend + Vite dev server)

Room lifecycle: Start → `CREATED` (QR shown) → Go LIVE → `LIVE` → End Broadcast →
**`IDLE`**, QR gone, language picker back, *Start New Live Room* clickable, and a
second room started in the same page session (new code, QR shown) — **no reload**.

Projector surface: computed styles on `/projector/<CODE>` vs `/r/<CODE>` —
background `rgb(244, 244, 238)` on both, text `rgb(28, 31, 25)` on both, caption
card `rgb(255, 255, 255)` on both, card accent `rgb(11, 61, 46)`.

No API, WebSocket, safety, or pipeline behaviour changed; the backend test suite
is unchanged by this ADR.
