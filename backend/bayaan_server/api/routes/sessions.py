"""Live session API (BAYAAN_MASTER_SPEC.md §189 "Basic API").

Phase 0 scope: create / get / list / status transition with concurrency
bound (§149) and audit trail (§98). No AI logic here.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Depends, Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.exc import IntegrityError, OperationalError

from bayaan_server.db.repository import (
    AuditLogRepository,
    CaptionTargetRepository,
    LiveSegmentRepository,
    LiveSessionRepository,
    RoomRepository,
)
from bayaan_server.api.client_ip import client_ip
from bayaan_server.domain.enums import AuditAction, SessionStatus
from bayaan_server.domain.models import LiveSession
from bayaan_server.domain.video import VIDEO_FEED_KINDS, validate_video_feed_kind
from bayaan_server.auth.admin_auth import verify_admin
from bayaan_server.logging_setup import get_logger
from bayaan_server.services.live_export import SOURCE_LANGS, build_live_srt

logger = get_logger(__name__)

router = APIRouter(prefix="/api/v1/sessions", tags=["sessions"])

_ALLOWED_TRANSITIONS: dict[SessionStatus, set[SessionStatus]] = {
    # BUG-END-4: a room that was created but never taken LIVE can be closed.
    # Without this, "End Broadcast" on a stale room answered 409
    # "transition created -> ended not allowed" and the operator was stuck
    # with an orphan room (§110/§197).
    SessionStatus.CREATED: {
        SessionStatus.READY,
        SessionStatus.ENDED,
        SessionStatus.FAILED,
    },
    SessionStatus.READY: {
        SessionStatus.LIVE,
        SessionStatus.ENDED,
        SessionStatus.FAILED,
    },
    # §111: watchdog must never silently reopen a live session.
    SessionStatus.LIVE: {SessionStatus.ENDED, SessionStatus.FAILED},
    SessionStatus.ENDED: set(),
    SessionStatus.FAILED: set(),
}


class CreateSessionRequest(BaseModel):
    room_id: uuid.UUID
    sermon_version_id: Optional[uuid.UUID] = None
    active_languages: list[str] = Field(default_factory=list)


class SessionResponse(BaseModel):
    id: uuid.UUID
    room_id: uuid.UUID
    # Operator recovery: the public room code so a reloaded dashboard can
    # reconnect to the room it was already broadcasting to.
    room_code: Optional[str] = None
    # Feature 1: the room's human-readable title, so the dashboard can show the
    # event name next to the code. Display only; None for an untitled room.
    room_title: Optional[str] = None
    sermon_version_id: Optional[uuid.UUID]
    status: SessionStatus
    started_at: Optional[str]
    ended_at: Optional[str]
    active_languages: list[str]
    video_feed_url: Optional[str] = None
    video_feed_kind: Optional[str] = None
    video_feed_mobile: bool = False


class StatusTransitionRequest(BaseModel):
    status: SessionStatus


class VideoFeedRequest(BaseModel):
    url: Optional[str] = None
    kind: Optional[str] = "hls"
    # ADR-0015: also show the feed on the worshipper room page (phones).
    mobile: bool = False

    @model_validator(mode="after")
    def _kind_must_be_supported(self) -> "VideoFeedRequest":
        # ADR-0015: reject a typo'd kind up front (422) instead of letting the
        # client fall into the wrong renderer silently (§184).
        if self.kind is not None and not validate_video_feed_kind(self.kind):
            raise ValueError(
                f"unsupported video feed kind: {self.kind!r} "
                f"(supported: {', '.join(sorted(VIDEO_FEED_KINDS))})"
            )
        return self


class DemoLineRequest(BaseModel):
    """§200 operator "Send a test line" - drive a scripted utterance through the
    real pipeline without a microphone/ASR, so captions + live translation
    appear on the room page for a demo or troubleshooting. It does NOT bypass
    any safety gate: the line runs through the identical validate -> safety
    path as live audio (§0 rule 5). Requires a LIVE session (§190)."""

    arabic: str = Field(min_length=1)


class TranscriptLineRequest(BaseModel):
    """One browser-speech-recognition final utterance (§190).

    Unlike the demo line, this is a production input path: the client supplies a
    ``client_utterance_id`` so a retried POST cannot create a second caption for
    the same spoken line. The line runs through the same safety/translation
    pipeline as audio (§0 rule 5).
    """

    arabic: str = Field(min_length=1, max_length=4000)
    client_utterance_id: uuid.UUID


def _to_response(
    domain: LiveSession,
    room_code: str | None = None,
    room_title: str | None = None,
) -> SessionResponse:
    return SessionResponse(
        id=domain.id,
        room_id=domain.room_id,
        room_code=room_code,
        room_title=room_title,
        sermon_version_id=domain.sermon_version_id,
        status=domain.status,
        started_at=domain.started_at.isoformat() if domain.started_at else None,
        ended_at=domain.ended_at.isoformat() if domain.ended_at else None,
        active_languages=domain.active_languages,
        video_feed_url=domain.video_feed_url,
        video_feed_kind=domain.video_feed_kind,
        video_feed_mobile=domain.video_feed_mobile,
    )


@router.get("/active", response_model=list[SessionResponse])
async def list_active_sessions(request: Request, _=Depends(verify_admin)) -> list[SessionResponse]:
    """§200: operator dashboard view of running sessions (READY/LIVE).

    Bounded by ``max_active_sessions`` (§149) - the same bound that caps
    creation - so this can never return an unbounded list. Registered before
    ``/{session_id}`` so the literal ``active`` path is never shadowed.
    """
    state = request.app.state.service
    async with state.session_factory() as db:
        sessions = await LiveSessionRepository(db).list_active(
            state.settings.max_active_sessions
        )
        # One batched lookup (never N+1) so a reloaded operator dashboard can
        # rebuild the room + socket it was already broadcasting to.
        codes = await RoomRepository(db).codes_for_sessions(
            [s.id for s in sessions]
        )
        titles = await RoomRepository(db).titles_for_sessions(
            [s.id for s in sessions]
        )
    return [
        _to_response(s, codes.get(s.id), titles.get(s.id)) for s in sessions
    ]


@router.post("", response_model=SessionResponse, status_code=201)
async def create_session(
    payload: CreateSessionRequest, request: Request, _=Depends(verify_admin)
) -> SessionResponse:
    state = request.app.state.service
    async with state.session_factory() as db:
        # §1.2: only PUBLISHED versions may be attached for live retrieval.
        if payload.sermon_version_id is not None:
            from bayaan_server.db.repository import SermonRepository
            from bayaan_server.domain.enums import SermonStatus

            version = await SermonRepository(db).get_version(
                payload.sermon_version_id
            )
            if version is None:
                raise HTTPException(status_code=404, detail="sermon version not found")
            if version.status is not SermonStatus.PUBLISHED:
                raise HTTPException(
                    status_code=422,
                    detail=f"sermon version must be PUBLISHED for live use "
                    f"(current: {version.status.value})",
                )
        repo = LiveSessionRepository(db)
        active = await repo.count_active()
        if active >= state.settings.max_active_sessions:
            raise HTTPException(
                status_code=409,
                detail="maximum number of concurrent active sessions reached",
            )
        session = await repo.create(
            LiveSession(
                room_id=payload.room_id,
                sermon_version_id=payload.sermon_version_id,
                active_languages=payload.active_languages,
            )
        )
        # Keep the room<->session graph consistent when the room exists;
        # sessions may still reference a bare room_id (Phase 0 behavior).
        from bayaan_server.db.repository import RoomRepository

        room_row = await RoomRepository(db).get(payload.room_id)
        if room_row is not None:
            await RoomRepository(db).link_session(payload.room_id, session.id)
        await AuditLogRepository(db).record(
            AuditAction.SESSION_STARTED, target_id=session.id
        )
        await db.commit()
    return _to_response(session)


@router.get("/{session_id}", response_model=SessionResponse)
async def get_session(session_id: uuid.UUID, request: Request, _=Depends(verify_admin)) -> SessionResponse:
    state = request.app.state.service
    async with state.session_factory() as db:
        session = await LiveSessionRepository(db).get(session_id)
        code = None
        title = None
        if session is not None:
            room_repo = RoomRepository(db)
            codes = await room_repo.codes_for_sessions([session_id])
            code = codes.get(session_id)
            titles = await room_repo.titles_for_sessions([session_id])
            title = titles.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found")
    return _to_response(session, code, title)


class SegmentResponse(BaseModel):
    id: uuid.UUID
    session_id: uuid.UUID
    sequence: int
    raw_arabic: str
    normalized_arabic: str
    content_type: str
    source_segment_id: Optional[uuid.UUID]
    client_utterance_id: Optional[uuid.UUID] = None
    # R5b (AC-R5-4): None means "no ASR score exists for this line" — never 0.0,
    # which is also a number. The persisted column keeps its documented 0.0
    # sentinel; the *served* value is derived from the provenance flag.
    asr_confidence: float | None
    alignment_confidence: float


def _segment_response(segment) -> SegmentResponse:
    # R5b: derived, not echoed — a row is served with a score only when the
    # provenance says a measurement exists. Legacy rows (NULL provenance) are
    # served as None rather than claiming the historical constant was a score.
    scored = getattr(segment, "asr_scored", None)
    return SegmentResponse(
        id=segment.id,
        session_id=segment.session_id,
        sequence=segment.sequence,
        raw_arabic=segment.raw_arabic,
        normalized_arabic=segment.normalized_arabic,
        content_type=segment.content_type.value,
        source_segment_id=segment.source_segment_id,
        client_utterance_id=segment.client_utterance_id,
        asr_confidence=segment.asr_confidence if scored is True else None,
        alignment_confidence=segment.alignment_confidence,
    )


@router.get("/{session_id}/segments", response_model=list[SegmentResponse])
async def list_segments(
    session_id: uuid.UUID, request: Request, _=Depends(verify_admin)
) -> list[SegmentResponse]:
    state = request.app.state.service
    async with state.session_factory() as db:
        repo = LiveSessionRepository(db)
        if await repo.get(session_id) is None:
            raise HTTPException(status_code=404, detail="session not found")
        segments = await LiveSegmentRepository(db).list_for_session(session_id)
    return [_segment_response(s) for s in segments]


@router.get("/{session_id}/export")
async def export_session_captions(
    session_id: uuid.UUID,
    request: Request,
    lang: str = "it",
    format: str = "srt",
    _=Depends(verify_admin),
) -> Response:
    """§191 durable SRT export of the captions this session actually broadcast.

    Reads the persisted post-gate captions, so the export still works after an
    operator reload or a server restart (the old in-browser export could not).
    ``lang=ar`` exports the Arabic source lines. Operator-only: captions are
    internal content, not a public room resource.
    """
    if format.lower() != "srt":
        raise HTTPException(status_code=422, detail="unsupported export format")
    lang = lang.strip().lower()
    if not lang or len(lang) > 16:
        raise HTTPException(status_code=422, detail="invalid language")
    state = request.app.state.service
    async with state.session_factory() as db:
        if await LiveSessionRepository(db).get(session_id) is None:
            raise HTTPException(status_code=404, detail="session not found")
        segments = await LiveSegmentRepository(db).list_for_session(session_id)
        targets = []
        if lang not in SOURCE_LANGS:
            targets = await CaptionTargetRepository(db).list_for_session(
                session_id, lang
            )
    content = build_live_srt(segments, targets, lang)
    if not content:
        raise HTTPException(
            status_code=409,
            detail=f"no captions available for language '{lang}'",
        )
    return Response(
        content=content,
        media_type="application/x-subrip; charset=utf-8",
        headers={
            "Content-Disposition": (
                f'attachment; filename="bayaan_{session_id}_{lang}.srt"'
            )
        },
    )


async def _ingest_operator_text(
    request: Request,
    session_id: uuid.UUID,
    arabic: str,
    *,
    client_utterance_id: uuid.UUID | None = None,
    segment_text: bool = True,
) -> SegmentResponse:
    """Shared operator text-ingest path for the demo line and browser ASR.

    Both routes run through the identical ``LiveIngestService.ingest_text``
    safety/translation pipeline (§0 rule 5); only segmentation and idempotency
    differ.
    """
    state = request.app.state.service
    # Same operator rate-limit bucket as the other /operator actions (§115).
    # BUG-RL-002: keyed on the real client behind the reverse proxy.
    ip = client_ip(request, state.settings.network.trusted_proxies)
    if not state.rate_limiter.check("admin", ip):
        raise HTTPException(
            status_code=429,
            detail="too many operator actions; try again in a minute",
            headers={"Retry-After": "60"},
        )
    try:
        segment = await state.ingest_service.ingest_text(
            session_id,
            state.session_factory,
            arabic,
            client_utterance_id=client_utterance_id,
            segment_text=segment_text,
        )
    except ValueError as exc:
        detail = str(exc)
        status = 404 if "not found" in detail else 409
        raise HTTPException(status_code=status, detail=detail) from exc
    except (IntegrityError, OperationalError) as exc:
        # A sequence collision that survived the in-process lock/retry, or a
        # SQLite lock timeout. This is transient, so the delivery queue should
        # retry with backoff instead of surfacing an opaque 500.
        logger.exception(
            "operator text ingest persistence failed",
            extra={
                "event": "transcript_persist_failed",
                "data": {
                    "session_id": str(session_id),
                    "client_utterance_id": str(client_utterance_id),
                },
            },
        )
        raise HTTPException(
            status_code=503,
            detail="database busy; retry the line",
            headers={"Retry-After": "2"},
        ) from exc
    if segment is None:  # pragma: no cover - empty text is rejected by the model
        raise HTTPException(status_code=422, detail="nothing to translate")
    return _segment_response(segment)


@router.post("/{session_id}/demo-line", response_model=SegmentResponse)
async def send_demo_line(
    session_id: uuid.UUID, payload: DemoLineRequest, request: Request, _=Depends(verify_admin)
) -> SegmentResponse:
    """§200: push a scripted utterance through the real pipeline for a demo or
    troubleshooting, with no microphone/ASR. The line runs through the identical
    validate -> safety-gate -> broadcast + TTS path as live audio (§0 rule 5),
    so the room page shows a real, safety-checked translation. Requires the
    session to be LIVE (409 otherwise), mirroring /ingest (§190)."""
    return await _ingest_operator_text(request, session_id, payload.arabic)


@router.post("/{session_id}/transcript", response_model=SegmentResponse)
async def ingest_transcript_line(
    session_id: uuid.UUID,
    payload: TranscriptLineRequest,
    request: Request,
    _=Depends(verify_admin),
) -> SegmentResponse:
    """Production browser-ASR input (§190): one complete final utterance.

    Idempotent on ``client_utterance_id`` so a retried POST cannot create a
    second caption for the same spoken line. The line is NOT re-segmented - the
    browser already delivered a complete utterance - and it runs through the
    same safety/translation pipeline as live audio (§0 rule 5).
    """
    return await _ingest_operator_text(
        request,
        session_id,
        payload.arabic,
        client_utterance_id=payload.client_utterance_id,
        segment_text=False,
    )


@router.post("/{session_id}/status", response_model=SessionResponse)
async def transition_status(
    session_id: uuid.UUID, payload: StatusTransitionRequest, request: Request, _=Depends(verify_admin)
) -> SessionResponse:
    state = request.app.state.service
    async with state.session_factory() as db:
        repo = LiveSessionRepository(db)
        current = await repo.get(session_id)
        if current is None:
            raise HTTPException(status_code=404, detail="session not found")
        # BUG-END-5: a repeated click (or a client retry after a timeout) must
        # never surface a 409 for a transition that already happened - that is
        # what made "End Broadcast" look broken while the room was in fact
        # closed. Re-requesting the CURRENT status is a successful no-op, and a
        # terminal session answers any terminal request the same way.
        if payload.status is current.status:
            return _to_response(current)
        if current.status in (
            SessionStatus.ENDED,
            SessionStatus.FAILED,
        ) and payload.status in (SessionStatus.ENDED, SessionStatus.FAILED):
            return _to_response(current)
        allowed = _ALLOWED_TRANSITIONS.get(current.status, set())
        if payload.status not in allowed:
            raise HTTPException(
                status_code=409,
                detail=f"transition {current.status.value} -> {payload.status.value} not allowed",
            )
        terminal = payload.status in (SessionStatus.ENDED, SessionStatus.FAILED)
        updated = await repo.update_status(session_id, payload.status)
        if payload.status is SessionStatus.ENDED:
            await AuditLogRepository(db).record(
                AuditAction.SESSION_ENDED, target_id=session_id
            )
        elif terminal:
            await AuditLogRepository(db).record(
                AuditAction.SESSION_ENDED,
                target_id=session_id,
                metadata={"status": payload.status.value},
            )
        if terminal and current.room_id is not None:
            # BUG-END-2: close the public room in the SAME transaction as the
            # status, so a crash can never leave a finished session pointing at
            # a room that phones can still join.
            await RoomRepository(db).deactivate(current.room_id)
        await db.commit()
    assert updated is not None
    # ADR-0014: PC audio input follows the session lifecycle (§110). Going LIVE
    # starts server-side device capture (only when capture_mode ==
    # "server_device"); ending or failing the session stops it. No-op unless
    # audio.capture_enabled (§184).
    if payload.status is SessionStatus.LIVE:
        state.capture_service.start(
            session_id, state.ingest_service, state.session_factory
        )
    elif payload.status in (SessionStatus.ENDED, SessionStatus.FAILED):
        # §110 terminal-state guarantee: stop every producer BEFORE announcing
        # the terminal state. ``stop_and_wait`` awaits server-device capture, and
        # ``close_session`` stops/closes browser ingest streams and releases the
        # per-session caches. Failures are logged, never silently swallowed.
        await state.capture_service.stop_and_wait(session_id)
        await state.ingest_service.close_session(session_id)
        # ADR-0015: ending the session drops the camera relay slot, ending any
        # in-flight MJPEG streams (the feed must not outlive the session).
        try:
            await state.camera_relay.drop(session_id)
        except Exception as exc:  # noqa: BLE001 - cleanup must not mask END
            logger.warning(
                "camera relay drop failed on session close",
                extra={
                    "event": "camera_drop_error",
                    "data": {"error": str(exc)[:200]},
                },
            )
    # Broadcast lifecycle change to room subscribers (§55, §191). A terminal
    # transition is the LAST thing a client hears: ``close_room`` sends the
    # status, closes every socket with 4405 ("broadcast ended") and drops the
    # replay state - so a phone can neither stay attached to nor reload into a
    # dead room (BUG-END-3).
    if updated.room_id is not None:
        if payload.status in (SessionStatus.ENDED, SessionStatus.FAILED):
            from bayaan_server.api.routes.media_proxy import note_video_feeds_changed

            note_video_feeds_changed()
            await state.broker.close_room(
                updated.room_id, status=payload.status.value
            )
        else:
            await state.broker.publish(
                updated.room_id,
                {"type": "session", "status": updated.status.value},
            )
        if getattr(state, "notifier", None) and state.notifier.enabled:
            async with state.session_factory() as db:
                room_rec = await RoomRepository(db).get(updated.room_id)
                r_code = room_rec.code if room_rec else str(updated.room_id)[:8]
                r_title = room_rec.title if room_rec else None
            if payload.status is SessionStatus.LIVE:
                state.notifier.announce_session_started(r_code, title=r_title)
            elif payload.status is SessionStatus.ENDED:
                state.notifier.announce_session_ended(r_code, title=r_title)
    return _to_response(updated)



@router.put("/{session_id}/video-feed", response_model=SessionResponse)
async def update_video_feed(
    session_id: uuid.UUID,
    payload: VideoFeedRequest,
    request: Request,
    _=Depends(verify_admin),
) -> SessionResponse:
    """Configure or update video stream feed URL and format kind for this session."""
    from bayaan_server.api.routes.media_proxy import note_video_feeds_changed

    state = request.app.state.service
    async with state.session_factory() as db:
        repo = LiveSessionRepository(db)
        updated = await repo.update_video_feed(
            session_id, payload.url, payload.kind, payload.mobile
        )
        if updated is None:
            raise HTTPException(status_code=404, detail="session not found")
        await db.commit()
    note_video_feeds_changed()

    if updated.room_id is not None:
        await state.broker.publish(
            updated.room_id,
            {
                "type": "video_feed",
                "video_feed_url": updated.video_feed_url,
                "video_feed_kind": updated.video_feed_kind,
                "video_feed_mobile": updated.video_feed_mobile,
            },
        )
    return _to_response(updated)