import test from "node:test";
import assert from "node:assert/strict";

const { microphoneGuidance, isLocalHostname, DEFAULT_HTTPS_PORT } = await import(
  "../dist-tests/secureContext.js"
);

const lanPhone = {
  hostname: "192.168.1.17",
  protocol: "http:",
  secureContext: false,
  httpsPort: 8443,
};

test("localhost over http is a secure context and needs no guidance", () => {
  assert.equal(
    microphoneGuidance({ ...lanPhone, hostname: "localhost", secureContext: false }),
    null
  );
  assert.equal(
    microphoneGuidance({ ...lanPhone, hostname: "127.0.0.1", secureContext: false }),
    null
  );
});

test("https anywhere is fine even without an explicit secure context flag", () => {
  assert.equal(
    microphoneGuidance({
      hostname: "192.168.1.17",
      protocol: "https:",
      secureContext: true,
      httpsPort: 8443,
    }),
    null
  );
});

test("a phone on http gets the https address of the same host", () => {
  const guidance = microphoneGuidance(lanPhone);
  assert.ok(guidance);
  assert.equal(guidance.reason, "insecure-http");
  assert.equal(guidance.secureUrl, "https://192.168.1.17:8443");
  // The message must name the address, not just say "not secure".
  assert.match(guidance.message, /https:\/\/192\.168\.1\.17:8443/);
});

test("the server-reported port is used when it differs from the default", () => {
  const guidance = microphoneGuidance({ ...lanPhone, httpsPort: 9443 });
  assert.equal(guidance?.secureUrl, "https://192.168.1.17:9443");
});

test("an unknown port falls back to the documented default", () => {
  const guidance = microphoneGuidance({ ...lanPhone, httpsPort: null });
  assert.equal(guidance?.secureUrl, `https://192.168.1.17:${DEFAULT_HTTPS_PORT}`);
});

test("https with a rejected certificate asks for trust, not for a new URL", () => {
  const guidance = microphoneGuidance({
    hostname: "192.168.1.17",
    protocol: "https:",
    secureContext: false,
    httpsPort: 8443,
  });
  assert.ok(guidance);
  assert.equal(guidance.reason, "untrusted-certificate");
  assert.equal(guidance.secureUrl, null);
});

test("hostname matching is case-insensitive and trimmed", () => {
  assert.equal(isLocalHostname("  LOCALHOST "), true);
  assert.equal(isLocalHostname("[::1]"), true);
  assert.equal(isLocalHostname("192.168.1.17"), false);
});
