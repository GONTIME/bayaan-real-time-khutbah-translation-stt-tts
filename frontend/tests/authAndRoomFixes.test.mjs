import assert from "node:assert/strict";
import test from "node:test";

import {
  clearAuth,
  getStoredToken,
  isAuthenticated,
  saveAuth,
  shouldClearOperatorSession,
} from "../dist-tests/auth.js";

function installFakeLocalStorage() {
  const store = new Map();
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
    clear: () => store.clear(),
  };
  return store;
}

function makeFakeToken(expDate) {
  const payload = JSON.stringify({
    sub: "admin",
    exp: expDate.toISOString(),
    iat: new Date(expDate.getTime() - 3600_000).toISOString(),
  });
  const b64 = Buffer.from(payload, "utf8")
    .toString("base64")
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/g, "");
  return `${b64}.deadbeef`;
}

test("expired operator token in localStorage is rejected and purged automatically", () => {
  const store = installFakeLocalStorage();
  const expired = makeFakeToken(new Date(Date.now() - 60_000));
  saveAuth(expired, "admin");

  assert.equal(isAuthenticated(), false);
  assert.equal(getStoredToken(), null);
  assert.equal(store.has("bayaan_operator_token"), false);
});

test("valid unexpired operator token is accepted", () => {
  installFakeLocalStorage();
  const future = makeFakeToken(new Date(Date.now() + 3600_000));
  saveAuth(future, "admin");

  assert.equal(isAuthenticated(), true);
  assert.equal(getStoredToken(), future);
  clearAuth();
});

test("shouldClearOperatorSession catches both 401 and token-rejected 403", () => {
  assert.equal(shouldClearOperatorSession(401, "Authentication required"), true);
  assert.equal(shouldClearOperatorSession(403, "Invalid or expired operator token"), true);
  assert.equal(shouldClearOperatorSession(403, "Invalid admin credentials"), true);
  assert.equal(shouldClearOperatorSession(403, "some non-auth business error"), false);
  assert.equal(shouldClearOperatorSession(200, "ok"), false);
});
