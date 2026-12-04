import test from "node:test";
import assert from "node:assert/strict";

const {
  RECONNECT_DELAYS_MS,
  MAX_RECONNECT_ATTEMPTS,
  reconnectDelay,
  isFatalIngestClose,
  isRetryable,
  ingestCloseReason,
} = await import("../dist-tests/ingestPolicy.js");

test("the first retry is eager so the blind window stays short", () => {
  assert.equal(reconnectDelay(0), 100);
  assert.equal(RECONNECT_DELAYS_MS[0], 100);
});

test("delays back off and then clamp instead of growing without limit", () => {
  assert.equal(reconnectDelay(1), 250);
  assert.equal(reconnectDelay(2), 500);
  assert.equal(reconnectDelay(3), 1000);
  // Past the table: stay at the last step, never grow unbounded.
  assert.equal(reconnectDelay(4), 1000);
  assert.equal(reconnectDelay(99), 1000);
});

test("a negative attempt is treated as the first", () => {
  assert.equal(reconnectDelay(-3), 100);
});

test("dead credentials and disabled features are not retried", () => {
  // Reconnecting cannot fix these; the operator must see the real reason.
  for (const code of [4401, 4404, 4430]) {
    assert.equal(isFatalIngestClose(code), true, `code ${code}`);
    assert.equal(isRetryable(code), false, `code ${code}`);
  }
});

test("a lost network or a server hiccup IS retried", () => {
  // 1006: the socket died without a close frame (Wi-Fi blip).
  // 1011: the server pipeline failed; it may recover.
  // 4409: the session is momentarily not LIVE.
  // 4429: rate limited; retry after the pause.
  for (const code of [1006, 1001, 1011, 4409, 4429]) {
    assert.equal(isFatalIngestClose(code), false, `code ${code}`);
    assert.equal(isRetryable(code), true, `code ${code}`);
  }
});

test("messages name the cause for known codes and never leak an empty string", () => {
  assert.match(ingestCloseReason(4401), /log in again/);
  assert.match(ingestCloseReason(4409), /no longer LIVE/);
  assert.match(ingestCloseReason(1011), /pipeline failed/);
  assert.match(ingestCloseReason(4999), /code 4999/);
});

test("the attempt budget is the length of the backoff table", () => {
  assert.equal(MAX_RECONNECT_ATTEMPTS, RECONNECT_DELAYS_MS.length);
});
