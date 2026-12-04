import { memo, useCallback, useEffect, useRef, useState } from "react";
import {
  api,
  Draft,
  GlossaryTerm,
  RoomStart,
  SafetyBlockEntry,
  ScriptureStats,
  ScriptureVerse,
  Sermon,
  SermonSegment,
  SermonVersion,
  SessionInfo,
  SystemSummary,
  TestTranslationResult,
} from "./adminApi";
import { LiveArabicRecognizer, MicCapture } from "./capture";
import type { CaptureIssue, CaptureState, MicAudioProfile } from "./capture";
import { TranscriptDeliveryQueue, TranscriptDeliveryStatus } from "./transcriptDelivery";
import { CameraRelayClient } from "./camera";
import { languageLabel } from "./languages";
import {
  AudioLevelChannel,
  createAudioLevelChannel,
  LiveAudioStrip,
} from "./components/audio/LiveAudioStrip";
import { LiveFeedItem, upsertLiveFeed } from "./liveFeed";
import { buildSrt, captionsToCues, downloadSrtFile } from "./srt";
import { logoutOperator, getStoredUsername, getStoredToken } from "./auth";
import type { VideoFeedKind } from "./video";
// ADR-0026: why the microphone is refused, and which address does work.
import { microphoneGuidance } from "./secureContext";

import { ConnectionState, RoomSocket, ServerEvent } from "./ws";
import { Icon } from "./components/Icon";


type ActiveTab = "live" | "sermon" | "diagnostics" | "scripture";

// BUG-MIC-002: which path turns the microphone into text.
//  * "server"  - PCM frames streamed to this server's ASR (ADR-0014/§190). The
//                only path that keeps the audio on the mosque's own server, and
//                the one that was silently never used because a confirm dialog
//                steered every click into the browser recogniser.
//  * "browser" - Chrome/Edge Web Speech API: audio goes to the browser vendor's
//                cloud and recognition quality/behaviour is theirs, not ours.
type MicSource = "server" | "browser";

const AUDIO_PROFILE_STORAGE_KEY = "bayaan.mic.audioProfile";

type SegPanel = {
  segment: SermonSegment;
  drafts: Draft[];
  glossary_hits: string[];
  warnings: string[];
};

const LiveFeedRow = memo(function LiveFeedRow({ item }: { item: LiveFeedItem }) {
  return (
    <div className="feed-item">
      <div className="feed-meta">
        <span className="feed-seq">#{item.sequence}</span>
        <span className="feed-time">{item.displayTime}</span>
        {/* D-2: a line the server is still filling in. */}
        {item.partial && <span className="feed-partial">updating…</span>}
      </div>
      <div className="feed-arabic" dir="rtl">{item.arabic}</div>
      <div className="feed-translations">
        {Object.entries(item.targets).map(([langKey, target]) => (
          <div key={langKey} className="feed-target">
            <span className="lang-tag">{langKey.toUpperCase()}</span>
            <span className={`target-text ${target.state === "unavailable" ? "fallback" : ""}`}>
              {target.text || "..."}
            </span>
          </div>
        ))}
      </div>
    </div>
  );
});

export default function Dashboard() {
  const [tab, setTab] = useState<ActiveTab>("live");
  // D-0 (Phase 0): a persistent banner when the deployment is running mock
  // providers. The pilot's ASR is a scripted mock, so the captions look
  // perfect while the microphone is ignored; the operator must not have to
  // remember that.
  const [demoNotice, setDemoNotice] = useState<string | null>(null);
  const [darkMode, setDarkMode] = useState<boolean>(() => {
    return localStorage.getItem("bayaan_dark_mode") === "true";
  });

  // Global status
  const [summary, setSummary] = useState<SystemSummary | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [deletingDraftId, setDeletingDraftId] = useState<string | null>(null);

  // Live session state
  const [room, setRoom] = useState<RoomStart | null>(null);
  // Feature 1 / ADR-0002: the optional title typed when STARTING a room. Held
  // here (never persisted) so a new room begins empty instead of inheriting the
  // previous room's name - the operator reported a fresh room "having the same
  // title" as the one before it.
  const [roomTitleInput, setRoomTitleInput] = useState("");
  const [_sessions, setSessions] = useState<SessionInfo[]>([]);
  const [activeSession, setActiveSession] = useState<SessionInfo | null>(null);
  const [demoText, setDemoText] = useState("الحمد لله رب العالمين، الرحمن الرحيم");
  const [liveFeed, setLiveFeed] = useState<LiveFeedItem[]>([]);

  // Audio capture state. Live PCM streaming and level-only metering use
  // separate controllers so a pre-live test never opens an ingest WebSocket.
  const [micActive, setMicActive] = useState(false);
  const [micTestActive, setMicTestActive] = useState(false);
  const [micTestBusy, setMicTestBusy] = useState(false);
  // Stage 3 (C2): imperative level channel isolated inside <LiveAudioStrip /> so
  // audio frames cause ZERO Dashboard root re-renders.
  const levelChannelRef = useRef<AudioLevelChannel | null>(null);
  if (!levelChannelRef.current) levelChannelRef.current = createAudioLevelChannel();
  const [speechText, setSpeechText] = useState("");
  // Honest capture/connection/delivery state (never a dead "active" button).
  const [captureState, setCaptureState] = useState<CaptureState>("idle");
  const [operatorConn, setOperatorConn] = useState<ConnectionState>("closed");
  const [delivery, setDelivery] = useState<TranscriptDeliveryStatus>({
    pending: 0,
    delivered: 0,
    failed: 0,
    lastError: null,
  });
  const micRef = useRef<MicCapture | null>(null);
  if (!micRef.current) micRef.current = new MicCapture();
  const meterRef = useRef<MicCapture | null>(null);
  if (!meterRef.current) meterRef.current = new MicCapture();
  const recognizerRef = useRef<LiveArabicRecognizer | null>(null);
  if (!recognizerRef.current) recognizerRef.current = new LiveArabicRecognizer();
  // Ordered, idempotent browser-ASR delivery. Initialized lazily with the
  // production /transcript endpoint.
  const deliveryRef = useRef<TranscriptDeliveryQueue | null>(null);
  if (!deliveryRef.current) {
    deliveryRef.current = new TranscriptDeliveryQueue(
      ({ sessionId, arabic, client_utterance_id }) =>
        api.sendTranscriptLine(sessionId, arabic, client_utterance_id),
      50,
      3,
      (status) => setDelivery(status)
    );
  }
  // Live mirror of the current room so the 4s summary poll can restore a room
  // after reload without clobbering a room the operator just started.
  const HELD_ROOM_KEY = "bayaan_held_room";
  const roomRef = useRef<RoomStart | null>(null);
  const updateRoom = useCallback((next: RoomStart | null) => {
    roomRef.current = next;
    setRoom(next);
    try {
      if (next) {
        sessionStorage.setItem(
          HELD_ROOM_KEY,
          JSON.stringify({ code: next.code, session_id: next.session_id })
        );
      } else {
        sessionStorage.removeItem(HELD_ROOM_KEY);
      }
    } catch {
      /* ignore storage errors */
    }
  }, []);
  useEffect(() => {
    roomRef.current = room;
  }, [room]);
  // A session change invalidates any queued/in-flight browser-ASR deliveries.
  useEffect(() => {
    deliveryRef.current?.cancel();
  }, [room?.session_id, activeSession?.id]);
  const sessionStartTimeRef = useRef<number>(Date.now());

  // Video feed stream state
  const [videoFeedUrl, setVideoFeedUrl] = useState("");
  const [videoFeedKind, setVideoFeedKind] = useState<VideoFeedKind>("hls");
  // ADR-0015: also show the feed on worshipper phones (off by default).
  const [videoFeedMobile, setVideoFeedMobile] = useState(false);

  // PC camera relay state (ADR-0015)
  const [cameraActive, setCameraActive] = useState(false);
  const [cameraPreview, setCameraPreview] = useState<MediaStream | null>(null);
  const cameraRef = useRef<CameraRelayClient | null>(null);
  if (!cameraRef.current) cameraRef.current = new CameraRelayClient();
  const cameraPreviewRef = useRef<HTMLVideoElement | null>(null);

  // Bind the operator's local camera preview (srcObject via ref so React 18
  // types are satisfied and the stream is attached without a re-mount).
  useEffect(() => {
    if (cameraPreviewRef.current) {
      cameraPreviewRef.current.srcObject = cameraPreview;
    }
  }, [cameraPreview]);

  // Room WS listener for operator preview
  const operatorSocketRef = useRef<RoomSocket | null>(null);

  // Khutbah / Sermon state
  const [sermons, setSermons] = useState<Sermon[]>([]);
  const [selectedSermon, setSelectedSermon] = useState<string | null>(null);
  const [_versions, setVersions] = useState<SermonVersion[]>([]);

  const [selectedVersion, setSelectedVersion] = useState<string | null>(null);
  const [versionStatus, setVersionStatus] = useState<string | null>(null);
  const [panels, setPanels] = useState<SegPanel[]>([]);
  const [reviewerName, setReviewerName] = useState("operator");
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  // Diagnostics Playground state
  const [playText, setPlayText] = useState("إن الله مع الصابرين");
  // ADR-0017: the target is one of the CONFIGURED languages, not a hard-coded
  // it/en pair ("" = "use the first configured target").
  const [playLang, setPlayLang] = useState<string>("");
  const [playResult, setPlayResult] = useState<TestTranslationResult | null>(null);
  const [playBusy, setPlayBusy] = useState(false);
  // ADR-0017: operator-only view of WHY lines were held back (§98/§168). The
  // room keeps seeing just the §134 fallback - this is the explainable side.
  const [safetyBlocks, setSafetyBlocks] = useState<SafetyBlockEntry[]>([]);

  // ADR-0017: languages this server is configured for, straight from the
  // backend catalog. The fallback keeps the UI usable for the split second
  // before the first summary arrives (and on an older backend).
  const configuredTargets = summary?.languages?.targets ?? [];
  const targetCodes = configuredTargets.length
    ? configuredTargets.map((t) => t.code)
    : ["it", "en"];
  // Per-room selection (§63): null = "all configured targets" (the default).
  const [roomLangs, setRoomLangs] = useState<string[] | null>(null);
  const effectiveRoomLangs = roomLangs ?? targetCodes;
  const effectivePlayLang = playLang || targetCodes[0];
  // ADR-0015: the PC camera relay only accepts a LIVE session - the UI mirrors
  // that rule so the webcam never switches on for a relay that will be refused.
  const currentStatus = room?.status || activeSession?.status || null;
  const sessionIsLive = currentStatus === "LIVE";
  // BUG-END-1: a room that exists but is not LIVE (CREATED/READY) can still be
  // closed. The operator must never be stuck with an uncloseable room.
  const sessionIsOpen =
    !!currentStatus && currentStatus !== "ENDED" && currentStatus !== "FAILED";
  // Catalog entries the admin has NOT enabled yet - shown as a hint so the
  // picker is a real list, not a code the operator has to remember.
  const notConfiguredCodes = (summary?.languages?.catalog ?? [])
    .filter((entry) => entry.code !== (summary?.languages?.source ?? "ar"))
    .filter((entry) => !targetCodes.includes(entry.code))
    .map((entry) => entry.code);

  // Scripture & Glossary state. Scripture shows only translations already in
  // the governed store; the picker never machine-generates a missing one.
  const SCRIPTURE_PAGE_SIZE = 30;
  const [scriptureList, setScriptureList] = useState<ScriptureVerse[]>([]);
  const [scriptureStats, setScriptureStats] = useState<ScriptureStats | null>(null);
  const [scriptureSearch, setScriptureSearch] = useState("");
  const [scriptureKind, setScriptureKind] = useState("QURAN");
  const [scriptureLang, setScriptureLang] = useState("");
  const [scriptureOffset, setScriptureOffset] = useState(0);
  const [scriptureLoading, setScriptureLoading] = useState(false);
  const [scriptureSeeding, setScriptureSeeding] = useState(false);
  const [scriptureDbError, setScriptureDbError] = useState<string | null>(null);
  const [showAddScripture, setShowAddScripture] = useState(false);
  const [newScriptureKind, setNewScriptureKind] = useState("HADITH");
  const [newScriptureKey, setNewScriptureKey] = useState("");
  const [newScriptureArabic, setNewScriptureArabic] = useState("");
  const [newScriptureTranslations, setNewScriptureTranslations] = useState<
    Record<string, string>
  >({});
  const [glossaryTerms, setGlossaryTerms] = useState<GlossaryTerm[]>([]);
  const [newTermAr, setNewTermAr] = useState("");
  const [newTermTranslations, setNewTermTranslations] = useState<Record<string, string>>({});
  const effectiveScriptureLang = targetCodes.includes(scriptureLang)
    ? scriptureLang
    : targetCodes[0];
  // Keep existing glossary values visible if an operator later narrows the
  // configured targets; new terms can be edited only for configured targets.
  const glossaryDisplayCodes = Array.from(
    new Set([
      ...targetCodes,
      ...glossaryTerms.flatMap((term) => Object.keys(term.translations ?? {})),
    ])
  );

  const flash = (msg: string) => {
    setNotice(msg);
    setError(null);
    setTimeout(() => setNotice(null), 6000);
  };

  const toggleDarkMode = () => {
    const next = !darkMode;
    setDarkMode(next);
    localStorage.setItem("bayaan_dark_mode", String(next));
  };

  // Load summary and sessions
  const refreshSummary = useCallback(async () => {
    try {
      const s = await api.systemSummary();
      setSummary(s);
      const active = await api.activeSessions();
      setSessions(active);
      const held = roomRef.current;
      if (held) {
        // BUG-END-1: follow the session THIS console holds. Adopting
        // `active[0]` blindly attached the dashboard to an older room left
        // behind by a closed tab, so "End Broadcast" targeted that dead session
        // instead of the live one (and the button appeared at the wrong time).
        const matched = active.find((item) => item.id === held.session_id) ?? null;
        setActiveSession(matched);
        if (!matched && (held.status === "READY" || held.status === "LIVE")) {
          const check = await fetch(`/api/v1/rooms/${held.code}`);
          if (!check.ok) {
            updateRoom(null);
          }
        }
        return;
      }
      if (active.length > 0) {
        // No room held (fresh page load): adopt the NEWEST active session -
        // the API returns them newest-first - and rebuild its room.
        setActiveSession(active[0]);
        const code = active[0].room_code;
        if (code) {
          const res = await fetch(`/api/v1/rooms/${code}`);
          if (res.ok) {
            const info = await res.json();
            updateRoom({
              room_id: info.room_id,
              code: info.room_code,
              session_id: info.session_id,
              status: active[0].status,
              languages: info.languages ?? [],
              // Feature 1: keep the title across the 4s summary poll. Without
              // this the room's name vanished a few seconds after it was
              // created, because this rebuild only copied a subset of fields.
              title: info.title ?? null,
              qr_url: `${location.origin}/api/v1/rooms/${code}/qr.svg`,
              join_url: `${location.origin}/r/${code}`,
              capture_enabled: s.config.audio_capture_enabled,
              capture_mode: s.config.audio_capture_mode,
              ingest_ws_enabled: true,
            });
            flash(`Reconnected to active room ${code}.`);
          }
        }
      } else {
        setActiveSession(null);
        // Restore a CREATED room across page reloads before Go LIVE.
        try {
          const rawSaved = sessionStorage.getItem(HELD_ROOM_KEY);
          if (rawSaved) {
            const saved = JSON.parse(rawSaved) as { code?: string };
            if (saved?.code) {
              const res = await fetch(`/api/v1/rooms/${saved.code}`);
              if (res.ok) {
                const info = await res.json();
                if (
                  info.session_id &&
                  info.session_status !== "ENDED" &&
                  info.session_status !== "FAILED"
                ) {
                  updateRoom({
                    room_id: info.room_id,
                    code: info.room_code,
                    session_id: info.session_id,
                    status: info.session_status || "CREATED",
                    languages: info.languages ?? [],
                    title: info.title ?? null,
                    qr_url: `${location.origin}/api/v1/rooms/${saved.code}/qr.svg`,
                    join_url: `${location.origin}/r/${saved.code}`,
                    capture_enabled: s.config.audio_capture_enabled,
                    capture_mode: s.config.audio_capture_mode,
                    ingest_ws_enabled: true,
                  });
                  return;
                }
              }
              sessionStorage.removeItem(HELD_ROOM_KEY);
            }
          }
        } catch {
          /* ignore sessionStorage restore errors */
        }
      }
    } catch (e) {
      // Keep silent on periodic polling error; authFetch handles 401/expired tokens.
    }
  }, [updateRoom]);

  useEffect(() => {
    // Verify operator token immediately on mount so expired/rotated tokens
    // redirect straight to /login instead of leaving a dead cockpit.
    void api.me().catch(() => {
      /* authFetch triggers logoutOperator() on 401/403 */
    });
    void refreshSummary();
    const interval = setInterval(refreshSummary, 4000);
    return () => clearInterval(interval);
  }, [refreshSummary]);

  // Logout/unmount must release every microphone owner, including a local test
  // or the level-only stream used alongside browser SpeechRecognition.
  useEffect(() => {
    return () => {
      recognizerRef.current?.setStateCallback(null);
      recognizerRef.current?.stop();
      for (const capture of [micRef.current, meterRef.current]) {
        capture?.setStateCallback(null);
        capture?.setStatusCallback(null);
        capture?.setErrorCallback(null);
        capture?.setLevelCallback(null);
        void capture?.stop();
      }
      cameraRef.current?.setOnClose(null);
      cameraRef.current?.stop();
    };
  }, []);

  // Connect operator WS to room when room is known
  useEffect(() => {
    const code = room?.code;
    if (!code) return;
    let disposed = false;

    fetch(`/api/v1/rooms/${code}`)
      .then((r) => r.json())
      .then((info) => {
        if (disposed) return;
        operatorSocketRef.current?.close();
        const sock = new RoomSocket(code, "ar", info.visitor_token, {
          onState: setOperatorConn,
          onEvent: (event: ServerEvent) => {
            if (event.type === "caption") {
              setLiveFeed((prev) =>
                upsertLiveFeed(prev, {
                  sequence: event.sequence,
                  arabic: event.arabic,
                  targets: event.targets,
                  createdAt: event.created_at,
                  partial: event.partial === true,
                })
              );
              if (event.arabic) {
                setSpeechText(event.arabic);
              }
            }
          },
        });
        operatorSocketRef.current = sock;
        sock.connect();
      })
      .catch((e) => {
        if (!disposed) {
          setError(`Operator preview unavailable: ${String(e)}`);
        }
      });

    return () => {
      disposed = true;
      operatorSocketRef.current?.close();
    };
  }, [room?.code]);

  // ADR-0017: load the operator-facing safety explanations when the Diagnostics
  // tab is opened (and on demand from the card's Refresh button).
  const loadSafetyBlocks = useCallback(async () => {
    try {
      const res = await api.safetyBlocks(20);
      setSafetyBlocks(res.blocks);
    } catch {
      // Diagnostics must never break the cockpit; the card simply stays empty.
    }
  }, []);

  useEffect(() => {
    if (tab === "diagnostics") {
      void loadSafetyBlocks();
    }
  }, [tab, loadSafetyBlocks]);

  // --- LIVE ROOM CONTROL ---
  const createFreshRoom = async (langsArg?: string[], titleArg?: string) => {
    setSelectedSermon(null);
    setVersions([]);
    setPanels([]);
    setSelectedVersion(null);
    setVersionStatus(null);
    setSpeechText("");
    setLiveFeed([]);
    sessionStartTimeRef.current = Date.now();
    try {
      return await api.startRoom(langsArg, titleArg);
    } catch (err) {
      const status = (err as Error & { status?: number })?.status;
      if (
        status === 409 &&
        window.confirm(
          "Maximum concurrent active sessions reached on the server. Close stale active sessions and generate a new room now?"
        )
      ) {
        const stale = await api.activeSessions();
        for (const item of stale) {
          await api.setSessionStatus(item.id, "ENDED");
        }
        return await api.startRoom(langsArg, titleArg);
      }
      throw err;
    }
  };

  const handleStartRoom = async () => {
    setBusy(true);
    setError(null);
    try {
      // ADR-0017: start the room with the languages the operator ticked (which
      // default to everything this server is configured for) - never a
      // hard-coded pair that a differently-configured server would reject.
      if (roomLangs !== null && roomLangs.length === 0) {
        setError("Pick at least one language for this room.");
        return;
      }
      const requestedLangs =
        roomLangs !== null
          ? roomLangs
          : configuredTargets.length > 0
            ? effectiveRoomLangs
            : undefined;
      const preservedTitle = roomTitleInput.trim() || room?.title?.trim() || "";
      const started = await createFreshRoom(
        requestedLangs,
        preservedTitle ? preservedTitle : undefined
      );
      updateRoom(started);
      setRoomTitleInput("");
      flash(
        `Room ${started.code} generated${
          started.title ? ` as "${started.title}"` : ""
        }. Share QR code, then click "Go LIVE".`
      );
      await refreshSummary();
    } catch (e) {
      setError(`Could not generate room: ${ e instanceof Error ? e.message : String(e) }`);
    } finally {
      setBusy(false);
    }
  };

  const handleRegenerateRoom = async () => {
    const sid = room?.session_id || activeSession?.id;
    setBusy(true);
    setError(null);
    try {
      if (sid) {
        await stopAllCapture();
        if (cameraActive) {
          handleStopCamera();
        }
        await api.setSessionStatus(sid, "ENDED");
      }
      resetRoomState();
      const requestedLangs =
        roomLangs !== null && roomLangs.length > 0
          ? roomLangs
          : configuredTargets.length > 0
            ? effectiveRoomLangs
            : undefined;
      const preservedTitle = roomTitleInput.trim() || room?.title?.trim() || "";
      const started = await createFreshRoom(
        requestedLangs,
        preservedTitle ? preservedTitle : undefined
      );
      updateRoom(started);
      setRoomTitleInput("");
      flash(`Generated new room ${started.code}. Share QR code, then click "Go LIVE".`);
      await refreshSummary();
    } catch (e) {
      setError(`Could not generate room: ${ e instanceof Error ? e.message : String(e) }`);
    } finally {
      setBusy(false);
    }
  };

  const handleGoLive = async () => {
    const sid = room?.session_id || activeSession?.id;
    if (!sid) return;
    setBusy(true);
    setError(null);
    try {
      // §184: never declare a broadcast LIVE on a RED preflight (e.g. mock
      // providers in production). YELLOW requires an explicit confirmation.
      const report = await api.preflight();
      if (report.status === "RED") {
        const fails = report.components
          .filter((c) => c.status === "FAIL")
          .map((c) => `${c.name}: ${c.detail}`)
          .join(" | ");
        setError(`Go LIVE blocked by preflight: ${fails}`);
        return;
      }
      if (report.status === "YELLOW") {
        const warns = report.components
          .filter((c) => c.status === "WARN")
          .map((c) => `${c.name}: ${c.detail}`)
          .join(" | ");
        if (!window.confirm(`Preflight warnings:\n${warns}\n\nStart the broadcast anyway?`)) {
          return;
        }
      }
      // Only transition CREATED -> READY; an already-READY session must not be
      // sent an invalid transition (the old blanket catch hid real errors).
      const current = room?.status || activeSession?.status;
      if (current === "CREATED") {
        await api.setSessionStatus(sid, "READY");
      }
      await api.setSessionStatus(sid, "LIVE");
      if (room) updateRoom({ ...room, status: "LIVE" });
      flash("Broadcast is now LIVE! Attendees will receive live captions.");
      await refreshSummary();
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  };

  const handleExportSrt = async () => {
    const timestampStr = new Date().toISOString().replace(/[:.]/g, "-").slice(0, 19);
    const roomCode = room?.code || "room";
    const sid = room?.session_id || activeSession?.id;

    // ADR-0017: export every language this room actually broadcasts (source +
    // configured targets), instead of a hard-coded ar/it/en triple.
    const languagesToExport = [
      summary?.languages?.source ?? "ar",
      ...(room?.languages ?? targetCodes),
    ];
    let count = 0;

    // Preferred path: durable server-side export (§191). The server reads the
    // post-gate captions it persisted, so the FULL sermon is exported even
    // after a dashboard reload, not just the lines currently in memory.
    if (sid) {
      for (const lang of languagesToExport) {
        try {
          const res = await api.exportSessionSrt(sid, lang);
          if (!res.ok) continue; // 409: nothing broadcast in this language
          const srtContent = await res.text();
          if (srtContent.trim()) {
            downloadSrtFile(`bayaan_${roomCode}_${timestampStr}_${lang}.srt`, srtContent);
            count++;
          }
        } catch {
          // Network/older-backend failure: fall back to the live feed below.
          break;
        }
      }
    }

    if (count === 0 && liveFeed.length) {
      // Fallback for sessions recorded before server-side export existed:
      // rebuild cues from the operator's in-memory live feed. D-2: only lines
      // the room actually finished, so a partially translated line is never
      // exported as if it were the broadcast text.
      const cueInput = liveFeed
        .filter((item) => item.partial !== true)
        .map((item) => ({
        sequence: item.sequence,
        arabic: item.arabic,
        targets: Object.entries(item.targets).reduce((acc, [k, v]) => {
          acc[k] = { text: v.text, state: v.state };
          return acc;
        }, {} as Record<string, { text: string; state: string }>),
        time: item.createdAt,
      }));
      for (const lang of languagesToExport) {
        const cues = captionsToCues(cueInput, lang, sessionStartTimeRef.current);
        if (cues.length > 0) {
          const srtContent = buildSrt(cues);
          downloadSrtFile(`bayaan_${roomCode}_${timestampStr}_${lang}.srt`, srtContent);
          count++;
        }
      }
    }

    flash(
      count > 0
        ? `Exported ${count} SRT broadcast subtitle files.`
        : "No live captions available to export yet."
    );
  };

  /**
   * Clear every piece of state tied to a closed room, so the cockpit returns to
   * IDLE and a new room can be started immediately.
   *
   * Without this the room object stayed in state with status ENDED: the header
   * gates "Start New Live Room" on `!room && !activeSession`, "Go LIVE" on
   * READY/CREATED and "End Broadcast" on LIVE - so an ENDED room matched none of
   * them and the operator had NO button at all until a page reload.
   */
  const resetRoomState = () => {
    updateRoom(null);
    setActiveSession(null);
    setLiveFeed([]);
    setRoomLangs(null);
    setVideoFeedUrl("");
    setVideoFeedKind("hls");
    setVideoFeedMobile(false);
    setSpeechText("");
    sessionStartTimeRef.current = Date.now();
  };

  const handleEndSession = async (sessionId?: string) => {
    const sid = sessionId || room?.session_id || activeSession?.id;
    if (!sid) return;

    const isLive = (room?.status || activeSession?.status) === "LIVE";
    const question = isLive
      ? "Are you sure you want to end the live broadcast? Worshippers will be disconnected."
      : "Close this room? It was never taken LIVE and nobody can join it afterwards.";
    if (!window.confirm(question)) {
      return;
    }

    // BUG-END-6: block the button BEFORE the (async) SRT export. Previously the
    // export ran while End Broadcast was still enabled, so a second click sent
    // a duplicate END and surfaced a scary 409 after the room was closed.
    setBusy(true);
    setError(null);
    try {
      if (
        isLive &&
        liveFeed.length > 0 &&
        window.confirm("Save broadcast subtitles (.SRT) for this sermon before closing?")
      ) {
        await handleExportSrt();
      }
      // BUG-END-7: ALWAYS release the microphone. The old code stopped capture
      // only when `micActive` was true, so a fatal recognizer error (which sets
      // it false) left the device open after the room had closed.
      await stopAllCapture();
      if (cameraActive) {
        handleStopCamera();
      }
      const closedCode = room?.session_id === sid ? room.code : null;
      await api.setSessionStatus(sid, "ENDED");
      // The room is finished: drop its state (the operator socket closes with
      // the room effect's cleanup) so the cockpit offers a fresh room at once.
      resetRoomState();
      flash(
        `Room ${closedCode ? `${closedCode} ` : ""}closed. You can start a new room now.`
      );
      await refreshSummary();
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  };

  const handleSaveVideoFeed = async () => {
    const sid = room?.session_id || activeSession?.id;
    if (!sid) {
      setError("No active session to configure video feed for.");
      return;
    }
    try {
      // camera kind derives its URL from the room code on the viewer side, so
      // the url is cleared (nothing to persist).
      const kind = videoFeedKind;
      const url = kind === "camera" ? null : videoFeedUrl.trim() || null;
      await api.setVideoFeed(sid, url, kind, videoFeedMobile);
      flash("Video stream feed configured successfully!");
    } catch (e) {
      setError(`Failed to set video feed: ${String(e)}`);
    }
  };

  const handleStartCamera = async () => {
    const sid = room?.session_id || activeSession?.id;
    if (!sid) {
      setError("Cannot start the camera without an active session. Create or start a room first.");
      return;
    }
    try {
      const token = getStoredToken();
      if (!token) {
        setError("Operator session expired — log in again.");
        return;
      }
      // ADR-0015 pre-flight: ask the server BEFORE getUserMedia switches the
      // webcam on. Without this the relay rejects a non-LIVE session after the
      // webcam is already on, which looked like "camera starts then closes".
      const ready = await api.cameraReady(sid);
      if (!ready.ready) {
        setError(`Camera not started: ${ready.reason}`);
        return;
      }
      cameraRef.current?.setOnClose(null);
      cameraRef.current?.stop();
      cameraRef.current = new CameraRelayClient({
        width: ready.width ?? summary?.config.camera_width ?? 640,
        height: ready.height ?? summary?.config.camera_height ?? 360,
        fps: ready.fps ?? summary?.config.camera_fps ?? 15,
        quality: ready.quality ?? summary?.config.camera_quality ?? 0.65,
      });
      cameraRef.current.setOnClose((_code, reason) => {
        setCameraActive(false);
        setCameraPreview(null);
        flash(reason || "Camera stream ended.");
      });
      await cameraRef.current.start(sid, token);
      setCameraActive(true);
      setCameraPreview(cameraRef.current.getStream() ?? null);
      // One-click flow (camera forward): starting the camera makes it the live
      // feed immediately — projector (and phones when the toggle is on) switch
      // to it without a second "Save" step.
      setVideoFeedKind("camera");
      setVideoFeedUrl("");
      flash("PC camera relay active.");
      try {
        await api.setVideoFeed(sid, null, "camera", videoFeedMobile);
        flash("Camera feed is live on the projector.");
      } catch (err) {
        setError(
          `Camera started, but saving the feed failed: ${String(err)}`
        );
      }
    } catch (e) {
      setError(`Camera error: ${String(e)}`);
    }
  };

  const handleStopCamera = () => {
    cameraRef.current?.stop();
    setCameraActive(false);
    setCameraPreview(null);
    flash("PC camera relay stopped.");
  };

  // BUG-MIC-002: the source is an explicit, remembered choice - not a confirm
  // dialog. The dialog used to ask once, and accepting it set a sticky consent
  // for the rest of the page load, so every later click stayed on the browser
  // recogniser and the server audio path was never reached again. That is why
  // "mic streaming" looked unsolved even though /ws/.../ingest works.
  const [micSource, setMicSource] = useState<MicSource>(() =>
    localStorage.getItem("bayaan_mic_source") === "browser" ? "browser" : "server"
  );
  const chooseMicSource = (next: MicSource) => {
    setMicSource(next);
    localStorage.setItem("bayaan_mic_source", next);
  };
  const [audioProfile, setAudioProfile] = useState<MicAudioProfile>(() => {
    try {
      return localStorage.getItem(AUDIO_PROFILE_STORAGE_KEY) === "filtered"
        ? "filtered"
        : "clean";
    } catch {
      return "clean";
    }
  });
  const chooseAudioProfile = (next: MicAudioProfile) => {
    setAudioProfile(next);
    try {
      localStorage.setItem(AUDIO_PROFILE_STORAGE_KEY, next);
    } catch {
      /* ignore storage errors */
    }
  };
  useEffect(() => {
    const asr = summary?.config.asr_provider;
    if (asr && asr !== "mock" && !localStorage.getItem("bayaan_mic_source")) {
      setMicSource("server");
    }
  }, [summary?.config.asr_provider]);
  // What actually left this machine, polled from the capture controller.
  const [micStats, setMicStats] = useState({
    sentFrames: 0,
    sentBytes: 0,
    droppedFrames: 0,
    reconnects: 0,
  });
  useEffect(() => {
    if (!micActive) return;
    const timer = setInterval(() => {
      const stats = micRef.current?.stats();
      if (stats) setMicStats(stats);
    }, 1000);
    return () => clearInterval(timer);
  }, [micActive]);

  const stopLevelMeter = async () => {
    const meter = meterRef.current;
    if (!meter) return;
    // A deliberate mode switch is not a microphone failure.
    meter.setStatusCallback(null);
    meter.setErrorCallback(null);
    meter.setStateCallback(null);
    await meter.stop();
    meter.setLevelCallback(null);
  };

  const handleStartMicTest = async () => {
    if (micActive) {
      setError("Stop live microphone capture before running the local test.");
      return;
    }
    const meter = meterRef.current;
    if (!meter) return;
    setMicTestBusy(true);
    setError(null);
    levelChannelRef.current?.emit(0);
    meter.setLevelCallback((rms: number) => levelChannelRef.current?.emit(rms));
    meter.setErrorCallback((issue: CaptureIssue) => {
      setMicTestActive(false);
      levelChannelRef.current?.emit(0);
      setError(`Microphone test stopped: ${issue.message}`);
    });
    try {
      await meter.startLevelOnly(16000);
      setMicTestActive(true);
      flash("Microphone test active. Speak and watch Input Level; nothing is sent or transcribed.");
    } catch (e) {
      setMicTestActive(false);
      levelChannelRef.current?.emit(0);
      setError(`Microphone test unavailable: ${String(e)}`);
    } finally {
      setMicTestBusy(false);
    }
  };

  const handleStopMicTest = async () => {
    setMicTestBusy(true);
    try {
      await stopLevelMeter();
      setMicTestActive(false);
      levelChannelRef.current?.emit(0);
      flash("Microphone test stopped.");
    } finally {
      setMicTestBusy(false);
    }
  };

  const handleStartMic = async () => {
    const sid = room?.session_id || activeSession?.id;
    if (!sid) {
      setError("Cannot start mic without an active session. Create or start a room first.");
      return;
    }
    if (!sessionIsLive) {
      setError('Start the microphone only after clicking "Go LIVE".');
      return;
    }
    setError(null);
    setCaptureState("starting");
    micRef.current?.setStateCallback(setCaptureState);
    // Stage 3 (N7): non-fatal operational notices (network_backpressure,
    // stream_reconnected) inform the operator WITHOUT marking the mic dead.
    micRef.current?.setStatusCallback((issue: CaptureIssue) => {
      if (issue.code === "stream_reconnected") {
        flash(issue.message);
      } else {
        setError(issue.message);
      }
    });
    micRef.current?.setErrorCallback((issue: CaptureIssue) => {
      if (issue.fatal === false) {
        setError(issue.message);
        return;
      }
      setError(issue.message);
      setCaptureState("failed");
      setMicActive(false);
      levelChannelRef.current?.emit(0);
    });
    recognizerRef.current?.setStateCallback(setCaptureState);
    try {
      // A pre-live test owns only the level meter. Release it before switching
      // modes so start() can never no-op against an already-running controller.
      if (micTestActive || meterRef.current?.isRunning()) {
        await stopLevelMeter();
        setMicTestActive(false);
        levelChannelRef.current?.emit(0);
      }
      const serverAsr = summary?.config.asr_provider ?? "unknown";
      const browserSpeechAvailable = LiveArabicRecognizer.isSupported();
      // BUG-MIC-002: honour the operator's explicit choice. There is no confirm
      // dialog and no sticky consent any more - a browser that cannot do Web
      // Speech simply falls back to streaming to the server.
      const useBrowserSpeech = micSource === "browser" && browserSpeechAvailable;
      if (micSource === "browser" && !browserSpeechAvailable) {
        setError(
          "This browser has no Web Speech API, so the microphone is using the " +
            `server ASR path (${serverAsr}) instead. Switch the source in the ` +
            "Audio Mixer card to stop seeing this."
        );
      }
      if (useBrowserSpeech) {
        // Browser Speech API does not expose microphone levels. A separate,
        // level-only stream restores the meter on browsers that permit it; a
        // failure disables ONLY the meter, never transcription. No PCM is sent
        // to the server on this path.
        recognizerRef.current?.start(
          (text: string, isFinal: boolean) => {
            setSpeechText(text);
            const trimmed = text.trim();
            if (isFinal && trimmed) {
              // Ordered + idempotent: the queue retries transient failures
              // safely and never drops a line silently. Repeated identical
              // phrases are legitimate and are all delivered.
              deliveryRef.current?.enqueue(sid, trimmed);
            }
          },
          (err, fatal) => {
            setError(`Speech recognition: ${err}`);
            if (fatal) {
              // The recognizer has stopped for good (fatal permission error or
              // repeated cloud-network failure). Release the level-only stream
              // and return the UI to a restartable state instead of leaving a
              // misleading "active" microphone.
              void stopLevelMeter();
              setCaptureState("failed");
              setMicActive(false);
              levelChannelRef.current?.emit(0);
              if (serverAsr === "mock") {
                setError(
                  `Speech recognition: ${err} Click "Start PC Microphone" to retry. ` +
                    `The server-side ASR is "${serverAsr}" in this configuration, so ` +
                    "browser speech is the path that produces real captions here " +
                    "(Whisper can be configured in the Control Panel for server-side speech)."
                );
              } else {
                setError(
                  `Speech recognition: ${err} Click "Start PC Microphone" to retry, ` +
                    `or use server ASR (${serverAsr}).`
                );
              }
            } else {
              setCaptureState("degraded");
            }
          },
          "ar-SA"
        );
        if (!recognizerRef.current?.isRunning()) {
          // start() failed synchronously; its callback already set the reason.
          setCaptureState("failed");
          setMicActive(false);
          return;
        }
        let meterWarning: string | null = null;
        const meter = meterRef.current;
        if (meter) {
          meter.setLevelCallback((rms: number) => levelChannelRef.current?.emit(rms));
          meter.setErrorCallback((issue: CaptureIssue) => {
            levelChannelRef.current?.emit(0);
            setError(`Input level meter stopped; transcription continues: ${issue.message}`);
          });
          try {
            await meter.startLevelOnly(16000);
          } catch (meterError) {
            await stopLevelMeter();
            levelChannelRef.current?.emit(0);
            meterWarning =
              "Speech recognition is active, but input-level metering is " +
              `unavailable on this browser/device: ${String(meterError)}`;
          }
        }
        flash("Live Speech Recognition active! Speak Arabic into your microphone.");
        if (meterWarning) setError(meterWarning);
        if (!recognizerRef.current?.isRunning()) {
          // The cloud failed while the level-only meter was starting. Do not
          // flip the UI back to "active" after the failure callback ran.
          await stopLevelMeter();
          setCaptureState("failed");
          setMicActive(false);
          levelChannelRef.current?.emit(0);
          return;
        }
      } else {
        // Fallback: stream raw PCM to server for server-side ASR.
        micRef.current?.setLevelCallback((rms: number) => levelChannelRef.current?.emit(rms));
        await micRef.current?.start(sid, 16000, getStoredToken() ?? undefined, audioProfile);
        flash("Microphone streaming active (server ASR).");
      }
      setMicActive(true);
    } catch (e) {
      recognizerRef.current?.stop();
      await micRef.current?.stop();
      await stopLevelMeter();
      setMicActive(false);
      setMicTestActive(false);
      levelChannelRef.current?.emit(0);
      setCaptureState("failed");
      setError(`Microphone error: ${String(e)}`);
    }
  };

  /** Release every microphone owner: recognizer, PCM capture, level meter. */
  const stopAllCapture = async () => {
    deliveryRef.current?.cancel();
    recognizerRef.current?.stop();
    await micRef.current?.stop();
    await stopLevelMeter();
    setMicActive(false);
    setMicTestActive(false);
    levelChannelRef.current?.emit(0);
    setSpeechText("");
    setCaptureState("idle");
  };

  const handleStopMic = async () => {
    await stopAllCapture();
    flash("Microphone capture stopped.");
  };


  const handleSendDemoLine = async (text?: string) => {
    const sid = room?.session_id || activeSession?.id;
    if (!sid) {
      setError("Please create or select an active session first.");
      return;
    }
    const toSend = text || demoText;
    if (!toSend.trim()) return;
    setBusy(true);
    try {
      const seg = await api.sendDemoLine(sid, toSend.trim());
      flash(`Sent test line #${seg.sequence} to live broadcast.`);
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  };

  // --- SERMON STUDIO ---
  const loadSermons = useCallback(async () => {
    try {
      const s = await api.listSermons();
      setSermons(s);
    } catch (e) {
      setError(String(e));
    }
  }, []);

  const openSermon = async (sermonId: string) => {
    setSelectedSermon(sermonId);
    setPanels([]);
    setSelectedVersion(null);
    try {
      const vs = await api.versions(sermonId);
      setVersions(vs);
      if (vs.length > 0) {
        const last = vs[vs.length - 1];
        await openVersion(last.id, last.status);
      }
    } catch (e) {
      setError(String(e));
    }
  };

  const openVersion = async (vid: string, status?: string) => {
    setSelectedVersion(vid);
    setVersionStatus(status || null);
    try {
      if (status === "PUBLISHED") {
        const segs = await api.segments(vid);
        setPanels(
          segs.map((s) => ({
            segment: s,
            drafts: [],
            glossary_hits: [],
            warnings: [],
          }))
        );
        return;
      }
      try {
        const bulk = await api.reviewVersionPanels(vid);
        setPanels(
          bulk.map((panel) => ({
            segment: panel.segment,
            drafts: panel.drafts,
            glossary_hits: panel.glossary_hits,
            warnings: panel.warnings,
          }))
        );
        return;
      } catch (bulkErr) {
        const statusCode = (bulkErr as Error & { status?: number })?.status;
        if (statusCode !== 404 && statusCode !== 405) {
          throw bulkErr;
        }
      }
      const segs = await api.segments(vid);
      const built: SegPanel[] = [];
      for (const seg of segs) {
        const panel = await api.reviewPanel(seg.id);
        built.push({
          segment: seg,
          drafts: panel.drafts,
          glossary_hits: panel.glossary_hits,
          warnings: panel.warnings,
        });
      }
      setPanels(built);
    } catch (e) {
      setError(String(e));
    }
  };

  const handleUploadSermon = async (file: File) => {
    setBusy(true);
    try {
      const v = await api.upload(file, file.name.replace(/\.[^.]+$/, ""));
      flash(`Uploaded sermon -> version ${v.version} (${v.status})`);
      await loadSermons();
      await openSermon(v.sermon_id);
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  };

  const handleGenerateDrafts = async () => {
    if (!selectedVersion) return;
    setBusy(true);
    try {
      const res = await api.generateDrafts(selectedVersion);
      flash(`Drafts ready: ${res.created} created, ${res.skipped} already existed.`);
      if (selectedVersion) await openVersion(selectedVersion, versionStatus || undefined);
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  };

  const handleApproveAll = async () => {
    if (!selectedVersion) return;
    setBusy(true);
    try {
      const res = await api.approveAll(selectedVersion, reviewerName);
      flash(`Approved all ${res.approved} drafts.`);
      if (selectedVersion) await openVersion(selectedVersion, versionStatus || undefined);
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteDraft = async (draftId: string, e: React.MouseEvent) => {
    e.stopPropagation();
    if (!window.confirm("Delete this draft translation?")) return;
    setDeletingDraftId(draftId);
    setBusy(true);
    try {
      await api.deleteDraft(draftId);
      if (selectedVersion) await openVersion(selectedVersion, versionStatus || undefined);
    } catch (e) {
      setError(String(e));
    } finally {
      setDeletingDraftId(null);
      setBusy(false);
    }
  };

  const handleDeleteSermon = async () => {
    if (!selectedSermon) return;
    const sermonId = selectedSermon;
    const sermon = sermons.find((item) => item.id === sermonId);
    const title = sermon?.title || sermon?.source_file_name || "this sermon";
    if (sermon?.status === "PUBLISHED") {
      setError("Published sermons are immutable and cannot be deleted (§41).");
      return;
    }
    if (!window.confirm(
      `Permanently delete the entire unpublished sermon "${title}", including ` +
      "all versions, segments and translation drafts? This cannot be undone."
    )) return;

    setBusy(true);
    try {
      await api.deleteSermon(sermonId);
      setSelectedSermon(null);
      setSelectedVersion(null);
      setVersionStatus(null);
      setVersions([]);
      setPanels([]);
      await loadSermons();
      flash(`Deleted sermon "${title}".`);
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  };

  const handlePublishVersion = async () => {
    if (!selectedVersion) return;
    setBusy(true);
    try {
      const updated = await api.transitionVersion(selectedVersion, "PUBLISHED", reviewerName);
      setVersionStatus(updated.status);
      flash(`Sermon version is now PUBLISHED and immutable (§41)! Ready for live Friday sermon.`);
      await loadSermons();
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  };

  // --- DIAGNOSTICS PLAYGROUND ---
  const handleTestTranslation = async () => {
    if (!playText.trim()) return;
    setPlayBusy(true);
    try {
      const res = await api.testTranslation(playText.trim(), effectivePlayLang);
      setPlayResult(res);
    } catch (e) {
      setError(String(e));
    } finally {
      setPlayBusy(false);
    }
  };

  // --- SCRIPTURE & GLOSSARY ---
  const loadScriptureStats = useCallback(async () => {
    try {
      const stats = await api.scriptureStats();
      setScriptureStats(stats);
      setScriptureDbError(null);
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      setScriptureDbError(`Database access error: ${msg}`);
    }
  }, []);

  const handleSearchScripture = useCallback(
    async (override?: { kind?: string; q?: string; offset?: number }) => {
      setScriptureLoading(true);
      setScriptureDbError(null);
      const effectiveKind = override?.kind ?? scriptureKind;
      const effectiveQ = (override?.q ?? scriptureSearch).trim();
      const effectiveOffset = override?.offset ?? scriptureOffset;
      try {
        const items = await api.listScripture({
          kind: effectiveKind,
          q: effectiveQ || undefined,
          limit: SCRIPTURE_PAGE_SIZE,
          offset: effectiveOffset,
        });
        setScriptureList(items);
      } catch (e) {
        const msg = e instanceof Error ? e.message : String(e);
        setScriptureDbError(`Could not read scripture store: ${msg}`);
        setError(msg);
      } finally {
        setScriptureLoading(false);
      }
    },
    [scriptureKind, scriptureSearch, scriptureOffset]
  );

  const handleApproveVerse = async (id: string) => {
    try {
      await api.approveScripture(id);
      flash("Scripture reference approved! It is now reachable by live router.");
      await Promise.all([handleSearchScripture(), loadScriptureStats()]);
    } catch (e) {
      setError(String(e));
    }
  };

  const handleSeedTanzil = async () => {
    setScriptureSeeding(true);
    setScriptureDbError(null);
    try {
      const res = await api.seedTanzilScripture();
      flash(
        `Loaded ${res.ayat} Tanzil Quran verses (${res.created} new, ${res.updated} updated, approved).`
      );
      setScriptureKind("QURAN");
      setScriptureOffset(0);
      await Promise.all([
        handleSearchScripture({ kind: "QURAN", offset: 0 }),
        loadScriptureStats(),
      ]);
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      setScriptureDbError(`Failed to load Tanzil SQL: ${msg}`);
      setError(msg);
    } finally {
      setScriptureSeeding(false);
    }
  };

  const handleAddScripture = async () => {
    if (!newScriptureKey.trim() || !newScriptureArabic.trim()) {
      setError("Reference ID (e.g. bukhari:1 or 2:255) and Arabic text are required.");
      return;
    }
    try {
      const translations: Record<string, string> = {};
      for (const code of targetCodes) {
        const val = newScriptureTranslations[code]?.trim();
        if (val) translations[code] = val;
      }
      const created = await api.upsertScripture({
        kind: newScriptureKind,
        key: newScriptureKey.trim(),
        arabic: newScriptureArabic.trim(),
        translations,
      });
      flash(
        `Saved ${created.kind} reference "${created.key}". Click Approve to enable live matching.`
      );
      setNewScriptureKey("");
      setNewScriptureArabic("");
      setNewScriptureTranslations({});
      setShowAddScripture(false);
      setScriptureKind(created.kind);
      setScriptureSearch(created.key);
      setScriptureOffset(0);
      await Promise.all([
        handleSearchScripture({ kind: created.kind, q: created.key, offset: 0 }),
        loadScriptureStats(),
      ]);
    } catch (e) {
      setError(String(e));
    }
  };

  const loadGlossary = useCallback(async () => {
    try {
      const terms = await api.glossary();
      setGlossaryTerms(terms);
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      setScriptureDbError(`Could not load glossary: ${msg}`);
    }
  }, []);

  const handleAddGlossary = async () => {
    if (!newTermAr.trim()) return;
    try {
      const translations: Record<string, string> = {};
      for (const code of targetCodes) {
        const value = newTermTranslations[code]?.trim();
        if (value) translations[code] = value;
      }
      await api.addGlossary(newTermAr.trim(), translations);
      flash(`Term "${newTermAr}" added to glossary.`);
      setNewTermAr("");
      setNewTermTranslations({});
      await Promise.all([loadGlossary(), loadScriptureStats()]);
    } catch (e) {
      setError(String(e));
    }
  };

  const handleApproveTerm = async (id: string) => {
    try {
      await api.approveGlossary(id);
      flash("Glossary term approved (revision bumped).");
      await Promise.all([loadGlossary(), loadScriptureStats()]);
    } catch (e) {
      setError(String(e));
    }
  };

  // Load initial tab data
  useEffect(() => {
    if (tab === "sermon") void loadSermons();
    if (tab === "scripture") {
      void loadScriptureStats();
      void handleSearchScripture();
      void loadGlossary();
    }
  }, [tab, loadSermons, loadScriptureStats, handleSearchScripture, loadGlossary]);

  // D-0 (Phase 0): one preflight read on mount so a mock deployment is visible
  // before the operator ever presses Go LIVE, not only in the confirm dialog.
  useEffect(() => {
    let disposed = false;
    api
      .preflight()
      .then((report) => {
        if (disposed) return;
        const providers = report.components.find((c) => c.name === "providers");
        const detail = providers?.detail ?? "";
        if (detail.includes("mock ASR") || detail.includes("mock translation")) {
          setDemoNotice(detail);
        } else {
          setDemoNotice(null);
        }
      })
      .catch(() => {
        /* preflight is best-effort here; Go LIVE still gates on it */
      });
    return () => {
      disposed = true;
    };
  }, []);

  const currentRoomCode = room?.code || (activeSession?.room_id ? "Active" : null);
  const selectedSermonRecord = sermons.find((sermon) => sermon.id === selectedSermon);

  // ADR-0026: the browser refuses the microphone on a plain-http LAN address,
  // and its own wording ("site is not secure") reads like a Bayaan fault. Say
  // what is happening, and which address works, before a button is pressed.
  const guidance = microphoneGuidance({
    hostname: location.hostname,
    protocol: location.protocol,
    secureContext: window.isSecureContext,
    httpsPort: summary?.config.tls_https_port ?? null,
  });
  const micBanner =
    guidance && summary && summary.config.tls_enabled === false
      ? {
          reason: guidance.reason,
          message:
            "The microphone is blocked: browsers only allow it on HTTPS. This " +
            "server is not serving HTTPS yet, so run " +
            "backend\\tools\\make_dev_cert.py and set BAYAAN_TLS__ENABLED=true " +
            "(docs/HTTPS_AND_MICROPHONE.md). Local test capture still works on " +
            "this PC at http://localhost.",
          secureUrl: null as string | null,
        }
      : guidance;

  return (
    <div className={`dashboard-root ${darkMode ? "dark" : "light"}`}>
      {/* Top Navbar */}
      <header className="dash-nav">
        <div className="nav-brand">
          <span className="brand-badge">BAYAAN</span>
          <span className="brand-title">Mosque Operations Cockpit</span>
        </div>

        {/* System Health Indicators */}
        <div className="nav-indicators">
          <span className={`pill-badge ${summary?.mode === "full" ? "green" : "yellow"}`}>
            ● Mode: {summary?.mode?.toUpperCase() || "OK"}
          </span>
          <span className="pill-badge gray">
            MT: {summary?.config.translation_provider}
          </span>
          {summary?.config.tts_enabled && (
            <span className="pill-badge blue">TTS: Active</span>
          )}
        </div>

        {/* Quick Links & Theme Toggle */}
        <div className="nav-actions">
          {room?.code && (
            <>
              <a
                href={`/r/${room.code}`}
                target="_blank"
                rel="noreferrer"
                className="nav-btn"
                title="Open Worshipper View"
              >
                <Icon name="smartphone" size={14} /> Mobile View
              </a>
              <a
                href={`/projector/${room.code}`}
                target="_blank"
                rel="noreferrer"
                className="nav-btn"
                title="Open Projector Screen"
              >
                <Icon name="monitor" size={14} /> Projector Mode
              </a>
            </>
          )}
          {liveFeed.length > 0 && (
            <button
              className="nav-btn nav-btn-srt"
              onClick={handleExportSrt}
              title="Download Broadcast SRT Subtitles"
            >
              <Icon name="download" size={14} /> Export SRT
            </button>
          )}
          {(location.hostname === "localhost" || location.hostname === "127.0.0.1") && (
            <a
              href="http://localhost:8765/"
              target="_blank"
              rel="noreferrer"
              className="nav-btn"
              title="Open Bayaan Control Panel (Settings & Server Logs)"
            >
              <Icon name="zap" size={14} /> Control Panel
            </a>
          )}
          <button className="theme-toggle" onClick={toggleDarkMode} title="Toggle Dark/Light AV Mode">
            {darkMode ? (
              <>
                <Icon name="sun" size={14} /> Light
              </>
            ) : (
              <>
                <Icon name="moon" size={14} /> Dark AV
              </>
            )}
          </button>
          <button
            className="nav-btn nav-btn-danger"
            onClick={logoutOperator}
            title={`Signed in as ${getStoredUsername() || "operator"} - Sign out`}
          >
            <Icon name="logout" size={14} /> Sign Out
          </button>
        </div>
      </header>

      {/* Notifications */}
      {notice && <div className="dash-alert notice">{notice}</div>}
      {error && <div className="dash-alert error">{error}</div>}

      {/* D-0 (Phase 0): persistent demo-provider banner. Never a warning the
          operator can dismiss, because a mock ASR makes every utterance look
          translated while the microphone is ignored. */}
      {demoNotice && (
        <div className="dash-alert demo" role="status">
          <strong>Demo providers active — this deployment does not really listen.</strong>{" "}
          {demoNotice}
        </div>
      )}

      {/* ADR-0026: a microphone that the BROWSER refuses cannot be fixed by
          clicking harder, so this is stated once, plainly, with the address
          that does work. */}
      {micBanner && (
        <div className="dash-alert insecure-mic" role="alert">
          <strong>Microphone unavailable on this address.</strong>{" "}
          {micBanner.message}
          {micBanner.secureUrl && (
            <>
              {" "}
              <a href={micBanner.secureUrl} className="insecure-mic-link">
                Open {micBanner.secureUrl}
              </a>
            </>
          )}
        </div>
      )}

      {/* Main Tabs */}
      <nav className="dash-tabs">
        <button
          className={`tab-btn ${tab === "live" ? "active" : ""}`}
          onClick={() => setTab("live")}
        >
          <Icon name="radio" size={16} /> Live Broadcast Cockpit
        </button>
        <button
          className={`tab-btn ${tab === "sermon" ? "active" : ""}`}
          onClick={() => setTab("sermon")}
        >
          <Icon name="book-open" size={16} /> Khutbah Studio
        </button>
        <button
          className={`tab-btn ${tab === "diagnostics" ? "active" : ""}`}
          onClick={() => setTab("diagnostics")}
        >
          <Icon name="zap" size={16} /> AI Providers & Health
        </button>
        <button
          className={`tab-btn ${tab === "scripture" ? "active" : ""}`}
          onClick={() => setTab("scripture")}
        >
          <Icon name="scroll" size={16} /> Scripture & Glossary
        </button>
      </nav>

      {/* TAB 1: LIVE BROADCAST COCKPIT */}
      {tab === "live" && (
        <div className="tab-pane live-cockpit">
          {/* Cockpit Actions Header */}
          <div className="cockpit-bar card">
            <div className="cockpit-status">
              <span className="label">Session Status:</span>
              <span className={`status-badge ${(room?.status || activeSession?.status || "IDLE").toLowerCase()}`}>
                {room?.status || activeSession?.status || "IDLE"}
              </span>
              {currentRoomCode && (
                <span className="room-code-tag">Room: {currentRoomCode}</span>
              )}
              {/* Feature 1: the name this room was started with, so two rooms
                  are never confused on screen. Absent for an untitled room. */}
              {room?.title && (
                <span className="room-title-tag" title="Room title">
                  {room.title}
                </span>
              )}
            </div>

            {/* Feature 1: the title is typed ONCE per room, at creation, and is
                deliberately not remembered: a new room starts empty instead of
                silently inheriting the previous room's name. The room code and
                every URL are unaffected by it. */}
            {!room && !activeSession && (
              <div className="room-title-pick">
                <label className="label" htmlFor="room-title-input">
                  Room title (optional):
                </label>
                <input
                  id="room-title-input"
                  type="text"
                  className="input-text-sm"
                  maxLength={120}
                  placeholder="e.g. Friday Khutbah - Eid al-Fitr"
                  value={roomTitleInput}
                  onChange={(e) => setRoomTitleInput(e.target.value)}
                  disabled={busy}
                />
              </div>
            )}

            {!room && !activeSession && (
              <div className="play-lang-select room-lang-pick">
                <span className="label">Languages for this room:</span>
                {targetCodes.map((code) => {
                  const on = effectiveRoomLangs.includes(code);
                  return (
                    <button
                      key={code}
                      className={`btn-sm ${on ? "active" : ""}`}
                      aria-pressed={on}
                      title={`${languageLabel(code)} (${code})`}
                      onClick={() =>
                        setRoomLangs(
                          on
                            ? effectiveRoomLangs.filter((c) => c !== code)
                            : [...effectiveRoomLangs, code]
                        )
                      }
                    >
                      {languageLabel(code)} ({code})
                    </button>
                  );
                })}
                {notConfiguredCodes.length > 0 && (
                  <span className="small muted">
                    More languages available in the Control Panel → Languages:{" "}
                    {notConfiguredCodes.join(", ")}
                  </span>
                )}
              </div>
            )}

            <div className="cockpit-buttons">
              {!room && !activeSession ? (
                <button
                  className="btn btn-primary"
                  onClick={handleStartRoom}
                  disabled={busy}
                >
                  <Icon name="sparkles" size={16} /> Start New Live Room
                </button>
              ) : (room?.status === "READY" || activeSession?.status === "READY" || room?.status === "CREATED") ? (
                <>
                  <button
                    className="btn btn-live"
                    onClick={handleGoLive}
                    disabled={busy}
                  >
                    <Icon name="dot" size={12} /> Go LIVE
                  </button>
                  <button
                    className="btn btn-secondary"
                    onClick={handleRegenerateRoom}
                    disabled={busy}
                    title="Close this unstarted room and generate a fresh room code & QR"
                  >
                    <Icon name="sparkles" size={15} /> New Room Code
                  </button>
                </>
              ) : null}

              {sessionIsOpen && (
                <button
                  className="btn btn-danger"
                  onClick={() => handleEndSession()}
                  disabled={busy}
                  title={
                    sessionIsLive
                      ? "End the broadcast and release every worshipper"
                      : "Close this room (it was never taken LIVE)"
                  }
                >
                  <Icon name="stop" size={14} />{" "}
                  {sessionIsLive ? "End Broadcast" : "Close Room"}
                </button>
              )}
            </div>
          </div>

          <div className="cockpit-grid">
            {/* Left Column: Room & Audio Ingest */}
            <div className="cockpit-left">
              {/* Room Card with QR */}
              {room && (
                <div className="card room-card">
                  <h3>Room Access & QR Code</h3>
                  <div className="qr-container">
                    {/* §197/ADR-0013: fetch the QR same-origin (relative path) so
                        the operator's own browser always reaches the backend via
                        the Vite proxy. room.qr_url is the absolute LAN URL (used
                        when BAYAAN_PUBLIC_BASE_URL points at a LAN IP); using it
                        directly here breaks the image on the operator's machine
                        because the dev server binds to 127.0.0.1 only. The QR
                        content still encodes the public LAN URL for phones. */}
                    <img src={`/api/v1/rooms/${room.code}/qr.svg`} alt="Room QR Code" className="qr-img" />
                  </div>
                  <div className="join-url-box">
                    <input type="text" readOnly value={room.join_url} className="input-text" />
                    <button
                      className="btn-sm"
                      onClick={() => {
                        navigator.clipboard.writeText(room.join_url);
                        flash("Link copied to clipboard!");
                      }}
                    >
                      Copy
                    </button>
                  </div>
                  <p className="small muted">
                    Worshippers on the mosque Wi-Fi scan this QR code or open the link to read live captions.
                  </p>
                </div>
              )}

              {/* Audio Ingest & VU Meter */}
              <div className="card audio-card">
                <h3>Audio Mixer & Microphone</h3>
                <div className="audio-mode-info">
                  <span className="label">Speech to text:</span>
                  <div className="audio-source-pick">
                    <button
                      type="button"
                      className={`btn-sm ${micSource === "server" ? "active" : ""}`}
                      aria-pressed={micSource === "server"}
                      onClick={() => chooseMicSource("server")}
                      disabled={micActive}
                      title="Stream audio to this server and transcribe it here (recommended)"
                    >
                      Server ASR ({summary?.config.asr_provider ?? "?"})
                    </button>
                    {LiveArabicRecognizer.isSupported() && (
                      <button
                        type="button"
                        className={`btn-sm ${micSource === "browser" ? "active" : ""}`}
                        aria-pressed={micSource === "browser"}
                        onClick={() => chooseMicSource("browser")}
                        disabled={micActive}
                        title="Use the browser's built-in recognition (audio leaves for the browser vendor)"
                      >
                        Browser speech
                      </button>
                    )}
                  </div>
                  <span className="small muted audio-warn-line">
                    {micSource === "server" ? (
                      <>
                        Audio is streamed to this server (16 kHz mono) and transcribed
                        there with <strong>{summary?.config.asr_provider ?? "server"}</strong>; nothing is sent to a browser vendor.
                      </>
                    ) : (
                      <>
                        <Icon name="alert" size={13} /> Browser speech uses Chrome/Edge Web Speech API, which ends and restarts sessions after each sentence (~0.5s pause). For continuous streaming, switch to <strong>Server ASR</strong>.
                      </>
                    )}
                  </span>
                  {micSource === "server" && (
                    <div className="audio-source-pick" style={{ marginTop: "0.35rem" }}>
                      <span className="label">Mic profile:</span>
                      <button
                        type="button"
                        className={`btn-sm ${audioProfile === "clean" ? "active" : ""}`}
                        aria-pressed={audioProfile === "clean"}
                        onClick={() => chooseAudioProfile("clean")}
                        disabled={micActive}
                        title="Disable browser AGC/noise-suppression for PA line-in or quiet room (recommended)"
                      >
                        Clean (PA / quiet)
                      </button>
                      <button
                        type="button"
                        className={`btn-sm ${audioProfile === "filtered" ? "active" : ""}`}
                        aria-pressed={audioProfile === "filtered"}
                        onClick={() => chooseAudioProfile("filtered")}
                        disabled={micActive}
                        title="Enable browser echo cancellation and noise suppression for noisy rooms"
                      >
                        Noise-filtered (noisy hall)
                      </button>
                    </div>
                  )}
                  {summary?.config.asr_provider === "mock" && (
                    <span className="small muted audio-warn-line">
                      <Icon name="alert" size={13} /> Server-side ASR is currently{" "}
                      <strong>mock</strong>: it returns a fixed test line instead of
                      listening. Configure Whisper (or the OpenRouter transcription
                      model) in the Control Panel for real transcription.
                    </span>
                  )}
                </div>

                {/* Real-time VU-Meter (isolated from Dashboard root state) */}
                <LiveAudioStrip channel={levelChannelRef.current!} />

                <div className="audio-status small muted">
                  Capture: {captureState} · Operator feed: {operatorConn}
                  {micTestActive ? " · Mic test: local only" : ""}
                  {/* BUG-MIC-002: "microphone on" is not "audio arriving". Show
                      what actually left this machine so a silent stream is
                      visible instead of being guessed at. */}
                  {micActive && micSource === "server"
                    ? ` · Streamed ${(micStats.sentBytes / 32000).toFixed(1)} s to server` +
                      (micStats.droppedFrames > 0
                        ? ` (${micStats.droppedFrames} frame(s) shed)`
                        : "") +
                      (micStats.reconnects > 0
                        ? ` · ${micStats.reconnects} reconnect(s)`
                        : "")
                    : ""}
                  {delivery.pending > 0 ? ` · ${delivery.pending} line(s) waiting` : ""}
                  {delivery.failed > 0 ? ` · ${delivery.failed} line(s) failed` : ""}
                  {delivery.lastError ? ` · ${delivery.lastError}` : ""}
                  {/* BUG-LAT-006: the real transcript -> broadcast lag, so a
                      room whose translations trail the imam is visible here
                      instead of only in the database. */}
                  {summary?.caption_latency_ms &&
                  (summary.caption_latency_ms.samples ?? 0) > 0
                    ? ` · Translation lag p95 ${Math.round(
                        summary.caption_latency_ms.p95 ?? 0
                      )} ms`
                    : ""}
                </div>

                <div className="audio-controls">
                  <button
                    className="btn btn-secondary full-width"
                    onClick={micTestActive ? handleStopMicTest : handleStartMicTest}
                    disabled={micActive || micTestBusy}
                  >
                    <Icon name={micTestActive ? "stop" : "mic"} size={15} />
                    {micTestBusy
                      ? "Please wait…"
                      : micTestActive
                        ? "Stop Microphone Test"
                        : "Test Microphone (Before LIVE)"}
                  </button>
                  {micTestActive && (
                    <p className="small muted audio-test-note">
                      Speak and watch Input Level. This test does not save, transcribe,
                      upload, or play back your microphone.
                    </p>
                  )}
                  {!micActive ? (
                    <button
                      className="btn btn-primary full-width"
                      onClick={handleStartMic}
                      disabled={!sessionIsLive || micTestBusy}
                      title={sessionIsLive ? "Start the PC microphone (stops any local test)" : 'Click "Go LIVE" first'}
                    >
                      <Icon name="mic" size={16} /> Start PC Microphone
                      {micSource === "server" ? " (server ASR)" : " (browser speech)"}
                    </button>
                  ) : (
                    <button
                      className="btn btn-warning full-width"
                      onClick={handleStopMic}
                    >
                      <Icon name="stop" size={14} /> Stop Microphone
                    </button>
                  )}
                </div>

                {micActive && (
                  <div className="speech-box">
                    <div className="speech-label">
                      <span className="dot live" />
                      <span>Transcribing Arabic Voice:</span>
                    </div>
                    <div className="speech-transcript" dir="rtl">
                      {speechText || "Listening... تكلم باللغة العربية"}
                    </div>
                  </div>
                )}
              </div>

              {/* PC Camera Capture Card (ADR-0015). Hidden entirely when the
                  server has the relay off, so no dead button is offered. */}
              {summary?.config.camera_enabled !== false && (
              <div className="card camera-card">
                <h3>
                  <Icon name="camera" size={18} /> PC Camera (relay)
                </h3>
                <p className="small muted">
                  Stream this PC's webcam to the projector / phones. Frames are
                  relayed through the server and shown at up to 10 fps — no
                  camera app needed.
                </p>
                {cameraPreview ? (
                  <video
                    ref={cameraPreviewRef}
                    autoPlay
                    muted
                    playsInline
                    className="camera-preview"
                  />
                ) : null}
                {!cameraActive ? (
                  <button
                    className="btn btn-primary full-width"
                    onClick={handleStartCamera}
                    disabled={!sessionIsLive || (!room?.session_id && !activeSession?.id)}
                    title={
                      sessionIsLive
                        ? "Relay this PC's webcam to the projector / phones"
                        : "The camera can only relay during a live session"
                    }
                  >
                    <Icon name="camera" size={16} /> Start PC Camera
                  </button>
                ) : (
                  <button
                    className="btn btn-warning full-width"
                    onClick={handleStopCamera}
                  >
                    <Icon name="stop" size={14} /> Stop Camera
                  </button>
                )}
                {/* ADR-0015: the relay only accepts a LIVE session, so say so
                    instead of letting the webcam switch on and back off. */}
                {!cameraActive && !sessionIsLive ? (
                  <p className="small muted mt-sm">
                    The camera relays only during a live session — click{" "}
                    <strong>Go LIVE</strong> first.
                  </p>
                ) : null}
                <p className="small muted mt-sm">
                  Tip: after saving, choose "PC camera (relay)" as the feed kind
                  on the "Live Video Stream Feed" card so the projector and
                  phones render this stream.
                </p>
              </div>
              )}

              {/* Video Stream Configuration Card */}
              <div className="card video-config-card">
                <h3>
                  <Icon name="video" size={18} /> Live Video Stream Feed
                </h3>
                <p className="small muted">
                  Link a live video broadcast (HLS, MP4, WebM, MJPEG, PC camera,
                  or embed) to display alongside subtitles on the projector
                  screen.
                </p>
                <div className="feed-url-row">
                  <input
                    type="text"
                    className="input-text"
                    placeholder={
                      videoFeedKind === "camera"
                        ? "No URL — derived from the room code"
                        : "https://stream.mosque.org/live/stream.m3u8"
                    }
                    value={videoFeedKind === "camera" ? "" : videoFeedUrl}
                    disabled={videoFeedKind === "camera"}
                    onChange={(e) => setVideoFeedUrl(e.target.value)}
                  />
                  <select
                    className="input-select"
                    value={videoFeedKind}
                    onChange={(e: any) => setVideoFeedKind(e.target.value as VideoFeedKind)}
                  >
                    <option value="hls">HLS (.m3u8)</option>
                    <option value="mp4">MP4</option>
                    <option value="webm">WebM</option>
                    <option value="mjpeg">MJPEG stream</option>
                    <option value="camera">PC camera (relay)</option>
                    <option value="iframe">Embed</option>
                  </select>
                </div>
                <label className="checkbox-row">
                  <input
                    type="checkbox"
                    checked={videoFeedMobile}
                    onChange={(e) => setVideoFeedMobile(e.target.checked)}
                  />
                  <span className="small">Also show on worshipper phones (room page)</span>
                </label>
                <button
                  className="btn btn-secondary full-width"
                  onClick={handleSaveVideoFeed}
                  disabled={!room?.session_id && !activeSession?.id}
                >
                  Save Stream Feed
                </button>
              </div>

              {/* Operator Quick Utterances */}
              <div className="card demo-card">
                <h3>Operator Quick Utterance</h3>
                <p className="small muted">Send an announcement or test line directly to live attendees:</p>
                <div className="input-group">
                  <input
                    type="text"
                    className="input-text"
                    value={demoText}
                    dir="rtl"
                    onChange={(e) => setDemoText(e.target.value)}
                    placeholder="Enter Arabic text..."
                  />
                  <button
                    className="btn btn-secondary"
                    onClick={() => handleSendDemoLine()}
                    disabled={busy}
                  >
                    Send Line
                  </button>
                </div>
                <div className="preset-chips">
                  <button
                    className="chip"
                    onClick={() => setDemoText("بسم الله الرحمن الرحيم")}
                  >
                    Basmala
                  </button>
                  <button
                    className="chip"
                    onClick={() => setDemoText("الحمد لله رب العالمين")}
                  >
                    Hamd
                  </button>
                  <button
                    className="chip"
                    onClick={() => setDemoText("أيها الإخوة الكرام، السلام عليكم ورحمة الله")}
                  >
                    Greeting
                  </button>
                </div>
              </div>
            </div>

            {/* Right Column: Live Stream Monitor */}
            <div className="cockpit-right">
              <div className="card live-monitor-card">
                <div className="monitor-header">
                  <h3>Real-time Broadcast Feed</h3>
                  <span className="counter-badge">
                    {liveFeed.length} {liveFeed.length === 1 ? "caption" : "captions"}
                  </span>
                </div>

                {liveFeed.length === 0 ? (
                  <div className="monitor-empty">
                    <p className="muted">No captions broadcast yet.</p>
                    <p className="small muted">Start microphone or send a test line to see live translation stream.</p>
                  </div>
                ) : (
                  <div className="live-feed-list">
                    {liveFeed.slice().reverse().map((item) => (
                      <LiveFeedRow key={item.sequence} item={item} />
                    ))}
                  </div>
                )}
              </div>
            </div>
          </div>
        </div>
      )}

      {/* TAB 2: KHUTBAH STUDIO (SERMON PREP) */}
      {tab === "sermon" && (
        <div className="tab-pane sermon-studio">
          <div className="studio-top card">
            <div className="upload-section">
              <label className="btn btn-primary file-btn">
                <Icon name="file-text" size={16} /> Upload Sermon (.docx, .pdf, .md, .txt)
                <input
                  type="file"
                  ref={fileInputRef}
                  hidden
                  accept=".docx,.pdf,.md,.txt"
                  onChange={(e) => {
                    const f = e.target.files?.[0];
                    if (f) void handleUploadSermon(f);
                  }}
                />
              </label>
              <div className="reviewer-box">
                <label className="small muted">Reviewer:</label>
                <input
                  type="text"
                  className="input-text-sm"
                  value={reviewerName}
                  onChange={(e) => setReviewerName(e.target.value)}
                />
              </div>
            </div>

            {selectedSermon && (
              <div className="version-actions">
                <button
                  className="btn btn-warning"
                  onClick={handleDeleteSermon}
                  disabled={busy || selectedSermonRecord?.status === "PUBLISHED"}
                  title={selectedSermonRecord?.status === "PUBLISHED"
                    ? "Published sermons are immutable (§41)"
                    : "Delete this unpublished sermon and all of its drafts"}
                >
                  <Icon name="trash" size={15} /> Delete Sermon File
                </button>
              </div>
            )}

            {selectedVersion && versionStatus !== "PUBLISHED" && (
              <div className="version-actions">
                <button
                  className="btn btn-secondary"
                  onClick={handleGenerateDrafts}
                  disabled={busy}
                >
                  <Icon name="zap" size={16} /> Generate Drafts
                </button>
                <button
                  className="btn btn-secondary"
                  onClick={handleApproveAll}
                  disabled={busy}
                >
                  <Icon name="check-circle" size={16} /> Approve All
                </button>
                <button
                  className="btn btn-live"
                  onClick={handlePublishVersion}
                  disabled={busy}
                >
                  <Icon name="lock" size={16} /> Publish Sermon (Immutable §41)
                </button>
              </div>
            )}
          </div>

          <div className="studio-grid">
            {/* Sermons List */}
            <div className="card sermon-sidebar">
              <h3>Uploaded Khutbahs</h3>
              <div className="sermon-list">
                {sermons.map((s) => (
                  <button
                    key={s.id}
                    className={`sermon-item ${selectedSermon === s.id ? "active" : ""}`}
                    onClick={() => openSermon(s.id)}
                  >
                    <div className="sermon-name">{s.title || s.source_file_name}</div>
                    <span className="badge gray">{s.status}</span>
                  </button>
                ))}
              </div>
            </div>

            {/* Version & Review Segments */}
            <div className="card sermon-segments-view">
              <div className="segments-header">
                <h3>
                  {selectedVersion ? `Reviewing Version (${versionStatus})` : "Select a sermon to review"}
                </h3>
              </div>

              <div className="panels-container">
                {panels.map((p) => (
                  <div key={p.segment.id} className="segment-card">
                    <div className="seg-top">
                      <span className="seg-num">#{p.segment.segment_order + 1}</span>
                      <span className="badge blue">{p.segment.content_type}</span>
                      {p.warnings.length > 0 && (
                        <span className="badge red" title={p.warnings.join(", ")}>
                          <Icon name="alert" size={12} /> {p.warnings.length} warning(s)
                        </span>
                      )}
                    </div>
                    <div className="seg-arabic" dir="rtl">{p.segment.arabic}</div>
                    <div className="seg-drafts">
                      {p.drafts.map((d) => (
                        <div key={d.id} className="draft-row">
                          <span className="lang-tag">{d.language.toUpperCase()}</span>
                          <span className="draft-text">{d.text}</span>
                          <span className={`pill-badge ${d.approved ? "green" : "yellow"}`}>
                            {d.approved ? "Approved" : "Pending"}
                          </span>
                          <button
                            className="btn-sm"
                            onClick={(e) => handleDeleteDraft(d.id, e)}
                            disabled={busy || deletingDraftId === d.id}
                            title="Delete draft"
                          >
                            <Icon name="trash" size={14} />
                          </button>
                        </div>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          </div>
        </div>
      )}

      {/* TAB 3: AI PROVIDERS & HEALTH */}
      {tab === "diagnostics" && (
        <div className="tab-pane diagnostics-view">
          <div className="diagnostics-grid">
            {/* Interactive Playground */}
            <div className="card">
              <h3>
                <Icon name="flask" size={18} /> Interactive Translation Playground
              </h3>
              <p className="small muted">
                Test the live provider chain (Ollama Cloud / Ollama / Libre) and measure roundtrip latency:
              </p>
              <div className="play-input-box">
                <textarea
                  className="input-textarea"
                  value={playText}
                  dir="rtl"
                  rows={3}
                  onChange={(e) => setPlayText(e.target.value)}
                />
                <div className="play-row">
                  <div className="play-lang-select">
                    <label className="small muted">Target:</label>
                    {targetCodes.map((code) => (
                      <button
                        key={code}
                        className={`btn-sm ${effectivePlayLang === code ? "active" : ""}`}
                        onClick={() => setPlayLang(code)}
                      >
                        {languageLabel(code)} ({code})
                      </button>
                    ))}
                  </div>
                  <button
                    className="btn btn-primary"
                    onClick={handleTestTranslation}
                    disabled={playBusy}
                  >
                    {playBusy ? (
                      "Translating..."
                    ) : (
                      <>
                        <Icon name="zap" size={16} /> Run Test
                      </>
                    )}
                  </button>
                </div>
              </div>

              {playResult && (
                <div className="play-result-box">
                  <div className="result-header">
                    <span className="pill-badge green">{playResult.provider}</span>
                    <span className="pill-badge gray">{playResult.model}</span>
                    <span className="pill-badge blue">
                      <Icon name="timer" size={12} /> {playResult.latency_ms} ms
                    </span>
                  </div>
                  <div className="result-text">{playResult.text}</div>
                </div>
              )}
            </div>

            {/* ADR-0017: WHY lines were held back - operator-only (§98/§168). */}
            <div className="card">
              <h3>
                <Icon name="lock" size={18} /> Safety Holds — why a line was held back
              </h3>
              <p className="small muted">
                Worshippers only ever see the safe fallback text. These are the
                reasons BAYAAN recorded for holding a line back — visible to you,
                never to the room (§98/§168). Safety itself is unchanged.
              </p>
              {safetyBlocks.length === 0 ? (
                <p className="small muted">No held-back lines recorded yet.</p>
              ) : (
                <div className="circuits-table">
                  {safetyBlocks.map((block) => (
                    <div key={block.id} className="circuit-row">
                      <span className="c-name">
                        {block.action === "SAFETY_BLOCK" ? "Blocked" : "Audio held"}
                        {block.metadata.sequence !== undefined
                          ? ` · line #${block.metadata.sequence}`
                          : ""}
                        {block.metadata.lang
                          ? ` · ${languageLabel(block.metadata.lang)}`
                          : ""}
                        {block.timestamp
                          ? ` · ${new Date(block.timestamp).toLocaleTimeString([], {
                              hour: "2-digit",
                              minute: "2-digit",
                              second: "2-digit",
                            })}`
                          : ""}
                      </span>
                      <span className="small muted">
                        {block.metadata.reason ?? block.metadata.raw ?? ""}
                      </span>
                    </div>
                  ))}
                </div>
              )}
              <button className="btn-sm mt-sm" onClick={() => void loadSafetyBlocks()}>
                Refresh
              </button>
            </div>

            {/* Provider Circuit Breakers & Configuration */}
            <div className="card">
              <h3>
                <Icon name="zap" size={18} /> Provider Circuit Breakers & Tuning
              </h3>
              <div className="circuits-table">
                {summary &&
                  Object.entries(summary.providers).map(([cap, chain]) => (
                    <div key={cap} className="circuit-group">
                      <h4>{cap.toUpperCase()} Chain</h4>
                      {chain.map((c) => (
                        <div key={c.provider} className="circuit-row">
                          <span className="c-name">{c.provider}</span>
                          <span className={`pill-badge ${c.state === "closed" ? "green" : "red"}`}>
                            {c.state.toUpperCase()}
                          </span>
                        </div>
                      ))}
                    </div>
                  ))}
              </div>

              <div className="config-overview">
                <h4>Active Deployment Tuning</h4>
                <ul className="config-list">
                  <li>Translation: <strong>{summary?.config.translation_provider}</strong></li>
                  <li>ASR: <strong>{summary?.config.asr_provider}</strong></li>
                  <li>Fallback: <strong>{summary?.config.translation_fallback || "None"}</strong></li>
                  <li>TTS Spoken Audio: <strong>{summary?.config.tts_enabled ? "Enabled" : "Disabled (Text-First)"}</strong></li>
                  <li>Audio Ingest: <strong>{summary?.config.audio_capture_mode}</strong></li>
                </ul>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* TAB 4: SCRIPTURE & GLOSSARY */}
      {tab === "scripture" && (
        <div className="tab-pane scripture-view">
          {scriptureDbError && (
            <div className="dash-alert error" role="alert">
              {scriptureDbError}
            </div>
          )}

          {/* Database Connection & Governance Counts Bar */}
          <div className="card" style={{ marginBottom: "1rem", padding: "0.85rem 1.1rem" }}>
            <div
              style={{
                display: "flex",
                flexWrap: "wrap",
                alignItems: "center",
                justifyContent: "space-between",
                gap: "0.75rem",
              }}
            >
              <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "0.5rem" }}>
                <span className={`pill-badge ${scriptureStats?.database === "ok" ? "green" : "yellow"}`}>
                  ● Database: {scriptureStats?.database === "ok" ? "Connected" : "Checking…"}
                </span>
                {scriptureStats && (
                  <>
                    <span className="pill-badge blue">
                      Quran: {scriptureStats.quran_total.toLocaleString()} ({scriptureStats.quran_approved.toLocaleString()} approved)
                    </span>
                    <span className="pill-badge gray">
                      Hadith: {scriptureStats.hadith_total.toLocaleString()} ({scriptureStats.hadith_approved.toLocaleString()} approved)
                    </span>
                    <span className="pill-badge gray">
                      Glossary: {scriptureStats.glossary_total.toLocaleString()} ({scriptureStats.glossary_approved.toLocaleString()} approved)
                    </span>
                  </>
                )}
              </div>
              <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap" }}>
                {scriptureStats &&
                  scriptureStats.quran_total === 0 &&
                  scriptureStats.tanzil_sql_available && (
                    <button
                      className="btn btn-primary btn-sm"
                      onClick={() => void handleSeedTanzil()}
                      disabled={scriptureSeeding}
                    >
                      {scriptureSeeding ? "Loading Quran SQL…" : "Load Tanzil Quran SQL"}
                    </button>
                  )}
                <button
                  className="btn-sm"
                  onClick={() => setShowAddScripture((prev) => !prev)}
                >
                  {showAddScripture ? "Cancel Add" : "+ Add Reference"}
                </button>
                <button
                  className="btn-sm"
                  onClick={() => {
                    void loadScriptureStats();
                    void handleSearchScripture();
                    void loadGlossary();
                  }}
                  disabled={scriptureLoading}
                >
                  Refresh DB
                </button>
              </div>
            </div>

            {showAddScripture && (
              <div
                className="add-glossary-box"
                style={{ marginTop: "0.85rem", borderTop: "1px solid var(--border, #2a332d)", paddingTop: "0.85rem" }}
              >
                <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap", marginBottom: "0.5rem" }}>
                  <select
                    value={newScriptureKind}
                    onChange={(e) => setNewScriptureKind(e.target.value)}
                    className="select-sm"
                  >
                    <option value="HADITH">Hadith</option>
                    <option value="QURAN">Quran</option>
                  </select>
                  <input
                    type="text"
                    className="input-text-sm"
                    placeholder="Ref key (e.g. bukhari:1 or 2:255)"
                    value={newScriptureKey}
                    onChange={(e) => setNewScriptureKey(e.target.value)}
                  />
                  <input
                    type="text"
                    className="input-text"
                    style={{ flex: 1, minWidth: "220px" }}
                    dir="rtl"
                    placeholder="Arabic text…"
                    value={newScriptureArabic}
                    onChange={(e) => setNewScriptureArabic(e.target.value)}
                  />
                </div>
                <div className="glossary-language-grid" style={{ marginBottom: "0.5rem" }}>
                  {targetCodes.map((code) => (
                    <input
                      key={code}
                      type="text"
                      className="input-text-sm"
                      placeholder={`${languageLabel(code)} (${code.toUpperCase()}) approved translation`}
                      value={newScriptureTranslations[code] ?? ""}
                      onChange={(e) =>
                        setNewScriptureTranslations((prev) => ({
                          ...prev,
                          [code]: e.target.value,
                        }))
                      }
                      dir="auto"
                    />
                  ))}
                </div>
                <button className="btn btn-primary btn-sm" onClick={() => void handleAddScripture()}>
                  Save Reference
                </button>
              </div>
            )}
          </div>

          <div className="scripture-grid">
            {/* Scripture Store Search */}
            <div className="card scripture-search-card">
              <h3>📖 Tanzil Quran & Hadith Repository</h3>
              <p className="small muted">
                Verified scripture references used for live sacred text matching (§78/§206):
              </p>
              <div className="search-bar">
                <select
                  value={scriptureKind}
                  onChange={(e) => {
                    const nextKind = e.target.value;
                    setScriptureKind(nextKind);
                    setScriptureOffset(0);
                    void handleSearchScripture({ kind: nextKind, offset: 0 });
                  }}
                  className="select-sm"
                >
                  <option value="QURAN">Quran</option>
                  <option value="HADITH">Hadith</option>
                </select>
                <select
                  aria-label="Scripture translation language"
                  title="Choose a stored scripture translation"
                  value={effectiveScriptureLang}
                  onChange={(e) => setScriptureLang(e.target.value)}
                  className="select-sm"
                >
                  {targetCodes.map((code) => (
                    <option key={code} value={code}>
                      {languageLabel(code)} ({code.toUpperCase()})
                    </option>
                  ))}
                </select>
                <input
                  type="text"
                  className="input-text"
                  placeholder="Search Surah:Ayah (e.g. 2:255), Arabic, or translation (empty = browse all)…"
                  value={scriptureSearch}
                  onChange={(e) => {
                    setScriptureSearch(e.target.value);
                    setScriptureOffset(0);
                  }}
                  onKeyDown={(e) =>
                    e.key === "Enter" && void handleSearchScripture({ offset: 0 })
                  }
                />
                <button
                  className="btn btn-secondary"
                  onClick={() => {
                    setScriptureOffset(0);
                    void handleSearchScripture({ offset: 0 });
                  }}
                  disabled={scriptureLoading}
                >
                  {scriptureLoading ? "Loading…" : "Search"}
                </button>
                {scriptureSearch && (
                  <button
                    className="btn-sm"
                    onClick={() => {
                      setScriptureSearch("");
                      setScriptureOffset(0);
                      void handleSearchScripture({ q: "", offset: 0 });
                    }}
                    disabled={scriptureLoading}
                  >
                    Clear
                  </button>
                )}
              </div>

              <div className="preset-chips" style={{ marginBottom: "0.6rem" }}>
                <button
                  className="chip"
                  onClick={() => {
                    setScriptureKind("QURAN");
                    setScriptureSearch("");
                    setScriptureOffset(0);
                    void handleSearchScripture({ kind: "QURAN", q: "", offset: 0 });
                  }}
                >
                  Browse All Quran
                </button>
                <button
                  className="chip"
                  onClick={() => {
                    setScriptureKind("QURAN");
                    setScriptureSearch("1:1");
                    setScriptureOffset(0);
                    void handleSearchScripture({ kind: "QURAN", q: "1:1", offset: 0 });
                  }}
                >
                  1:1 Al-Fatihah
                </button>
                <button
                  className="chip"
                  onClick={() => {
                    setScriptureKind("QURAN");
                    setScriptureSearch("2:255");
                    setScriptureOffset(0);
                    void handleSearchScripture({ kind: "QURAN", q: "2:255", offset: 0 });
                  }}
                >
                  2:255 Ayat al-Kursi
                </button>
                <button
                  className="chip"
                  onClick={() => {
                    setScriptureKind("QURAN");
                    setScriptureSearch("112:");
                    setScriptureOffset(0);
                    void handleSearchScripture({ kind: "QURAN", q: "112:", offset: 0 });
                  }}
                >
                  Surah 112 Al-Ikhlas
                </button>
              </div>

              <div className="scripture-table-wrap">
                <table className="dash-table">
                  <thead>
                    <tr>
                      <th>Ref</th>
                      <th>Arabic</th>
                      <th>{languageLabel(effectiveScriptureLang)} ({effectiveScriptureLang.toUpperCase()})</th>
                      <th>Status</th>
                      <th>Action</th>
                    </tr>
                  </thead>
                  <tbody>
                    {scriptureLoading && scriptureList.length === 0 ? (
                      <tr>
                        <td colSpan={5} className="muted" style={{ textAlign: "center", padding: "1.25rem" }}>
                          Loading scripture database…
                        </td>
                      </tr>
                    ) : scriptureList.length === 0 ? (
                      <tr>
                        <td colSpan={5} className="muted" style={{ textAlign: "center", padding: "1.25rem" }}>
                          {scriptureKind === "HADITH" && (scriptureStats?.hadith_total ?? 0) === 0
                            ? 'No Hadith entries stored yet. Click "+ Add Reference" above to add an approved Hadith.'
                            : scriptureSearch.trim()
                              ? `No verses matched "${scriptureSearch.trim()}". Click Clear to browse all stored verses.`
                              : "No scripture verses stored in this database yet."}
                        </td>
                      </tr>
                    ) : (
                      scriptureList.map((v) => (
                        <tr key={v.id}>
                          <td><strong>{v.key}</strong></td>
                          <td dir="rtl">{v.arabic || v.normalized_arabic || v.key}</td>
                          <td dir="auto">{v.translations?.[effectiveScriptureLang] || "—"}</td>
                          <td>
                            <span className={`pill-badge ${v.approved ? "green" : "yellow"}`}>
                              {v.approved ? "Approved" : "Pending"}
                            </span>
                          </td>
                          <td>
                            {!v.approved && (
                              <button
                                className="btn-sm"
                                onClick={() => void handleApproveVerse(v.id)}
                              >
                                Approve
                              </button>
                            )}
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
              <div
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  marginTop: "0.6rem",
                  gap: "0.5rem",
                  flexWrap: "wrap",
                }}
              >
                <span className="small muted">
                  {scriptureList.length > 0
                    ? `Showing rows ${scriptureOffset + 1}–${scriptureOffset + scriptureList.length}`
                    : "0 rows shown"}
                </span>
                <div style={{ display: "flex", gap: "0.4rem" }}>
                  <button
                    className="btn-sm"
                    disabled={scriptureLoading || scriptureOffset === 0}
                    onClick={() => {
                      const nextOffset = Math.max(0, scriptureOffset - SCRIPTURE_PAGE_SIZE);
                      setScriptureOffset(nextOffset);
                      void handleSearchScripture({ offset: nextOffset });
                    }}
                  >
                    ← Prev
                  </button>
                  <button
                    className="btn-sm"
                    disabled={scriptureLoading || scriptureList.length < SCRIPTURE_PAGE_SIZE}
                    onClick={() => {
                      const nextOffset = scriptureOffset + SCRIPTURE_PAGE_SIZE;
                      setScriptureOffset(nextOffset);
                      void handleSearchScripture({ offset: nextOffset });
                    }}
                  >
                    Next →
                  </button>
                </div>
              </div>
              <p className="small muted">
                Only translations stored with the governed reference are shown. Missing
                languages display “—” and are never machine-filled.
              </p>
            </div>

            {/* Sacred Glossary Governance */}
            <div className="card glossary-card">
              <h3>
                <Icon name="bookmark" size={18} /> Sacred Islamic Glossary
              </h3>
              <p className="small muted">
                Strict glossary terms to prevent machine translation drift (§22/§180):
              </p>
              <div className="add-glossary-box">
                <input
                  type="text"
                  className="input-text-sm"
                  placeholder="Arabic (e.g. تقوى)"
                  value={newTermAr}
                  onChange={(e) => setNewTermAr(e.target.value)}
                />
                <div className="glossary-language-grid">
                  {targetCodes.map((code) => (
                    <input
                      key={code}
                      type="text"
                      className="input-text-sm"
                      aria-label={`${languageLabel(code)} glossary translation`}
                      placeholder={`${languageLabel(code)} (${code.toUpperCase()}) translation`}
                      value={newTermTranslations[code] ?? ""}
                      onChange={(e) => setNewTermTranslations((current) => ({
                        ...current,
                        [code]: e.target.value,
                      }))}
                      dir="auto"
                    />
                  ))}
                </div>
                <button className="btn btn-primary btn-sm" onClick={handleAddGlossary}>
                  + Add Term
                </button>
              </div>

              <div className="glossary-list">
                {glossaryTerms.length === 0 ? (
                  <p className="small muted" style={{ padding: "0.75rem 0" }}>
                    No glossary terms added yet. Enter an Arabic term and its approved translation(s) above.
                  </p>
                ) : (
                  glossaryTerms.map((t) => (
                    <div key={t.id} className="glossary-item">
                      <div className="term-ar" dir="rtl">{t.term_ar}</div>
                      <div className="term-tr">
                        {glossaryDisplayCodes.map((code) => (
                          <span key={code} dir="auto">
                            <strong>{code.toUpperCase()}:</strong> {t.translations[code] || "—"}
                          </span>
                        ))}
                      </div>
                      <div className="term-actions">
                        <span className={`pill-badge ${t.approved ? "green" : "yellow"}`}>
                          r{t.revision} {t.approved ? "Approved" : "Draft"}
                        </span>
                        {!t.approved && (
                          <button
                            className="btn-sm"
                            onClick={() => handleApproveTerm(t.id)}
                          >
                            Approve
                          </button>
                        )}
                      </div>
                    </div>
                  ))
                )}
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
