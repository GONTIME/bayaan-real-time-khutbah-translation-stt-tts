import test from "node:test";
import assert from "node:assert/strict";

const {
  WORKLET_BATCH_SAMPLES,
  RECONNECT_BUFFER_MAX_BYTES,
  PcmRingBuffer,
  PcmBatchAccumulator,
} = await import("../dist-tests/pcmBuffer.js");

const { MAX_LIVE_FEED_ITEMS, upsertLiveFeed } = await import(
  "../dist-tests/liveFeed.js"
);

test("worklet batch accumulator groups 128-sample quanta into 40ms (640-sample) frames", () => {
  assert.equal(WORKLET_BATCH_SAMPLES, 640);
  const acc = new PcmBatchAccumulator(WORKLET_BATCH_SAMPLES);
  const emitted = [];
  // 10 render quanta of 128 samples = 1,280 samples -> exactly 2 frames (25 FPS @ 16 kHz)
  for (let q = 0; q < 10; q++) {
    const f32 = new Float32Array(128).fill(q < 5 ? 0.5 : -0.5);
    emitted.push(...acc.pushFloat32(f32));
  }
  assert.equal(emitted.length, 2);
  assert.equal(emitted[0].length, 640);
  assert.equal(emitted[1].length, 640);
  assert.ok(emitted[0][0] > 16000 && emitted[0][0] < 16400);
  assert.ok(emitted[1][0] < -16000 && emitted[1][0] > -16400);
});

test("PCM reconnect ring buffer preserves chronological order and evicts oldest past 4s cap", () => {
  assert.equal(RECONNECT_BUFFER_MAX_BYTES, 128 * 1024);
  const ring = new PcmRingBuffer(16); // small test cap: 4 chunks of 4 bytes each

  const mk = (tag) => new Uint8Array([tag, tag, tag, tag]).buffer;
  assert.equal(ring.push(mk(1)), 0);
  assert.equal(ring.push(mk(2)), 0);
  assert.equal(ring.push(mk(3)), 0);
  assert.equal(ring.push(mk(4)), 0);
  assert.equal(ring.byteLength, 16);

  // Pushing 5th chunk evicts oldest (1) and retains [2, 3, 4, 5] in order.
  assert.equal(ring.push(mk(5)), 1);
  assert.equal(ring.byteLength, 16);

  const drained = ring.drain().map((b) => new Uint8Array(b)[0]);
  assert.deepEqual(drained, [2, 3, 4, 5]);
  assert.equal(ring.byteLength, 0);
  assert.equal(ring.length, 0);
});

test("liveFeed caps at 500 items, updates partials in place, and pre-formats displayTime", () => {
  assert.equal(MAX_LIVE_FEED_ITEMS, 500);
  let feed = [];
  for (let seq = 1; seq <= 510; seq++) {
    feed = upsertLiveFeed(feed, {
      sequence: seq,
      arabic: `line ${seq}`,
      targets: { en: { text: `en ${seq}`, state: "ok", speak: false } },
      createdAt: "2026-12-03T12:00:00.000Z",
      partial: seq === 510,
    });
  }
  assert.equal(feed.length, 500);
  assert.equal(feed[0].sequence, 11);
  assert.equal(feed[feed.length - 1].sequence, 510);
  assert.equal(feed[feed.length - 1].partial, true);
  assert.ok(feed[0].displayTime.length > 0);

  // Finalizing sequence 510 replaces the partial without growing length
  feed = upsertLiveFeed(feed, {
    sequence: 510,
    arabic: "line 510",
    targets: {
      en: { text: "en 510", state: "ok", speak: false },
      it: { text: "it 510", state: "ok", speak: false },
    },
    createdAt: "2026-12-03T12:00:00.000Z",
    partial: false,
  });
  assert.equal(feed.length, 500);
  assert.equal(feed[feed.length - 1].partial, false);
  assert.equal(Object.keys(feed[feed.length - 1].targets).length, 2);
});
