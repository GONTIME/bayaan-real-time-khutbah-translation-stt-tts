"""Durable, server-side SRT export of a live session (§191).

The old export ran in the operator's browser from its in-memory live feed, so
reloading the dashboard silently lost the sermon subtitles. The source of truth
is now the database: ``live_segments`` (timing + Arabic source) and
``caption_targets`` (the exact post-gate text each language broadcast).

Safety note: only text that already passed the scripture/safety gates is
exported. A suppressed segment exports the same public fallback message the
room saw - never the blocked machine translation.
"""

from __future__ import annotations

from datetime import datetime
from typing import Iterable, Sequence

#: Cues shorter than this are unreadable; also used when two segments share a
#: timestamp (bursty browser-ASR delivery).
MIN_CUE_MS = 1000
#: Duration of the final cue, and of every cue when no timestamps are known.
DEFAULT_CUE_MS = 5000

#: Language codes that mean "the Arabic source line", not a translated target.
SOURCE_LANGS = {"ar", "ara", "arb", "source"}


def _naive(value: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes while PostgreSQL may return aware ones.

    Normalising to naive UTC keeps subtraction safe on either backend.
    """
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.replace(tzinfo=None) - value.utcoffset()
    return value


def format_srt_timestamp(ms: int) -> str:
    ms = max(0, int(ms))
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def render_srt(cues: Iterable[tuple[int, int, str]]) -> str:
    """Render ``(start_ms, end_ms, text)`` cues relative to the session start."""
    blocks = []
    for index, (start, end, text) in enumerate(cues, 1):
        blocks.append(
            f"{index}\n{format_srt_timestamp(start)} --> "
            f"{format_srt_timestamp(end)}\n{text}\n"
        )
    return "\n".join(blocks) + ("\n" if blocks else "")


def build_live_srt(segments: Sequence, targets: Sequence, lang: str) -> str:
    """Build an SRT document for one language of a live session.

    ``segments`` are ``LiveSegment`` rows ordered by sequence; ``targets`` are
    the persisted post-gate captions. Segments without text for this language
    are skipped (no blank cues), and an empty result means "nothing to export".
    """
    lang = (lang or "").strip().lower()
    is_source = lang in SOURCE_LANGS
    by_sequence = {t.sequence: t for t in targets if t.lang == lang}

    entries: list[tuple[object, str]] = []
    for segment in sorted(segments, key=lambda s: s.sequence):
        if is_source:
            text = segment.raw_arabic
        else:
            target = by_sequence.get(segment.sequence)
            text = target.text if target is not None else ""
        text = (text or "").strip()
        if text:
            entries.append((segment, text))
    if not entries:
        return ""

    first_ts = _naive(entries[0][0].created_at)
    starts: list[int] = []
    for index, (segment, _) in enumerate(entries):
        ts = _naive(segment.created_at)
        if first_ts is not None and ts is not None:
            starts.append(max(0, round((ts - first_ts).total_seconds() * 1000)))
        else:
            # No timestamps (synthetic fixtures): keep cues evenly spaced.
            starts.append(index * DEFAULT_CUE_MS)

    cues: list[tuple[int, int, str]] = []
    for index, (_, text) in enumerate(entries):
        start = starts[index]
        end = starts[index + 1] if index + 1 < len(starts) else start + DEFAULT_CUE_MS
        if end - start < MIN_CUE_MS:
            end = start + MIN_CUE_MS
        cues.append((start, end, text))
    return render_srt(cues)
