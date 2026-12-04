import test from "node:test";
import assert from "node:assert/strict";

const { resolveCaption, resolveVisibleCaption, isFinal, PENDING_TEXT } = await import(
  "../dist-tests/captionState.js"
);

const ok = (text) => ({ text, state: "ok", speak: false });
const unavailable = (text) => ({ text, state: "unavailable", speak: false });

test("a partial caption with no entry for the language is pending, not unavailable", () => {
  const caption = { sequence: 2, arabic: "بسم الله", targets: { it: ok("In nome") }, partial: true };
  const shown = resolveCaption(caption, "en");
  assert.equal(shown.state, "pending");
  assert.equal(shown.text, "");
});

test("a final caption with no entry for the language is unavailable", () => {
  const caption = { sequence: 2, arabic: "بسم الله", targets: { it: ok("In nome") }, partial: false };
  assert.equal(resolveCaption(caption, "en").state, "unavailable");
});

test("a real refusal stays a refusal even on a partial event", () => {
  const caption = {
    sequence: 2,
    arabic: "بسم الله",
    targets: { en: unavailable("Translation unavailable") },
    partial: true,
  };
  const shown = resolveCaption(caption, "en");
  assert.equal(shown.state, "unavailable");
  assert.equal(shown.text, "Translation unavailable");
});

test("the previous final line stays visible while the new one is pending", () => {
  const captions = [
    { sequence: 1, arabic: "آية", targets: { en: ok("Verse one") }, partial: false },
    { sequence: 2, arabic: "آية أخرى", targets: { it: ok("Versetto") }, partial: true },
  ];
  const shown = resolveVisibleCaption(captions, "en");
  assert.equal(shown.text, "Verse one");
  assert.equal(shown.state, "pending");
  assert.equal(shown.staleFrom, 1);
});

test("the pending line replaces the old text as soon as its language arrives", () => {
  const captions = [
    { sequence: 1, arabic: "آية", targets: { en: ok("Verse one") }, partial: false },
    { sequence: 2, arabic: "آية أخرى", targets: { en: ok("Verse two") }, partial: true },
  ];
  const shown = resolveVisibleCaption(captions, "en");
  assert.equal(shown.text, "Verse two");
  assert.equal(shown.state, "ok");
  assert.equal(shown.staleFrom, undefined);
});

test("with no earlier text the pending state is returned, never the fallback", () => {
  const captions = [{ sequence: 1, arabic: "آية", targets: {}, partial: true }];
  const shown = resolveVisibleCaption(captions, "en");
  assert.equal(shown.state, "pending");
  assert.equal(shown.text, "");
  // The UI substitutes the placeholder itself; the module never invents text.
  assert.equal(PENDING_TEXT, "…");
});

test("an empty caption list resolves to null", () => {
  assert.equal(resolveVisibleCaption([], "en"), null);
});

test("a refusal on the newest line is shown, not masked by older text", () => {
  const captions = [
    { sequence: 1, arabic: "آية", targets: { en: ok("Verse one") }, partial: false },
    { sequence: 2, arabic: "آية أخرى", targets: { en: unavailable("Translation unavailable") }, partial: false },
  ];
  const shown = resolveVisibleCaption(captions, "en");
  assert.equal(shown.state, "unavailable");
  assert.equal(shown.text, "Translation unavailable");
});

test("isFinal distinguishes partial from final events", () => {
  assert.equal(isFinal({ partial: true }), false);
  assert.equal(isFinal({ partial: false }), true);
  assert.equal(isFinal({}), true);
});
