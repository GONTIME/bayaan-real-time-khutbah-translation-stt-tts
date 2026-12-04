import { useCallback, useEffect, useRef, useState } from "react";
import {
  ConnectionState,
  CaptionEvent,
  CaptionTarget,
  RoomSocket,
  ServerEvent,
} from "./ws";
import { AudioPlayer } from "./audio";
import {
  PENDING_TEXT,
  isFinal,
  resolveVisibleCaption,
} from "./captionState";
import { Icon } from "./components/Icon";
import { languageLabel } from "./languages";
import {
  AdaptiveVideo,
  VideoFeedKind,
} from "./video";

type Phase =
  | { kind: "loading" }
  | { kind: "unavailable" } // §188: room unavailable
  | { kind: "busy"; retryInSeconds: number } // BUG-RL-002: rate limited, not unavailable
  | { kind: "ended" } // §110: the operator ended the broadcast
  | { kind: "ready"; languages: string[]; status: string | null };

type Caption = {
  sequence: number;
  arabic: string;
  // §134: keep EVERY language the server sent, then resolve the visible text
  // for whichever language is selected at render time. Storing a pre-resolved
  // single string here is what broke language switching (captions kept showing
  // the language that was selected when they arrived).
  targets: Record<string, CaptionTarget>;
  createdAt: string;
  // D-2 (Phase 0): true while the server is still filling in languages for
  // this line. A language missing from a partial event is "not yet", not
  // "refused" - see captionState.ts.
  partial?: boolean;
};

const UNAVAILABLE_TARGET: CaptionTarget = { text: "", state: "unavailable", speak: false };

// D-2 (Phase 0): display resolution lives in a pure, unit-tested module
// (captionState.ts) because the partial/final distinction is a correctness
// rule, not a rendering detail. resolveCaption() below stays for the
// per-caption history rows; the CURRENT line uses resolveVisibleCaption() so a
// pending language keeps the previous line's text instead of blanking it.
function resolveCaption(caption: Caption, lang: string): CaptionTarget {
  return caption.targets[lang] ?? UNAVAILABLE_TARGET;
}

function roomCodeFromLocation(): string | null {
  const match = location.pathname.match(/\/r\/([A-Za-z0-9]+)/);
  if (match) return match[1];
  const param = new URLSearchParams(location.search).get("room");
  return param && /^[A-Za-z0-9]+$/.test(param) ? param : null;
}

export default function RoomPage() {
  const [phase, setPhase] = useState<Phase>({ kind: "loading" });
  const [language, setLanguage] = useState<string | null>(null);
  const [showArabic, setShowArabic] = useState(false);
  const [fontSize, setFontSize] = useState<"normal" | "large" | "xlarge">(() => {
    return (localStorage.getItem("bayaan_fontsize") as "normal" | "large" | "xlarge") || "normal";
  });

  const cycleFontSize = () => {
    const next = fontSize === "normal" ? "large" : fontSize === "large" ? "xlarge" : "normal";
    setFontSize(next);
    localStorage.setItem("bayaan_fontsize", next);
  };
  const [captions, setCaptions] = useState<Caption[]>([]);
  const [connState, setConnState] = useState<ConnectionState>("closed");
  const [audioOn, setAudioOn] = useState(false);
  // §201: server tells us whether spoken audio is enabled at all. Defaults to
  // true until the hello event arrives, then reflects the real server policy.
  const [ttsEnabled, setTtsEnabled] = useState(true);
  // ADR-0015: video feed surfaced only when the operator enables it for the
  // room page (video_feed_mobile). Hidden by default -> phones stay
  // captions-only unless the operator opts a session in.
  const [videoFeedUrl, setVideoFeedUrl] = useState<string | null>(null);
  const [videoFeedKind, setVideoFeedKind] = useState<VideoFeedKind | null>(null);
  const [videoFeedMobile, setVideoFeedMobile] = useState(false);
  const [visitorToken, setVisitorToken] = useState<string>("");
  const [roomCode, setRoomCode] = useState<string | null>(null);
  // Feature 1: the room's display title (null for an untitled room, in which
  // case only the code is shown — the pre-feature rendering).
  const [roomTitle, setRoomTitle] = useState<string | null>(null);
  const socketRef = useRef<RoomSocket | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  const langRef = useRef<string>("ar");
  const audioRef = useRef<AudioPlayer | null>(null);
  if (audioRef.current === null) audioRef.current = new AudioPlayer();
  const speechRef = useRef<SpeechSynthesisUtterance | null>(null);
  const lastSpokenSequenceRef = useRef<number | null>(null);
  // Live mirrors of state that the memoized socket handler must read without
  // re-creating the socket. The socket's onEvent closure is created once
  // (§188 reconnect logic owns it), so pushing UI state through refs keeps
  // pushCaption correct on the latest audioOn/ttsEnabled without a stale
  // first-render capture (the bug that made browser speech never fire).
  const audioOnRef = useRef(false);
  const ttsEnabledRef = useRef(true);
  const serverAudioActiveRef = useRef(true);
  const realAudioSeqRef = useRef<number | null>(null);

  const pushCaption = useCallback((event: CaptionEvent) => {
    // §134: keep every language's translation on the caption so the visible
    // text can be re-resolved whenever the visitor switches language. Do NOT
    // collapse to a single language here (that froze captions at the language
    // selected when they arrived).
    // One bounded, sequence-ordered update (the old code queued two separate
    // setCaptions calls for the same event).
    setCaptions((prev) =>
      [
        ...prev.filter((c) => c.sequence !== event.sequence),
        {
          sequence: event.sequence,
          arabic: event.arabic,
          targets: event.targets,
          createdAt: event.created_at,
          partial: event.partial === true,
        },
      ]
        .sort((a, b) => a.sequence - b.sequence)
        .slice(-30)
    );

    // Fallback browser SpeechSynthesis ONLY when no real server TTS engine
    // is active (e.g. mock TTS in demo mode). Never speak partial captions or
    // race ahead of real server audio (which caused mid-word cutoffs).
    if (!audioOnRef.current || !ttsEnabledRef.current || serverAudioActiveRef.current) return;
    if (event.partial === true) return;
    if (!("speechSynthesis" in window)) return;
    const speakLang = langRef.current;
    const target = event.targets[speakLang];
    if (!target || !target.speak) return;
    if (realAudioSeqRef.current === event.sequence) return;
    if (lastSpokenSequenceRef.current === event.sequence) return;
    const text = (target.text || "").trim();
    if (!text) return;
    lastSpokenSequenceRef.current = event.sequence;
    try {
      window.speechSynthesis.cancel();
      const utt = new SpeechSynthesisUtterance(text);
      utt.lang = speakLang;
      utt.rate = 1;
      const voices = window.speechSynthesis.getVoices?.() ?? [];
      const matchingVoice =
        voices.find((v) => v.lang.toLowerCase() === speakLang.toLowerCase()) ||
        voices.find((v) => v.lang.toLowerCase().startsWith(speakLang.toLowerCase() + "-"));
      if (matchingVoice) {
        utt.voice = matchingVoice;
      }
      speechRef.current = utt;
      window.speechSynthesis.speak(utt);
    } catch {
      /* best-effort: never break captions if speech fails */
    }
  }, []);

  const join = useCallback((code: string, token: string, lang: string) => {
    langRef.current = lang;
    audioRef.current?.setLanguage(lang);
    socketRef.current?.close();
    const socket = new RoomSocket(code, lang, token, {
      onState: setConnState,
      onEvent: (event: ServerEvent) => {
        if (event.type === "caption") {
          pushCaption(event);
        } else if (event.type === "audio") {
          // §194: play §80-approved audio for the selected language; the
          // player applies its own stale drop (§88) and computes voice peak in
          // the same PCM decode pass.
          const res = audioRef.current?.handleDetailed(event, Date.now());
          // A real (non-silent) TTS provider voiced this line: record it and
          // cancel any browser-speech fallback for the same line so it is
          // never double-spoken (§194). Silent events (the bundled mock emits
          // silence by design, ADR-0006) leave the fallback alone.
          if (res?.played && res.voiced) {
            realAudioSeqRef.current = event.sequence;
            if ("speechSynthesis" in window) window.speechSynthesis.cancel();
          }
        } else if (event.type === "hello") {
          // §201: reflect the server's real audio policy so the toggle is
          // honest (disabled on the server => show that, not a dead switch).
          const enabled = event.tts_enabled !== false;
          const serverActive = enabled && event.server_audio_active !== false;
          setTtsEnabled(enabled);
          ttsEnabledRef.current = enabled;
          serverAudioActiveRef.current = serverActive;
        } else if (event.type === "video_feed") {
          // ADR-0015: the operator may change the feed (or its mobile flag)
          // live; track it so the room page follows without a reload.
          setVideoFeedUrl(event.video_feed_url || null);
          setVideoFeedKind(
            (event.video_feed_kind as VideoFeedKind) || null
          );
          setVideoFeedMobile(event.video_feed_mobile === true);
        } else if (event.type === "session") {
          // §110: ENDED/FAILED is terminal - show it instead of leaving the last
          // caption on screen as if the khutbah were still running.
          if (event.status === "ENDED" || event.status === "FAILED") {
            setPhase({ kind: "ended" });
            return;
          }
          setPhase((p) =>
            p.kind === "ready" ? { ...p, status: event.status } : p
          );
        }
      },
    });
    socketRef.current = socket;
    socket.connect();
    setLanguage(lang);
    localStorage.setItem("bayaan_lang", lang);
  }, []);

  // Discover the room, then join with the selected language.
  useEffect(() => {
    const code = roomCodeFromLocation();
    if (!code) {
      setPhase({ kind: "unavailable" });
      return;
    }
    setRoomCode(code);
    let disposed = false;

    fetch(`/api/v1/rooms/${code}`)
      .then((r) => (r.ok ? r.json() : Promise.reject(r.status)))
      .then((info) => {
        if (disposed) return;
        setPhase({
          kind: "ready",
          languages: info.languages,
          status: info.session_status,
        });
        // ADR-0015: reflect the operator-configured feed (surfaced only when
        // the mobile flag is set; the projector uses the same source).
        setVideoFeedUrl(info.video_feed_url || null);
        setVideoFeedKind((info.video_feed_kind as VideoFeedKind) || null);
        setVideoFeedMobile(info.video_feed_mobile === true);
        setVisitorToken(info.visitor_token);
        setRoomTitle(typeof info.title === "string" && info.title ? info.title : null);
        const remembered = localStorage.getItem("bayaan_lang");
        let targetLang: string =
          remembered && info.languages.includes(remembered) ? remembered : "";
        if (!targetLang) {
          // GAP-W1 / ADD-12: Auto-select language from browser locale
          const browserLang = navigator.language?.split("-")[0]?.toLowerCase();
          if (browserLang && info.languages.includes(browserLang)) {
            targetLang = browserLang;
          } else {
            targetLang = info.languages[0] || "ar";
          }
        }
        join(code, info.visitor_token, targetLang);
      })
      .catch((status: unknown) => {
        if (disposed) return;
        // BUG-RL-002: a 429 is "the room is busy for a moment", not "this QR
        // code is wrong" - telling a worshipper to re-scan a valid code sent
        // them to the operator for no reason.
        setPhase(
          status === 429
            ? { kind: "busy", retryInSeconds: 30 }
            : { kind: "unavailable" }
        );
      });

    return () => {
      disposed = true;
      socketRef.current?.close();
      audioRef.current?.stop();
      if ("speechSynthesis" in window) window.speechSynthesis.cancel();
    };
  }, [join]);

  const switchLanguage = (lang: string) => {
    langRef.current = lang;
    setLanguage(lang);
    localStorage.setItem("bayaan_lang", lang);
    socketRef.current?.setLanguage(lang);
    audioRef.current?.setLanguage(lang);
    if ("speechSynthesis" in window) window.speechSynthesis.cancel();
    // §134: each caption stores every language's translation, and the visible
    // text is resolved from the current language at render time. Changing
    // `language` re-renders the whole list in the newly selected language.
    setCaptions((prev) => [...prev]);
  };

  // §201 text-first: audio is a deliberate opt-in behind a user gesture so the
  // browser autoplay policy is satisfied and the worshipper chooses to listen.
  const toggleAudio = async () => {
    const player = audioRef.current;
    if (!player) return;
    if (audioOn) {
      player.disable();
      if ("speechSynthesis" in window) window.speechSynthesis.cancel();
      setAudioOn(false);
      audioOnRef.current = false;
    } else {
      await player.enable();
      const on = player.isEnabled();
      setAudioOn(on);
      audioOnRef.current = on;
    }
  };

  useEffect(() => {
    listRef.current?.scrollTo({ top: listRef.current.scrollHeight });
  }, [captions]);

  if (phase.kind === "loading") {
    return <div className="center muted">Loading room…</div>;
  }
  if (phase.kind === "unavailable") {
    // §188: explicit "room unavailable", never a blank screen. If there is no
    // room code at all (landed on the bare home URL), point the visitor to the
    // operator console rather than implying a broken code.
    const hasCode = roomCodeFromLocation() !== null;
    return (
      <div className="center">
        <div className="badge red">
          {hasCode ? "Room unavailable" : "No room selected"}
        </div>
        <p className="muted">
          {hasCode
            ? "Check the QR code and try again."
            : "Scan a room QR code, or open the operator console to start a room."}
        </p>
        {!hasCode && (
          <p>
            <a href="/operator">Open the operator console →</a>
          </p>
        )}
      </div>
    );
  }

  if (phase.kind === "busy") {
    // BUG-RL-002: the room is rate-limiting joins (a full congregation arriving
    // at once). Valid code, transient condition - offer a retry, not a re-scan.
    return (
      <div className="center">
        <div className="badge gray">Almost there…</div>
        <p className="muted">
          The room is handling many worshippers right now. Please tap Retry in a
          few seconds.
        </p>
        <button className="btn btn-primary" onClick={() => location.reload()}>
          Retry
        </button>
      </div>
    );
  }

  if (phase.kind === "ended" || connState === "ended") {
    // §110/§188: the operator ended the broadcast (or the server closed the
    // room). Say so plainly - a frozen last caption looked like a stalled page.
    return (
      <div className="center">
        <div className="badge gray">Broadcast ended</div>
        <p className="muted">
          This khutbah translation has finished. Scan the room QR code again when
          the next broadcast starts.
        </p>
      </div>
    );
  }

  const latest = captions[captions.length - 1];
  const live = phase.status === "LIVE";
  // D-2 (Phase 0): the text for the CURRENT line, with the previous final line
  // kept visible while this one is still being translated. `visible.sequence`
  // says which caption the text belongs to, so the Arabic line stays in sync
  // with its own translation instead of showing new Arabic over old text.
  const visible = resolveVisibleCaption(captions, language ?? "ar");
  const shownCaption =
    captions.find((c) => c.sequence === visible?.sequence) ?? latest;
  const visiblePending = visible?.state === "pending";
  const visibleText =
    visible && visiblePending && !visible.text ? PENDING_TEXT : visible?.text ?? "";

  return (
    <main className="room">
      <header className="topbar">
        <span className={`badge ${live ? "green" : "gray"}`}>
          {live ? "LIVE" : (phase.status ?? "IDLE")}
        </span>
        {/* Feature 1: the room's title names the event, with the room code
            beside it so a worshipper can match the projected/printed URL. Both
            are gated on the title: an untitled room renders exactly as it did
            before the feature (no code pill) — the frozen AC5b. */}
        {roomTitle && (
          <>
            <span className="room-title">{roomTitle}</span>
            <span className="room-code-tag">Room {roomCode}</span>
          </>
        )}
        <span className={`conn ${connState}`}>{connState}</span>
        {/* §194/§201: optional spoken audio. When the server has TTS locked
            (the shipped default) the toggle is replaced by an honest note, so a
            worshipper is never left tapping a switch that can never play. */}
        {ttsEnabled ? (
          <button
            type="button"
            className={audioOn ? "audio-toggle on" : "audio-toggle"}
            aria-pressed={audioOn}
            onClick={toggleAudio}
            title="Listen to the translation (spoken audio)"
          >
            {audioOn ? (
              <>
                <Icon name="volume-2" size={14} /> Audio on
              </>
            ) : (
              <>
                <Icon name="volume-x" size={14} /> Audio off
              </>
            )}
          </button>
        ) : (
          <span className="audio-toggle" title="Spoken audio is disabled on the server; text captions are the main output.">
            <Icon name="volume-x" size={14} /> Audio off (server)
          </span>
        )}
        <button
          type="button"
          className="font-toggle"
          onClick={cycleFontSize}
          title="Toggle caption text size"
        >
          {fontSize === "normal" ? "A" : fontSize === "large" ? "A+" : "A++"}
        </button>
        <label className="ar-toggle">
          <input
            type="checkbox"
            checked={showArabic}
            onChange={(e) => setShowArabic(e.target.checked)}
          />
          العربية
        </label>
      </header>

      <section className="langbar">
        {phase.languages.map((lang) => (
          <button
            key={lang}
            className={lang === language ? "lang active" : "lang"}
            onClick={() => switchLanguage(lang)}
          >
            {languageLabel(lang)}
          </button>
        ))}
      </section>

      {/* ADR-0015: operator-configured video feed, shown on phones only when
          explicitly enabled for this session (video_feed_mobile). */}
      {(videoFeedUrl || videoFeedKind === "camera") &&
        videoFeedKind &&
        videoFeedMobile && (
          <section className="room-video" aria-label="Live video feed">
            <AdaptiveVideo
              url={videoFeedUrl ?? ""}
              kind={videoFeedKind}
              code={roomCode}
              visitorToken={visitorToken}
              muted
              autoPlay
              showControls={false}
              style={{ width: "100%", maxHeight: "28vh" }}
            />
          </section>
        )}

<section className="current" aria-live={visiblePending ? "off" : "polite"} style={fontSize === "large" ? { fontSize: "1.25rem" } : fontSize === "xlarge" ? { fontSize: "1.55rem" } : undefined}>
        {visible ? (
          <>
            {showArabic && shownCaption && (
              <p className="arabic" dir="rtl" lang="ar">
                {shownCaption.arabic}
              </p>
            )}
            {/* §134: fallback message, never internal diagnostics. Resolve the
                text for the language currently selected, not the one that was
                active when the caption arrived. D-2: a language that has not
                been produced yet is "pending" (dimmed), never the red fallback,
                and is not announced to screen readers. */}
            <p
              className={
                visible.state === "ok"
                  ? "text"
                  : visiblePending
                    ? "text pending"
                    : "text fallback"
              }
            >
              {visibleText}
            </p>
          </>
        ) : (
          <p className="muted">Waiting for the khutbah to start…</p>
        )}
      </section>

<section className="history" ref={listRef} style={fontSize === "large" ? { fontSize: "1.1rem" } : fontSize === "xlarge" ? { fontSize: "1.35rem" } : undefined}>
        {captions
          // D-2 (Phase 0): history is finished lines only. A partial caption is
          // not a line the room has seen yet, and the line currently on screen
          // is not repeated here (it may be an older caption while the newest
          // one is still pending).
          .filter((c) => isFinal(c) && c.sequence !== visible?.sequence)
          .reverse()
          .map((c) => {
            const target = resolveCaption(c, language ?? "ar");
            return (
              <div key={c.sequence} className="history-item">
                {showArabic && (
                  <span className="arabic small" dir="rtl" lang="ar">
                    {c.arabic}
                  </span>
                )}
                <span className={target.state === "ok" ? "" : "fallback"}>
                  {target.text}
                </span>
              </div>
            );
          })}
      </section>
    </main>
  );
}

