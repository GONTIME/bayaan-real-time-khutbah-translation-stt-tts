import test from "node:test";
import assert from "node:assert/strict";

// The queue's retry backoff uses window.setTimeout; Node has no `window`.
globalThis.window = globalThis;

const { TranscriptDeliveryQueue } = await import(
  "../dist-tests/transcriptDelivery.js"
);

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitFor(predicate, timeoutMs = 4000) {
  const started = Date.now();
  while (!predicate()) {
    if (Date.now() - started > timeoutMs) throw new Error("timed out");
    await sleep(10);
  }
}

function retryableError(status) {
  const err = new Error(`HTTP ${status}`);
  err.status = status;
  return err;
}

test("delivers lines strictly in speaking order", async () => {
  const sent = [];
  const queue = new TranscriptDeliveryQueue(async (payload) => {
    sent.push(payload.arabic);
    await sleep(5);
  });

  queue.enqueue("s1", "one");
  queue.enqueue("s1", "two");
  queue.enqueue("s1", "three");

  await waitFor(() => queue.status().delivered === 3);
  assert.deepEqual(sent, ["one", "two", "three"]);
  assert.equal(queue.status().pending, 0);
});

test("retries a transient failure with the SAME idempotency id", async () => {
  const ids = [];
  let attempts = 0;
  const queue = new TranscriptDeliveryQueue(async (payload) => {
    ids.push(payload.client_utterance_id);
    attempts += 1;
    if (attempts === 1) throw retryableError(503);
  });

  queue.enqueue("s1", "line");
  await waitFor(() => queue.status().delivered === 1, 6000);

  assert.equal(attempts, 2, "one retry, then success");
  assert.equal(new Set(ids).size, 1, "the retry reuses the same id");
  assert.equal(queue.status().failed, 0);
});

test("does not retry a client error and reports it", async () => {
  let attempts = 0;
  const queue = new TranscriptDeliveryQueue(async () => {
    attempts += 1;
    throw retryableError(422);
  });

  queue.enqueue("s1", "line");
  await waitFor(() => queue.status().failed === 1);

  assert.equal(attempts, 1, "422 is permanent - no retry storm");
  assert.match(queue.status().lastError ?? "", /not delivered/i);
});

test("drops the OLDEST line when the backlog overflows, and says so", async () => {
  const sent = [];
  let release;
  const gate = new Promise((resolve) => {
    release = resolve;
  });
  const queue = new TranscriptDeliveryQueue(
    async (payload) => {
      sent.push(payload.arabic);
      await gate;
    },
    2, // maxQueue
    3,
  );

  queue.enqueue("s1", "first"); // goes in flight and blocks
  await sleep(10);
  queue.enqueue("s1", "second");
  queue.enqueue("s1", "third"); // overflow -> "second" is dropped
  assert.match(queue.status().lastError ?? "", /overflow/i);

  release();
  await waitFor(() => queue.status().pending === 0);
  assert.deepEqual(sent, ["first", "third"]);
});

test("cancel() discards queued work and ignores an in-flight result", async () => {
  let resolveSend;
  const inflight = new Promise((resolve) => {
    resolveSend = resolve;
  });
  const queue = new TranscriptDeliveryQueue(async () => {
    await inflight;
  });

  queue.enqueue("s1", "line");
  await sleep(10);
  queue.cancel();
  resolveSend();
  await sleep(30);

  assert.equal(queue.status().pending, 0);
  assert.equal(queue.status().delivered, 0, "a cancelled delivery is not counted");
});

test("empty text is never queued", () => {
  const queue = new TranscriptDeliveryQueue(async () => undefined);
  assert.equal(queue.enqueue("s1", "   "), false);
  assert.equal(queue.status().pending, 0);
});
