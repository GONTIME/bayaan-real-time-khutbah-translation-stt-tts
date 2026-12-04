"""Live ingest pipeline (§190 ASR live integration, §55 caption broadcast).

    audio frames -> VAD utterances -> ASR -> normalization -> rule detection
                 -> persist LiveSegment
                 -> translate per target language -> safety gate
                 -> broadcast caption event to room WebSocket clients

Phase 2: target text reaches phones (acceptance: live Arabic/target text).
Alignment and validator engines do not exist yet (Phase 4 §193), so those
safety signals are None (config-flagged off), never faked (§166/§167).
Unsafe output NEVER reaches clients: blocked/fallback captions become the
public fallback message (§134) and are audited (§98, §168).
"""

from __future__ import annotations

import asyncio
import collections
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError

from bayaan_server.config import Settings
from bayaan_server.db.repository import AuditLogRepository, LiveSegmentRepository
from bayaan_server.domain.enums import (
    AuditAction,
    ContentType,
    SafetyDecision,
    SessionStatus,
)
from bayaan_server.domain.models import ConfidenceBreakdown, LiveSegment
from bayaan_server.domain.safety import get_public_fallback_message, evaluate_safety
from bayaan_server.domain.tts import TtsCandidate, allow_tts
from bayaan_server.domain.validation import ValidationVerdict
from bayaan_server.logging_setup import get_logger
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.audio.format import PcmFormat, frame_iterator, pcm_rms
from bayaan_server.audio.vad import build_vad, merge_utterances
from bayaan_server.providers.errors import ProviderUnavailableError
from bayaan_server.providers.failover import call_budget
from bayaan_server.providers.interfaces import ASRProvider, TranslationProvider
from bayaan_server.pipeline.aligner import AlignmentCandidate, SermonAligner
from bayaan_server.pipeline.asr_quality import (
    ASR_PROVENANCE_DERIVED,
    ASR_PROVENANCE_PROVIDER,
    ASR_PROVENANCE_UNKNOWN,
    assess,
    assess_text,
)
from bayaan_server.pipeline.confidence import translation_confidence
from bayaan_server.pipeline.segmenter import ArabicDiscourseSegmenter
from bayaan_server.pipeline.reassembler import strip_duplicated_overlap, tail
from bayaan_server.pipeline.validators import Validator
from .classifier import RuleContentDetector
from .normalizer import ArabicNormalizerV1

logger = get_logger(__name__)

# Live-streaming backpressure: how many completed VAD utterances may wait in the
# consumer queue before the producer is allowed to stall. This decouples the
# ingest WebSocket receive loop (which must keep draining in real time) from the
# slow per-utterance pipeline (ASR + per-language translation + safety + TTS),
# while still bounding work (§149 bounded resources): at ~4 utterances the
# stream waits rather than growing without limit.
#
# Phase 1 (D-6): a full queue now COALESCES its oldest entry with the newest
# instead of dropping it (see ``_enqueue_utterance``), so this number bounds
# memory and lag without ever deleting speech. 8 gives a slow recognizer more
# headroom to catch up before merging starts.
_MAX_PENDING_UTTERANCES = 8


#: t66: the workbook for a line whose RECOGNITION has finished and whose translation is
#: still to come. The recogniser hands this to the translation queue and immediately
#: returns to the audio; nothing here is audio, so the queue can never shed voice.
@dataclass(slots=True)
class _LineJob:
    session_id: uuid.UUID
    sequence: int
    normalized: str
    content_type: object
    asr_confidence: float | None
    prepared_segment_id: uuid.UUID | None
    alignment_score: float | None
    asr_ran: bool
    provenance: str
    room_id: uuid.UUID | None
    caption_started: float
    raw_arabic: str = ""


class _CoalescingUtteranceQueue:
    """Bounded FIFO utterance queue that coalesces its two OLDEST items on
    overflow (preserving strict chronological order) and supports an explicit
    ``close()`` so stop/drain never hangs even when the queue is full."""

    def __init__(self, maxsize: int) -> None:
        self._maxsize = max(1, int(maxsize))
        self._items: collections.deque = collections.deque()
        self._closed = False
        self._not_empty = asyncio.Event()

    def qsize(self) -> int:
        return len(self._items)

    def full(self) -> bool:
        return len(self._items) >= self._maxsize

    def put_or_coalesce(self, utterance) -> tuple[bool, object | None]:
        """Append ``utterance``. When full, coalesce the two oldest entries in
        place at the head so strict chronological order is preserved."""
        if len(self._items) < self._maxsize:
            self._items.append(utterance)
            self._not_empty.set()
            return False, None
        if len(self._items) >= 2:
            oldest = self._items.popleft()
            next_oldest = self._items.popleft()
            merged = merge_utterances(oldest, next_oldest)
            self._items.appendleft(merged)
            self._items.append(utterance)
        else:
            oldest = self._items.popleft()
            merged = merge_utterances(oldest, utterance)
            self._items.appendleft(merged)
        self._not_empty.set()
        return True, merged

    def close(self) -> None:
        self._closed = True
        self._not_empty.set()

    async def get(self):
        """Return the next utterance, or ``None`` once closed and drained."""
        while not self._items:
            if self._closed:
                return None
            self._not_empty.clear()
            await self._not_empty.wait()
        item = self._items.popleft()
        if not self._items and not self._closed:
            self._not_empty.clear()
        return item


def _provider_concurrency_cap(provider_name: str) -> int:
    """D-4 (Phase 0): how many translations one provider can usefully run at once.

    Local generation on a single GPU serializes, so parallel calls inflate each
    other; cloud endpoints rate-limit per key. Mock/test providers are free.
    """
    name = (provider_name or "").lower()
    if not name or name == "mock":
        return 0  # no clamp
    if (
        "cloud" in name
        or "openai" in name
        or "gemini" in name
        or "anthropic" in name
        or "openrouter" in name
    ):
        return 8
    if "ollama" in name or "libre" in name or "whisper" in name:
        return 3
    return 0


def _auto_translation_concurrency(provider_name: str) -> int:
    """Default fan-out width when ``translation_concurrency == 0`` (auto)."""
    name = (provider_name or "").lower()
    if not name or name.startswith("mock"):
        return 1
    if (
        "cloud" in name
        or "openai" in name
        or "gemini" in name
        or "anthropic" in name
        or "openrouter" in name
    ):
        return 6
    if "ollama" in name or "libre" in name:
        return 2
    return 1
# BUG-LAT-2: minimum spacing between progressive caption snapshots. The FIRST
# language of a line is always sent immediately; later ones are coalesced into
# the next snapshot so a 12-language room cannot flood every phone with twelve
# frames per line.
_PARTIAL_MIN_INTERVAL_MS = 250.0


class IngestResult(BaseModel):
    session_id: uuid.UUID
    utterances: int
    segments: list[LiveSegment]
    audio_seconds: float


class LiveIngestService:
    def __init__(
        self,
        settings: Settings,
        asr: ASRProvider,
        translation: TranslationProvider,
        metrics: MetricsRegistry,
        tts_service=None,
        health=None,
        alerts=None,
        notifier=None,
    ) -> None:
        self._settings = settings
        self._asr = asr
        self._translation = translation
        self._metrics = metrics
        self._broker = None
        self._tts_service = tts_service
        # §57/§195: optional runtime health + alerts wired by the API layer.
        self._health = health
        self._alerts = alerts
        # ADR-0016: optional Telegram caption mirror. None/disabled = the live
        # path is untouched, so captions behave exactly as before.
        self._notifier = notifier
        # ADR-0017: the target languages of each session (per-room selection),
        # cached per session exactly like the room code below - a caption line
        # must never cost an extra DB read.
        self._session_languages: dict[uuid.UUID, list[str]] = {}
        self._fmt = PcmFormat(
            sample_rate=settings.audio.sample_rate,
            channels=settings.audio.channels,
        )
        self._normalizer = ArabicNormalizerV1()
        self._detector = RuleContentDetector(self._normalizer)
        self._segmenter = ArabicDiscourseSegmenter(settings.live_transcript)
        # Phase 4 engines (§193): aligner + validator. Pure logic, thresholds
        # from settings (§185). The scripture matcher is built per-session
        # against the approved scripture store (see _scripture_matcher).
        self._aligner = SermonAligner(settings.alignment)
        self._validator = Validator(settings.validation)
        # §76 approved-reference index cache: (store_version, monotonic, matcher).
        # Reloaded when a governance write bumps the store version or the
        # configured TTL expires (see _scripture_matcher).
        self._scripture_cache: tuple[int, float, object] | None = None
        # Guards the cache rebuild so concurrent per-language tasks cannot build
        # the (large) approved-scripture matcher twice or race the assignment.
        self._scripture_lock = asyncio.Lock()
        # §22 approved-glossary cache: (glossary_version, monotonic, terms).
        # Eliminates 12× per-line full-table glossary scans during fan-out.
        self._glossary_cache: tuple[int, float, list] | None = None
        self._glossary_lock = asyncio.Lock()
        # Immutable published-sermon segments cache (bounded, max 16 versions).
        self._prepared_segments_cache: dict[uuid.UUID, list] = {}
        self._previous_alignment_order: dict[uuid.UUID, int | None] = {}
        # D-1 (Phase 0): the tail words of the last CAP-CUT utterance per
        # session. The VAD repeats a little audio at a capped boundary, so the
        # next transcript starts with words we have already published; the
        # reassembler removes them. Dropped when the next utterance was not cut
        # and cleared with the session.
        self._reassembly_tail: dict[uuid.UUID, str] = {}
        # ADR-0016: room code per room for the mirror header. Resolved at most
        # once per session (never a DB read per caption line) and dropped with
        # the session below.
        self._room_codes: dict[uuid.UUID, str] = {}
        # Feature 1: room title per room for the same header (display only; the
        # code above is what every link and lookup uses). Cached identically so
        # an untitled room costs one lookup, never one per caption line.
        self._room_titles: dict[uuid.UUID, str | None] = {}
        # Maps session_id -> room_id so release_session() can evict room caches.
        self._session_rooms: dict[uuid.UUID, uuid.UUID] = {}
        # Monotonic per-session sequence high-water mark so rejected/unavailable
        # ASR captions never collide with the next persisted segment's sequence.
        self._session_next_seq: dict[uuid.UUID, int] = {}
        # §110 terminal-state guarantee: one stop event per session, set when the
        # session ends/fails so a running ingest stream stops promptly, plus the
        # set of async closers (e.g. the operator ingest WebSocket) that unblock
        # a stream waiting on network input.
        self._stream_stops: dict[uuid.UUID, asyncio.Event] = {}
        self._ended_sessions: dict[uuid.UUID, None] = {}
        self._stream_closers: dict[uuid.UUID, set] = {}
        # Operator text ingest (browser ASR + demo line) is serialized per
        # session in this process. A segment row is flushed before its
        # translation runs, but the transaction is not committed until after
        # translation; a second request would otherwise read the same
        # MAX(sequence) and collide even with the unique index. The database
        # constraint remains the multi-worker backstop.
        self._text_locks: dict[uuid.UUID, asyncio.Lock] = {}
        # Initialize audio-frame counter to 0.0 so WatchdogService distinguishes
        # an idle text/browser-speech session from a stalled audio pipeline.
        self._metrics.incr("bayaan_audio_frames_total", 0.0)

    def set_broker(self, broker) -> None:
        """Wired by the API layer at startup (§184 explicit wiring)."""
        self._broker = broker

    def release_session(self, session_id) -> None:
        """BUG-016: drop per-session alignment and room caches on session end."""
        self._previous_alignment_order.pop(session_id, None)
        # ADR-0016: room caches are keyed by room_id; evict via session->room map.
        room_id = self._session_rooms.pop(session_id, None)
        if room_id is not None:
            self._room_codes.pop(room_id, None)
            self._room_titles.pop(room_id, None)
        self._room_codes.pop(session_id, None)
        self._room_titles.pop(session_id, None)
        # ADR-0017: so is the session's target-language list.
        self._session_languages.pop(session_id, None)
        # The operator-text lock and sequence counter are per-session state too.
        self._text_locks.pop(session_id, None)
        self._session_next_seq.pop(session_id, None)
        # D-1: the last capped-cut transcript tail is per-session state too.
        self._reassembly_tail.pop(session_id, None)
        # Evict stop event to prevent unbounded growth across sessions.
        stop_ev = self._stream_stops.pop(session_id, None)
        if stop_ev is not None and stop_ev.is_set():
            self._ended_sessions[session_id] = None
            while len(self._ended_sessions) > 256:
                self._ended_sessions.pop(next(iter(self._ended_sessions)))

    async def _next_sequence(
        self, session_id: uuid.UUID, repo: LiveSegmentRepository
    ) -> int:
        """Return the next monotonic sequence per session, accounting for
        emitted fallback captions (ASR rejection/outage) that have no DB row.

        Does NOT advance the in-memory high-water mark until a segment or
        fallback caption is actually persisted/emitted (see
        ``_mark_sequence_emitted``), so an unexpected exception before output
        never burns a sequence number."""
        db_next = await repo.next_sequence(session_id)
        mem_next = self._session_next_seq.get(session_id, 0)
        return max(db_next, mem_next)

    def _mark_sequence_emitted(self, session_id: uuid.UUID, sequence: int) -> None:
        """Advance the monotonic sequence high-water mark after output is emitted."""
        prev = self._session_next_seq.get(session_id, 0)
        if sequence + 1 > prev:
            self._session_next_seq[session_id] = sequence + 1

    def _text_lock(self, session_id: uuid.UUID) -> asyncio.Lock:
        """Return this session's operator-text lock, creating it on demand."""
        lock = self._text_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._text_locks[session_id] = lock
        return lock

    # -- §110 stream lifecycle -------------------------------------------------

    def stream_stop_event(self, session_id: uuid.UUID) -> asyncio.Event:
        """The stop signal for one session's ingest stream (created on demand)."""
        event = self._stream_stops.get(session_id)
        if event is None:
            event = asyncio.Event()
            if session_id in self._ended_sessions:
                event.set()
            self._stream_stops[session_id] = event
        return event

    def is_stream_stopped(self, session_id: uuid.UUID) -> bool:
        if session_id in self._ended_sessions:
            return True
        event = self._stream_stops.get(session_id)
        return event is not None and event.is_set()

    def register_stream_closer(self, session_id: uuid.UUID, closer) -> None:
        """Register an async callable that unblocks a stream on session end.

        The operator ingest WebSocket parks on ``receive()``; setting a flag is
        not enough, so the route registers a closer that closes the socket. The
        registry is per session and cleared by :meth:`close_session`.
        """
        self._stream_closers.setdefault(session_id, set()).add(closer)

    def unregister_stream_closer(self, session_id: uuid.UUID, closer) -> None:
        closers = self._stream_closers.get(session_id)
        if not closers:
            return
        closers.discard(closer)
        if not closers:
            self._stream_closers.pop(session_id, None)

    async def close_session(self, session_id: uuid.UUID, timeout: float = 5.0) -> None:
        """Stop every producer for a terminal session and drop its caches.

        Called by the lifecycle route AFTER the terminal status is committed, so
        a stream that is mid-translation sees the terminal row on its next
        status check and never broadcasts. Setting the stop event and closing
        the ingest socket makes even an idle (blocked-on-receive) stream exit.
        """
        self.stream_stop_event(session_id).set()
        closers = list(self._stream_closers.pop(session_id, ()))
        for closer in closers:
            try:
                await asyncio.wait_for(closer(), timeout)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a close failure must not mask END
                logger.debug(
                    "stream closer failed during session close",
                    extra={"event": "stream_close_error"},
                )
        self.release_session(session_id)

    async def _session_is_live(self, session_id, db) -> bool:
        """True only while the session row is still LIVE (§110)."""
        from bayaan_server.db.repository import LiveSessionRepository

        row = await LiveSessionRepository(db).get(session_id)
        return row is not None and row.status is SessionStatus.LIVE

    def _utterance_is_near_silent(self, pcm: bytes) -> bool:
        """t66: is this VAD utterance below the VAD's OWN speech threshold?

        The energy VAD already refuses most non-speech, but a sub-threshold chunk can
        still slip through at an utterance boundary (e.g. flush() on ambient noise) —
        and a recogniser asked to transcribe sub-threshold audio is exactly what produces
        the "but." class of hallucination (a confident answer to silence). The threshold
        is ``vad.rms_speech_threshold``, the same value the VAD uses to call a frame speech.

        We inspect 20ms frames: if ANY frame in the utterance reached the speech threshold,
        it contains real speech energy and must not be discarded. An utterance is only
        skipped if NO frame in the entire clip reached this threshold.
        """
        threshold = float(self._settings.vad.rms_speech_threshold)
        if not pcm or threshold <= 0:
            return False
        frame_bytes = self._fmt.frame_bytes
        for offset in range(0, len(pcm) - frame_bytes + 1, frame_bytes):
            if pcm_rms(pcm[offset : offset + frame_bytes]) >= threshold:
                return False
        return True

    def _enqueue_utterance(
        self, pending, utterance, session_id: uuid.UUID
    ) -> None:
        """Hand one utterance to the consumer WITHOUT losing any audio.

        Phase 1 (D-6): the queue COALESCES instead of dropping. When full, the
        two oldest pending utterances are merged in-place at the head of the
        queue so strict chronological order is preserved and every audio frame
        still reaches a recognizer.
        """
        if isinstance(pending, _CoalescingUtteranceQueue):
            coalesced, merged = pending.put_or_coalesce(utterance)
            if coalesced and merged is not None:
                self._metrics.incr("bayaan_ingest_utterances_coalesced_total")
                self._metrics.observe(
                    "bayaan_ingest_coalesced_duration_ms", merged.duration_ms
                )
                logger.warning(
                    "coalescing queued utterances: recognizer is behind real time",
                    extra={
                        "event": "ingest_utterance_coalesced",
                        "data": {
                            "session_id": str(session_id),
                            "merged_ms": merged.duration_ms,
                        },
                    },
                )
            return

        # Plain asyncio.Queue compatibility path (unit tests).
        try:
            pending.put_nowait(utterance)
            return
        except asyncio.QueueFull:
            pass
        # Drain queued items so merging the two OLDEST preserves strict
        # chronological order even when maxsize > 2.
        buffered: list = []
        while True:
            try:
                buffered.append(pending.get_nowait())
                pending.task_done()
            except asyncio.QueueEmpty:
                break
        if not buffered:
            try:
                pending.put_nowait(utterance)
            except asyncio.QueueFull:
                pass
            return
        if len(buffered) >= 2:
            merged = merge_utterances(buffered[0], buffered[1])
            requeue = [merged, *buffered[2:], utterance]
        else:
            merged = merge_utterances(buffered[0], utterance)
            requeue = [merged]
        self._metrics.incr("bayaan_ingest_utterances_coalesced_total")
        self._metrics.observe(
            "bayaan_ingest_coalesced_duration_ms", merged.duration_ms
        )
        logger.warning(
            "coalescing queued utterances: recognizer is behind real time",
            extra={
                "event": "ingest_utterance_coalesced",
                "data": {
                    "session_id": str(session_id),
                    "merged_ms": merged.duration_ms,
                },
            },
        )
        for item in requeue:
            try:
                pending.put_nowait(item)
            except asyncio.QueueFull:
                self._metrics.incr("bayaan_ingest_utterances_dropped_total")
                logger.error(
                    "dropped an utterance after coalescing: queue still full",
                    extra={
                        "event": "ingest_utterance_dropped",
                        "data": {"session_id": str(session_id)},
                    },
                )

    def _enqueue_line(
        self, lines: asyncio.Queue, job: _LineJob | None, session_id: uuid.UUID
    ) -> None:
        """Bound the translation backlog the same way audio does (§149, ADR-0027 Gap-2).

        A full queue sheds the OLDEST pending line (already a durable DB row, so no
        speech is lost — only a caption is delayed/dropped) instead of blocking the
        recognizer or raising QueueFull into _drain.
        """
        try:
            lines.put_nowait(job)
            return
        except asyncio.QueueFull:
            pass
        # Full: shed the oldest pending translation and enqueue the new one.
        try:
            lines.get_nowait()
            lines.task_done()
        except asyncio.QueueEmpty:
            pass
        try:
            lines.put_nowait(job)
        except asyncio.QueueFull:
            pass
        self._metrics.incr("bayaan_translation_queue_overflow_total")
        logger.warning(
            "translation queue full; oldest line dropped (translator behind recognizer)",
            extra={
                "event": "translation_queue_overflow",
                "data": {"session_id": str(session_id)},
            },
        )

    async def ingest_pcm(
        self, session_id: uuid.UUID, session_factory, pcm: bytes
    ) -> IngestResult:
        vad = build_vad(self._settings.vad, self._fmt)
        segments: list[LiveSegment] = []
        room_id: uuid.UUID | None = None
        sermon_version_id: uuid.UUID | None = None

        async with session_factory() as db:
            from bayaan_server.db.repository import LiveSessionRepository

            session_row = await LiveSessionRepository(db).get(session_id)
            room_id = session_row.room_id if session_row else None
            if room_id is not None:
                self._session_rooms[session_id] = room_id
            sermon_version_id = (
                session_row.sermon_version_id if session_row else None
            )

            repo = LiveSegmentRepository(db)

            for frame in frame_iterator(pcm, self._fmt):
                utterance = vad.feed(frame)
                # WATCHDOG CONTRACT (t63/t66 + H4): advance expected-work signal
                # only on speech-active frames so an open silent mic during a
                # khutbah pause does not false-trip the watchdog.
                if (
                    utterance is not None
                    or getattr(vad, "last_frame_is_speech", True)
                    or getattr(vad, "in_speech", False)
                ):
                    self._metrics.incr("bayaan_audio_frames_total")
                if utterance is not None:
                    sequence = await self._next_sequence(session_id, repo)
                    try:
                        segment = await self._process_utterance(
                            session_id, sequence, repo, db, utterance.pcm, room_id,
                            sermon_version_id, session_factory=session_factory,
                            truncated=utterance.truncated,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - ADR-0027: one utterance must not stop the stream
                        self._metrics.incr("bayaan_utterance_failures_total")
                        logger.error(
                            "utterance pipeline failed in WAV ingest; stream continues",
                            extra={
                                "event": "utterance_failed",
                                "data": {"session_id": str(session_id), "error": str(exc)[:300]},
                            },
                        )
                        segment = None
                    if segment is not None:
                        segments.append(segment)

            trailing = vad.flush()
            if trailing is not None:
                sequence = await self._next_sequence(session_id, repo)
                try:
                    segment = await self._process_utterance(
                        session_id, sequence, repo, db, trailing.pcm, room_id,
                        sermon_version_id, session_factory=session_factory,
                        truncated=trailing.truncated,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - ADR-0027: one utterance must not stop the stream
                    self._metrics.incr("bayaan_utterance_failures_total")
                    logger.error(
                        "trailing utterance pipeline failed in WAV ingest; stream continues",
                        extra={
                            "event": "utterance_failed",
                            "data": {"session_id": str(session_id), "error": str(exc)[:300]},
                        },
                    )
                    segment = None
                if segment is not None:
                    segments.append(segment)

            await db.commit()

        audio_seconds = self._fmt.duration_ms(len(pcm)) / 1000
        self._metrics.incr("bayaan_ingest_audio_seconds_total", audio_seconds)
        self._metrics.incr("bayaan_vad_utterances_total", len(segments))
        logger.info(
            "ingest complete",
            extra={
                "event": "ingest_complete",
                "data": {
                    "session_id": str(session_id),
                    "utterances": len(segments),
                    "audio_seconds": audio_seconds,
                },
            },
        )
        return IngestResult(
            session_id=session_id,
            utterances=len(segments),
            segments=segments,
            audio_seconds=audio_seconds,
        )

    async def ingest_stream_frames(
        self, session_id: uuid.UUID, session_factory, frames
    ) -> None:
        """Stream live PCM frames through the full pipeline (ADR-0014 PC input).

        ``frames`` is an async iterator of fixed-size int16 PCM frames in the
        configured format (20 ms mono @ 16 kHz). Both PC-input paths funnel
        through here - server-side ``DeviceAudioSource`` capture and the
        operator browser ingest WebSocket - so there is NEVER a second, weaker
        path (§0 rule 5): each VAD utterance runs the identical
        VAD -> ASR -> normalize -> §78 route -> §77 align -> persist -> §79
        validate -> §95 gate -> broadcast -> §80 TTS chain as a WAV upload.

        One persistent EnergyVAD gives clean utterance boundaries across the
        whole live stream. Each utterance is processed in its own short DB
        session (never one long-lived session across a khutbah - §149 bounded
        resources), so a failed/flushed utterance never blocks the next.

        Frame receipt and utterance processing are DECOUPLED by a small bounded
        queue: the caller pulls ``frames`` (and therefore the live WebSocket is
        drained) in real time while a previous utterance is still inside
        ASR/translation. Before this, the whole receive loop paused for the
        duration of translation and voice spoken during that window was lost
        (§216 voice-to-text gap). Utterances stay strictly sequential so
        ``next_sequence`` ordering and the BUG-018 race retry are preserved.
        """
        vad = build_vad(self._settings.vad, self._fmt)
        audio_bytes = 0

        # t66: text lines awaiting translation. Text is tiny (a sentence) and is the only
        # thing that may wait here — audio never does. Bounded (same cap as the audio
        # queue) so a slow translation provider cannot grow memory without limit (§149).
        # A full queue sheds the OLDEST pending line (already a durable DB row) instead
        # of blocking the recognizer or dropping the newest speech (Gap-2 fix, ADR-0027).
        lines: asyncio.Queue = asyncio.Queue(maxsize=_MAX_PENDING_UTTERANCES)
        recognised = [0]
        published = [0]
        publish_failures = [0]

        async def _drain(utterance) -> None:
            if utterance is None:
                return
            # §110 terminal-state guarantee: never process an utterance after the
            # session has ended/failed, even if it was already queued.
            if self.is_stream_stopped(session_id):
                return
            async with session_factory() as db:
                from bayaan_server.db.repository import (
                    LiveSegmentRepository,
                    LiveSessionRepository,
                )

                session_row = await LiveSessionRepository(db).get(session_id)
                if session_row is None or session_row.status is not SessionStatus.LIVE:
                    return
                if session_row.room_id is not None:
                    self._session_rooms[session_id] = session_row.room_id
                repo = LiveSegmentRepository(db)
                sequence = await self._next_sequence(session_id, repo)
                segment = await self._process_utterance(
                    session_id, sequence, repo, db, utterance.pcm,
                    session_row.room_id, session_row.sermon_version_id,
                    session_factory=session_factory,
                    truncated=utterance.truncated,
                    # t66: hand the TEXT off; the audio path must not wait for MT.
                    defer_publish=lambda job: self._enqueue_line(lines, job, session_id),
                )
                await db.commit()
            if segment is not None:
                self._metrics.incr("bayaan_vad_utterances_total")

        async def _consumer() -> None:
            while True:
                item = await pending.get()
                if item is None:  # queue closed and drained
                    return
                try:
                    if not self._utterance_is_near_silent(item.pcm):
                        # ADR-0027: ONE utterance's failure must never end the
                        # stream. This used to be a bare ``await _drain(item)``,
                        # so an unexpected error inside a provider adapter (not a
                        # ProviderOutageError, which failover handles) propagated
                        # out of this task, the consumer died, and the frame loop
                        # blocked on a full queue for the rest of the khutbah -
                        # one bad ASR option and every later line was lost with no
                        # visible cause. Count it, log it, keep listening.
                        try:
                            await _drain(item)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:  # noqa: BLE001 - keep the stream alive
                            self._metrics.incr("bayaan_utterance_failures_total")
                            logger.error(
                                "utterance pipeline failed; stream continues",
                                extra={
                                    "event": "utterance_failed",
                                    "data": {
                                        "session_id": str(session_id),
                                        "utterance_ms": item.duration_ms,
                                        "error": str(exc)[:300],
                                    },
                                },
                            )
                    else:
                        # t66: do not spend a recogniser call on sub-threshold audio.
                        self._metrics.incr("bayaan_asr_silence_skips_total")
                        logger.info(
                            "skipped a near-silent utterance before ASR",
                            extra={
                                "event": "ingest_utterance_silent",
                                "data": {
                                    "session_id": str(session_id),
                                    "utterance_ms": item.duration_ms,
                                    "threshold": self._settings.vad.rms_speech_threshold,
                                },
                            },
                        )
                finally:
                    recognised[0] += 1
                    depth = lines.qsize()
                    self._metrics.set_gauge("bayaan_translation_queue_depth", float(depth))
                    if depth >= _MAX_PENDING_UTTERANCES:
                        self._metrics.incr("bayaan_translation_queue_high_water_total")

        async def _translator() -> None:
            """t66: publish deferred lines in order, at MT's own pace."""
            while True:
                job = await lines.get()
                try:
                    if job is None:  # end-of-stream sentinel
                        return
                    try:
                        await self._publish_line(job, session_factory)
                        published[0] += 1
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - one line must not stop the rest
                        # t66 terminal guarantee: a translation failure on one line is
                        # logged and counted, and the recogniser plus every other line
                        # continue — the segment row is already durable.
                        publish_failures[0] += 1
                        self._metrics.incr("bayaan_line_publish_failures_total")
                        logger.error(
                            "deferred line publication failed",
                            extra={
                                "event": "line_publish_failed",
                                "data": {
                                    "session_id": str(session_id),
                                    "sequence": job.sequence,
                                    "error": str(exc)[:300],
                                },
                            },
                        )
                finally:
                    lines.task_done()

        pending = _CoalescingUtteranceQueue(maxsize=_MAX_PENDING_UTTERANCES)
        consumer = asyncio.create_task(_consumer())
        translator = asyncio.create_task(_translator())
        try:
            async for frame in frames:
                if self.is_stream_stopped(session_id):
                    # Session ended/failed: stop receiving and discard the rest.
                    break
                audio_bytes += len(frame)
                utterance = vad.feed(frame)
                # WATCHDOG CONTRACT (t63/t66 + H4): count speech-active frames
                # (never silent open-mic background noise) so real hangs still
                # trip while khutbah pauses stay idle and warm.
                if (
                    utterance is not None
                    or getattr(vad, "last_frame_is_speech", True)
                    or getattr(vad, "in_speech", False)
                ):
                    self._metrics.incr("bayaan_audio_frames_total")
                if utterance is not None:
                    # BUG-ASR-1: NEVER block the frame reader on the translator.
                    # Coalesce the two oldest queued utterances in chronological
                    # order when the queue is full.
                    self._enqueue_utterance(pending, utterance, session_id)
                    # Re-raise a consumer failure so the stream stops loudly
                    # instead of running against a dead pipeline.
                    if consumer.done():
                        await consumer
            if not self.is_stream_stopped(session_id):
                # Flush the in-progress utterance at end of stream (§190 continuity).
                trailing = vad.flush()
                if trailing is not None:
                    self._enqueue_utterance(pending, trailing, session_id)
                # Explicit close unblocks the consumer even if the queue is full.
                pending.close()
                # Bounded drain: a full queue of 12-language lines could otherwise
                # hold this route (and the operator's Stop button) for a minute.
                # BUG-ASR-2: the cap keeps Stop/END responsive; the segments are
                # already committed, and anything cut here is stale speech.
                drain_s = self._settings.live_transcript.stop_drain_timeout_ms / 1000.0
                try:
                    await asyncio.wait_for(consumer, timeout=drain_s)
                    # t66: recognition is done; let the translation worker finish the
                    # lines it already holds, then stop. Same budget, because Stop is
                    # the operator's promise, not the pipeline's convenience.
                    self._enqueue_line(lines, None, session_id)
                    await asyncio.wait_for(translator, timeout=drain_s)
                    logger.info(
                        "stream ingest drained",
                        extra={
                            "event": "ingest_drained",
                            "data": {
                                "session_id": str(session_id),
                                "recognised": recognised[0],
                                "published": published[0],
                                "publish_failures": publish_failures[0],
                            },
                        },
                    )
                except asyncio.TimeoutError:
                    self._metrics.incr("bayaan_ingest_stop_drain_timeout_total")
                    logger.warning(
                        "ingest stop drain timed out; dropping stale utterances",
                        extra={
                            "event": "ingest_drain_timeout",
                            "data": {"session_id": str(session_id)},
                        },
                    )
        finally:
            for task in (consumer, translator):
                if not task.done():
                    # Abrupt disconnect: stop processing queued work so this route
                    # returns promptly (§149 bounded resources). If a worker was
                    # mid-call, cancellation rolls back its DB session via the async
                    # context manager.
                    task.cancel()
            for task in (consumer, translator):
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            audio_seconds = self._fmt.duration_ms(audio_bytes) / 1000
            self._metrics.incr(
                "bayaan_ingest_audio_seconds_total", audio_seconds
            )
            logger.info(
                "stream ingest complete",
                extra={
                    "event": "stream_ingest_complete",
                    "data": {
                        "session_id": str(session_id),
                        "audio_seconds": audio_seconds,
                    },
                },
            )

    async def _scripture_matcher(self, db):
        """Build a §76 matcher over the APPROVED scripture store (§42, §206).

        Only approved verses are loaded: unapproved verses are never reachable
        live (§78, §0 rule 8). Empty store => every Quran hit is UNKNOWN and
        blocks (the safe default).

        The store is read once per ``scripture.index_ttl_seconds`` instead of
        once per line per language: loading 6,236 verses from SQLite measured
        ~50 ms, so a 12-language room paid ~600 ms per line of pure overhead.
        A governance write (approve/upsert) bumps the store version and the
        cache is rebuilt on the next line, so approval is visible immediately.
        """
        from bayaan_server.db.repository import ScriptureRepository
        from bayaan_server.sermon.scripture import ScriptureMatcher, store_version

        version = store_version()
        ttl = self._settings.scripture.index_ttl_seconds

        def _fresh() -> object | None:
            cached = self._scripture_cache
            if cached is not None and cached[0] == version and (
                ttl <= 0.0 or (time.monotonic() - cached[1]) < ttl
            ):
                return cached[2]
            return None

        hit = _fresh()
        if hit is not None:
            return hit

        # Concurrent per-language tasks share one matcher; build it once.
        async with self._scripture_lock:
            hit = _fresh()
            if hit is not None:
                return hit
            quran = await ScriptureRepository(db).list_approved("QURAN")
            hadith = await ScriptureRepository(db).list_approved("HADITH")
            matcher = ScriptureMatcher(self._settings.scripture, quran + hadith)
            self._scripture_cache = (version, time.monotonic(), matcher)
            return matcher

    async def _approved_glossary_terms(self, db) -> list:
        """Cached approved glossary terms (§22). Rebuilt on governance write
        (``note_glossary_changed()``) or after 30 s TTL."""
        from bayaan_server.db.repository import GlossaryRepository, glossary_version

        version = glossary_version()
        ttl = 30.0

        def _fresh() -> list | None:
            cached = self._glossary_cache
            if cached is not None and cached[0] == version and (time.monotonic() - cached[1]) < ttl:
                return cached[2]
            return None

        hit = _fresh()
        if hit is not None:
            return hit

        async with self._glossary_lock:
            hit = _fresh()
            if hit is not None:
                return hit
            terms = await GlossaryRepository(db).list_terms(approved_only=True)
            self._glossary_cache = (version, time.monotonic(), terms)
            return terms

    async def _prepared_segments(self, sermon_version_id: uuid.UUID, db) -> list:
        """Cached prepared-sermon segments for a published (immutable §41) version."""
        cached = self._prepared_segments_cache.get(sermon_version_id)
        if cached is not None:
            return cached
        from bayaan_server.db.repository import SermonRepository

        segments = await SermonRepository(db).list_segments(sermon_version_id)
        if segments:
            self._prepared_segments_cache[sermon_version_id] = segments
            while len(self._prepared_segments_cache) > 16:
                self._prepared_segments_cache.pop(next(iter(self._prepared_segments_cache)))
        return segments

    def _general_scripture_decision_from_match(self, match, partial, lang: str):
        """Pure per-language §206 decision from a pre-computed scripture match."""
        from bayaan_server.pipeline.translation_router import RoutingDecision

        settings = self._settings.scripture
        if match is not None and match.verified and match.reference is not None:
            approved = match.approved_translation(lang)
            if approved:
                return RoutingDecision(
                    text=approved,
                    blocked=False,
                    content_type=ContentType.QURAN,
                    route=f"scripture_auto_{match.level.value.lower()}",
                    approved_reference=match.reference.key,
                    verification_level=match.level.value,
                )
            return RoutingDecision(
                text="", blocked=True, content_type=ContentType.QURAN,
                route="quran_blocked_language_without_reference",
                approved_reference=match.reference.key,
                verification_level=match.level.value,
                metadata={"reason": "scripture_unverified"},
            )

        if partial is not None and partial.reference is not None:
            if partial.direction == "fragment" and settings.partial_show_containing_reference:
                containing = (partial.reference.translations or {}).get(lang)
                if containing:
                    return RoutingDecision(
                        text=containing, blocked=False, content_type=ContentType.QURAN,
                        route="scripture_partial_containing_reference",
                        approved_reference=partial.reference.key,
                        verification_level=partial.level.value,
                    )
            reason = (
                "quran_partial_unverified"
                if partial.direction == "fragment"
                else "quran_quoted_ayah_unverified"
            )
            return RoutingDecision(
                text="", blocked=True, content_type=ContentType.QURAN,
                route=reason,
                approved_reference=partial.reference.key,
                verification_level=partial.level.value,
                metadata={"reason": reason},
            )
        return None

    async def _general_scripture_decision(self, arabic, lang, db):
        """§206: verify a GENERAL/DUA line against the approved store."""
        matcher = await self._scripture_matcher(db)
        if matcher.store_size == 0:
            return None
        match = matcher.detect(arabic)
        partial = (
            match
            if match.partial
            else (None if match.verified else matcher.detect_partial(arabic))
        )
        return self._general_scripture_decision_from_match(match, partial, lang)

    async def _alignment_confidence(
        self, session_id, normalized, sermon_version_id, db, current_index
    ) -> tuple[float | None, str | None]:
        """§77 align live text against the prepared version's local window.

        Returns (alignment_confidence, confirmed_segment_id). With no prepared
        version, alignment disabled, or no candidates, alignment is genuinely
        ABSENT: None (§166 absent != zero), so the §167 composite excludes it
        rather than treating "no sermon" as "zero alignment". A real (possibly
        low) score is returned only when alignment actually ran."""
        if sermon_version_id is None or not self._settings.alignment.enabled:
            return None, None

        segments = await self._prepared_segments(sermon_version_id, db)
        if not segments:
            return None, None
        candidates = [
            AlignmentCandidate(
                id=str(s.id), normalized_arabic=s.normalized_arabic, order=s.segment_order
            )
            for s in segments
        ]
        previous = self._previous_alignment_order.get(session_id)
        result = self._aligner.align(normalized, current_index, candidates, previous)

        decision = result.decision.value
        if decision == "CONFIRMED" and result.segment_id is not None:
            self._previous_alignment_order[session_id] = self._order_of(
                candidates, result.segment_id
            )
            self._metrics.incr("bayaan_alignment_confirmed_total")
            return result.score, result.segment_id
        if decision == "WAIT":
            self._metrics.incr("bayaan_alignment_wait_total")
        else:
            self._metrics.incr("bayaan_alignment_fallback_total")
        return result.score, None

    @staticmethod
    def _order_of(candidates: list[AlignmentCandidate], segment_id: str) -> int:
        for candidate in candidates:
            if candidate.id == segment_id:
                return candidate.order
        return 0

    async def _process_utterance(self, session_id, sequence, repo, db, pcm,
                                 room_id=None, sermon_version_id=None,
                                 session_factory=None, truncated: bool = False,
                                 defer_publish=None):
        self._metrics.incr("bayaan_asr_calls_total")
        start = time.perf_counter()
        try:
            asr_result = await self._asr.transcribe(
                pcm, self._settings.languages.source_language
            )
        except ProviderUnavailableError as exc:
            # §195/§87 SAFE_UNAVAILABLE: every ASR provider failed. §58/§178:
            # the original audio service continues; public clients see the
            # §134 fallback and the pipeline stays alive for the next frame.
            await self._asr_unavailable(
                session_id, sequence, db, room_id, exc
            )
            return None
        self._metrics.observe(
            "bayaan_asr_latency_ms", (time.perf_counter() - start) * 1000
        )
        self._heartbeat("asr")

        # Phase 1 (D-6): provider-agnostic ASR quality. Every provider can
        # hallucinate on non-speech or loop; every provider is judged the same
        # way here, before the text reaches the safety pipeline. A rejected
        # transcript is published as the §134 fallback (never as a caption) and
        # is NOT treated as an ASR outage.
        duration_ms = self._fmt.duration_ms(len(pcm))
        active_prompt = (
            self._settings.providers.openrouter_asr_prompt
            or self._settings.providers.whisper_prompt
            or self._settings.providers.whisper_local_prompt
            or None
        )
        quality = assess(
            asr_result.text,
            duration_ms=duration_ms,
            settings=self._settings.asr_quality,
            provider_confidence=asr_result.confidence,
            avg_logprob=getattr(asr_result, "avg_logprob", None),
            no_speech_prob=getattr(asr_result, "no_speech_prob", None),
            compression_ratio=getattr(asr_result, "compression_ratio", None),
            prompt=active_prompt,
        )
        if not quality.usable:
            await self._asr_rejected(
                session_id, sequence, db, room_id, quality.reason or "unknown",
                quality.confidence,
            )
            return None
        self._metrics.observe(
            "bayaan_asr_quality_confidence",
            quality.confidence if quality.confidence is not None else 0.0,
        )

        # D-1 (Phase 0): a capped cut repeats a little audio, so this transcript
        # can start with words the previous caption already showed. Remove them
        # before the line enters the safety pipeline. A chunk that was entirely
        # repetition publishes nothing (an empty caption is worse than none).
        arabic = quality.text
        previous_tail = self._reassembly_tail.pop(session_id, None)
        if previous_tail:
            deduped = strip_duplicated_overlap(previous_tail, arabic)
            if deduped != arabic:
                self._metrics.incr("bayaan_reassembly_dedup_total")
            arabic = deduped
            if not arabic.strip():
                self._metrics.incr("bayaan_reassembly_empty_total")
                return None
        if truncated:
            self._reassembly_tail[session_id] = tail(arabic)

        # Shared post-ASR path (also used by the operator "Send a test line").
        # R5: state where this line's score came from, so persistence can
        # distinguish a measurement from an absence (AC-R5-3).
        if asr_result.confidence is not None:
            provenance = ASR_PROVENANCE_PROVIDER
        elif quality.confidence is not None:
            provenance = ASR_PROVENANCE_DERIVED
        else:
            provenance = ASR_PROVENANCE_UNKNOWN
        return await self._emit_transcript(
            session_id, sequence, repo, db, arabic,
            quality.confidence, room_id=room_id,
            sermon_version_id=sermon_version_id,
            session_factory=session_factory,
            asr_ran=True,
            provenance=provenance,
            # t66: the caller decides whether publication happens here (operator text
            # lines) or on the translation worker (audio lines).
            defer_publish=defer_publish,
        )

    async def _emit_transcript(self, session_id, sequence, repo, db, arabic,
                               asr_confidence: float | None, room_id=None,
                               sermon_version_id=None,
                               client_utterance_id=None,
                               session_factory=None, asr_ran: bool = True,
                               provenance: str = ASR_PROVENANCE_UNKNOWN,
                               defer_publish=None):
        """Shared path from a transcript to a broadcast caption (§190/§55).

        normalize -> §78 router (prepared/scripture) -> §77 align -> persist
        LiveSegment -> §79 validate -> §95/§167 gate -> broadcast caption ->
        §80 TTS enqueue. Both the audio ingest path (``_process_utterance``) and
        the operator "Send a test line" path (``ingest_text``) run through THIS,
        so a demo line and a real utterance go through the identical safety and
        translation machinery - there is no second, weaker path (§0 rule 5).
        """
        normalized = self._normalizer.normalize(arabic)
        if not normalized:
            self._metrics.incr("bayaan_empty_transcripts_total")
            return None
        caption_started = time.perf_counter()

        # §78 router: exact normalized match against the PUBLISHED prepared
        # version links the segment; the approved draft (per language) wins
        # over live MT in _caption_for_language.
        prepared_segment_id = None
        if sermon_version_id is not None:
            from bayaan_server.db.repository import SermonRepository
            from bayaan_server.sermon.retrieval import PreparedRetrieval

            hit = await PreparedRetrieval(SermonRepository(db)).find_segment(
                arabic, sermon_version_id
            )
            if hit is not None:
                prepared_segment_id = hit.id
                self._metrics.incr("bayaan_prepared_match_total")

        # §77 alignment: a distinct confidence signal, never the ASR score.
        alignment_score, aligned_id = await self._alignment_confidence(
            session_id, normalized, sermon_version_id, db, sequence
        )
        # A confirmed fuzzy alignment can link a segment the exact match missed.
        if prepared_segment_id is None and aligned_id is not None:
            import uuid as _uuid

            prepared_segment_id = _uuid.UUID(aligned_id)

        content_type = self._detector.detect(normalized)
        segment = LiveSegment(
            session_id=session_id,
            sequence=sequence,
            raw_arabic=arabic,
            normalized_arabic=normalized,
            content_type=content_type,
            source_segment_id=prepared_segment_id,
            # Browser-ASR idempotency key (None for audio-ingested rows).
            client_utterance_id=client_utterance_id,
            # BUG-013: DB column is non-null; persist 0.0 as the absent
            # sentinel while the safety composite receives None (excluded).
            asr_confidence=asr_confidence if asr_confidence is not None else 0.0,
            # Persisted as 0.0 when alignment did not run (absent); the DB
            # column is non-null. The §167 composite uses the None form below
            # so absent alignment is excluded, not counted as zero (§166).
            alignment_confidence=alignment_score or 0.0,
        )
        # BUG-018: concurrent ingests can race next_sequence; the UNIQUE
        # constraint rejects the loser — retry once with a fresh sequence.
        # Only an IntegrityError is retried: a locked/busy database is a
        # transient operational failure that the API reports as 503.
        try:
            await repo.create(segment)
        except IntegrityError:
            await db.rollback()
            if client_utterance_id is not None:
                # A retried/concurrent transcript POST already stored this
                # utterance: return the existing segment WITHOUT re-broadcasting.
                existing = await repo.get_by_client_id(
                    session_id, client_utterance_id
                )
                if existing is not None:
                    return existing
            sequence = await repo.next_sequence(session_id)
            segment.sequence = sequence
            await repo.create(segment)

        # BUG-LAT-1: commit the segment BEFORE any translation. A caption line
        # cost 12 sequential MT calls (7-27 s measured on this deployment), and
        # the insert used to stay uncommitted for that whole window - holding
        # SQLite's single writer, so END, a /transcript retry or any other write
        # waited (or failed with "database is locked"). The row is durable now;
        # one short second transaction persists the post-gate captions below.
        await db.commit()
        self._mark_sequence_emitted(session_id, segment.sequence)

        # t66: the RECOGNITION half ends here. The segment is durable, its sequence is
        # allocated, and everything the translation half needs is in the job — so the
        # audio path can return to the frames immediately instead of waiting 1-2 s per
        # language. The caller's translation worker publishes from this job, in order.
        if defer_publish is not None:
            defer_publish(
                _LineJob(
                    session_id=session_id,
                    sequence=sequence,
                    normalized=normalized,
                    content_type=content_type,
                    asr_confidence=asr_confidence,
                    prepared_segment_id=prepared_segment_id,
                    alignment_score=alignment_score,
                    asr_ran=asr_ran,
                    provenance=provenance,
                    room_id=room_id,
                    caption_started=caption_started,
                    raw_arabic=arabic,
                )
            )
            return segment

        # t66: publication now lives in `_broadcast_line`, so the same code serves the
        # immediate path (operator text lines) and the deferred path (audio lines, where
        # the recogniser must not wait for MT).
        await self._broadcast_line(
            db,
            _LineJob(
                session_id=session_id,
                sequence=sequence,
                normalized=normalized,
                content_type=content_type,
                asr_confidence=asr_confidence,
                prepared_segment_id=prepared_segment_id,
                alignment_score=alignment_score,
                asr_ran=asr_ran,
                provenance=provenance,
                room_id=room_id,
                caption_started=caption_started,
                raw_arabic=arabic,
            ),
            session_factory=session_factory,
        )
        return segment
    async def _publish_line(self, job: _LineJob, session_factory) -> None:
        """Publish ONE deferred line: validate -> gate -> caption -> TTS (t66).

        Runs on the translation worker, in the order the recogniser produced the lines
        (a single worker, FIFO), so published sequences are monotonic even though ASR and
        MT now run at completely different rates. §110 is re-checked here as well: a line
        whose session ended while it waited is never broadcast.
        """
        async with session_factory() as db:
            if not await self._session_is_live(job.session_id, db):
                self._metrics.incr("bayaan_captions_after_terminal_dropped_total")
                return
            await self._broadcast_line(db, job, session_factory=session_factory)

    async def _broadcast_line(self, db, job: _LineJob, session_factory=None) -> None:
        """The post-gate publication half of `_emit_transcript`, extracted for t66.

        Identical behaviour to the inline block it came from: §110 terminal re-check,
        partial-then-final caption events, durable caption-target export, Telegram mirror
        and the TTS hand-off. It now runs from the translation worker, so the audio path
        never waits for any of it.
        """
        session_id = job.session_id
        sequence = job.sequence
        normalized = job.normalized
        display_arabic = job.raw_arabic or normalized
        content_type = job.content_type
        asr_confidence = job.asr_confidence
        prepared_segment_id = job.prepared_segment_id
        alignment_score = job.alignment_score
        asr_ran = job.asr_ran
        provenance = job.provenance
        room_id = job.room_id
        caption_started = job.caption_started
        if room_id is None or self._broker is None:
            # Nothing to publish (headless test / no room): the line still finished, so
            # the latency observation below runs exactly as the inline block did.
            self._metrics.observe(
                "bayaan_caption_latency_ms",
                (time.perf_counter() - caption_started) * 1000.0,
            )
            return
        self._session_rooms[session_id] = room_id
        event_time = datetime.now(timezone.utc).isoformat()
        published: dict[str, dict] = {}
        last_partial_ms = [0.0]
        dirty_partial = [False]
        flush_task: list[asyncio.Task | None] = [None]

        async def _emit_partial_now(trigger_lang: str) -> None:
            if self._broker is None or not published:
                return
            dirty_partial[0] = False
            last_partial_ms[0] = time.monotonic() * 1000.0
            try:
                await self._broker.publish(
                    room_id,
                    {
                        "type": "caption",
                        "sequence": sequence,
                        "content_type": content_type.value,
                        "created_at": event_time,
                        "arabic": display_arabic,
                        "targets": dict(published),
                        "partial": True,
                    },
                )
            except Exception:  # noqa: BLE001 - a slow phone must not stop MT
                logger.debug(
                    "partial caption publish failed",
                    extra={
                        "event": "caption_partial_publish_error",
                        "data": {"sequence": sequence, "lang": trigger_lang},
                    },
                )

        async def _delayed_partial_flush(delay_s: float) -> None:
            try:
                await asyncio.sleep(delay_s)
                if dirty_partial[0]:
                    await _emit_partial_now("flush")
            except asyncio.CancelledError:
                pass

        async def _publish_partial(lang: str, target: dict) -> None:
            """BUG-LAT-2: show each language the moment it is ready, with a
            trailing-edge flush timer so throttled languages are never stranded
            waiting on the slowest target."""
            published[lang] = target
            if self._broker is None:
                return
            now_ms = time.monotonic() * 1000.0
            elapsed = now_ms - last_partial_ms[0]
            if last_partial_ms[0] == 0.0 or elapsed >= _PARTIAL_MIN_INTERVAL_MS:
                if flush_task[0] is not None and not flush_task[0].done():
                    flush_task[0].cancel()
                    flush_task[0] = None
                await _emit_partial_now(lang)
            else:
                dirty_partial[0] = True
                if flush_task[0] is None or flush_task[0].done():
                    delay_s = max(0.0, (_PARTIAL_MIN_INTERVAL_MS - elapsed) / 1000.0)
                    flush_task[0] = asyncio.create_task(_delayed_partial_flush(delay_s))

        try:
            event, speakable = await self._build_caption_event(
                session_id, sequence, normalized, content_type,
                asr_confidence, db,
                prepared_segment_id=prepared_segment_id,
                alignment_score=alignment_score,
                session_factory=session_factory,
                on_target=_publish_partial,
                asr_ran=asr_ran,
                provenance=provenance,
                display_arabic=display_arabic,
            )
        finally:
            if flush_task[0] is not None and not flush_task[0].done():
                flush_task[0].cancel()
                try:
                    await flush_task[0]
                except asyncio.CancelledError:
                    pass
        from bayaan_server.db.repository import CaptionTargetRepository

        await CaptionTargetRepository(db).add_many(
            session_id, sequence, event.get("targets", {})
        )
        await db.commit()
        await self._broker.publish_caption(room_id, event)
        await self._mirror_caption(room_id, event, db)
        if self._tts_service is not None:
            for candidate in speakable:
                await self._tts_service.enqueue_for_room(
                    room_id, sequence, candidate
                )
        self._metrics.observe(
            "bayaan_caption_latency_ms",
            (time.perf_counter() - caption_started) * 1000.0,
        )

    async def ingest_text(
        self, session_id: uuid.UUID, session_factory, arabic: str,
        asr_confidence: float | None = None,
        client_utterance_id: uuid.UUID | None = None,
        segment_text: bool = True,
        provenance: str = ASR_PROVENANCE_UNKNOWN,
    ) -> LiveSegment | None:
        """Serialize one operator text line per session, then ingest it.

        Serializing matters because the segment row is inserted, committed and
        only THEN translated (BUG-LAT-1: holding SQLite's writer across a
        multi-second MT round blocked END): a concurrent request would read the
        same ``MAX(sequence)`` even with the unique index in place. The lock makes
        duplicate delivery (including a retry that overlaps the still-running
        first request) idempotent and keeps
        sequence allocation deterministic in this process.

        R5: ``asr_confidence`` defaults to **None** — no recogniser ran on this
        line, so the line carries no score and the gate excludes the ASR signal
        (``asr_ran=True`` keeps it counted for coverage). ``provenance`` says so
        explicitly; the old ``0.99`` default is gone (AC-R5-1).
        """
        async with self._text_lock(session_id):
            return await self._ingest_text_locked(
                session_id,
                session_factory,
                arabic,
                asr_confidence=asr_confidence,
                client_utterance_id=client_utterance_id,
                segment_text=segment_text,
                provenance=provenance,
            )

    async def _ingest_text_locked(
        self, session_id: uuid.UUID, session_factory, arabic: str,
        asr_confidence: float | None = None,
        client_utterance_id: uuid.UUID | None = None,
        segment_text: bool = True,
        provenance: str = ASR_PROVENANCE_UNKNOWN,
    ) -> LiveSegment | None:
        """Operator "Send a test line" (§200): drive a scripted utterance
        through the REAL pipeline WITHOUT a microphone or an ASR backend, so
        captions + live translation appear on the room page for a demo or when
        troubleshooting. It reuses the identical normalize -> route -> translate
        -> validate -> safety-gate -> broadcast + TTS path as live audio
        (``_emit_transcript``); it does NOT bypass any safety gate (§0 rule 5).

        Requires a LIVE session, mirroring the /ingest endpoint (§190).

        R5 (D-01): this path now runs the same provider-agnostic quality guards
        as the audio path, via :func:`assess_text` — no audio duration means the
        two duration-dependent checks cannot fire, and the one text-only check
        (a line with no Arabic letter at all) is added. A rejected line publishes
        the §134 fallback and is audited as ``asr_quality``; it is never turned
        into a caption and never given a score it does not have.
        """
        from bayaan_server.db.repository import (
            LiveSessionRepository,
            LiveSegmentRepository,
        )
        from bayaan_server.domain.enums import SessionStatus

        async with session_factory() as db:
            session_row = await LiveSessionRepository(db).get(session_id)
            if session_row is None:
                raise ValueError("session not found")
            if session_row.status is not SessionStatus.LIVE:
                raise ValueError(
                    "session must be LIVE to send a line (current: "
                    f"{session_row.status.value})"
                )
            room_id = session_row.room_id
            if room_id is not None:
                self._session_rooms[session_id] = room_id
            sermon_version_id = session_row.sermon_version_id
            repo = LiveSegmentRepository(db)
            if client_utterance_id is not None:
                # Idempotency: a retried delivery returns the original segment
                # without translating or broadcasting it a second time.
                existing = await repo.get_by_client_id(
                    session_id, client_utterance_id
                )
                if existing is not None:
                    return existing
            # Browser-ASR lines are already complete utterances, so the caller
            # can disable discourse re-segmentation (one row per client id).
            # R5/D-01: the text path gets the same provider-agnostic guards as
            # the audio path before anything is persisted or translated.
            text_quality = assess_text(
                arabic,
                settings=self._settings.asr_quality,
                provenance=provenance,
            )
            if not text_quality.usable:
                sequence = await self._next_sequence(session_id, repo)
                await self._asr_rejected(
                    session_id, sequence, db, room_id,
                    text_quality.reason or "unknown", None,
                )
                await db.commit()
                return None
            arabic = text_quality.text
            chunks = self._segmenter.segment(arabic) if segment_text else [arabic]
            if not chunks:
                chunks = [arabic]

            last_segment = None
            for chunk in chunks:
                sequence = await self._next_sequence(session_id, repo)
                last_segment = await self._emit_transcript(
                    session_id, sequence, repo, db, chunk, asr_confidence,
                    room_id=room_id, sermon_version_id=sermon_version_id,
                    client_utterance_id=client_utterance_id,
                    session_factory=session_factory,
                    # R5 repair (F3): state it rather than inherit the default.
                    # No recogniser ran on this line, so the ASR *score* is absent
                    # while the *signal* stays active for coverage (SAF-05).
                    asr_ran=True,
                    provenance=provenance,
                )
            await db.commit()
        return last_segment

    def _effective_translation_concurrency(self, languages: list[str]) -> int:
        """D-4 (Phase 0): the configured concurrency, clamped to what the
        active translation provider can actually serve.

        ``translation_concurrency == 0`` selects the provider-aware auto width
        (6 for cloud providers, 2 for local Ollama/Libre, 1 for mock/tests).
        Explicit ``1`` stays sequential; explicit ``2..12`` is clamped to
        ``provider_concurrency_cap`` (or the provider's built-in safe cap).
        """
        raw = int(self._settings.live_transcript.translation_concurrency)
        configured = (
            _auto_translation_concurrency(self._settings.providers.translation)
            if raw <= 0
            else raw
        )
        if configured <= 1 or len(languages) <= 1:
            return max(1, configured)
        cap = int(self._settings.live_transcript.provider_concurrency_cap)
        if cap <= 0:
            cap = _provider_concurrency_cap(self._settings.providers.translation)
        if cap <= 0 or configured <= cap:
            return configured
        self._metrics.incr("bayaan_translation_concurrency_clamped_total")
        logger.info(
            "translation concurrency clamped to the provider's safe limit",
            extra={
                "event": "translation_concurrency_clamped",
                "data": {
                    "configured": configured,
                    "effective": cap,
                    "provider": self._settings.providers.translation,
                },
            },
        )
        return cap

    async def _build_caption_event(self, session_id, sequence, arabic,
                                   content_type, asr_confidence, db,
                                   prepared_segment_id=None,
                                   alignment_score=0.0,
                                   session_factory=None,
                                   on_target=None,
                                   asr_ran=True,
                                   provenance: str = ASR_PROVENANCE_UNKNOWN,
                                   display_arabic: str | None = None):
        """Route/translate/gate every language; ``on_target`` sees each result
        the moment it completes (true progressive delivery via FIRST_COMPLETED).

        All shared DB reads (session languages, approved scripture matcher,
        approved glossary terms, and prepared drafts) are pre-fetched ONCE on
        the caller's ``db`` before fan-out, and per-language audit rows are
        collected and written back on the caller's ``db`` after fan-out — so
        concurrent translation opens ZERO per-language DB sessions and holds no
        SQLite writer locks while waiting on MT providers.
        """
        from bayaan_server.db.repository import SermonRepository

        _ = session_factory  # zero per-language DB sessions needed now
        targets: dict[str, dict] = {}
        speakable: list[TtsCandidate] = []
        audit_entries: list[tuple[AuditAction, uuid.UUID, dict]] = []
        build_started = time.perf_counter()

        # Pre-fetch every shared read ONCE on caller's db before fan-out.
        languages = await self._languages_for(session_id, db)
        glossary_terms = await self._approved_glossary_terms(db)
        matcher = await self._scripture_matcher(db)
        prepared_drafts = (
            await SermonRepository(db).list_approved_drafts_for_segment(prepared_segment_id)
            if prepared_segment_id is not None
            else {}
        )
        # Pre-compute the unmarked scripture match ONCE per line instead of 12x.
        unmarked_match = None
        unmarked_partial = None
        if matcher.store_size > 0:
            unmarked_match = matcher.detect(arabic)
            unmarked_partial = (
                unmarked_match
                if unmarked_match.partial
                else (None if unmarked_match.verified else matcher.detect_partial(arabic))
            )

        concurrency = self._effective_translation_concurrency(languages)
        deadline_ms = int(self._settings.live_transcript.line_deadline_ms)
        deadline_at = (
            build_started + deadline_ms / 1000.0 if deadline_ms > 0 else None
        )

        def _remaining_s() -> float | None:
            if deadline_at is None:
                return None
            return deadline_at - time.perf_counter()

        def _deadline_fallback(lang: str) -> dict:
            return {
                "text": get_public_fallback_message(lang),
                "state": "unavailable",
                "route": "deadline",
                "speak": False,
            }

        try:
            if concurrency <= 1 or len(languages) <= 1:
                for lang in languages:
                    remaining = _remaining_s()
                    if remaining is not None and remaining <= 0:
                        self._metrics.incr("bayaan_caption_deadline_exceeded_total")
                        target = _deadline_fallback(lang)
                        targets[lang] = target
                        if on_target is not None:
                            await on_target(lang, target)
                        continue
                    lang_audits: list[tuple[AuditAction, uuid.UUID, dict]] = []
                    try:
                        target, candidate = await asyncio.wait_for(
                            self._caption_for_language(
                                session_id, sequence, arabic, asr_confidence, lang, db,
                                content_type=content_type,
                                prepared_segment_id=prepared_segment_id,
                                alignment_score=alignment_score,
                                asr_ran=asr_ran,
                                provenance=provenance,
                                budget_ms=(remaining * 1000.0) if remaining is not None else None,
                                matcher=matcher,
                                glossary_terms=glossary_terms,
                                prepared_draft=prepared_drafts.get(lang),
                                unmarked_match=unmarked_match,
                                unmarked_partial=unmarked_partial,
                                audit_sink=lang_audits,
                            ),
                            timeout=remaining,
                        )
                    except asyncio.TimeoutError:
                        self._metrics.incr("bayaan_caption_deadline_exceeded_total")
                        target, candidate = _deadline_fallback(lang), None
                    audit_entries.extend(lang_audits)
                    targets[lang] = target
                    if candidate is not None:
                        speakable.append(candidate)
                    if on_target is not None:
                        await on_target(lang, target)
            else:
                semaphore = asyncio.Semaphore(concurrency)

                async def _one(lang: str):
                    async with semaphore:
                        left = _remaining_s()
                        lang_audits: list[tuple[AuditAction, uuid.UUID, dict]] = []
                        target, candidate = await self._caption_for_language(
                            session_id, sequence, arabic, asr_confidence, lang,
                            None,
                            content_type=content_type,
                            prepared_segment_id=prepared_segment_id,
                            alignment_score=alignment_score,
                            asr_ran=asr_ran,
                            provenance=provenance,
                            budget_ms=(left * 1000.0) if left is not None else None,
                            matcher=matcher,
                            glossary_terms=glossary_terms,
                            prepared_draft=prepared_drafts.get(lang),
                            unmarked_match=unmarked_match,
                            unmarked_partial=unmarked_partial,
                            audit_sink=lang_audits,
                        )
                        return target, candidate, lang_audits

                # True progressive fan-out: emit each language via on_target the
                # instant it finishes instead of waiting for ALL_COMPLETED.
                task_to_lang: dict[asyncio.Task, str] = {}
                for lang in languages:
                    task_to_lang[asyncio.create_task(_one(lang))] = lang
                pending_tasks: set[asyncio.Task] = set(task_to_lang.keys())
                completed_results: dict[str, tuple[dict, TtsCandidate | None]] = {}

                while pending_tasks:
                    rem = _remaining_s()
                    if rem is not None and rem <= 0:
                        break
                    done_now, pending_tasks = await asyncio.wait(
                        pending_tasks,
                        timeout=rem,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done_now:
                        break
                    for task in done_now:
                        lang = task_to_lang[task]
                        try:
                            res = task.result()
                        except BaseException as exc:  # noqa: BLE001 - per-language isolation
                            res = exc
                        if isinstance(res, BaseException):
                            self._metrics.incr("bayaan_caption_language_errors_total")
                            logger.error(
                                "per-language caption failed",
                                extra={
                                    "event": "caption_language_error",
                                    "data": {
                                        "session_id": str(session_id),
                                        "lang": lang,
                                        "error": type(res).__name__,
                                    },
                                },
                            )
                            fallback_target = {
                                "text": get_public_fallback_message(lang),
                                "state": "unavailable",
                                "route": "internal_error",
                                "speak": False,
                            }
                            completed_results[lang] = (fallback_target, None)
                        else:
                            target, candidate, lang_audits = res
                            audit_entries.extend(lang_audits)
                            completed_results[lang] = (target, candidate)
                        if on_target is not None:
                            await on_target(lang, completed_results[lang][0])

                if pending_tasks:
                    for task in pending_tasks:
                        task.cancel()
                    await asyncio.gather(*pending_tasks, return_exceptions=True)
                    self._metrics.incr(
                        "bayaan_caption_deadline_exceeded_total", len(pending_tasks)
                    )
                    for task in pending_tasks:
                        lang = task_to_lang[task]
                        fallback_target = _deadline_fallback(lang)
                        completed_results[lang] = (fallback_target, None)
                        if on_target is not None:
                            await on_target(lang, fallback_target)

                # Assemble final payload in strict configured language order.
                for lang in languages:
                    target, candidate = completed_results[lang]
                    targets[lang] = target
                    if candidate is not None:
                        speakable.append(candidate)
        finally:
            if audit_entries and db is not None:
                audit_repo = AuditLogRepository(db)
                for action, target_id, meta in audit_entries:
                    await audit_repo.record(
                        action, target_id=target_id, metadata=meta
                    )

        event = {
            "type": "caption",
            "sequence": sequence,
            "content_type": content_type.value,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "arabic": display_arabic or arabic,
            "targets": targets,
        }
        # §190 latency: per-language route/translate/gate fan-out time.
        self._metrics.observe(
            "bayaan_caption_build_ms",
            (time.perf_counter() - build_started) * 1000.0,
        )
        return event, speakable

    async def _caption_for_language(self, session_id, sequence, arabic,
                                    asr_confidence, lang, db,
                                    content_type=None, prepared_segment_id=None,
                                    alignment_score=0.0, asr_ran=True,
                                    provenance: str = ASR_PROVENANCE_UNKNOWN,
                                    budget_ms: float | None = None,
                                    *,
                                    matcher=None,
                                    glossary_terms=None,
                                    prepared_draft=None,
                                    unmarked_match=None,
                                    unmarked_partial=None,
                                    audit_sink: list | None = None) -> tuple[dict, TtsCandidate | None]:
        """§78/§86 route -> §79 validate -> §95/§134 gate one target language.

        When called from ``_build_caption_event`` with pre-fetched ``matcher``,
        ``glossary_terms``, ``prepared_draft``, and ``audit_sink``, this method
        performs ZERO database I/O so N languages run concurrently without
        per-language DB sessions or SQLite lock contention.
        """
        from bayaan_server.domain.enums import ContentType
        from bayaan_server.db.repository import GlossaryRepository, SermonRepository

        ctype = content_type or ContentType.GENERAL
        route = "general_mt"
        provider_confidence: float | None = None
        metadata: dict = {}
        text = ""

        async def _record_audit(action: AuditAction, target_id, meta: dict) -> None:
            if audit_sink is not None:
                audit_sink.append((action, target_id, meta))
            elif db is not None:
                await AuditLogRepository(db).record(
                    action, target_id=target_id, metadata=meta
                )

        async def _blocked(reason: str, extra: dict | None = None) -> dict:
            self._metrics.incr("bayaan_safety_blocks_total")
            meta = {"sequence": sequence, "lang": lang, "reason": reason}
            if extra:
                meta.update(extra)
            await _record_audit(AuditAction.SAFETY_BLOCK, session_id, meta)
            return {
                "text": get_public_fallback_message(lang),
                "state": "unavailable",
                "speak": False,
            }

        async def _resolve_general_scripture():
            if matcher is not None:
                if matcher.store_size == 0:
                    return None
                return self._general_scripture_decision_from_match(
                    unmarked_match, unmarked_partial, lang
                )
            return await self._general_scripture_decision(arabic, lang, db)

        # (1) prepared approved translation wins over general live MT (§78/§1.2),
        # EXCEPT §206 sacred-text policy ALWAYS wins over an unreferenced draft:
        # an uploaded sermon segment without an approved scripture reference can
        # never smuggle a machine-translated Quranic ayah past the scripture store.
        if prepared_segment_id is not None:
            draft = (
                prepared_draft
                if matcher is not None or prepared_draft is not None
                else await SermonRepository(db).get_approved_draft(prepared_segment_id, lang)
            )
            if draft is not None:
                draft_has_scripture_ref = (
                    draft.provider == "scripture_store"
                    and bool(draft.retrieval_version)
                    and draft.retrieval_version != "none"
                )
                quran_override = None
                if not draft_has_scripture_ref and ctype is not ContentType.QURAN:
                    quran_override = await _resolve_general_scripture()
                if ctype is ContentType.QURAN and not draft_has_scripture_ref:
                    # Force Step (2) approved scripture routing instead of an unreferenced draft.
                    pass
                elif quran_override is not None:
                    # §206: approved store (or partial hold) governs unmarked Quran.
                    route = quran_override.route
                    metadata["approved_reference"] = quran_override.approved_reference
                    metadata["verification_level"] = quran_override.verification_level
                    if quran_override.blocked:
                        blocked = await _blocked(
                            str(quran_override.metadata.get("reason") or "scripture_unverified"),
                        )
                        return blocked, None
                    text = quran_override.text
                else:
                    self._metrics.incr("bayaan_prepared_reuse_total")
                    route = "prepared_approved"
                    text = draft.text
                    if draft_has_scripture_ref:
                        metadata["approved_reference"] = draft.retrieval_version
                    provider_confidence = max(
                        0.99,
                        self._settings.safety.translation_min_confidence,
                    )

        # (2)+(3): execute the provider-backed paths.
        try:
            if route == "general_mt" and ctype in (ContentType.QURAN, ContentType.HADITH):
                from bayaan_server.pipeline.translation_router import TranslationRouter

                active_matcher = matcher if matcher is not None else await self._scripture_matcher(db)
                router = TranslationRouter(active_matcher, self._settings.scripture)
                if ctype is ContentType.QURAN:
                    decision = await router.route_quran(arabic, lang)
                else:
                    # R6: scope Hadith fallback MT to the line's remaining budget.
                    with call_budget(budget_ms):
                        decision = await router.route_hadith(arabic, lang, self._translation)
                route = decision.route
                metadata["approved_reference"] = decision.approved_reference
                metadata["verification_level"] = decision.verification_level
                if decision.blocked:
                    blocked = await _blocked(
                        str(decision.metadata.get("reason") or "scripture_unverified"),
                    )
                    return blocked, None
                text = decision.text

            # (2b) §206: an UNMARKED line (GENERAL or DUA) may still be Quran.
            if route == "general_mt" and ctype in (ContentType.GENERAL, ContentType.DUA):
                decision = await _resolve_general_scripture()
                if decision is not None:
                    route = decision.route
                    metadata["approved_reference"] = decision.approved_reference
                    metadata["verification_level"] = decision.verification_level
                    if decision.blocked:
                        blocked = await _blocked(
                            str(decision.metadata.get("reason") or "scripture_unverified"),
                        )
                        return blocked, None
                    text = decision.text

            # (3) general live MT for everything else.
            if route == "general_mt":
                with call_budget(budget_ms):
                    translation = await self._translation.translate(
                        arabic, self._settings.languages.source_language, lang
                    )
                text = translation.text
                provider_confidence = translation.confidence
        except ProviderUnavailableError as exc:
            self._metrics.incr("bayaan_translation_unavailable_total")
            self._degrade("translation_unavailable")
            if self._alerts is not None:
                self._alerts.emit(
                    "translation_unavailable",
                    "error",
                    f"translation chain unavailable for language '{lang}' (§87)",
                    capability="translation",
                    language=lang,
                    error=str(exc)[:300],
                )
            await _record_audit(
                AuditAction.DEGRADED,
                session_id,
                {
                    "sequence": sequence,
                    "lang": lang,
                    "capability": "translation",
                    "reason": str(exc)[:200],
                },
            )
            return await _blocked("translation_unavailable"), None
        self._heartbeat("translation")

        if route == "prepared_approved" or metadata.get("approved_reference"):
            metadata["approved_text"] = True
        active_glossary = (
            glossary_terms
            if glossary_terms is not None
            else await GlossaryRepository(db).list_terms(approved_only=True)
        )
        verdict: ValidationVerdict = self._validator.validate(
            arabic, text, lang,
            content_type=ctype.value,
            metadata=metadata,
            glossary_terms=active_glossary,
        )
        self._metrics.incr(f"bayaan_validation_{verdict.decision.value.lower()}_total")
        for warning in verdict.warnings:
            self._metrics.incr(f"bayaan_validation_warning_{warning.code}_total")

        tconf = translation_confidence(provider_confidence, verdict)
        breakdown = ConfidenceBreakdown(
            asr_confidence=asr_confidence,
            alignment_confidence=(
                alignment_score if self._settings.safety.alignment_enabled else None
            ),
            translation_confidence=tconf,
            validation_score=(
                (1.0 - verdict.risk)
                if self._settings.safety.validation_enabled
                else None
            ),
            approved_text=bool(metadata.get("approved_text")),
            asr_ran=asr_ran,
        )
        gate = evaluate_safety(breakdown, self._settings.safety)
        self._metrics.incr("bayaan_captions_total")

        if (
            verdict.decision is SafetyDecision.BLOCK
            or gate.decision is not SafetyDecision.ALLOW
        ):
            reasons = [w.code for w in verdict.warnings] + list(gate.reasons)
            extra: dict = {"asr_provenance": provenance}
            if (
                verdict.decision is not SafetyDecision.BLOCK
                and asr_confidence is None
            ):
                reasons.append("asr_score_unavailable")
                self._metrics.incr(
                    "bayaan_captions_fallback_no_asr_score_total"
                )
            blocked = await _blocked(
                "|".join(reasons) or gate.decision.value, extra=extra,
            )
            return blocked, None

        candidate = TtsCandidate(
            text=text,
            language=lang,
            content_type=ctype,
            safety_decision=gate.decision,
            validation_decision=verdict.decision,
            translation_confidence=breakdown.translation_confidence,
            age_ms=0,
            approved_reference=metadata.get("approved_reference"),
        )
        tts_verdict = allow_tts(
            candidate, self._settings.safety, self._settings.tts
        )
        speak = tts_verdict.speak
        if not speak and self._settings.safety.tts_enabled:
            self._metrics.incr("bayaan_tts_gate_blocked_total")
            await _record_audit(
                AuditAction.TTS_BLOCK,
                session_id,
                {
                    "sequence": sequence,
                    "lang": lang,
                    "reason": "|".join(tts_verdict.reasons) or "tts_gate_blocked",
                },
            )

        target = {
            "text": text,
            "state": "ok",
            "route": route,
            "speak": speak,
        }
        return target, (candidate if speak else None)

    async def _blocked_caption(self, session_id, sequence, lang, reason, db,
                               extra: dict | None = None) -> dict:
        """§134/§98/§168: unsafe output becomes the public fallback message;
        operator-facing reasons go to the audit log, never to the client."""
        self._metrics.incr("bayaan_safety_blocks_total")
        metadata = {"sequence": sequence, "lang": lang, "reason": reason}
        if extra:
            metadata.update(extra)
        await AuditLogRepository(db).record(
            AuditAction.SAFETY_BLOCK,
            target_id=session_id,
            metadata=metadata,
        )
        return {
            "text": get_public_fallback_message(lang),
            "state": "unavailable",
            "speak": False,
        }

    # -- §195 health/alerts helpers -----------------------------------------
    def _heartbeat(self, capability: str) -> None:
        """Record a fresh capability success for the §111 watchdog."""
        if self._health is not None:
            self._health.heartbeat(capability)

    def _degrade(self, reason: str) -> None:
        """§57: mark the service degraded with an explainable reason."""
        if self._health is not None:
            self._health.set_degraded(reason)

    # -- ADR-0016 Telegram mirror helpers -------------------------------------
    async def _mirror_caption(self, room_id, event: dict, db) -> None:
        """Mirror one broadcast caption to Telegram, best-effort (§107).

        The event handed over is the one already sent to the room - after the
        §78 router, §79 validator and §95/§167 gate - so the mirror is a report
        of published text, never a second publication path (§0 rule 5). It is a
        no-op unless a notifier is wired AND configured, and it never raises: a
        mirror must not be able to break captions.
        """
        if self._notifier is None or not getattr(self._notifier, "enabled", False):
            return
        try:
            room_code = await self._room_code(room_id, db)
            room_title = await self._room_title(room_id, db)
            self._notifier.enqueue_caption(event, room_code, title=room_title)
        except Exception:  # noqa: BLE001 - a mirror must never break captions
            logger.exception(
                "telegram mirror enqueue failed",
                extra={"event": "telegram_mirror_error", "data": {}},
            )

    async def _languages_for(self, session_id, db) -> list[str]:
        """Target languages for one session (ADR-0017), cached per session.

        A room started with a per-room selection (``active_languages``) speaks
        exactly those languages; a session without one - e.g. an older row, or a
        room created straight from config - falls back to the configured
        targets. Cached like the room code so a caption line never costs an
        extra read (§149), and dropped by ``release_session``.
        """
        cached = self._session_languages.get(session_id)
        if cached is not None:
            return cached
        from bayaan_server.db.repository import LiveSessionRepository

        row = await LiveSessionRepository(db).get(session_id)
        languages = (
            list(row.active_languages)
            if row is not None and row.active_languages
            else list(self._settings.languages.target_languages)
        )
        self._session_languages[session_id] = languages
        return languages

    async def _room_code(self, room_id: uuid.UUID, db) -> str | None:
        """Room code for the mirror header (ADR-0016), cached per session.

        A mirror must never add a DB read per caption line, so the code is
        looked up once and kept until ``release_session`` drops it (the BUG-016
        pattern). None when the room is gone - the header line is then omitted
        rather than invented (§0 rule 8).
        """
        cached = self._room_codes.get(room_id)
        if cached is not None:
            return cached
        from bayaan_server.db.repository import RoomRepository

        room = await RoomRepository(db).get(room_id)
        if room is None:
            return None
        self._room_codes[room_id] = room.code
        return room.code

    async def _room_title(self, room_id: uuid.UUID, db) -> str | None:
        """The room's title for the mirror header, cached per room (Feature 1).

        The title is display text: when the room has none this returns None and
        the mirror falls back to today's room-code wording. Cached with a
        sentinel so an untitled room costs one lookup, not one per caption line.
        """
        if room_id in self._room_titles:
            return self._room_titles[room_id]
        from bayaan_server.db.repository import RoomRepository

        title = await RoomRepository(db).title_for_room(room_id)
        self._room_titles[room_id] = title
        return title

    def _unavailable_event(self, sequence: int, arabic: str, languages) -> dict:
        """§134/§178: every target shows the public fallback for an outage."""
        targets = {
            lang: {"text": get_public_fallback_message(lang), "state": "unavailable", "speak": False}
            for lang in languages
        }
        return {
            "type": "caption",
            "sequence": sequence,
            "content_type": ContentType.GENERAL.value,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "arabic": arabic,
            "targets": targets,
        }

    async def _asr_rejected(
        self, session_id, sequence, db, room_id, reason: str,
        confidence: float | None,
    ) -> None:
        """Phase 1 (D-6): the provider answered, but with output we will not show.

        A hallucinated line, a repetition loop, a transcript far too short for
        the audio, or a hopelessly low derived confidence. This is deliberately
        NOT ``_asr_unavailable``: the provider is healthy, so the session is not
        marked degraded and no outage alert fires. The room still gets the §134
        public fallback for that line, the operator gets an audit entry, and the
        reason is counted so the block rate is measurable.
        """
        self._metrics.incr("bayaan_asr_rejected_total")
        self._metrics.incr(f"bayaan_asr_rejected_{reason}_total")
        logger.warning(
            "rejected ASR output",
            extra={
                "event": "asr_output_rejected",
                "data": {
                    "session_id": str(session_id),
                    "sequence": sequence,
                    "reason": reason,
                    "confidence": confidence,
                },
            },
        )
        if room_id is None or self._broker is None:
            return
        await AuditLogRepository(db).record(
            AuditAction.DEGRADED,
            target_id=session_id,
            metadata={
                "sequence": sequence,
                "capability": "asr_quality",
                "reason": reason,
            },
        )
        self._mark_sequence_emitted(session_id, sequence)
        await self._broker.publish_caption(
            room_id,
            self._unavailable_event(
                sequence, "", await self._languages_for(session_id, db)
            ),
        )

    async def _asr_unavailable(
        self, session_id, sequence, db, room_id, exc: ProviderUnavailableError
    ) -> None:
        """§58/§178: ASR is gone - the original audio continues, phones see the
        public fallback, the operator is alerted and the service is degraded.
        The pipeline itself keeps running: no crash, no fabricated text."""
        self._metrics.incr("bayaan_asr_unavailable_total")
        self._degrade("asr_unavailable")
        if self._alerts is not None:
            self._alerts.emit(
                "asr_unavailable",
                "error",
                f"ASR chain unavailable at sequence {sequence} (§87)",
                capability="asr",
                sequence=sequence,
                error=str(exc)[:300],
            )
        if room_id is not None and self._broker is not None:
            await AuditLogRepository(db).record(
                AuditAction.DEGRADED,
                target_id=session_id,
                metadata={"sequence": sequence, "capability": "asr",
                          "reason": str(exc)[:200]},
            )
            # NOTE (ADR-0016): outage notices are deliberately NOT mirrored to
            # Telegram - the mirror carries translated caption lines only. This
            # is a degraded-state signal and already reaches the operator via
            # alerts (§195).
            self._mark_sequence_emitted(session_id, sequence)
            await self._broker.publish_caption(
                room_id,
                self._unavailable_event(
                    sequence, "", await self._languages_for(session_id, db)
                ),
            )