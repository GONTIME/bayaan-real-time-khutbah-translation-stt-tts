"""Domain models (BAYAAN_MASTER_SPEC.md §64, §166, §167).

These are the immutable contracts of Phase 0: AI integration is forbidden
until these are stable (§189).
"""

from __future__ import annotations

import unicodedata

import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field

from .enums import ContentType, SafetyDecision, SessionStatus


def new_uuid() -> uuid.UUID:
    return uuid.uuid4()


# --------------------------------------------------------------------------- #
# Room titles (Feature 1): one rule, stated once, used by every creating route
# --------------------------------------------------------------------------- #
#: The longest accepted title. Sized for the projector badge and the Telegram
#: header; the URL is never affected (the room CODE is the identifier).
ROOM_TITLE_MAX_LENGTH = 120

#: Bidi-override characters that can reorder a single-line surface. Unicode
#: category Cf is deliberately NOT refused wholesale: U+200C ZWNJ and U+200D ZWJ
#: live in Cf too, and ZWNJ is ordinary orthography in Persian, Urdu and Bengali
#: while ZWJ joins emoji - a blanket Cf ban would stop those operators naming a
#: room the way they spell it (review-ROOMTITLES N-01).
ROOM_TITLE_BIDI_REJECTED = frozenset(
    chr(code)
    for code in (
        0x061C,  # ARABIC LETTER MARK
        0x200B,  # ZERO WIDTH SPACE - invisible, not orthography
        0x200E,  # LEFT-TO-RIGHT MARK
        0x200F,  # RIGHT-TO-LEFT MARK
        *range(0x202A, 0x202F),  # LRE RLE PDF LRO RLO (embeddings/overrides)
        *range(0x2066, 0x206A),  # LRI RLI FSI PDI (isolates)
    )
)


class RoomTitleError(ValueError):
    """A supplied room title broke the rule. ``reason`` names the rule."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def normalise_room_title(value: str | None) -> str | None:
    """Trim, collapse inner whitespace and validate a room title.

    The rule (docs/ROOM_TITLES.md), and nothing else:

    * ``None`` (omitted) -> ``None``: the untitled path is unchanged;
    * a supplied title is **trimmed** and its **inner whitespace collapsed**
      ("  Eid   al-Fitr  " -> "Eid al-Fitr");
    * it must be **non-empty** after trimming;
    * it must contain **no control characters and no bidi-format characters**
      (newline, tab, NUL, U+202E ... — the Telegram mirror and the projector are
      single-line surfaces, and a direction override would reorder them);
    * it must be at most :data:`ROOM_TITLE_MAX_LENGTH` characters.

    Titles are display text only: they may repeat, and no lookup ever matches on
    one - the room code stays the sole identifier.
    """
    if value is None:
        return None
    raw = value if isinstance(value, str) else str(value)
    # Controls are refused because a newline or tab breaks the single-line
    # projector and Telegram surfaces. The bidi-override families are refused for
    # the same reason: they reorder whatever follows them, including the rest of a
    # Telegram header. Category Cf is NOT refused as a class - U+200C ZWNJ is
    # ordinary Persian/Urdu/Bengali orthography and U+200D ZWJ joins emoji, so
    # both are accepted (review-ROOMTITLES N-01). One rule, one message.
    if any(
        ord(ch) < 0x20
        or ord(ch) == 0x7F
        or ch in ROOM_TITLE_BIDI_REJECTED
        for ch in raw
    ):
        raise RoomTitleError(
            "characters",
            "a room title may not contain control or bidi-override characters such "
            "as newlines, tabs or direction overrides (rule: characters)",
        )
    title = " ".join(raw.split())
    if not title:
        raise RoomTitleError(
            "empty",
            "a room title must not be empty when supplied (rule: empty)",
        )
    # A title of nothing but joiners or soft hyphens is "non-empty" to Python yet
    # renders as nothing: the room page shows a blank title and Telegram reads
    # "Bayaan .  . room CODE". Require one character a person can actually see
    # (review-ROOMTITLES round 3 residual).
    if not any(unicodedata.category(ch) not in ("Cf", "Cc", "Zs") for ch in title):
        raise RoomTitleError(
            "empty",
            "a room title must contain at least one visible character (rule: empty)",
        )
    if len(title) > ROOM_TITLE_MAX_LENGTH:
        raise RoomTitleError(
            "length",
            f"a room title must be at most {ROOM_TITLE_MAX_LENGTH} characters "
            f"(got {len(title)}; rule: length)",
        )
    return title


class LiveSession(BaseModel):
    """§64 LiveSession."""

    id: uuid.UUID = Field(default_factory=new_uuid)
    room_id: uuid.UUID
    sermon_version_id: Optional[uuid.UUID] = None
    status: SessionStatus = SessionStatus.CREATED
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    active_languages: list[str] = Field(default_factory=list)
    video_feed_url: Optional[str] = None
    video_feed_kind: Optional[str] = None
    # ADR-0015: when True the video feed is also shown on the worshipper room
    # page (phones), not just the projector screen. Default False: phones stay
    # captions-only - the operator opts in per session.
    video_feed_mobile: bool = False
    # Wall-clock row creation time, read back from the DB. Used only by the
    # §110 session hygiene sweep to age a room that was never taken LIVE.
    created_at: Optional[datetime] = None


class LiveSegment(BaseModel):
    """§64 LiveSegment.

    §166: ASR confidence, alignment confidence, translation confidence and
    safety score are stored separately - never collapsed into one number.
    """

    id: uuid.UUID = Field(default_factory=new_uuid)
    session_id: uuid.UUID
    sequence: int = Field(ge=0)
    raw_arabic: str
    normalized_arabic: str
    content_type: ContentType = ContentType.UNKNOWN
    source_segment_id: Optional[uuid.UUID] = None
    # Browser-ASR delivery idempotency: a client-generated id so a retried
    # transcript POST cannot create a second caption for the same spoken line.
    client_utterance_id: Optional[uuid.UUID] = None
    asr_confidence: float = Field(ge=0.0, le=1.0)
    # R5b: provenance of ``asr_confidence``. True = a score exists; False = no
    # score exists (no recogniser ran on this path, or it returned none);
    # None = unknown / not yet derived. It travels with the segment so the
    # repository can persist the distinction and the API can stop serving the
    # 0.0 sentinel as though it were a measurement (ADR-0005-D5).
    asr_scored: bool | None = None
    alignment_confidence: float = Field(ge=0.0, le=1.0)
    # Wall-clock insert time, used only for SRT/VTT cue timing on export
    # (§191). None for a segment that has not been read back from the DB.
    created_at: Optional[datetime] = None


class CaptionTarget(BaseModel):
    """One post-gate broadcast caption for a segment in one language (§191).

    ``text`` is exactly what the room saw: an approved/passed translation, or
    the public fallback message when the safety gate suppressed the segment.
    Raw machine output that failed a gate is never stored here.
    """

    id: uuid.UUID = Field(default_factory=new_uuid)
    session_id: uuid.UUID
    sequence: int = Field(ge=0)
    lang: str
    text: str
    state: str = "ok"
    route: str = ""
    speak: bool = False


class ConfidenceBreakdown(BaseModel):
    """§166: the four confidence signals are distinct.

    A signal is `None` when its engine has not run yet (alignment Phase 4,
    validators Phase 4). None is different from 0.0: absent means "not
    evaluated", never "zero quality" (§0 rule 8).
    """

    asr_confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    alignment_confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    translation_confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    validation_score: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    # D-5 (Phase 0): True when the text is a governed, human-approved artifact
    # (an approved scripture reference or a reviewer-approved sermon draft)
    # rather than machine output. Such a line is not subject to the
    # minimum-verification-signals requirement: it was verified by a person,
    # not by the machine signals the requirement counts.
    approved_text: bool = False
    #: Phase 1 (D-6): True when ASR actually ran and produced a usable
    #: transcript. Coverage counts *engines that ran*, not scores that exist:
    #: the OpenAI-compatible transcription API returns no confidence at all, and
    #: penalising the line for that honest "no score" is what made the same audio
    #: broadcast with the mock provider and silently fall back with Whisper.
    #: The ASR *floor* still applies only when a score exists (§166).
    asr_ran: bool = False


class SafetyVerdict(BaseModel):
    """Result of the safety engine for one candidate output (§107, §167)."""

    decision: SafetyDecision
    overall_confidence: float = Field(ge=0.0, le=1.0)
    reasons: list[str] = Field(default_factory=list)