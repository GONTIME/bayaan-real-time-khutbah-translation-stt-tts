/**
 * Pure live-feed state helper for the Operator Dashboard (Stage 3: M3).
 *
 * Caps in-memory operator feed rows (preventing unbounded DOM growth during
 * multi-hour sermons) and pre-formats ``displayTime`` once on ingest instead of
 * re-running ``new Date(...).toLocaleTimeString()`` on every render.
 */

import type { CaptionTarget } from "./ws";

export const MAX_LIVE_FEED_ITEMS = 500;

export type LiveFeedItem = {
  sequence: number;
  arabic: string;
  targets: Record<string, CaptionTarget>;
  createdAt: string;
  displayTime: string;
  source?: string;
  contentType?: string;
  /** D-2 (Phase 0): true while the server is still filling in languages. */
  partial?: boolean;
};

export type IncomingFeedCaption = {
  sequence: number;
  arabic: string;
  targets: Record<string, CaptionTarget>;
  createdAt: string;
  partial?: boolean;
};

function formatDisplayTime(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleTimeString();
}

/**
 * Upsert a caption by sequence number (replacing any earlier partial snapshot),
 * pre-formatting its display timestamp once and keeping at most ``maxItems``
 * newest rows.
 */
export function upsertLiveFeed(
  prev: readonly LiveFeedItem[],
  incoming: IncomingFeedCaption,
  maxItems: number = MAX_LIVE_FEED_ITEMS
): LiveFeedItem[] {
  const item: LiveFeedItem = {
    sequence: incoming.sequence,
    arabic: incoming.arabic,
    targets: incoming.targets,
    createdAt: incoming.createdAt,
    displayTime: formatDisplayTime(incoming.createdAt),
    partial: incoming.partial === true,
  };
  const next = prev.filter((c) => c.sequence !== item.sequence);
  next.push(item);
  if (next.length > maxItems) {
    return next.slice(next.length - maxItems);
  }
  return next;
}
