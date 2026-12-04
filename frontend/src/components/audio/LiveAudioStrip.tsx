/**
 * Isolated rAF-throttled VU meter strip (Stage 3: C2).
 *
 * Decouples real-time microphone RMS updates from Dashboard root state so
 * audio capture triggers ZERO Dashboard root re-renders (down from 125 Hz).
 */

import { memo, useEffect, useState } from "react";
import { VUMeter } from "./VUMeter";

export interface AudioLevelChannel {
  emit(rms: number): void;
  subscribe(listener: (rms: number) => void): () => void;
  latest(): number;
}

export function createAudioLevelChannel(): AudioLevelChannel {
  let current = 0;
  const listeners = new Set<(rms: number) => void>();
  return {
    emit(rms: number): void {
      current = rms;
      for (const listener of listeners) {
        listener(rms);
      }
    },
    subscribe(listener: (rms: number) => void): () => void {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    latest(): number {
      return current;
    },
  };
}

interface LiveAudioStripProps {
  channel: AudioLevelChannel;
}

export const LiveAudioStrip = memo(function LiveAudioStrip({
  channel,
}: LiveAudioStripProps) {
  const [level, setLevel] = useState(() => channel.latest());

  useEffect(() => {
    let pending = channel.latest();
    let rendered = pending;
    let rafId: number | null = null;

    const flush = () => {
      rafId = null;
      if (Math.abs(pending - rendered) >= 0.005 || (pending === 0 && rendered !== 0)) {
        rendered = pending;
        setLevel(pending);
      }
    };

    const unsubscribe = channel.subscribe((rms) => {
      pending = rms;
      if (rafId === null) {
        rafId = window.requestAnimationFrame(flush);
      }
    });

    return () => {
      unsubscribe();
      if (rafId !== null) {
        window.cancelAnimationFrame(rafId);
      }
    };
  }, [channel]);

  return <VUMeter level={level} />;
});
