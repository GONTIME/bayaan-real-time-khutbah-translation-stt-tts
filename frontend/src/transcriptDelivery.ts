/* Ordered, bounded delivery of browser-ASR final lines to the server.

   The Web Speech API fires finals without awaiting our callback, so the old
   code could send two lines concurrently (arriving out of order) and swallowed
   every network failure. This queue:
     - sends strictly in speaking order (one in flight at a time);
     - retries transient failures with jitter, using an idempotency id so the
       server never double-captions a retry;
     - bounds the backlog and surfaces failures instead of dropping them.
*/

export type TranscriptDeliveryState = "queued" | "sending" | "sent" | "failed";

export type TranscriptDelivery = {
  id: string;
  sessionId: string;
  arabic: string;
  attempts: number;
  createdAt: number;
  state: TranscriptDeliveryState;
};

export type TranscriptDeliveryStatus = {
  pending: number;
  delivered: number;
  failed: number;
  lastError: string | null;
};

type SendFn = (payload: {
  sessionId: string;
  arabic: string;
  client_utterance_id: string;
}) => Promise<unknown>;

function newId(): string {
  const cryptoObj = globalThis.crypto as Crypto | undefined;
  if (cryptoObj && typeof cryptoObj.randomUUID === "function") {
    return cryptoObj.randomUUID();
  }
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    const v = c === "x" ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

function messageOf(err: unknown): string {
  if (err instanceof Error) return err.message;
  return String(err);
}

/** 4xx client errors are not worth retrying; everything else may be transient. */
function isRetryable(err: unknown): boolean {
  const status = (err as { status?: number } | null)?.status;
  if (typeof status === "number") {
    if (status === 429 || status >= 500) return true;
    if (status >= 400 && status < 500) return false;
  }
  const message = messageOf(err).toLowerCase();
  if (message.includes("429") || message.includes("too many")) return true;
  if (message.includes("401") || message.includes("403")) return false;
  if (message.includes("409") || message.includes("not live")) return false;
  if (message.includes("404") || message.includes("not found")) return false;
  if (message.includes("422") || message.includes("unprocessable")) return false;
  return true;
}

export class TranscriptDeliveryQueue {
  private queue: TranscriptDelivery[] = [];
  private running = false;
  private generation = 0;
  private delivered = 0;
  private failed = 0;
  private lastError: string | null = null;

  constructor(
    private readonly send: SendFn,
    private readonly maxQueue = 50,
    private readonly maxAttempts = 3,
    private readonly onStatus?: (status: TranscriptDeliveryStatus) => void
  ) {}

  /** Queue one final utterance; returns false when the text was empty. */
  enqueue(sessionId: string, arabic: string): boolean {
    const text = arabic.trim();
    if (!text) return false;
    if (this.queue.length >= this.maxQueue) {
      // Bound the backlog, but never silently: report the overflow.
      this.queue.shift();
      this.lastError =
        "Transcript backlog overflowed; the oldest waiting line was dropped.";
    }
    this.queue.push({
      id: newId(),
      sessionId,
      arabic: text,
      attempts: 0,
      createdAt: Date.now(),
      state: "queued",
    });
    this.emit();
    void this.drain();
    return true;
  }

  /** Drop queued work and invalidate any in-flight delivery (session change). */
  cancel(): void {
    this.generation += 1;
    this.queue = [];
    this.emit();
  }

  status(): TranscriptDeliveryStatus {
    return {
      pending: this.queue.length,
      delivered: this.delivered,
      failed: this.failed,
      lastError: this.lastError,
    };
  }

  private emit(): void {
    this.onStatus?.(this.status());
  }

  private async drain(): Promise<void> {
    if (this.running) return;
    this.running = true;
    const gen = this.generation;
    try {
      while (this.queue.length > 0) {
        if (gen !== this.generation) return;
        const item = this.queue[0];
        item.state = "sending";
        item.attempts += 1;
        this.emit();
        try {
          await this.send({
            sessionId: item.sessionId,
            arabic: item.arabic,
            client_utterance_id: item.id,
          });
          if (gen !== this.generation) return;
          this.queue.shift();
          item.state = "sent";
          this.delivered += 1;
          this.lastError = null;
        } catch (err) {
          if (gen !== this.generation) return;
          if (isRetryable(err) && item.attempts < this.maxAttempts) {
            item.state = "queued";
            this.lastError = `Retrying line: ${messageOf(err)}`;
            this.emit();
            // A 12-language line can hold the server's write transaction for
            // many seconds. Back off far enough that a retry does not pile up
            // another 500/503 while the first request is still finishing.
            const backoffMs = Math.min(1000 * 2 ** (item.attempts - 1), 8000);
            await sleep(backoffMs + Math.random() * 250);
            continue;
          }
          this.queue.shift();
          item.state = "failed";
          this.failed += 1;
          this.lastError = `Line not delivered: ${messageOf(err)}`;
        }
        this.emit();
      }
    } finally {
      this.running = false;
    }
  }
}
