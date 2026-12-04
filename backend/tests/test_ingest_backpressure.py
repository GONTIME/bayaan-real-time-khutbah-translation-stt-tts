"""Ingest backpressure: the frame reader must never wait on the translator.

BUG-ASR-1: ``await pending.put()`` blocked the WebSocket reader whenever the
pipeline was a few translations behind. The reader stopped draining frames, the
browser's send buffer grew, and the microphone aborted mid-khutbah ("the
network cannot keep up").

The first fix shed the OLDEST queued utterance. That kept the reader alive but
silently deleted speech, and it only *looked* safe because the mock recognizer
is instant: with a real recognizer (1-4 s per call) a fast speaker overflowed
the queue in seconds and lines vanished - the "it worked in mock, it loses voice
in Whisper" symptom.

Phase 1 (D-6): the queue COALESCES instead of dropping. A full queue merges its
oldest pending utterance with the newest and re-queues the result, so every
frame still reaches a recognizer and one longer call is cheaper than two short
ones (the queue catches up rather than falling further behind).
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

from bayaan_server.audio.vad import Utterance, merge_utterances
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.pipeline.live_pipeline import LiveIngestService


def _service() -> SimpleNamespace:
    """The helper only touches ``_metrics``; a stub keeps this a unit test."""
    return SimpleNamespace(_metrics=MetricsRegistry())


def _utt(tag: int, ms: int = 500) -> Utterance:
    return Utterance(pcm=bytes([tag]) * 4, duration_ms=ms)


def test_full_queue_coalesces_instead_of_losing_audio() -> None:
    service = _service()
    session_id = uuid.uuid4()
    queue: asyncio.Queue = asyncio.Queue(maxsize=2)

    LiveIngestService._enqueue_utterance(service, queue, _utt(1), session_id)
    LiveIngestService._enqueue_utterance(service, queue, _utt(2), session_id)
    assert queue.full()

    # Never blocks, and never drops: the oldest is merged with the newest.
    LiveIngestService._enqueue_utterance(service, queue, _utt(3), session_id)

    remaining = [queue.get_nowait(), queue.get_nowait()]
    # The two OLDEST clips were merged into the first slot (chronological order
    # preserved); the newest sits behind them. No audio is missing.
    assert remaining[0].pcm == bytes([1]) * 4 + bytes([2]) * 4
    assert remaining[0].duration_ms == 1000
    assert remaining[1].pcm == bytes([3]) * 4
    counters = service._metrics.snapshot()["counters"]
    assert counters["bayaan_ingest_utterances_coalesced_total"] == 1
    assert "bayaan_ingest_utterances_dropped_total" not in counters


def test_merge_keeps_every_frame_and_the_newer_truncation_flag() -> None:
    first = Utterance(pcm=b"aaaa", duration_ms=100, truncated=False)
    second = Utterance(pcm=b"bb", duration_ms=50, truncated=True)
    merged = merge_utterances(first, second)
    assert merged.pcm == b"aaaabb"
    assert merged.duration_ms == 150
    # What matters for cross-chunk de-duplication is whether the combined audio
    # still ends mid-sentence - only the newer clip knows that.
    assert merged.truncated is True


def test_queue_below_capacity_is_unchanged() -> None:
    service = _service()
    session_id = uuid.uuid4()
    queue: asyncio.Queue = asyncio.Queue(maxsize=4)

    LiveIngestService._enqueue_utterance(service, queue, _utt(1), session_id)
    LiveIngestService._enqueue_utterance(service, queue, _utt(2), session_id)

    assert queue.qsize() == 2
    assert queue.get_nowait().pcm == bytes([1]) * 4
    assert (
        service._metrics.snapshot()["counters"].get(
            "bayaan_ingest_utterances_coalesced_total", 0
        )
        == 0
    )
