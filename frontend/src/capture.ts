/* PC audio input from the browser (ADR-0014, BAYAAN_MASTER_SPEC.md §190).

   Lets the operator use THIS PC's microphone as the live khutbah source when
   the server is configured for ``browser`` capture mode. The captured audio is
   resampled by the browser to 16 kHz mono (``AudioContext({sampleRate:16000})``
   requests the exact rate the pipeline expects, §184 - the server never
   resamples), converted to signed 16-bit little-endian PCM by an AudioWorklet,
   and streamed as raw binary frames over the operator ingest WebSocket
   ``/ws/sessions/{id}/ingest``. The server reframes the bytes and runs the SAME
   safety/translation pipeline as any other input (§0 rule 5 - no weaker path).

   Requirements mirrored from the browser platform:
   - a secure context (https or localhost) is required for getUserMedia (§194);
   - a user gesture (the operator pressing "Start") is required both for mic
     permission and to satisfy autoplay policy.
   Failures (permission denied, no secure context, no worklet support) surface
   as an ``error`` string - honest, never faked (§0 rule 8).
*/

// PCM worklet: converts the mic's Float32 samples to int16 LE frames and posts
// them to the main thread. Defined as a string so it needs no separate file
// (loaded via a Blob URL), keeping the module self-contained.
/**
 * ADR-0026: one message for the browser-only refusal. ``getUserMedia`` is
 * absent (not merely denied) on a non-secure origin, so the operator must be
 * pointed at the HTTPS address instead of being told to check their headset.
 */
export const MICROPHONE_BLOCKED =
  "Microphone blocked by the browser: capture is only allowed on HTTPS or " +
  `localhost. Open https://${location.hostname}:8443 (the Control Panel shows ` +
  "the exact address) and accept the certificate warning once.";

import {
  PcmRingBuffer,
  RECONNECT_BUFFER_MAX_BYTES,
  WORKLET_BATCH_SAMPLES,
} from "./pcmBuffer";

const WORKLET_SRC = `
class PcmCaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._batchSize = ${WORKLET_BATCH_SAMPLES};
    this._buf = new Int16Array(this._batchSize);
    this._offset = 0;
  }
  process(inputs) {
    const input = inputs[0];
    if (input && input[0] && input[0].length) {
      const f32 = input[0];
      for (let i = 0; i < f32.length; i++) {
        const s = Math.max(-1, Math.min(1, f32[i]));
        this._buf[this._offset++] = s < 0 ? s * 0x8000 : s * 0x7fff;
        if (this._offset === this._batchSize) {
          const out = this._buf;
          this._buf = new Int16Array(this._batchSize);
          this._offset = 0;
          this.port.postMessage(out.buffer, [out.buffer]);
        }
      }
    }
    return true;
  }
}
registerProcessor("pcm-capture", PcmCaptureProcessor);
`;

import { wsProtocols } from "./wsAuth";

function ingestWsUrl(sessionId: string): string {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  // BUG-TOKEN-003: the operator token no longer travels in the URL (uvicorn
  // logs the full request target). It is sent as a WebSocket subprotocol, which
  // a browser CAN set and which no access log records.
  return `${proto}://${location.host}/ws/sessions/${sessionId}/ingest`;
}

/** Honest capture state surfaced to the operator UI (never faked). */
export type CaptureState =
  | "idle"
  | "starting"
  | "active"
  | "degraded"
  | "reconnecting"
  | "stopping"
  | "failed";

/** Audio DSP profile for browser mic capture:
 *  - "clean"  (default): preserves raw mosque mixer / quiet room dynamics (AGC off).
 *  - "filtered": enables WebRTC AGC/NS/AEC for noisy built-in laptop mics. */
export type MicAudioProfile = "clean" | "filtered";

export type CaptureIssue = {
  code: string;
  message: string;
  retryable: boolean;
  fatal?: boolean;
  at: number;
};

/** Server ingest close codes are classified in one place (ADR-0027). */
// ADR-0027: the SAME backoff/close-code policy as the Web Speech recogniser, so
// an ASR option change can never leave one input path recovering differently.
import {
  MAX_RECONNECT_ATTEMPTS,
  ingestCloseReason,
  isFatalIngestClose,
  reconnectDelay,
} from "./ingestPolicy";

// Bounded client-side send buffer. When the server cannot drain frames we SHED
// audio (the oldest speech is already stale, §88) instead of killing the
// microphone: a dead mic in the middle of a khutbah is worse than a gap. The
// cap only exists so memory cannot grow without limit (§149).
const MAX_BUFFERED_BYTES = 8 * 1024 * 1024;

export class MicCapture {
  private ctx: AudioContext | null = null;
  private stream: MediaStream | null = null;
  private worklet: AudioWorkletNode | null = null;
  private source: MediaStreamAudioSourceNode | null = null;
  private socket: WebSocket | null = null;
  private running = false;
  // ADR-0027: enough state to re-open the ingest socket after a transient close
  // without asking the operator to press Start again mid-khutbah.
  private sessionId: string | null = null;
  private authToken: string | undefined;
  private reconnectAttempts = 0;
  private reconnectTimer: number | null = null;
  private reconnects = 0;
  private onLevelCallback: ((rms: number) => void) | null = null;
  private onStateCallback: ((state: CaptureState) => void) | null = null;
  private onErrorCallback: ((issue: CaptureIssue) => void) | null = null;
  private onStatusCallback: ((issue: CaptureIssue) => void) | null = null;
  // Stage 3 (M6): bounded 4 s PCM ring buffer so brief Wi-Fi/reconnect blips
  // flush seamlessly instead of immediately dropping speech frames.
  private readonly reconnectBuffer = new PcmRingBuffer(RECONNECT_BUFFER_MAX_BYTES);
  // §149/§88 backpressure accounting: frames shed because the server is behind,
  // and whether the operator has already been told (never repeat the warning).
  private droppedFrames = 0;
  private backpressureReported = false;
  // BUG-MIC-002: what actually left this machine. "The microphone is on" and
  // "audio is reaching the server" are different facts, and the cockpit could
  // only report the first - so a stream that never opened looked identical to a
  // working one. Counted here, read by the cockpit.
  private sentFrames = 0;
  private sentBytes = 0;

  isRunning(): boolean {
    return this.running;
  }

  /** Frames handed to the server, frames shed, and transport reconnects. */
  stats(): {
    sentFrames: number;
    sentBytes: number;
    droppedFrames: number;
    reconnects: number;
  } {
    return {
      sentFrames: this.sentFrames,
      sentBytes: this.sentBytes,
      droppedFrames: this.droppedFrames,
      reconnects: this.reconnects,
    };
  }

  setLevelCallback(cb: ((rms: number) => void) | null): void {
    this.onLevelCallback = cb;
  }

  setStateCallback(cb: ((state: CaptureState) => void) | null): void {
    this.onStateCallback = cb;
  }

  setErrorCallback(cb: ((issue: CaptureIssue) => void) | null): void {
    this.onErrorCallback = cb;
  }

  /** Non-fatal operational notices (e.g. backpressure, stream reconnected). */
  setStatusCallback(cb: ((issue: CaptureIssue) => void) | null): void {
    this.onStatusCallback = cb;
  }

  private setState(state: CaptureState): void {
    this.onStateCallback?.(state);
  }

  private notifyStatus(code: string, message: string): void {
    const issue: CaptureIssue = {
      code,
      message,
      retryable: true,
      fatal: false,
      at: Date.now(),
    };
    if (this.onStatusCallback) {
      this.onStatusCallback(issue);
    } else {
      this.onErrorCallback?.(issue);
    }
  }

  private fail(code: string, message: string, retryable = true): void {
    this.setState("failed");
    this.onErrorCallback?.({ code, message, retryable, fatal: true, at: Date.now() });
  }

  private levelOf(data: ArrayBuffer): number {
    const samples = new Int16Array(data);
    let sum = 0;
    for (let i = 0; i < samples.length; i++) {
      const s = samples[i] / 32768;
      sum += s * s;
    }
    return Math.min(1, Math.sqrt(sum / Math.max(1, samples.length)) * 3);
  }

  /** Capture the PC mic and stream PCM frames to the session ingest channel. */
  async start(
    sessionId: string,
    sampleRate = 16000,
    onLevel?: ((rms: number) => void) | string,
    token?: string,
    audioProfile: MicAudioProfile = "clean"
  ): Promise<void> {
    if (this.running) return;
    // Allow start(sessionId, 16000, "<token>") overload.
    let levelCb: ((rms: number) => void) | undefined;
    let authToken = token;
    if (typeof onLevel === "string") {
      authToken = onLevel;
    } else if (onLevel) {
      levelCb = onLevel;
    }
    if (levelCb) this.onLevelCallback = levelCb;
    this.setState("starting");
    try {
      if (!navigator.mediaDevices?.getUserMedia) {
        // ADR-0026: the browser's secure-context rule, not a device problem.
        throw new Error(MICROPHONE_BLOCKED);
      }

      // 1. Ask the browser for exactly the pipeline's rate (§184). The request
      //    is not a guarantee: validate the ACTUAL context rate, because feeding
      //    48 kHz PCM as if it were 16 kHz would distort every transcription.
      const ctx = new AudioContext({ sampleRate });
      this.ctx = ctx;
      if (Math.abs(ctx.sampleRate - sampleRate) > 1) {
        throw new Error(
          `This browser opened the microphone at ${ctx.sampleRate} Hz, but the ` +
            `live pipeline requires ${sampleRate} Hz. Use Chrome/Edge, or the ` +
            "server-device capture path."
        );
      }
      if (ctx.state === "suspended") await ctx.resume();

      // 2. Open the microphone (must follow the operator's click gesture).
      // Clean/mixer mode turns off AGC so room noise is never amplified into ASR.
      const useFilters = audioProfile === "filtered";
      this.stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: useFilters,
          noiseSuppression: useFilters,
          autoGainControl: false,
        },
        video: false,
      });
      this.stream.getAudioTracks().forEach((track) => {
        track.onended = () => {
          if (this.running) {
            this.fail(
              "microphone_ended",
              "The microphone was disconnected or taken by another app. Reconnect it and start again."
            );
            void this.stop();
          }
        };
      });

      // 3. Load the PCM worklet.
      const blob = new Blob([WORKLET_SRC], { type: "application/javascript" });
      const url = URL.createObjectURL(blob);
      try {
        await ctx.audioWorklet.addModule(url);
      } finally {
        URL.revokeObjectURL(url);
      }
      this.worklet = new AudioWorkletNode(ctx, "pcm-capture");
      this.source = ctx.createMediaStreamSource(this.stream);
      this.source.connect(this.worklet);
      // Some browsers do not pull an unconnected audio graph. Keep the worklet
      // active through a ZERO-GAIN sink: metering/capture works without ever
      // playing the microphone back through the mosque speakers.
      const silentSink = ctx.createGain();
      silentSink.gain.value = 0;
      this.worklet.connect(silentSink);
      silentSink.connect(ctx.destination);

      // 4. Open the operator ingest WebSocket and wait until it is OPEN before
      //    capturing, so no audio is dropped before the channel is ready.
      this.running = true;
      this.sessionId = sessionId;
      this.authToken = authToken;
      this.reconnectAttempts = 0;
      await this.openSocket(sessionId, authToken);

      this.worklet.port.onmessage = (event: MessageEvent<ArrayBuffer>) => {
        if (this.socket && this.socket.readyState === WebSocket.OPEN) {
          if (this.socket.bufferedAmount > MAX_BUFFERED_BYTES) {
            // BUG-ASR-1: shed the frame and keep capturing. The server is behind
            // (a 12-language line takes seconds), so the audio in flight is
            // already too old to caption; killing the microphone here is what
            // made server-side ASR look broken in every browser.
            this.droppedFrames += 1;
            if (!this.backpressureReported) {
              this.backpressureReported = true;
              this.setState("degraded");
              this.notifyStatus(
                "network_backpressure",
                "The server is behind on transcription; a few frames of audio " +
                  "were skipped to keep the session alive. Captions continue."
              );
            }
          } else {
            if (this.backpressureReported) {
              // Caught up: clear the warning state, keep capturing.
              this.backpressureReported = false;
              this.setState("active");
            }
            this.socket.send(event.data);
            this.sentFrames += 1;
            this.sentBytes += event.data.byteLength;
          }
        } else if (this.running) {
          // Stage 3 (M6): retain up to 4 s of PCM across transient reconnects
          // and flush on socket open; only count genuinely evicted frames.
          const evicted = this.reconnectBuffer.push(event.data);
          if (evicted > 0) {
            this.droppedFrames += evicted;
          }
        }
        if (this.onLevelCallback && event.data.byteLength > 0) {
          this.onLevelCallback(this.levelOf(event.data));
        }
      };
      this.setState("active");
    } catch (err) {
      // Transactional start: never leave the microphone/context allocated when
      // any step fails (previously a failed worklet/socket left the mic open).
      await this.releaseResources();
      const message = err instanceof Error ? err.message : String(err);
      this.fail("microphone_start_failed", message, true);
      throw err instanceof Error ? err : new Error(message);
    }
  }

  /**
   * Open the mic for VU-meter feedback ONLY: no ingest WebSocket, transcription,
   * or audio upload. Used by the pre-live test and, best-effort, alongside Web
   * Speech recognition (which does not expose input levels itself).
   */
  async startLevelOnly(
    sampleRate = 16000,
    onLevel?: (rms: number) => void
  ): Promise<void> {
    if (this.running) return;
    if (onLevel) this.onLevelCallback = onLevel;
    this.setState("starting");
    try {
      if (!navigator.mediaDevices?.getUserMedia) {
        throw new Error(MICROPHONE_BLOCKED);
      }

      const ctx = new AudioContext({ sampleRate });
      this.ctx = ctx;
      if (ctx.state === "suspended") await ctx.resume();

      this.stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
        video: false,
      });
      this.stream.getAudioTracks().forEach((track) => {
        track.onended = () => {
          if (this.running) {
            this.fail(
              "microphone_ended",
              "The microphone was disconnected or taken by another app. Reconnect it and start again."
            );
            void this.stop();
          }
        };
      });

      const blob = new Blob([WORKLET_SRC], { type: "application/javascript" });
      const url = URL.createObjectURL(blob);
      try {
        await ctx.audioWorklet.addModule(url);
      } finally {
        URL.revokeObjectURL(url);
      }
      this.worklet = new AudioWorkletNode(ctx, "pcm-capture");
      this.source = ctx.createMediaStreamSource(this.stream);
      this.source.connect(this.worklet);
      const silentSink = ctx.createGain();
      silentSink.gain.value = 0;
      this.worklet.connect(silentSink);
      silentSink.connect(ctx.destination);

      // No socket: frames are used only to compute RMS on this device.
      this.running = true;
      this.worklet.port.onmessage = (event: MessageEvent<ArrayBuffer>) => {
        if (this.onLevelCallback && event.data.byteLength > 0) {
          this.onLevelCallback(this.levelOf(event.data));
        }
      };
      this.setState("active");
    } catch (err) {
      await this.releaseResources();
      const message = err instanceof Error ? err.message : String(err);
      this.fail("level_meter_start_failed", message, true);
      throw err instanceof Error ? err : new Error(message);
    }
  }

  private openSocket(sessionId: string, token?: string): Promise<void> {
    return new Promise((resolve, reject) => {
      const socket = new WebSocket(ingestWsUrl(sessionId), wsProtocols(token));
      socket.binaryType = "arraybuffer";
      this.socket = socket;
      const timer = window.setTimeout(() => {
        reject(new Error("Timed out opening the audio stream to the server."));
        try {
          socket.close();
        } catch {
          /* ignore */
        }
      }, 5000);
      socket.onopen = () => {
        window.clearTimeout(timer);
        resolve();
      };
      socket.onerror = () => {
        window.clearTimeout(timer);
        reject(new Error("Could not open the audio stream to the server."));
      };
      socket.onclose = (ev) => {
        window.clearTimeout(timer);
        if (!this.running) return;
        if (isFatalIngestClose(ev.code)) {
          // A dead credential or a disabled feature will fail identically
          // forever; say so now instead of retrying five times.
          this.fail("stream_closed", ingestCloseReason(ev.code), false);
          void this.stop();
          return;
        }
        // ADR-0027: a transient close (Wi-Fi blip, server restart, 4409) must
        // NOT end the capture. Give up the microphone and the operator has to
        // notice and press Start - mid-khutbah, that is the rest of the sermon.
        this.scheduleReconnect(ev.code);
      };
    });
  }

  /** Retry the ingest socket with the shared backoff (ADR-0027). */
  private scheduleReconnect(code: number): void {
    if (!this.running || this.sessionId === null) return;
    if (this.reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) {
      this.fail(
        "stream_closed",
        `${ingestCloseReason(code)} Reconnecting failed ${this.reconnectAttempts} ` +
          "times - the microphone stopped. Check the network, then press " +
          "Start PC Microphone again.",
        true
      );
      void this.stop();
      return;
    }
    const delay = reconnectDelay(this.reconnectAttempts);
    this.reconnectAttempts += 1;
    this.setState("reconnecting");
    if (this.reconnectTimer !== null) window.clearTimeout(this.reconnectTimer);
    this.reconnectTimer = window.setTimeout(() => {
      this.reconnectTimer = null;
      void this.attemptReconnect(code);
    }, delay);
  }

  private async attemptReconnect(code: number): Promise<void> {
    if (!this.running || this.sessionId === null) return;
    try {
      await this.openSocket(this.sessionId, this.authToken);
    } catch {
      // The socket refused again: keep backing off while the budget lasts.
      this.scheduleReconnect(code);
      return;
    }
    if (!this.running) return;
    // Flush buffered reconnect PCM chunks in chronological order before resuming live send.
    const buffered = this.reconnectBuffer.drain();
    let flushedBytes = 0;
    if (this.socket && this.socket.readyState === WebSocket.OPEN) {
      for (const chunk of buffered) {
        if (this.socket.bufferedAmount > MAX_BUFFERED_BYTES) {
          this.droppedFrames += 1;
          continue;
        }
        this.socket.send(chunk);
        this.sentFrames += 1;
        this.sentBytes += chunk.byteLength;
        flushedBytes += chunk.byteLength;
      }
    }
    this.reconnectAttempts = 0;
    this.reconnects += 1;
    this.backpressureReported = false;
    this.setState("active");
    const recoveryNote =
      flushedBytes > 0
        ? ` Flushed ${(flushedBytes / 32000).toFixed(1)} s of buffered audio; captions continue.`
        : " Captions continue.";
    this.notifyStatus(
      "stream_reconnected",
      `Audio stream reconnected after a brief interruption (${ingestCloseReason(code)})${recoveryNote}`
    );
  }

  private async releaseResources(): Promise<void> {
    this.running = false;
    // ADR-0027: a pending reconnect must not resurrect the socket after the
    // operator stopped (that would leave the server receiving audio from a
    // microphone the UI says is off).
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.reconnectAttempts = 0;
    this.sessionId = null;
    this.authToken = undefined;
    this.backpressureReported = false;
    this.reconnectBuffer.clear();
    this.droppedFrames = 0;
    this.sentFrames = 0;
    this.sentBytes = 0;
    this.reconnects = 0;
    if (this.worklet) this.worklet.port.onmessage = null;
    this.socket?.close();
    this.socket = null;
    this.source?.disconnect();
    this.worklet?.disconnect();
    this.source = null;
    this.worklet = null;
    this.stream?.getTracks().forEach((t) => {
      t.onended = null;
      t.stop();
    });
    this.stream = null;
    await this.ctx?.close().catch(() => undefined);
    this.ctx = null;
  }

  /** Stop capture and release the mic + audio resources (idempotent). */
  async stop(): Promise<void> {
    if (!this.running && !this.ctx && !this.stream && !this.socket) {
      this.setState("idle");
      return;
    }
    this.setState("stopping");
    this.running = false;
    const socket = this.socket;
    if (socket && socket.readyState === WebSocket.OPEN) {
      // Graceful stop: ask the server to flush, and wait briefly for its ack so
      // the trailing utterance is not lost by an immediate TCP close.
      const acked = new Promise<void>((resolve) => {
        const timer = window.setTimeout(() => {
          socket.onmessage = null;
          resolve();
        }, 500);
        socket.onmessage = (ev) => {
          try {
            const message = JSON.parse(String(ev.data));
            if (message?.type === "stopped") {
              window.clearTimeout(timer);
              socket.onmessage = null;
              resolve();
            }
          } catch {
            /* binary audio frame; ignore */
          }
        };
      });
      try {
        socket.send(JSON.stringify({ type: "stop" }));
      } catch {
        /* socket may already be closed */
      }
      await acked;
    }
    await this.releaseResources();
    this.setState("idle");
  }
}

/**
 * Live Arabic speech recognition in the browser using the Web Speech API.
 * Transcribes the speaker's Arabic voice in real-time with zero backend latency.
 */
export class LiveArabicRecognizer {
  private recognition: any = null;
  private running = false;
  private onTranscriptCallback: ((text: string, isFinal: boolean) => void) | null = null;
  private onErrorCallback: ((err: string, fatal?: boolean) => void) | null = null;
  private onStateCallback: ((state: CaptureState) => void) | null = null;
  // Browser duplicate finals are de-duplicated by RESULT identity, never by
  // text: two genuinely repeated phrases ("الحمد لله" twice) must both be sent.
  private readonly processedResults = new WeakSet<object>();
  // A generation invalidates callbacks from a stopped/replaced session.
  private generation = 0;
  private restartTimer: number | null = null;
  /** Consecutive failed restart attempts since the last successful capture
      session. The Web Speech API ends its session after every final chunk, so
      we must restart eagerly; back off when the browser refuses to start, and
      reset on the next successful `onstart`. Previously a fixed 250ms single
      retry left a ~0.5s blind window after every transcribed chunk (voice
      spoken during that window was lost) and a throwing start() killed
      recognition silently until the operator restarted the mic. */
  private restartAttempts = 0;
  // The Web Speech API's "network" error means the browser vendor's cloud
  // recognizer is unreachable. Restarting on every `onend` just repeats the
  // error (and fills the operator log), so stop after three consecutive
  // failures and point the operator at the server-side path.
  private consecutiveNetworkErrors = 0;
  private lastNetworkErrorAt = 0;
  private networkStopReported = false;
  private readonly maxNetworkErrors = 3;
  private readonly networkErrorResetMs = 60_000;

  static isSupported(): boolean {
    return (
      typeof window !== "undefined" &&
      ("webkitSpeechRecognition" in window || "SpeechRecognition" in window)
    );
  }

  setStateCallback(cb: ((state: CaptureState) => void) | null): void {
    this.onStateCallback = cb;
  }

  start(
    onTranscript: (text: string, isFinal: boolean) => void,
    onError?: (err: string, fatal?: boolean) => void,
    lang = "ar-SA"
  ): void {
    if (this.running) return;
    const SpeechRec =
      (window as any).SpeechRecognition ||
      (window as any).webkitSpeechRecognition;

    if (!SpeechRec) {
      onError?.(
        "Browser Speech Recognition is not supported. Please use Google Chrome or Microsoft Edge.",
        true
      );
      return;
    }

    try {
      const generation = ++this.generation;
      const rec = new SpeechRec();
      rec.continuous = true;
      rec.interimResults = true;
      rec.lang = lang;
      this.consecutiveNetworkErrors = 0;
      this.lastNetworkErrorAt = 0;
      this.networkStopReported = false;
      this.restartAttempts = 0;

      this.onTranscriptCallback = onTranscript;
      this.onErrorCallback = onError || null;
      this.onStateCallback?.("starting");

      rec.onresult = (event: any) => {
        if (generation !== this.generation) return;
        // A delivered result proves the recognizer is working again; reset the
        // network/restart failure counters here, NOT in onstart (onstart fires
        // even when the service immediately fails with a network error).
        this.consecutiveNetworkErrors = 0;
        this.lastNetworkErrorAt = 0;
        this.networkStopReported = false;
        this.restartAttempts = 0;
        let interim = "";
        for (let i = event.resultIndex; i < event.results.length; i++) {
          const item = event.results[i];
          const transcript = item[0]?.transcript?.trim();
          if (!transcript) continue;

          if (item.isFinal) {
            // De-duplicate by RESULT identity (the same final event may be
            // re-delivered), never by text: repeated phrases are legitimate.
            if (this.processedResults.has(item)) continue;
            this.processedResults.add(item);
            this.onTranscriptCallback?.(transcript.replace(/\s+/g, " "), true);
          } else {
            interim += transcript + " ";
          }
        }
        if (interim.trim()) {
          this.onTranscriptCallback?.(interim.trim(), false);
        }
      };

      rec.onerror = (e: any) => {
        if (generation !== this.generation) return;
        // "aborted" and "no-speech" are benign lifecycle events the browser
        // fires around a session end; they are handled by the eager restart.
        if (e.error === "no-speech" || e.error === "aborted") return;
        if (e.error === "network") {
          const now = Date.now();
          if (now - this.lastNetworkErrorAt > this.networkErrorResetMs) {
            this.consecutiveNetworkErrors = 0;
          }
          this.lastNetworkErrorAt = now;
          this.consecutiveNetworkErrors += 1;
          if (this.consecutiveNetworkErrors >= this.maxNetworkErrors) {
            this.running = false;
            if (!this.networkStopReported) {
              this.networkStopReported = true;
              this.onStateCallback?.("failed");
              this.onErrorCallback?.(
                "Speech recognition cannot reach its cloud service. " +
                  "Stop/start the mic, or switch to server-side transcription.",
                true
              );
            }
          } else {
            this.onStateCallback?.("degraded");
            if (this.consecutiveNetworkErrors === 1) {
              this.onErrorCallback?.(
                "Speech recognition network error — retrying; if it persists, " +
                  "switch to server-side transcription.",
                false
              );
            }
          }
          return;
        }
        const fatal =
          e.error === "not-allowed" ||
          e.error === "service-not-allowed" ||
          e.error === "audio-capture";
        if (fatal) {
          this.running = false;
          this.onStateCallback?.("failed");
        } else {
          this.onStateCallback?.("degraded");
        }
        this.onErrorCallback?.(
          `Speech recognition error: ${e.error}`,
          fatal
        );
      };

      rec.onstart = () => {
        if (generation !== this.generation) return;
        // Do NOT reset restartAttempts or the network counter here: onstart
        // fires even when the vendor service is about to fail immediately.
        // A successful onresult (or an explicit stop/start) resets them.
        this.onStateCallback?.("active");
      };

      rec.onend = () => {
        if (generation !== this.generation) return;
        // The Web Speech API ends its session after every final chunk; a slow
        // single retry here is exactly the "voice is lost during the chunk
        // being sent" window. Restart eagerly with backoff instead.
        if (this.running) {
          this.onStateCallback?.("reconnecting");
          this.scheduleRestart();
        }
      };

      this.recognition = rec;
      this.running = true;
      rec.start();
    } catch (err) {
      this.running = false;
      this.onStateCallback?.("failed");
      onError?.(`Could not start speech recognition: ${String(err)}`, true);
    }
  }

  stop(): void {
    this.running = false;
    this.generation += 1; // invalidate any in-flight callbacks
    this.consecutiveNetworkErrors = 0;
    this.lastNetworkErrorAt = 0;
    this.networkStopReported = false;
    this.restartAttempts = 0;
    this.onStateCallback?.("idle");
    if (this.restartTimer) {
      window.clearTimeout(this.restartTimer);
      this.restartTimer = null;
    }
    if (this.recognition) {
      try {
        this.recognition.stop();
      } catch {
        /* ignore */
      }
      this.recognition = null;
    }
  }

  /** Re-arm capture after the browser ends its recognition session (which it
      does after every final chunk). Back off across attempts so a browser that
      is not ready yet does not starve the restart with hot retries.
      ADR-0027: the numbers come from ingestPolicy.ts, shared with the PCM
      ingest socket, so every input path recovers at the same speed. */
  private scheduleRestart(): void {
    if (this.restartTimer) window.clearTimeout(this.restartTimer);
    const delay = reconnectDelay(this.restartAttempts);
    this.restartTimer = window.setTimeout(() => {
      this.restartTimer = null;
      this.tryRestart();
    }, delay);
  }

  private tryRestart(): void {
    if (!this.running || !this.recognition) return;
    try {
      // A throwing start() (e.g. InvalidStateError when the browser is not
      // ready) used to kill recognition silently. Retry with backoff instead,
      // and surface it once so the operator sees a warning, not a dead mic.
      this.recognition.start();
      // ADR-0027 Gap-1: the browser accepted start() — reset the backoff
      // counter so the NEXT onend gets the fast 100 ms path, not the accumulated
      // penalty. onresult resets on a delivered transcript; this resets on a
      // successful START — they are separate facts (a recognizer that starts but
      // immediately gets a network error should not get the fast path; a recognizer
      // that the browser accepted cleanly should, regardless of what happens next).
      this.restartAttempts = 0;
    } catch {
      this.restartAttempts += 1;
      this.onStateCallback?.("degraded");
      if (this.restartAttempts >= MAX_RECONNECT_ATTEMPTS) {
        this.running = false;
        this.onStateCallback?.("failed");
        this.onErrorCallback?.(
          `Speech recognition is failing to restart (${this.restartAttempts} ` +
            "attempts) — check the microphone and network, then stop/start the mic.",
          true
        );
        return;
      }
      this.scheduleRestart();
    }
  }

  isRunning(): boolean {
    return this.running;
  }
}

