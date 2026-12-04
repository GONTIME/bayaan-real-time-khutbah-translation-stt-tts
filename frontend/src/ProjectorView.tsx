import { useCallback, useEffect, useRef, useState } from "react";
import {
  CaptionEvent,
  CaptionTarget,
  ConnectionState,
  RoomSocket,
  VideoFeedEvent,
} from "./ws";
import {
  AdaptiveVideo,
  VideoFeedKind,
} from "./video";
import { PENDING_TEXT, resolveVisibleCaption } from "./captionState";
import { Icon } from "./components/Icon";

type Caption = {
  sequence: number;
  arabic: string;
  targets: Record<string, CaptionTarget>;
  createdAt: string;
  // D-2 (Phase 0): true while the server is still filling in languages.
  partial?: boolean;
};

const UNAVAILABLE_TARGET: CaptionTarget = { text: "", state: "unavailable", speak: false };
const MAX_PROJECTOR_CAPTIONS = 100;

function roomCodeFromPath(): string | null {
  const match = location.pathname.match(/\/projector\/([A-Za-z0-9]+)/);
  if (match) return match[1];
  const rMatch = location.pathname.match(/\/r\/([A-Za-z0-9]+)/);
  if (rMatch) return rMatch[1];
  return new URLSearchParams(location.search).get("room");
}

export default function ProjectorView() {
  const [code, setCode] = useState<string | null>(null);
  // Feature 1: the room's display title (null => only the code is shown).
  const [roomTitle, setRoomTitle] = useState<string | null>(null);
  const [lang, setLang] = useState<string>("");
  const [availableLangs, setAvailableLangs] = useState<string[]>([]);
  const [sessionStatus, setSessionStatus] = useState<string | null>(null);
  const [phase, setPhase] = useState<"loading" | "ready" | "unavailable">("loading");
  const [captions, setCaptions] = useState<Caption[]>([]);
  const [connState, setConnState] = useState<ConnectionState>("closed");
  const [fontSize, setFontSize] = useState<number>(36);
  const [videoFeedUrl, setVideoFeedUrl] = useState<string | null>(null);
  const [videoFeedKind, setVideoFeedKind] = useState<VideoFeedKind | null>("hls");
  const [visitorToken, setVisitorToken] = useState<string>("");
  const socketRef = useRef<RoomSocket | null>(null);

  const pushCaption = useCallback((event: CaptionEvent) => {
    setCaptions((prev) =>
      [
        ...prev.filter((c) => c.sequence !== event.sequence),
        {
          sequence: event.sequence,
          arabic: event.arabic,
          targets: event.targets,
          createdAt: event.created_at,
          // D-2 (Phase 0): keep the partial flag so the projector can show a
          // pending state instead of the red fallback while a language is still
          // being translated.
          partial: event.partial === true,
        },
      ]
        .sort((a, b) => a.sequence - b.sequence)
        .slice(-MAX_PROJECTOR_CAPTIONS)
    );
  }, []);

  const join = useCallback((roomCode: string, token: string, targetLang: string) => {
    socketRef.current?.close();
    const socket = new RoomSocket(roomCode, targetLang, token, {
      onState: setConnState,
      onEvent: (event: VideoFeedEvent | any) => {
        if (event.type === "caption") {
          pushCaption(event);
        } else if (event.type === "video_feed") {
          setVideoFeedUrl(event.video_feed_url || null);
          setVideoFeedKind((event.video_feed_kind as VideoFeedKind) || "hls");
        } else if (event.type === "hello") {
          if (Array.isArray(event.languages) && event.languages.length) {
            setAvailableLangs(event.languages);
          }
          setSessionStatus(event.status ?? null);
        } else if (event.type === "session") {
          setSessionStatus(event.status ?? null);
        }
      },
    });
    socketRef.current = socket;
    socket.connect();
    setLang(targetLang);
  }, [pushCaption]);

  useEffect(() => {
    const rc = roomCodeFromPath();
    setCode(rc);
    if (!rc) return;

    let disposed = false;
    fetch(`/api/v1/rooms/${rc}`)
      .then((r) => (r.ok ? r.json() : Promise.reject(r.status)))
      .then((info) => {
        if (disposed) return;
        setAvailableLangs(info.languages);
        // Feature 1: the room's title names the event on the big screen; the
        // code below stays visible so the URL spelling is unchanged and legible.
        setRoomTitle(
          typeof info.title === "string" && info.title ? info.title : null
        );
        if (info.video_feed_url || info.video_feed_kind) {
          setVideoFeedUrl(info.video_feed_url || null);
          setVideoFeedKind(
            (info.video_feed_kind as VideoFeedKind) || "hls"
          );
        }
        setVisitorToken(info.visitor_token);
        const preferred = info.languages.includes("en")
          ? "en"
          : info.languages[0] || "ar";
        join(rc, info.visitor_token, preferred);
        setPhase("ready");
      })
      .catch(() => setPhase("unavailable"));

    return () => {
      disposed = true;
      socketRef.current?.close();
    };
  }, [join]);

  const latest = captions.length > 0 ? captions[captions.length - 1] : null;
  // D-2 (Phase 0): a language missing from a partial caption is pending, not
  // refused. Keep the previous final line on the wall while this one finishes
  // rather than flashing the red fallback style at the congregation.
  const visible = resolveVisibleCaption(captions, lang);
  const history = captions
    .filter((c) => c.partial !== true && c.sequence !== visible?.sequence)
    .slice(-3)
    .reverse();
  const shownCaption =
    captions.find((c) => c.sequence === visible?.sequence) ?? latest;
  const visiblePending = visible?.state === "pending";
  const currentTarget = visible
    ? { text: visible.text || (visiblePending ? PENDING_TEXT : ""), state: visible.state }
    : null;

  const toggleFullscreen = () => {
    if (!document.fullscreenElement) {
      document.documentElement.requestFullscreen().catch(() => {});
    } else {
      document.exitFullscreen().catch(() => {});
    }
  };

  if (phase === "unavailable") {
    return (
      <div className="center">
        <h1>BAYAAN Projector Display</h1>
        <p className="muted">
          Room unavailable, or the server cannot be reached.
        </p>
        <button className="btn btn-primary" onClick={() => location.reload()}>
          Retry
        </button>
      </div>
    );
  }
  if (connState === "ended" || sessionStatus === "ENDED" || sessionStatus === "FAILED") {
    // §110: the projector must never keep showing the last caption as if the
    // khutbah were live after the operator ended the broadcast.
    return (
      <div className="center">
        <h1>BAYAAN Projector Display</h1>
        <p className="muted">The broadcast has ended. This room is closed.</p>
      </div>
    );
  }
  if (!code) {
    return (
      <div className="projector-screen center">
        <h1>BAYAAN Projector Display</h1>
        <p className="muted">No room code specified. Use /projector/&lt;ROOM_CODE&gt;</p>
      </div>
    );
  }

  return (
    <div className="projector-screen">
      <header className="projector-header">
        <div className="projector-title">
          <span className={`dot ${connState === "open" ? "live" : "offline"}`} />
          <span>{sessionStatus === "LIVE" ? "BAYAAN LIVE" : "BAYAAN"}</span>
          {roomTitle && <span className="room-title-tag">{roomTitle}</span>}
          <span className="room-code-tag">Room {code}</span>
          {connState !== "open" && (
            <span className="room-code-tag">{connState}</span>
          )}
        </div>
        <div className="projector-controls">
          <div className="lang-switcher">
            {availableLangs.map((l) => (
              <button
                key={l}
                className={`btn-sm ${lang === l ? "active" : ""}`}
                onClick={() => {
                  setLang(l);
                  socketRef.current?.setLanguage(l);
                }}
              >
                {l.toUpperCase()}
              </button>
            ))}
          </div>
          <div className="font-scaler">
            <button className="btn-icon" onClick={() => setFontSize((s) => Math.max(24, s - 4))}>A-</button>
            <button className="btn-icon" onClick={() => setFontSize((s) => Math.min(64, s + 4))}>A+</button>
          </div>
          <button className="btn-icon" onClick={toggleFullscreen} title="Toggle Fullscreen">
            <Icon name="maximize" size={18} />
          </button>
        </div>
      </header>

      <main className="projector-main">
        <div className="projector-layout">
          <div className="projector-content">
            {visible ? (
              <div className="projector-current" style={{ fontSize: `${fontSize}px` }}>
                <div className="projector-arabic" dir="rtl">{shownCaption?.arabic ?? ""}</div>
                <div className="projector-divider" />
                <div
                  className={`projector-translation ${
                    visiblePending
                      ? "pending"
                      : currentTarget?.state === "unavailable"
                        ? "fallback"
                        : ""
                  }`}
                >
                  {currentTarget?.text || "..."}
                </div>
              </div>
            ) : (
              <div className="projector-waiting">
                <div className="pulse-ring" />
                <h2>Waiting for the khutbah to begin...</h2>
                <p className="muted">في انتظار بدء الخطبة</p>
              </div>
            )}

            {history.length > 0 && (
              <div className="projector-history">
                {history
                  // D-2 (Phase 0): only finished lines belong on the wall.
                  .filter((c) => c.partial !== true)
                  .map((c) => {
                    const t = c.targets[lang] ?? UNAVAILABLE_TARGET;
                    return (
                      <div key={c.sequence} className="projector-history-item">
                        <div className="hist-ar" dir="rtl">{c.arabic}</div>
                        <div className="hist-tr">{t.text}</div>
                      </div>
                    );
                  })}
              </div>
            )}
          </div>

          {(videoFeedUrl || videoFeedKind === "camera") && videoFeedKind && (
            <aside className="projector-video-side">
              <div className="projector-video-wrapper">
                <AdaptiveVideo
                  url={videoFeedUrl ?? ""}
                  kind={videoFeedKind}
                  code={code}
                  visitorToken={visitorToken}
                  style={{ width: "100%" }}
                />
              </div>
            </aside>
          )}
        </div>
      </main>
    </div>
  );
}
