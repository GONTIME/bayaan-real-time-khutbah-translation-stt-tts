/**
 * Pure PCM buffering primitives for browser audio capture (Stage 3: C2 / M6).
 *
 * Kept free of DOM/React imports so Node's test runner verifies exact ring-buffer
 * overflow, ordering, and frame-batching math directly.
 */

/** 640 samples @ 16 kHz = 40 ms = 25 FPS (exactly 2x backend's 20 ms VAD frames). */
export const WORKLET_BATCH_SAMPLES = 640;

/** 4 seconds of 16 kHz mono 16-bit PCM = 128,000 bytes (rounded to 128 KiB). */
export const RECONNECT_BUFFER_MAX_BYTES = 128 * 1024;

/**
 * Bounded FIFO ring buffer of raw PCM ArrayBuffers used during transient
 * ingest-WebSocket reconnects. When full, evicts the OLDEST chunks so the
 * most recent 4 seconds of speech are preserved and flushed on reconnect.
 */
export class PcmRingBuffer {
  private readonly maxBytes: number;
  private chunks: ArrayBuffer[] = [];
  private totalBytes = 0;

  constructor(maxBytes: number = RECONNECT_BUFFER_MAX_BYTES) {
    this.maxBytes = Math.max(1, Math.floor(maxBytes));
  }

  get byteLength(): number {
    return this.totalBytes;
  }

  get length(): number {
    return this.chunks.length;
  }

  /**
   * Append one PCM chunk. Returns the number of oldest chunks evicted to stay
   * within ``maxBytes`` (0 when the buffer had room).
   */
  push(chunk: ArrayBuffer): number {
    const size = chunk.byteLength;
    if (size === 0) return 0;
    if (size > this.maxBytes) {
      // Single chunk larger than the whole budget: keep only its trailing tail.
      const evicted = this.chunks.length;
      const tail = chunk.slice(size - this.maxBytes);
      this.chunks = [tail];
      this.totalBytes = tail.byteLength;
      return evicted;
    }
    let evicted = 0;
    while (this.chunks.length > 0 && this.totalBytes + size > this.maxBytes) {
      const oldest = this.chunks.shift()!;
      this.totalBytes -= oldest.byteLength;
      evicted += 1;
    }
    this.chunks.push(chunk);
    this.totalBytes += size;
    return evicted;
  }

  /** Return all buffered chunks in chronological order and empty the buffer. */
  drain(): ArrayBuffer[] {
    const out = this.chunks;
    this.chunks = [];
    this.totalBytes = 0;
    return out;
  }

  clear(): void {
    this.chunks = [];
    this.totalBytes = 0;
  }
}

/**
 * Pure reference implementation of the AudioWorklet's fixed-size Float32 -> Int16
 * batch accumulator (640 samples = 40 ms @ 16 kHz).
 */
export class PcmBatchAccumulator {
  private readonly batchSamples: number;
  private buf: Int16Array;
  private offset = 0;

  constructor(batchSamples: number = WORKLET_BATCH_SAMPLES) {
    this.batchSamples = Math.max(1, Math.floor(batchSamples));
    this.buf = new Int16Array(this.batchSamples);
  }

  pushFloat32(input: Float32Array): Int16Array[] {
    const ready: Int16Array[] = [];
    for (let i = 0; i < input.length; i++) {
      const clamped = Math.max(-1, Math.min(1, input[i]));
      this.buf[this.offset++] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
      if (this.offset === this.batchSamples) {
        ready.push(this.buf);
        this.buf = new Int16Array(this.batchSamples);
        this.offset = 0;
      }
    }
    return ready;
  }
}
