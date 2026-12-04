# ADR-0027 — Live audio never waits for the pipeline

**Status:** accepted (engineering rule, 2026-11-01) · **Record type:** invariant
**Defects it closes:** BUG-MIC-002 (per-chunk audio loss), the `_consumer` death path, and the
Web-Speech-only restart policy
**Related:** ADR-0014 (PC audio input), ADR-0026 (HTTPS/microphone), §88 (stale audio is
worthless), §216 (voice-to-text gap)

---

## 1. The rule, in one sentence

**No live audio input may ever wait on ASR, translation, the gate, TTS, or the database** — and if
the transport between the microphone and the pipeline breaks, it repairs itself without the
operator touching anything.

This is a *single* invariant, not a feature of one path. It exists because the same bug kept
reappearing in different clothes: the Web Speech recogniser had a fixed 250 ms dead window after
every chunk; the PCM ingest socket gave up permanently on a transient close; and the utterance
consumer died on one unexpected adapter error, so every later line of the khutbah was lost with no
visible cause. In each case the microphone looked fine and the audio was gone.

## 2. Where the rule is enforced

| # | Enforcement point | File | What it guarantees |
|---|---|---|---|
| 1 | **Frame receipt is decoupled** from utterance processing: frames are drained continuously, completed utterances go to a bounded queue, and the queue sheds the *oldest* (already stale) item rather than stalling the socket | `pipeline/live_pipeline.py` (`ingest_stream_frames`) | a slow ASR or a 12-language translation cannot stop `websocket.receive()` |
| 2 | **One failing utterance never ends the stream**: the consumer catches, counts (`bayaan_utterance_failures_total`) and logs, then keeps listening | `pipeline/live_pipeline.py` (`_consumer`) | a provider bug or a single bad decode costs one line, not the sermon |
| 3 | **Every transport recovers itself** with one shared backoff policy (`[100, 250, 500, 1000] ms`, then give up loudly) and a fatal/non-fatal close-code classification | `frontend/src/ingestPolicy.ts` used by `capture.ts` (both the Web Speech recogniser *and* the PCM ingest socket) | an ASR option change cannot give one path better recovery than another |
| 4 | **Adapters are asynchronous by contract**: blocking work goes to a thread (`whisper_local` → `asyncio.to_thread`) or an async HTTP client (cloud ASR) | `providers/*.py` | the event loop stays free, which is what makes (1) actually work |
| 5 | **Loss is visible**: frames shed under backpressure, frames lost while reconnecting, reconnects and failed utterances are all counted and shown | `capture.ts` → cockpit status line; metrics | "microphone on" can never again be mistaken for "audio arriving" |

## 3. Why (4) is part of the same rule

Points 1–3 are useless if the adapter freezes the loop: the queue exists, the consumer exists, and
nothing is drained anyway. A one-line "just call the model here" inside a provider would silently
reintroduce the original bug, and it would do so **only for that ASR option** — which is precisely
the "it breaks every time I change the ASR" pattern this ADR exists to stop.

`tests/test_asr_loop_safety.py` therefore asserts it per option (`mock`, `whisper`,
`whisper_local`): while an adapter works, the event loop must keep ticking. Adding a new ASR
provider without a test there is an incomplete change.

## 4. The checklist for changing the ASR option

When adding or switching an ASR provider:

1. `transcribe()` must be `async`; CPU work goes through `asyncio.to_thread`, network work through
   `httpx.AsyncClient` (or an equivalent async client).
2. Errors must be `ProviderOutageError` so the failover chain and breaker see them; anything else
   is treated as a bug and costs exactly one utterance (point 2).
3. Add the provider to `tests/test_asr_loop_safety.py` — the parametrised test is the enforcement.
4. Do not touch the frame/utterance plumbing. If the pipeline needs to be slower, the queue and
   the shed-oldest rule absorb it; a `await` on the frame path is the bug.

## 5. What is deliberately not done

- **No unbounded queues.** The pending-utterance queue is capped and sheds the oldest; the text
  queue is unbounded on purpose (dropping a transcript loses words, which is worse than a late
  caption) and its depth is exported as a gauge.
- **No parallel utterance processing.** Utterances stay strictly ordered (one consumer), so
  `next_sequence` and the BUG-018 race retry are unchanged; only *frame receipt* runs ahead.
- **No silent retries forever.** The shared policy gives up after four attempts and says so, so a
  genuinely broken transport becomes an operator-visible error instead of a quiet gap.
