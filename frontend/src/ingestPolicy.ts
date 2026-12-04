/**
 * How a live audio stream is kept alive (BUG-MIC-002 / §216).
 *
 * Every input path in Bayaan has the same hazard: the moment the transport
 * between the microphone and the pipeline stops moving bytes, speech disappears
 * without an error anyone can see. The Web Speech recogniser had it (a fixed
 * 250 ms dead window after every chunk, then a silently swallowed restart); the
 * PCM ingest socket has the same shape - it used to give up for good on a
 * transient close, so a single blip silenced the rest of the khutbah.
 *
 * The policy lives here, as pure functions, for two reasons:
 *  * the same numbers must govern every path (recogniser restart, ingest socket
 *    reconnect), so a future ASR option cannot introduce a third behaviour;
 *  * it is testable in Node without a browser, like `secureContext.ts`.
 */

/** Eager first retry, then back off. Speaker-visible gap stays ~0.1-0.25 s. */
export const RECONNECT_DELAYS_MS = [100, 250, 500, 1000] as const;

/** Give up (and say so) after this many consecutive failures, not before. */
export const MAX_RECONNECT_ATTEMPTS = RECONNECT_DELAYS_MS.length;

/**
 * Delay before retry number `attempt` (0-based). Clamps to the last step so a
 * caller that keeps trying does not hammer the server.
 */
export function reconnectDelay(attempt: number): number {
  const index = Math.max(0, Math.min(attempt, RECONNECT_DELAYS_MS.length - 1));
  return RECONNECT_DELAYS_MS[index];
}

/**
 * Close codes that mean "reconnecting cannot help".
 *
 * The server closes with a reason code (§110/§184). A dead credential, an
 * unknown session or a disabled feature will fail identically forever, so the
 * operator gets the real message immediately instead of watching five useless
 * retries. Everything else - including 1006 (network vanished), 1011 (server
 * pipeline error) and 4409 (session momentarily not LIVE) - is retried, because
 * the alternative is a silent microphone.
 */
const FATAL_INGEST_CLOSE_CODES = new Set([4401, 4404, 4430]);

export function isFatalIngestClose(code: number): boolean {
  return FATAL_INGEST_CLOSE_CODES.has(code);
}

/** Already operator-readable messages for the codes we know. */
const INGEST_CLOSE_REASONS: Record<number, string> = {
  4401: "Operator session expired - log in again.",
  4404: "This session no longer exists.",
  4409: "The session is no longer LIVE.",
  4429: "Too many connection attempts - wait a moment and retry.",
  4430: "Browser microphone streaming is disabled on this server.",
  1011: "The server pipeline failed - check the operator logs.",
};

export function ingestCloseReason(code: number): string {
  return (
    INGEST_CLOSE_REASONS[code] ??
    `The audio stream closed unexpectedly (code ${code}).`
  );
}

/**
 * Tick count for the "still working" heartbeat used by tests: a policy that
 * blocks the loop cannot tick.
 */
export function isRetryable(code: number): boolean {
  return !isFatalIngestClose(code);
}
