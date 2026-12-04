/* Typed client for the sermon preparation + review API (§117, §96, §192).
   Same-origin fetch only (CSP connect-src 'self', §114). */

export type Sermon = {
  id: string;
  title: string;
  source_file_name: string;
  status: string;
  imam_ref: string | null;
};

export type SermonVersion = {
  id: string;
  sermon_id: string;
  version: number;
  status: string;
  content_hash: string;
  approved_at: string | null;
  approved_by: string | null;
};

export type SermonSegment = {
  id: string;
  sermon_version_id: string;
  segment_order: number;
  arabic: string;
  normalized_arabic: string;
  content_type: string;
  source_ref: string | null;
};

export type Draft = {
  id: string;
  segment_id: string;
  language: string;
  text: string;
  provider: string;
  model: string;
  prompt_version: string;
  glossary_version: string;
  retrieval_version: string;
  approved: boolean;
  approved_by: string | null;
  approved_at: string | null;
  corrected_from: string | null;
  correction_reason: string | null;
};

export type ReviewPanel = {
  segment_id?: string;
  segment_order: number;
  content_type: string;
  arabic: string;
  drafts: Draft[];
  glossary_hits: string[];
  warnings: string[];
  glossary_version: string;
};

export type VersionReviewPanel = ReviewPanel & {
  segment_id: string;
  segment: SermonSegment;
};

export type GlossaryTerm = {
  id: string;
  term_ar: string;
  normalized_ar: string;
  translations: Record<string, string>;
  approved: boolean;
  revision: number;
};

export type RoomStart = {
  room_id: string;
  code: string;
  session_id: string;
  status: string;
  languages: string[];
  qr_url: string;
  join_url: string;
  // Feature 1: the room's display title (null/absent for an untitled room).
  // The code and join_url above are unchanged by it.
  title?: string | null;
  // ADR-0014 PC audio input: server tells the operator which input path is
  // configured, so the UI offers "use this PC's microphone" only when it works.
  capture_enabled?: boolean;
  capture_mode?: string;
  ingest_ws_enabled?: boolean;
};

export type SessionInfo = {
  id: string;
  room_id: string;
  // Operator recovery: the public room code, so a reloaded dashboard can
  // reconnect to the room it was already broadcasting to.
  room_code?: string | null;
  // Feature 1: the room's display title, for the dashboard header. The code
  // above remains the identifier and is what every URL uses.
  room_title?: string | null;
  sermon_version_id: string | null;
  status: string;
  started_at: string | null;
  ended_at: string | null;
  active_languages: string[];
  video_feed_url?: string | null;
  video_feed_kind?: string | null;
  // ADR-0015: also shown on the worshipper room page (phones).
  video_feed_mobile?: boolean;
};

export type ScriptureVerse = {
  id: string;
  kind: string;
  key: string;
  surah: string;
  ayah: string;
  arabic?: string;
  normalized_arabic: string;
  translations: Record<string, string>;
  edition: string;
  license: string;
  approved: boolean;
};

export type ScriptureStats = {
  database: string;
  quran_total: number;
  quran_approved: number;
  hadith_total: number;
  hadith_approved: number;
  glossary_total: number;
  glossary_approved: number;
  tanzil_sql_available: boolean;
};

export type SystemSummary = {
  status: string;
  mode: string;
  degraded_reason: string | null;
  active_sessions_count: number;
  // BUG-LAT-006: transcript -> broadcast latency, so the operator can see a
  // room whose translations trail the imam.
  caption_latency_ms?: {
    samples: number;
    p50: number | null;
    p95: number | null;
    max: number | null;
  };
  providers: Record<string, Array<{ provider: string; state: string }>>;
  // ADR-0017: every language picker in the operator UI is driven by this -
  // `targets` is what the server is configured for, `catalog` is the curated
  // list the admin can enable in the Control Panel.
  languages?: {
    source: string;
    targets: Array<{ code: string; label: string }>;
    catalog: Array<{ code: string; label: string; english: string }>;
  };
  config: {
    asr_provider: string;
    translation_provider: string;
    translation_fallback: string;
    tts_provider: string;
    tts_enabled: boolean;
    audio_capture_enabled: boolean;
    audio_capture_mode: string;
    audio_input_device: string;
    // ADR-0015: false = the PC camera relay is off on the server (hide the card).
    camera_enabled?: boolean;
    camera_width?: number;
    camera_height?: number;
    camera_fps?: number;
    camera_quality?: number;
    // ADR-0026: true = the backend is served over HTTPS, so a phone gets a
    // secure context and the microphone works. The port is what the cockpit
    // shows in its "open this address" guidance.
    tls_enabled?: boolean;
    tls_https_port?: number;
  };
};

export type CameraReady = {
  ready: boolean;
  /** The camera WS close code this verdict corresponds to (4432/4404/4409). */
  code: number | null;
  reason: string;
  width?: number;
  height?: number;
  fps?: number;
  quality?: number;
};

export type SafetyBlockEntry = {
  id: string;
  action: string;
  target_id: string | null;
  timestamp: string | null;
  metadata: {
    sequence?: number;
    lang?: string;
    reason?: string;
    capability?: string;
    raw?: string;
  };
};

export type TestTranslationResult = {
  success: boolean;
  text: string;
  target_language: string;
  confidence: number | null;
  provider: string;
  model: string;
  latency_ms: number;
  error?: string;
};

export type LiveSegmentItem = {
  id: string;
  session_id: string;
  sequence: number;
  raw_arabic: string;
  normalized_arabic: string;
  content_type: string;
  source_segment_id: string | null;
  asr_confidence: number;
  alignment_confidence: number;
};


import {
  getStoredToken,
  logoutOperator,
  shouldClearOperatorSession,
} from "./auth";

async function authFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const token = getStoredToken();
  const headers = new Headers(init?.headers || {});
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }
  const response = await fetch(input, { ...init, headers });
  if (response.status === 401 || response.status === 403) {
    let detail: string | null = null;
    if (response.status === 403) {
      try {
        const body = await response.clone().json();
        detail = typeof body?.detail === "string" ? body.detail : null;
      } catch {
        detail = null;
      }
    }
    if (
      shouldClearOperatorSession(response.status, detail) &&
      typeof window !== "undefined" &&
      !window.location.pathname.startsWith("/login")
    ) {
      logoutOperator();
    }
  }
  return response;
}

async function j<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = body.detail ?? detail;
    } catch {
      /* keep statusText */
    }
    // Keep the HTTP status on the error so the transcript delivery queue can
    // distinguish a transient 5xx from a non-retryable 4xx.
    const error = new Error(detail) as Error & { status?: number };
    error.status = res.status;
    throw error;
  }
  return (await res.json()) as T;
}

export const api = {
  /** Durable server-side SRT export of the post-gate live captions (§191).
   *  Returns the raw Response: 409 simply means "nothing broadcast in this
   *  language", which the caller treats as an empty export. */
  exportSessionSrt: (sessionId: string, lang: string) =>
    authFetch(
      `/api/v1/sessions/${sessionId}/export?lang=${encodeURIComponent(lang)}&format=srt`
    ),
  listSermons: () => authFetch("/api/v1/sermons").then((r) => j<Sermon[]>(r)),
  versions: (sermonId: string) =>
    authFetch(`/api/v1/sermons/${sermonId}/versions`).then((r) =>
      j<SermonVersion[]>(r)
    ),
  segments: (versionId: string) =>
    authFetch(`/api/v1/sermons/versions/${versionId}/segments`).then((r) =>
      j<SermonSegment[]>(r)
    ),
  generateDrafts: (versionId: string) =>
    authFetch(`/api/v1/sermons/versions/${versionId}/drafts`, { method: "POST" }).then(
      (r) =>
        j<{
          version_id: string;
          drafts: number;
          created: number;
          skipped: number;
          total: number;
        }>(r)
    ),
  reviewPanel: (segmentId: string) =>
    authFetch(`/api/v1/sermons/segments/${segmentId}/review`).then((r) =>
      j<ReviewPanel>(r)
    ),
  reviewVersionPanels: (versionId: string) =>
    authFetch(`/api/v1/sermons/versions/${versionId}/review`).then((r) =>
      j<VersionReviewPanel[]>(r)
    ),
  editDraft: (
    draftId: string,
    body: { text: string; corrected_by?: string; correction_reason?: string }
  ) =>
    authFetch(`/api/v1/sermons/drafts/${draftId}`, {
      method: "PATCH",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    }).then((r) => j<Draft>(r)),
  deleteDraft: (draftId: string) =>
    authFetch(`/api/v1/sermons/drafts/${draftId}`, { method: "DELETE" }).then(
      (r) => {
        if (r.status === 204) return null;
        return j<null>(r);
      }
    ),
  approveDraft: (draftId: string, approved_by: string) =>
    authFetch(`/api/v1/sermons/drafts/${draftId}/approve`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ approved_by }),
    }).then((r) => j<Draft>(r)),
  approveAll: (versionId: string, approved_by: string) =>
    authFetch(`/api/v1/sermons/versions/${versionId}/approve-all`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ approved_by }),
    }).then((r) => j<{ version_id: string; approved: number }>(r)),
  deleteSermon: (id: string) =>
    authFetch(`/api/v1/sermons/${id}`, { method: "DELETE" }).then((r) => {
      if (r.status === 204) return null;
      return j<null>(r);
    }),
  transitionVersion: (versionId: string, status: string, approved_by: string) =>
    authFetch(`/api/v1/sermons/versions/${versionId}/status`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ status, approved_by }),
    }).then((r) => j<SermonVersion>(r)),
  upload: (file: File, title: string) => {
    const form = new FormData();
    form.append("file", file);
    form.append("title", title);
    return authFetch(`/api/v1/sermons/upload?title=${encodeURIComponent(title)}`, {
      method: "POST",
      body: form,
    }).then((r) => j<SermonVersion>(r));
  },
  glossary: () => authFetch("/api/v1/glossary/terms").then((r) => j<GlossaryTerm[]>(r)),
  addGlossary: (term_ar: string, translations: Record<string, string>) =>
    authFetch("/api/v1/glossary/terms", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ term_ar, translations }),
    }).then((r) => j<GlossaryTerm>(r)),
  approveGlossary: (id: string) =>
    authFetch(`/api/v1/glossary/terms/${id}/approve`, { method: "POST" }).then((r) =>
      j<GlossaryTerm>(r)
    ),
  // §200 operator quick-start: one call -> room + CREATED session, no khutbah.
  // Feature 1: an optional title names the event; the room CODE and its URL are
  // unchanged by it (see docs/ROOM_TITLES.md).
  startRoom: (active_languages?: string[], title?: string) =>
    authFetch("/api/v1/rooms/start", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        ...(active_languages ? { active_languages } : {}),
        ...(title && title.trim() ? { title } : {}),
      }),
    }).then((r) => j<RoomStart>(r)),
  activeSessions: () =>
    authFetch("/api/v1/sessions/active").then((r) => j<SessionInfo[]>(r)),
  setSessionStatus: (sessionId: string, status: string) =>
    authFetch(`/api/v1/sessions/${sessionId}/status`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ status }),
    }).then((r) => j<SessionInfo>(r)),
  setVideoFeed: (
      sessionId: string,
      url: string | null,
      kind: string = "hls",
      mobile: boolean = false
    ) =>
      authFetch(`/api/v1/sessions/${sessionId}/video-feed`, {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ url, kind, mobile }),
      }).then((r) => j<SessionInfo>(r)),
  // §200: push a scripted utterance through the real pipeline (no mic/ASR) so
  // captions + live translation appear on the room page for a demo / when
  // troubleshooting. Requires the session to be LIVE; runs the full safety path.
  sendDemoLine: (sessionId: string, arabic: string) =>
    authFetch(`/api/v1/sessions/${sessionId}/demo-line`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ arabic }),
    }).then((r) =>
      j<{
        id: string;
        session_id: string;
        sequence: number;
        raw_arabic: string;
        normalized_arabic: string;
        content_type: string;
        asr_confidence: number;
        alignment_confidence: number;
      }>(r)
    ),
  // §190 production browser-ASR path: one complete final utterance, idempotent
  // on client_utterance_id so a retry cannot double-caption.
  sendTranscriptLine: (
    sessionId: string,
    arabic: string,
    clientUtteranceId: string
  ) =>
    authFetch(`/api/v1/sessions/${sessionId}/transcript`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        arabic,
        client_utterance_id: clientUtteranceId,
      }),
    }).then((r) =>
      j<{
        id: string;
        session_id: string;
        sequence: number;
        client_utterance_id: string | null;
      }>(r)
    ),
  sessionSegments: (sessionId: string) =>
    authFetch(`/api/v1/sessions/${sessionId}/segments`).then((r) =>
      j<LiveSegmentItem[]>(r)
    ),
  // ADR-0015: pre-flight for the PC camera relay - answers "will the camera WS
  // accept right now, and if not why" BEFORE getUserMedia switches the webcam
  // on (a rejected relay used to look like "camera starts then closes").
  cameraReady: (sessionId: string) =>
    authFetch(`/api/v1/sessions/${sessionId}/camera/ready`).then((r) =>
      j<CameraReady>(r)
    ),
  systemSummary: () =>
    authFetch("/api/v1/diagnostics/system-summary").then((r) =>
      j<SystemSummary>(r)
    ),
  // ADR-0017: operator-only explanation of WHY a line was held back (§98/§168).
  // The room itself only ever sees the §134 fallback message.
  safetyBlocks: (limit = 20) =>
    authFetch(`/api/v1/diagnostics/safety-blocks?limit=${limit}`).then((r) =>
      j<{ blocks: SafetyBlockEntry[]; count: number }>(r)
    ),
  testTranslation: (text: string, target_language: string) =>
    authFetch("/api/v1/diagnostics/test-translation", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ text, target_language }),
    }).then((r) => j<TestTranslationResult>(r)),
  listScripture: (params?: {
    kind?: string;
    q?: string;
    limit?: number;
    offset?: number;
  }) => {
    const sp = new URLSearchParams();
    if (params?.kind) sp.set("kind", params.kind);
    if (params?.q) sp.set("q", params.q);
    if (params?.limit !== undefined) sp.set("limit", String(params.limit));
    if (params?.offset !== undefined) sp.set("offset", String(params.offset));
    const qs = sp.toString();
    return authFetch(`/api/v1/scripture${qs ? `?${qs}` : ""}`).then((r) =>
      j<ScriptureVerse[]>(r)
    );
  },
  approveScripture: (id: string) =>
    authFetch(`/api/v1/scripture/${id}/approve`, { method: "POST" }).then((r) =>
      j<ScriptureVerse>(r)
    ),
  scriptureStats: () =>
    authFetch("/api/v1/scripture/stats").then((r) => j<ScriptureStats>(r)),
  seedTanzilScripture: () =>
    authFetch("/api/v1/scripture/seed-tanzil", { method: "POST" }).then((r) =>
      j<{
        ayat: number;
        created: number;
        updated: number;
        approved: number;
      }>(r)
    ),
  upsertScripture: (body: {
    kind: string;
    key: string;
    arabic: string;
    surah?: string;
    ayah?: string;
    translations?: Record<string, string>;
    edition?: string;
    license?: string;
  }) =>
    authFetch("/api/v1/scripture", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    }).then((r) => j<ScriptureVerse>(r)),
  me: () =>
    authFetch("/api/v1/auth/me").then((r) =>
      j<{ username: string; role: string }>(r)
    ),
  // §184 preflight: Go LIVE is gated on this report (RED blocks; YELLOW warns).
  preflight: () =>
    authFetch("/api/v1/preflight").then((r) =>
      j<{
        status: "GREEN" | "YELLOW" | "RED";
        environment: string;
        components: Array<{ name: string; status: string; detail: string }>;
      }>(r)
    ),
  health: () => fetch("/health").then((r) => j<any>(r)),
};

