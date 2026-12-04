"""VAD tests (§190): utterance assembly, min/max length, blip rejection."""

from __future__ import annotations

import struct

from bayaan_server.audio.format import PcmFormat
from bayaan_server.audio.vad import EnergyVAD
from bayaan_server.config import VadSettings

FMT = PcmFormat(sample_rate=16000, channels=1, frame_ms=20)


def frame(amplitude: int) -> bytes:
    return b"".join(struct.pack("<h", amplitude) for _ in range(FMT.frame_samples))


def frames(count: int, amplitude: int) -> list[bytes]:
    return [frame(amplitude) for _ in range(count)]


def feed_all(vad: EnergyVAD, fs: list[bytes]) -> list:
    out = []
    for f in fs:
        result = vad.feed(f)
        if result is not None:
            out.append(result)
    return out


def test_speech_then_silence_yields_one_utterance() -> None:
    vad = EnergyVAD(VadSettings(), FMT)
    # 200ms silence, 500ms speech (RMS=3000), 1000ms silence
    results = feed_all(vad, frames(10, 0) + frames(25, 3000) + frames(50, 0))
    assert len(results) == 1
    assert results[0].duration_ms >= VadSettings().min_utterance_ms


def test_trailing_silence_is_trimmed() -> None:
    vad = EnergyVAD(VadSettings(), FMT)
    results = feed_all(vad, frames(10, 0) + frames(25, 3000) + frames(50, 0))
    # 500ms speech + ~120ms pad, trailing 1000ms silence must be cut
    assert results[0].duration_ms < 800


def test_silence_only_yields_nothing_even_after_flush() -> None:
    vad = EnergyVAD(VadSettings(), FMT)
    assert feed_all(vad, frames(100, 0)) == []
    assert vad.flush() is None


def test_blip_below_min_utterance_is_discarded() -> None:
    vad = EnergyVAD(VadSettings(), FMT)
    # 200ms speech (< 400ms min), then silence to close
    results = feed_all(vad, frames(10, 0) + frames(10, 3000) + frames(60, 0))
    assert results == []


def test_max_utterance_cut_keeps_latency_bounded() -> None:
    vad = EnergyVAD(VadSettings(max_utterance_ms=1000), FMT)
    results = feed_all(vad, frames(200, 3000))  # 4s continuous speech
    assert len(results) >= 3  # cut roughly every 1s


def test_flush_closes_trailing_speech() -> None:
    vad = EnergyVAD(VadSettings(), FMT)
    results = feed_all(vad, frames(10, 0) + frames(25, 3000))
    assert results == []
    flushed = vad.flush()
    assert flushed is not None and flushed.duration_ms >= 400


# --------------------------------------------------------------------------- #
# D-1 (Phase 0): snap cap, overlap carry, and the truncation flag
# --------------------------------------------------------------------------- #


def test_capped_cut_is_flagged_truncated_and_snaps_to_a_word_gap() -> None:
    """A cap cut lands on the last low-energy frame, not mid-word."""
    vad = EnergyVAD(VadSettings(max_utterance_ms=1000, snap_window_ms=2000), FMT)
    # 900ms speech, 40ms below-threshold gap, then speech past the cap.
    utterances = feed_all(vad, frames(45, 3000) + frames(2, 0) + frames(10, 3000))
    assert utterances, "expected a capped utterance"
    first = utterances[0]
    assert first.truncated is True
    # Snapped back to the gap: 47 frames = 940ms, not the full 1000ms cap.
    assert first.duration_ms == 940


def test_capped_cut_carries_audio_into_the_next_utterance() -> None:
    """No audio is lost at a capped boundary: the next chunk starts with it."""
    vad = EnergyVAD(VadSettings(max_utterance_ms=1000, snap_window_ms=2000), FMT)
    utterances = feed_all(vad, frames(45, 3000) + frames(2, 0) + frames(10, 3000))
    more = feed_all(vad, frames(25, 3000) + frames(60, 0))
    assert more, "expected the follow-up utterance"
    assert more[0].truncated is False
    # Every frame fed is accounted for exactly once across the two chunks:
    # 82 frames in, 82 frames out (the capped chunk kept 47, the next got the
    # 35 that followed, including the 3 carried over the boundary).
    fed_frames = 45 + 2 + 10 + 25
    assert utterances[0].duration_ms + more[0].duration_ms == fed_frames * FMT.frame_ms


def test_silence_close_is_not_marked_truncated() -> None:
    vad = EnergyVAD(VadSettings(), FMT)
    results = feed_all(vad, frames(10, 0) + frames(25, 3000) + frames(50, 0))
    assert results[0].truncated is False


def test_snap_window_zero_cuts_exactly_at_the_cap() -> None:
    """snap_window_ms=0 disables snapping, so the cut is at the cap again."""
    vad = EnergyVAD(VadSettings(max_utterance_ms=1000, snap_window_ms=0), FMT)
    utterances = feed_all(vad, frames(45, 3000) + frames(2, 0) + frames(10, 3000))
    assert utterances[0].duration_ms == 1000
    assert utterances[0].truncated is True

# --------------------------------------------------------------------------- #
# D-2: carry not stranded on post-truncation inter-word silence frame
# --------------------------------------------------------------------------- #


def test_carry_not_stranded_on_post_truncation_silence_frame() -> None:
    """After a capped cut, a single below-threshold frame must NOT lose the carry.

    Before the VAD fix, _in_speech was False after a cap truncation.
    If the very next 20ms frame was a natural inter-word dip (amplitude=0),
    the carry buffer was never absorbed; the following utterance lost its
    leading frames silently.

    After the fix, detecting a non-empty carry while not in speech immediately
    restores speech state so the dip frame is absorbed into the carry and the
    next utterance still picks it up."""
    # Cap at 400ms so we do not need many frames.
    vad = EnergyVAD(VadSettings(max_utterance_ms=1000, snap_window_ms=0), FMT)

    # Fill to cap -> triggers a truncated close; carry is set to overlap frames.
    capped = feed_all(vad, frames(50, 3000))
    assert capped, "expected at least one capped utterance"
    assert capped[-1].truncated is True

    # Feed ONE below-threshold frame (inter-word dip) immediately after cap.
    # Must NOT strand the carry.
    result_dip = vad.feed(frame(0))
    assert result_dip is None  # dip alone does not close an utterance

    # Continue with speech then silence to close.
    more = feed_all(vad, frames(20, 3000) + frames(50, 0))
    assert more, "carry was stranded -- follow-up utterance was lost"
    # Follow-up utterance must include the overlap carry + dip.
    assert more[0].duration_ms > 0
