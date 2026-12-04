/* Reconnecting WebSocket client (§188: public room
   websocket -> reconnect -> room unavailable). */

import { wsProtocols } from "./wsAuth";

export type CaptionTarget = {
  text: string;
  state: "ok" | "unavailable";
  speak?: boolean;
};

/* §194 Phase 5 audio client: the server broadcasts spoken audio as raw PCM
   (base64) only for captions that passed the §80 TTS gate. The client plays
   it and applies its own staleness drop (§88) so late audio is never heard. */
export type AudioEvent = {
  type: "audio";
  sequence: number;
  created_at?: string;
  language: string;
  content_type: string;
  audio_format: string; // "pcm_s16le"
  sample_rate: number;
  duration_ms: number;
  voice: string;
  audio_b64: string;
};

export type CaptionEvent = {
  type: "caption";
  sequence: number;
  content_type: string;
  created_at: string;
  arabic: string;
  targets: Record<string, CaptionTarget>;
  /* D-2 (Phase 0): the server publishes a caption progressively - one event per
     language as soon as it is routed/validated/gated (BUG-LAT-2), then a final
     event carrying every target. A partial event simply has no entry yet for
     languages that are still being translated, and that absence is NOT a
     refusal. Without this flag the client rendered the missing language with
     the red "unavailable" style, i.e. a false failure on every line. */
  partial?: boolean;
};

export type HelloEvent = {
  type: "hello";
  room_code: string;
  session_id: string | null;
  status: string | null;
  languages: string[];
  // §201: whether the server will emit spoken audio at all. When false the
  // room page shows "Audio disabled on the server" instead of a dead toggle.
  tts_enabled?: boolean;
  // True when a real backend TTS provider (EdgeTTS/Kokoro/Piper) will voice lines,
  // so the client does not trigger browser SpeechSynthesis upfront and cut off mid-word.
  server_audio_active?: boolean;
};

export type VideoFeedEvent = {
  type: "video_feed";
  video_feed_url: string | null;
  video_feed_kind: string | null;
  // ADR-0015: whether worshipper phones should also render the feed.
  video_feed_mobile?: boolean;
};

export type ServerEvent =
  | HelloEvent
  | CaptionEvent
  | AudioEvent
  | VideoFeedEvent
  | { type: "session"; status: string }
  | { type: "language"; lang: string }
  | { type: "pong" };

export type ConnectionState =
  | "connecting"
  | "open"
  | "closed"
  | "unavailable"
  | "ended";

export type RoomCallbacks = {
  onState: (state: ConnectionState) => void;
  onEvent: (event: ServerEvent) => void;
};

export class RoomSocket {
  private ws: WebSocket | null = null;
  private openedLang = "";
  private attempt = 0;
  private closedByUser = false;
  private reconnectTimer: number | null = null;
  private heartbeatTimer: number | null = null;
  private lastMessageAt = 0;
  private readonly heartbeatMs = 15000;
  private readonly pongTimeoutMs = 10000;

  constructor(
    private code: string,
    private lang: string,
    private token: string,
    private callbacks: RoomCallbacks
  ) {}

  connect(): void {
    this.closedByUser = false;
    window.addEventListener("online", this.onResume);
    document.addEventListener("visibilitychange", this.onResume);
    this.open();
  }

  setLanguage(lang: string): void {
    this.lang = lang;
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.openedLang = lang;
      this.ws.send(JSON.stringify({ type: "set_language", lang }));
    }
  }

  close(): void {
    this.closedByUser = true;
    this.clearTimers();
    window.removeEventListener("online", this.onResume);
    document.removeEventListener("visibilitychange", this.onResume);
    this.ws?.close();
    this.ws = null;
  }

  /** A phone that was asleep or offline reconnects as soon as it can. */
  private onResume = (): void => {
    if (this.closedByUser) return;
    if (document.visibilityState === "hidden") return;
    if (this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.open();
  };

  private clearTimers(): void {
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.heartbeatTimer !== null) {
      window.clearInterval(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
  }

  private startHeartbeat(ws: WebSocket): void {
    if (this.heartbeatTimer !== null) window.clearInterval(this.heartbeatTimer);
    this.lastMessageAt = Date.now();
    this.heartbeatTimer = window.setInterval(() => {
      if (this.ws !== ws || ws.readyState !== WebSocket.OPEN) return;
      // No traffic for longer than ping + timeout means a half-open socket
      // (mobile networks do this constantly): force a reconnect.
      if (Date.now() - this.lastMessageAt > this.heartbeatMs + this.pongTimeoutMs) {
        try {
          ws.close();
        } catch {
          /* ignore */
        }
        return;
      }
      try {
        ws.send(JSON.stringify({ type: "ping" }));
      } catch {
        /* onclose follows */
      }
    }, this.heartbeatMs);
  }

  private open(): void {
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.callbacks.onState("connecting");
    const proto = location.protocol === "https:" ? "wss" : "ws";
    // BUG-TOKEN-003: the visitor token rides in the offered subprotocol, never
    // in the URL (which the access log would record).
    const url = `${proto}://${location.host}/ws/rooms/${this.code}?lang=${this.lang}`;
    this.openedLang = this.lang;
    const ws = new WebSocket(url, wsProtocols(this.token));
    this.ws = ws;

    ws.onopen = () => {
      if (this.ws !== ws) return;
      this.attempt = 0;
      this.callbacks.onState("open");
      this.startHeartbeat(ws);
      if (this.lang !== this.openedLang) {
        this.openedLang = this.lang;
        try {
          ws.send(JSON.stringify({ type: "set_language", lang: this.lang }));
        } catch {
          /* ignore */
        }
      }
    };

    ws.onmessage = (msg) => {
      if (this.ws !== ws) return;
      this.lastMessageAt = Date.now();
      try {
        this.callbacks.onEvent(JSON.parse(msg.data));
      } catch {
        /* ignore malformed frames */
      }
    };

    ws.onclose = (ev) => {
      // Ignore a stale socket's close event after a newer connection exists.
      if (this.ws !== ws) return;
      this.ws = null;
      if (this.heartbeatTimer !== null) {
        window.clearInterval(this.heartbeatTimer);
        this.heartbeatTimer = null;
      }
      if (this.closedByUser) return;
      // 4405 = the broadcast ended (server closed the room), 4404 = room
      // unavailable, 4401/4400 = rejected: none of these are worth retrying.
      // Without this branch a phone reconnected every few seconds into a dead
      // room and never showed that the khutbah was over (§188).
      if (ev.code === 4405) {
        this.callbacks.onState("ended");
        return;
      }
      if (ev.code === 4404 || ev.code === 4401 || ev.code === 4400) {
        this.callbacks.onState("unavailable");
        return;
      }
      this.scheduleReconnect();
    };

    ws.onerror = () => {
      /* onclose follows */
    };
  }

  private scheduleReconnect(): void {
    if (this.reconnectTimer !== null) return;
    // Exponential backoff with cap: 0.5s, 1s, 2s, 4s, ... max 5s.
    // GAP-N4: random jitter (0-1000ms) prevents a thundering herd when Wi-Fi restarts.
    const baseDelay = Math.min(500 * 2 ** this.attempt, 5000);
    const jitter = Math.floor(Math.random() * 1000);
    const delay = baseDelay + jitter;
    this.attempt += 1;
    this.callbacks.onState("closed");
    this.reconnectTimer = window.setTimeout(() => {
      this.reconnectTimer = null;
      this.open();
    }, delay);
  }
}
