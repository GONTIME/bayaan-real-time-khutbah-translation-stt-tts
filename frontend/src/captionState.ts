/* D-2 (Phase 0): caption display resolution for progressive (partial) captions.
 *
 * The server publishes a caption in stages: one event per language as soon as
 * that language clears the gate, marked `partial: true`, then a final event with
 * every target (BUG-LAT-2). A partial event has no entry for languages that are
 * still being translated - and that absence is NOT a refusal.
 *
 * The old rendering mapped a missing language to the "unavailable" placeholder,
 * so every phone briefly showed the red failure style (and an empty string)
 * before the translation arrived. This module keeps the two states apart and
 * keeps the previous final line visible while the new one is still pending.
 *
 * Pure module: no DOM, no React - unit-tested with Node's test runner.
 */

import type { CaptionTarget } from "./ws";

export type RoomCaption = {
  sequence: number;
  arabic: string;
  targets: Record<string, CaptionTarget>;
  /** True while the server is still filling in languages for this line. */
  partial?: boolean;
};

export type DisplayState = "ok" | "pending" | "unavailable";

export type DisplayCaption = {
  /** Sequence of the caption this text belongs to. */
  sequence: number;
  text: string;
  state: DisplayState;
  speak: boolean;
  /** Set when the newest line is pending and the text shown is an older line's. */
  staleFrom?: number;
};

/** Placeholder for a language that has not been produced yet. */
export const PENDING_TEXT = "…";

/** One caption, one language, no history. */
export function resolveCaption(caption: RoomCaption, lang: string): DisplayCaption {
  const target = caption.targets[lang];
  if (target) {
    return {
      sequence: caption.sequence,
      text: target.text,
      state: target.state === "ok" ? "ok" : "unavailable",
      speak: target.speak === true,
    };
  }
  if (caption.partial) {
    return { sequence: caption.sequence, text: "", state: "pending", speak: false };
  }
  // Final event without this language: the room does not broadcast it.
  return { sequence: caption.sequence, text: "", state: "unavailable", speak: false };
}

/**
 * The text to show for `lang`, given the room's captions ordered oldest-first.
 *
 * While the newest caption is still pending for this language, the previous
 * final text is returned with `state: "pending"` and `staleFrom` set, so the UI
 * can dim it instead of blanking the line. Returns `null` when there is nothing
 * to show at all.
 */
export function resolveVisibleCaption(
  captions: RoomCaption[],
  lang: string
): DisplayCaption | null {
  if (captions.length === 0) return null;
  const newest = resolveCaption(captions[captions.length - 1], lang);
  if (newest.state !== "pending") return newest;
  for (let i = captions.length - 2; i >= 0; i--) {
    const older = resolveCaption(captions[i], lang);
    if (older.state === "ok") {
      return { ...older, state: "pending", staleFrom: older.sequence };
    }
  }
  return newest;
}

/** Whether this caption should be announced / written to history. */
export function isFinal(caption: RoomCaption): boolean {
  return caption.partial !== true;
}
