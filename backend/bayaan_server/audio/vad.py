"""Voice Activity Detection (BAYAAN_MASTER_SPEC.md §190 VAD).

Provides:
- ``EnergyVAD``: deterministic RMS VAD (with optional adaptive noise floor +
  post-speech padding + lowest-RMS snap search).
- ``SileroVAD``: neural streaming Silero VAD v6 over ONNX Runtime (reusing the
  model bundled with ``faster-whisper``), eliminating noise triggers and
  mid-word truncation on noisy mosque PA/mixer audio.
- ``build_vad``: selects the configured VAD engine with safe fallback.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any

from bayaan_server.config import VadSettings
from bayaan_server.logging_setup import get_logger
from .format import PcmFormat, pcm_rms

logger = get_logger(__name__)


@dataclass
class Utterance:
    pcm: bytes
    duration_ms: int
    #: D-1: True when this utterance was closed by the length cap rather than by
    #: silence, i.e. the speaker was still talking. The next chunk repeats
    #: ``overlap_ms`` of audio, so the pipeline de-duplicates the transcripts.
    truncated: bool = False


def merge_utterances(first: "Utterance", second: "Utterance") -> "Utterance":
    """Concatenate two utterances into one (Phase 1, D-6: never lose audio).

    Used by the ingest queue when the recognizer is behind: merging two pending
    clips into a single, longer clip keeps every frame - and one longer
    recognition call is cheaper than two short ones, so the queue catches up
    instead of shedding speech.

    The result inherits the *second* clip's ``truncated`` flag: what matters for
    cross-chunk de-duplication is whether the combined audio still ends
    mid-sentence, and only the newer clip knows that.
    """
    return Utterance(
        pcm=first.pcm + second.pcm,
        duration_ms=first.duration_ms + second.duration_ms,
        truncated=second.truncated,
    )


class EnergyVAD:
    """Frame-synchronous VAD with pre-speech padding, snap cap and overlap.

    Design notes:
    - speech close: `silence_ms_to_close` of silence ends an utterance;
      trailing silence beyond the close point is trimmed.
    - blips below `min_utterance_ms` are discarded (not sent to ASR).
    - long continuous speech is cut at `max_utterance_ms` so ASR latency stays
      bounded (§149 bounded resources). D-1: the cut snaps back to the most
      recent low-energy frame within `snap_window_ms` so it lands between words,
      and the trailing `overlap_ms` is carried into the next utterance so the
      boundary word is complete in both chunks.
    """

    def __init__(self, settings: VadSettings, fmt: PcmFormat) -> None:
        self._settings = settings
        self._fmt = fmt
        self._in_speech = False
        self._last_frame_is_speech = False
        self._buffer: list[bytes] = []
        self._frame_rms: list[float] = []
        self._silence_frames = 0
        pad_frames = settings.pre_speech_pad_ms // fmt.frame_ms
        self._pad: deque[bytes] = deque(maxlen=pad_frames)
        self._noise_floor: float | None = None
        # D-1: index in `_buffer` just after the most recent low-energy frame
        # while in speech. Used to snap a capped cut to a word gap.
        self._last_gap_index: int | None = None
        # D-1: trailing frames carried into the next utterance after a capped
        # cut (bounded by `overlap_ms`).
        self._carry: list[bytes] = []

    @property
    def last_frame_is_speech(self) -> bool:
        """Whether the most recently fed frame met the speech RMS threshold."""
        return self._last_frame_is_speech

    @property
    def in_speech(self) -> bool:
        """Whether the VAD is currently inside an open speech utterance."""
        return self._in_speech

    def _effective_threshold(self) -> float:
        base = float(self._settings.rms_speech_threshold)
        if not self._settings.adaptive_noise_floor or self._noise_floor is None:
            return base
        return max(base, self._noise_floor * 2.2)

    def feed(self, frame: bytes) -> Utterance | None:
        if len(frame) != self._fmt.frame_bytes:
            raise ValueError(
                f"frame size mismatch: expected {self._fmt.frame_bytes}, got {len(frame)}"
            )
        rms = pcm_rms(frame)
        threshold = self._effective_threshold()
        self._last_frame_is_speech = rms >= threshold
        if self._settings.adaptive_noise_floor and not self._last_frame_is_speech:
            if self._noise_floor is None:
                self._noise_floor = rms
            else:
                self._noise_floor = 0.95 * self._noise_floor + 0.05 * rms
        if self._last_frame_is_speech:
            if not self._in_speech:
                self._in_speech = True
                self._buffer.extend(self._carry)
                self._frame_rms.extend([threshold] * len(self._carry))
                self._carry = []
                self._buffer.extend(self._pad)
                self._frame_rms.extend([0.0] * len(self._pad))
                self._pad.clear()
                self._last_gap_index = None
            self._buffer.append(frame)
            self._frame_rms.append(rms)
            self._silence_frames = 0
            if self._duration_ms() >= self._settings.max_utterance_ms:
                return self._close(truncated=True)
            return None

        if self._in_speech:
            self._buffer.append(frame)
            self._frame_rms.append(rms)
            self._silence_frames += 1
            # A frame below the speech threshold is a candidate word gap.
            self._last_gap_index = len(self._buffer)
            if self._silence_ms() >= self._settings.silence_ms_to_close:
                return self._close(truncated=False)
            return None

        # D-1: if audio was carried over from a capped cut and this frame is low energy,
        # restore speech state with the carry so speech across the boundary is not stranded.
        if self._carry:
            self._in_speech = True
            self._buffer.extend(self._carry)
            self._frame_rms.extend([threshold] * len(self._carry))
            self._carry = []
            self._buffer.append(frame)
            self._frame_rms.append(rms)
            self._silence_frames = 1
            self._last_gap_index = len(self._buffer)
            return None

        if self._pad.maxlen:
            self._pad.append(frame)
        return None

    def flush(self) -> Utterance | None:
        """Close any open utterance at end of stream."""
        if self._in_speech:
            return self._close(truncated=False)
        if self._carry:
            self._in_speech = True
            self._buffer.extend(self._carry)
            self._frame_rms.extend([float(self._settings.rms_speech_threshold)] * len(self._carry))
            self._carry = []
            return self._close(truncated=False)
        return None

    def _duration_ms(self) -> int:
        return self._fmt.duration_ms(len(self._buffer) * self._fmt.frame_bytes)

    def _silence_ms(self) -> int:
        return self._silence_frames * self._fmt.frame_ms

    def _snap_index(self) -> int:
        """Where to cut a capped utterance: the last word gap, if it is close.

        Returns the number of frames to keep. The gap must be inside the snap
        window (so we do not throw away most of the utterance) and must not sit
        inside the trailing silence we are already about to trim.
        """
        total = len(self._buffer)
        snap_frames = self._settings.snap_window_ms // self._fmt.frame_ms
        if snap_frames <= 0:
            return total
        gap = self._last_gap_index
        if gap is not None and total - gap <= snap_frames and gap >= 1:
            return gap
        # If adaptive_noise_floor is enabled and no frame fell under threshold,
        # pick the lowest-energy frame within the snap window as best pause proxy.
        if self._settings.adaptive_noise_floor and total > 2:
            start = max(1, total - snap_frames)
            window = self._frame_rms[start:total]
            if window:
                min_rel = min(range(len(window)), key=lambda idx: window[idx])
                return start + min_rel + 1
        return total

    def _close(self, *, truncated: bool) -> Utterance | None:
        total = len(self._buffer)
        if truncated:
            keep = self._snap_index()
        else:
            post_frames = max(0, self._settings.post_speech_pad_ms // self._fmt.frame_ms)
            kept_silence = min(self._silence_frames, post_frames)
            keep = total - (self._silence_frames - kept_silence)
        speech = self._buffer[:keep]
        remainder = self._buffer[keep:]

        # D-1: after a capped cut, hand the audio after the cut to the next
        # utterance so nothing is lost and the boundary is continuous.
        #
        # Two cases:
        # - the cut snapped to a word gap: `remainder` is real speech that the
        #   next chunk must still transcribe, so carry all of it;
        # - the cut had to land mid-word (no usable gap): carry the trailing
        #   `overlap_ms` of the closed audio so the boundary word is complete in
        #   both chunks and the reassembler can de-duplicate it.
        carry_frames = self._settings.overlap_ms // self._fmt.frame_ms
        if truncated and remainder:
            self._carry = remainder
        elif truncated and carry_frames:
            self._carry = speech[-carry_frames:]
        else:
            self._carry = []

        self._buffer.clear()
        self._frame_rms.clear()
        self._in_speech = False
        self._silence_frames = 0
        self._last_gap_index = None

        duration = self._fmt.duration_ms(len(speech) * self._fmt.frame_bytes)
        if duration < self._settings.min_utterance_ms:
            return None
        return Utterance(
            pcm=b"".join(speech), duration_ms=duration, truncated=truncated
        )


_SILERO_WINDOW_SAMPLES = 512
_SILERO_CONTEXT_SAMPLES = 64


class SileroVAD:
    """Streaming neural Silero VAD v6 over ONNX Runtime (512-sample @ 16 kHz)."""

    def __init__(
        self,
        settings: VadSettings,
        fmt: PcmFormat,
        *,
        vad_model: Any | None = None,
    ) -> None:
        if fmt.sample_rate != 16000 or fmt.channels != 1:
            raise ValueError("SileroVAD requires 16 kHz mono PCM frames")
        import numpy as np

        if vad_model is None:
            from faster_whisper.vad import get_vad_model

            vad_model = get_vad_model()
        self._np = np
        self._session = vad_model.session
        self._settings = settings
        self._fmt = fmt
        self._in_speech = False
        self._last_frame_is_speech = False
        self._last_prob = 0.0
        self._buffer: list[bytes] = []
        self._frame_probs: list[float] = []
        self._silence_frames = 0
        pad_ms = max(settings.silero_speech_pad_ms, settings.pre_speech_pad_ms)
        pad_frames = pad_ms // fmt.frame_ms
        self._pad: deque[bytes] = deque(maxlen=pad_frames)
        self._carry: list[bytes] = []
        # Streaming ONNX LSTM state + 64-sample context + pending audio samples.
        self._h = np.zeros((1, 1, 128), dtype="float32")
        self._c = np.zeros((1, 1, 128), dtype="float32")
        self._context = np.zeros((1, _SILERO_CONTEXT_SAMPLES), dtype="float32")
        self._sample_queue = np.zeros((0,), dtype="float32")

    @property
    def last_frame_is_speech(self) -> bool:
        return self._last_frame_is_speech

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    def _infer_prob(self, frame: bytes) -> float:
        np = self._np
        f32 = np.frombuffer(frame, dtype=np.int16).astype("float32") / 32768.0
        self._sample_queue = np.concatenate([self._sample_queue, f32])
        while self._sample_queue.shape[0] >= _SILERO_WINDOW_SAMPLES:
            chunk = self._sample_queue[:_SILERO_WINDOW_SAMPLES].reshape(
                1, _SILERO_WINDOW_SAMPLES
            )
            self._sample_queue = self._sample_queue[_SILERO_WINDOW_SAMPLES:]
            x = np.concatenate([self._context, chunk], axis=1)
            self._context = chunk[:, -_SILERO_CONTEXT_SAMPLES:]
            out, self._h, self._c = self._session.run(
                None, {"input": x, "h": self._h, "c": self._c}
            )
            self._last_prob = float(np.asarray(out).reshape(-1)[0])
        return self._last_prob

    def feed(self, frame: bytes) -> Utterance | None:
        if len(frame) != self._fmt.frame_bytes:
            raise ValueError(
                f"frame size mismatch: expected {self._fmt.frame_bytes}, got {len(frame)}"
            )
        prob = self._infer_prob(frame)
        enter_th = float(self._settings.silero_threshold)
        exit_th = max(0.15, enter_th - 0.15)
        is_speech = prob >= (exit_th if self._in_speech else enter_th)
        self._last_frame_is_speech = is_speech

        if is_speech:
            if not self._in_speech:
                self._in_speech = True
                if self._carry:
                    self._buffer.extend(self._carry)
                    self._frame_probs.extend([enter_th] * len(self._carry))
                    self._carry = []
                if self._pad:
                    self._buffer.extend(self._pad)
                    self._frame_probs.extend([0.0] * len(self._pad))
                    self._pad.clear()
            self._buffer.append(frame)
            self._frame_probs.append(prob)
            self._silence_frames = 0
            if self._duration_ms() >= self._settings.max_utterance_ms:
                return self._close(truncated=True)
            return None

        if self._in_speech:
            self._buffer.append(frame)
            self._frame_probs.append(prob)
            self._silence_frames += 1
            if self._silence_ms() >= self._settings.silence_ms_to_close:
                return self._close(truncated=False)
            return None

        if self._carry:
            self._in_speech = True
            self._buffer.extend(self._carry)
            self._frame_probs.extend([enter_th] * len(self._carry))
            self._carry = []
            self._buffer.append(frame)
            self._frame_probs.append(prob)
            self._silence_frames = 1
            return None

        if self._pad.maxlen:
            self._pad.append(frame)
        return None

    def flush(self) -> Utterance | None:
        if self._in_speech:
            return self._close(truncated=False)
        if self._carry:
            self._in_speech = True
            self._buffer.extend(self._carry)
            self._frame_probs.extend(
                [float(self._settings.silero_threshold)] * len(self._carry)
            )
            self._carry = []
            return self._close(truncated=False)
        return None

    def _duration_ms(self) -> int:
        return self._fmt.duration_ms(len(self._buffer) * self._fmt.frame_bytes)

    def _silence_ms(self) -> int:
        return self._silence_frames * self._fmt.frame_ms

    def _snap_index(self) -> int:
        total = len(self._buffer)
        snap_frames = self._settings.snap_window_ms // self._fmt.frame_ms
        if snap_frames <= 0 or total <= 2:
            return total
        start = max(1, total - snap_frames)
        window = self._frame_probs[start:total]
        if not window:
            return total
        # Pick the frame with lowest speech probability inside the snap window.
        min_rel = min(range(len(window)), key=lambda idx: window[idx])
        return start + min_rel + 1

    def _close(self, *, truncated: bool) -> Utterance | None:
        total = len(self._buffer)
        if truncated:
            keep = self._snap_index()
        else:
            post_ms = max(
                self._settings.silero_speech_pad_ms, self._settings.post_speech_pad_ms
            )
            post_frames = max(0, post_ms // self._fmt.frame_ms)
            kept_silence = min(self._silence_frames, post_frames)
            keep = total - (self._silence_frames - kept_silence)
        speech = self._buffer[:keep]
        remainder = self._buffer[keep:]

        carry_frames = self._settings.overlap_ms // self._fmt.frame_ms
        if truncated and remainder:
            self._carry = remainder
        elif truncated and carry_frames:
            self._carry = speech[-carry_frames:]
        else:
            self._carry = []

        self._buffer.clear()
        self._frame_probs.clear()
        self._in_speech = False
        self._silence_frames = 0

        duration = self._fmt.duration_ms(len(speech) * self._fmt.frame_bytes)
        if duration < self._settings.min_utterance_ms:
            return None
        return Utterance(
            pcm=b"".join(speech), duration_ms=duration, truncated=truncated
        )


def build_vad(settings: VadSettings, fmt: PcmFormat) -> EnergyVAD | SileroVAD:
    """Instantiate the configured VAD engine, falling back cleanly to EnergyVAD."""
    if getattr(settings, "engine", "energy") == "silero":
        try:
            return SileroVAD(settings, fmt)
        except Exception as exc:  # noqa: BLE001 - safe fallback
            logger.warning(
                "SileroVAD unavailable (%s); falling back to EnergyVAD",
                str(exc)[:160],
            )
    return EnergyVAD(settings, fmt)
