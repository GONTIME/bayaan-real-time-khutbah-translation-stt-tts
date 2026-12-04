/* PC camera relay client (ADR-0015).
 *
 * Captures the operator's webcam with getUserMedia, draws the latest frame
 * into a canvas at the server's target size, and sends a complete JPEG per
 * interval over the operator-authenticated relay WebSocket
 * /ws/sessions/{id}/camera. The server keeps only the latest frame and serves
 * viewers as an MJPEG stream, so the projector / phones never hold their own
 * capture connection.
 *
 * Mirrors the audio-ingest requirements: a secure context (https/localhost)
 * and a user gesture (pressing "Start") are required by getUserMedia.
 * Failures surface as thrown errors - honest, never faked (§0 rule 8).
 */

import { wsProtocols } from "./wsAuth.js";

export type CameraRelayOptions = {
  width?: number;
  height?: number;
  fps?: number;
  quality?: number;
};

/** Why the relay refused / ended, in operator words (ADR-0015).
 *
 * The server closes the camera WebSocket with an explicit code; a browser that
 * only reports "closed" leaves the operator guessing why the webcam switched on
 * and straight back off. ``1006`` is the browser's abnormal closure - it is what
 * a pre-accept rejection (e.g. "session is not LIVE") looks like from the page,
 * because the HTTP handshake never completed.
 */
export const CAMERA_CLOSE_REASONS: Record<number, string> = {
  1000: "Camera relay closed.",
  1006:
    "The server refused the camera relay. Most often the room is not LIVE yet, or the relay is disabled (BAYAAN_CAMERA__CAPTURE_ENABLED).",
  4401: "Operator session expired — log in again.",
  4404: "Session not found — create or start a room first.",
  4409: 'The room must be LIVE before the camera can be relayed — click "Go LIVE" first.',
  4429: "Too many operator actions just now — wait a minute and try again.",
  4431: "The server rejected the camera frames — check the camera is available and not in use by another app.",
  4432: "PC camera relay is disabled on the server (BAYAAN_CAMERA__CAPTURE_ENABLED=false).",
};

export function cameraCloseReason(code: number): string {
  return CAMERA_CLOSE_REASONS[code] ?? `Camera relay closed (code ${code}).`;
}

const CAMERA_WS_BACKPRESSURE_BYTES = 96 * 1024;

export class CameraRelayClient {
  private ws: WebSocket | null = null;
  private stream: MediaStream | null = null;
  private video: HTMLVideoElement | null = null;
  private canvas: HTMLCanvasElement | OffscreenCanvas | null = null;
  private ctx: CanvasRenderingContext2D | OffscreenCanvasRenderingContext2D | null = null;
  private frameTimer = 0;
  private pushing = false;
  private running = false;
  private onClose: ((code: number, reason: string) => void) | null = null;
  private readonly opts: Required<CameraRelayOptions>;

  constructor(opts: CameraRelayOptions = {}) {
    this.opts = {
      width: 640,
      height: 360,
      fps: 15,
      quality: 0.6,
      ...opts,
    };
  }

  isRunning(): boolean {
    return this.running;
  }

  /** Configured target options (exposed for diagnostics & tests). */
  options(): Required<CameraRelayOptions> {
    return { ...this.opts };
  }

  /** The live local preview stream (bind to a <video srcObject>). */
  getStream(): MediaStream | null {
    return this.stream;
  }

  /** Notify the caller when the server closes the relay (e.g. session ended). */
  setOnClose(cb: ((code: number, reason: string) => void) | null): void {
    this.onClose = cb;
  }

  async start(sessionId: string, token: string): Promise<void> {
    if (this.running) return;
    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error(
        "Camera capture needs a secure context (https or localhost)."
      );
    }

    const stream = await navigator.mediaDevices.getUserMedia({
      // PC camera: no facingMode hint (that is phone-oriented; a PC webcam is
      // user-facing and an "environment" ideal can pick the wrong camera on
      // multi-camera Windows devices).
      video: {
        width: { ideal: this.opts.width },
        height: { ideal: this.opts.height },
        frameRate: { ideal: this.opts.fps },
      },
      audio: false,
    });

    const proto = location.protocol === "https:" ? "wss" : "ws";
    const url = `${proto}://${location.host}/ws/sessions/${encodeURIComponent(
      sessionId
    )}/camera`;
    // BUG-TOKEN-003: operator token in the subprotocol, not the URL.
    const ws = new WebSocket(url, wsProtocols(token));
    try {
      await new Promise<void>((resolve, reject) => {
        const timer = window.setTimeout(() => {
          reject(new Error("Camera relay connection timed out"));
        }, 8000);
        ws.onopen = () => {
          window.clearTimeout(timer);
          resolve();
        };
        ws.onerror = () => {
          window.clearTimeout(timer);
          reject(new Error("Camera relay connection failed"));
        };
        // Rejection codes (4401 token, 4404 session, 4409 not LIVE, 4429 rate
        // limit, 4431 bad frames, 4432 relay disabled) arrive as a CLOSE, not
        // an error — without this the await above would hang forever.
        ws.onclose = (ev) => {
          window.clearTimeout(timer);
          reject(new Error(cameraCloseReason(ev.code)));
        };
      });
    } catch (err) {
      // Release the webcam so a failed relay never leaves it turned on.
      stream.getTracks().forEach((t) => t.stop());
      ws.close();
      throw err;
    }

    this.ws = ws;
    this.stream = stream;
    this.running = true;
    // From here the close hook is the STREAM's (session ended -> notify caller),
    // not the handshake's.
    ws.onclose = (ev) => {
      if (this.running) this.onClose?.(ev.code, cameraCloseReason(ev.code));
    };

    const video = document.createElement("video");
    video.muted = true;
    video.playsInline = true;
    video.srcObject = stream;
    // Keep the video attached off-screen so Chromium does not throttle its
    // frame pipeline as aggressively as a detached DOM element.
    video.style.cssText =
      "position:fixed;width:1px;height:1px;opacity:0;pointer-events:none;left:-9999px;top:0;";
    document.body?.appendChild(video);
    await video.play().catch(() => undefined);
    this.video = video;

    if (typeof OffscreenCanvas !== "undefined") {
      const offscreen = new OffscreenCanvas(this.opts.width, this.opts.height);
      this.canvas = offscreen;
      this.ctx = offscreen.getContext("2d");
    } else {
      const canvas = document.createElement("canvas");
      canvas.width = this.opts.width;
      canvas.height = this.opts.height;
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d");
    }
    this.pushing = false;

    this.scheduleNext(0);
  }

  private scheduleNext(delayMs: number): void {
    if (!this.running) return;
    this.frameTimer = window.setTimeout(() => {
      void this.captureStep();
    }, delayMs);
  }

  private async captureStep(): Promise<void> {
    if (!this.running) return;
    const intervalMs = Math.max(33, Math.round(1000 / Math.max(1, this.opts.fps)));
    const started = performance.now();
    if (
      !this.pushing &&
      this.ws &&
      this.ws.readyState === WebSocket.OPEN &&
      this.ws.bufferedAmount <= CAMERA_WS_BACKPRESSURE_BYTES
    ) {
      await this.pushFrame();
    }
    const elapsed = performance.now() - started;
    this.scheduleNext(Math.max(5, intervalMs - elapsed));
  }

  private async pushFrame(): Promise<void> {
    const ctx = this.ctx;
    const canvas = this.canvas;
    if (!ctx || !canvas || !this.video || !this.ws) return;
    if (this.video.readyState < 2) return;
    this.pushing = true;
    try {
      ctx.drawImage(this.video, 0, 0, this.opts.width, this.opts.height);
      let blob: Blob | null = null;
      if (typeof OffscreenCanvas !== "undefined" && canvas instanceof OffscreenCanvas) {
        blob = await canvas.convertToBlob({
          type: "image/jpeg",
          quality: this.opts.quality,
        });
      } else if (canvas instanceof HTMLCanvasElement) {
        blob = await new Promise<Blob | null>((resolve) =>
          canvas.toBlob(resolve, "image/jpeg", this.opts.quality)
        );
      }
      if (
        blob &&
        this.running &&
        this.ws?.readyState === WebSocket.OPEN &&
        this.ws.bufferedAmount <= CAMERA_WS_BACKPRESSURE_BYTES
      ) {
        this.ws.send(blob);
      }
    } catch {
      /* encode failure must not kill the capture loop */
    } finally {
      this.pushing = false;
    }
  }

  stop(): void {
    if (!this.running) return;
    this.running = false;
    if (this.frameTimer) {
      window.clearTimeout(this.frameTimer);
      this.frameTimer = 0;
    }
    this.pushing = false;
    this.stream?.getTracks().forEach((t) => t.stop());
    if (this.video) {
      try {
        this.video.srcObject = null;
        this.video.remove();
      } catch {
        /* already removed */
      }
    }
    if (this.ws) {
      const ws = this.ws;
      this.ws = null;
      try {
        ws.send(JSON.stringify({ type: "stop" }));
      } catch {
        /* already closed */
      }
      try {
        ws.close();
      } catch {
        /* already closed */
      }
    }
    this.stream = null;
    this.video = null;
    this.canvas = null;
    this.ctx = null;
  }
}