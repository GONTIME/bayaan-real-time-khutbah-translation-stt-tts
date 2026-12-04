"""Local Whisper ASR adapter (Phase 1, D-6).

Runs `faster-whisper <https://github.com/SYSTRAN/faster-whisper>`_ (CTranslate2)
fully offline on CPU or GPU. This is the accuracy answer to the two real
problems with the cloud/browser paths:

* **Cloud Whisper** costs a round trip per utterance (1-4 s), returns no
  confidence, and sends the khutbah audio off the mosque's network.
* **Browser Web Speech** is cloud-assisted, vendor-dependent, and its accuracy
  on Arabic religious speech is not controllable at all.

Design notes that matter for accuracy (all from the Whisper hallucination
literature, see ``similar_projects/STT_ACCURACY_AND_NO_LOSS_PLAN.md``):

* ``condition_on_previous_text=False`` - the single biggest hallucination fix.
  With it enabled a degenerate decode feeds itself and loops forever.
* ``vad_filter=True`` with Silero - Whisper is trained mostly on subtitles and
  invents boilerplate on non-speech. Never call it on silence.
* ``temperature=0.0`` single pass and ``beam_size`` from config - deterministic,
  reproducible output for a religious broadcast.
* ``no_speech_threshold`` / ``logprob_threshold`` / ``compression_ratio_threshold``
  - Whisper's own "this is not speech / this is a loop" gates.
* ``initial_prompt`` - the Arabic khutbah domain prompt biases the decode toward
  Quran/hadith vocabulary and honorifics instead of inventing Latin text.
* ``avg_logprob`` / ``no_speech_prob`` are returned so the pipeline derives a
  real confidence (the cloud API gives none).

The model is loaded lazily, once, and transcription runs in a worker thread so
the event loop (and therefore the WebSocket frame reader) never blocks. A
missing library or model raises ``ProviderUnavailableError``, exactly like every
other adapter, so the failover chain and the preflight report behave normally
instead of the process crashing at import time.
"""

from __future__ import annotations

import asyncio
import io
import threading
import wave
from typing import Any

from bayaan_server.config import Settings
from bayaan_server.logging_setup import get_logger
from bayaan_server.providers.errors import ProviderUnavailableError
from bayaan_server.providers.interfaces import AsrResult

logger = get_logger(__name__)

PROVIDER_NAME = "whisper_local"

#: Concise domain conditioning prompt. Avoid enumerating honorifics/phrases
#: verbatim so Whisper never echoes the prompt list back on noisy audio.
DEFAULT_ARABIC_PROMPT = "بسم الله الرحمن الرحيم. خطبة جمعة باللغة العربية الفصحى."


def library_available() -> bool:
    """Whether ``faster-whisper`` can be imported (cheap; no model load).

    Used by the §184 preflight so an operator who selected ``whisper_local``
    without installing the extra is told immediately instead of discovering it
    mid-khutbah.
    """
    try:
        import faster_whisper  # noqa: F401,PLC0415 - optional dependency probe

        return True
    except Exception:  # noqa: BLE001 - any import failure means unavailable
        return False


def _wav_bytes(pcm: bytes, sample_rate: int, channels: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)  # int16
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


class WhisperLocalASRProvider:
    """Offline faster-whisper adapter behind the §63 ASRProvider port."""

    def __init__(self, settings: Settings) -> None:
        self.name = PROVIDER_NAME
        self._settings = settings
        cfg = settings.providers
        self._model_name = cfg.whisper_local_model
        self._device = cfg.whisper_local_device
        self._compute_type = cfg.whisper_local_compute_type
        self._beam_size = cfg.whisper_local_beam_size
        self._cpu_threads = cfg.whisper_local_cpu_threads
        self._vad_filter = cfg.whisper_local_vad_filter
        self._prompt = cfg.whisper_local_prompt or DEFAULT_ARABIC_PROMPT
        self._timeout = cfg.whisper_local_timeout_seconds
        self._sample_rate = settings.audio.sample_rate
        self._channels = settings.audio.channels
        # The model is heavy (0.2-3 GB); load it once, lazily, and never twice.
        self._model: Any | None = None
        self._load_lock = threading.Lock()

    @property
    def min_timeout_ms(self) -> int:
        """§87/§185 timeout FLOOR for this adapter — its own decode timeout (R3c).

        The failover runner takes ``max(budget, min_timeout_ms)`` for a route, so
        this declaration is what stops the shared ASR budget from cutting a
        slow-but-working local decode off mid-flight. Before R3c the adapter
        declared nothing — it was the only latency-critical adapter without a
        floor (``libre.py:44``, ``ollama.py:105``, ``ollama_cloud.py:109`` and
        ``piper.py:88`` all declare one) — so ``failover.request_timeout_ms``
        (10 s by default) governed it.

        Measured consequence of the absence, twice and independently: faster-whisper
        ``small`` needed 8.8-14.6 s for a 6.61 s Arabic utterance and was cancelled
        at the 10 s budget with an **empty** error string — an ``asyncio`` timeout,
        not a provider error, which the operator sees as an unexplained failure.
        The offline degraded tier (§58) depends on this route, so the floor is
        declared here rather than left to the shared budget.

        The per-line deadline still wins: the runner applies
        ``min(line_budget, max(budget, this floor))``, so a live line is never
        extended past its deadline by this value.
        """
        return int(self._timeout * 1000)

    # -- model lifecycle -----------------------------------------------------

    def _load_model(self) -> Any:
        """Import + construct the model once. Raises ProviderUnavailableError."""
        with self._load_lock:
            if self._model is not None:
                return self._model
            try:
                from faster_whisper import WhisperModel  # noqa: PLC0415 - optional dep
            except Exception as exc:  # noqa: BLE001 - optional dependency
                raise ProviderUnavailableError(
                    PROVIDER_NAME,
                    "faster-whisper is not installed "
                    "(pip install 'bayaan-server[asr_local]')",
                ) from exc
            try:
                self._model = WhisperModel(
                    self._model_name,
                    device=self._device,
                    compute_type=self._compute_type,
                    cpu_threads=self._cpu_threads,
                )
            except Exception as exc:  # noqa: BLE001 - bad model/device/VRAM
                err_lower = str(exc).lower()
                if self._device in ("auto", "cuda") and (
                    "cublas" in err_lower or "cudnn" in err_lower or "cuda" in err_lower
                ):
                    logger.warning(
                        "CUDA library unavailable (%s); falling back to CPU int8 for faster-whisper",
                        str(exc)[:160],
                    )
                    try:
                        self._model = WhisperModel(
                            self._model_name,
                            device="cpu",
                            compute_type="int8",
                            cpu_threads=self._cpu_threads,
                        )
                    except Exception as cpu_exc:  # noqa: BLE001
                        raise ProviderUnavailableError(
                            PROVIDER_NAME,
                            f"could not load model '{self._model_name}' on "
                            f"{self._device} ({self._compute_type}) or cpu fallback: {cpu_exc}",
                        ) from cpu_exc
                else:
                    raise ProviderUnavailableError(
                        PROVIDER_NAME,
                        f"could not load model '{self._model_name}' on "
                        f"{self._device} ({self._compute_type}): {exc}",
                    ) from exc
            logger.info(
                "local whisper model loaded",
                extra={
                    "event": "whisper_local_loaded",
                    "data": {
                        "model": self._model_name,
                        "device": self._device,
                        "compute_type": self._compute_type,
                    },
                },
            )
            return self._model

    def is_available(self) -> bool:
        """Whether the adapter can transcribe (used by the §184 preflight)."""
        try:
            self._load_model()
            return True
        except ProviderUnavailableError:
            return False

    # -- transcription -------------------------------------------------------

    def _transcribe_sync(self, wav: bytes, source_language: str) -> AsrResult:
        model = self._load_model()
        # Avoid double-running Silero VAD inside faster-whisper when upstream
        # SileroVAD has already segmented the utterance into clean speech.
        use_internal_vad = self._vad_filter and (
            getattr(self._settings.vad, "engine", "energy") != "silero"
        )
        try:
            segments, info = model.transcribe(
                io.BytesIO(wav),
                language=source_language or "ar",
                task="transcribe",
                beam_size=self._beam_size,
                temperature=0.0,
                condition_on_previous_text=False,
                vad_filter=use_internal_vad,
                vad_parameters=(
                    {"min_silence_duration_ms": 300, "speech_pad_ms": 200}
                    if use_internal_vad
                    else None
                ),
                no_speech_threshold=0.6,
                log_prob_threshold=-1.0,
                compression_ratio_threshold=2.4,
                initial_prompt=self._prompt,
                without_timestamps=True,
            )
        except Exception as exc:  # noqa: BLE001 - decode failure is an outage
            raise ProviderUnavailableError(
                PROVIDER_NAME, f"decode failed: {exc}"
            ) from exc

        texts: list[str] = []
        logprobs: list[float] = []
        no_speech: list[float] = []
        ratios: list[float] = []
        try:
            for segment in segments:
                piece = (segment.text or "").strip()
                if piece:
                    texts.append(piece)
                if segment.avg_logprob is not None:
                    logprobs.append(float(segment.avg_logprob))
                if getattr(segment, "no_speech_prob", None) is not None:
                    no_speech.append(float(segment.no_speech_prob))
                if getattr(segment, "compression_ratio", None) is not None:
                    ratios.append(float(segment.compression_ratio))
        except Exception as exc:  # noqa: BLE001 - generator may fail mid-decode
            raise ProviderUnavailableError(
                PROVIDER_NAME, f"decode stream failed: {exc}"
            ) from exc

        text = " ".join(texts).strip()
        return AsrResult(
            text=text,
            language=getattr(info, "language", source_language) or source_language,
            # No score is fabricated here: the pipeline derives one from the
            # decode statistics below (pipeline/asr_quality.py).
            confidence=None,
            avg_logprob=(sum(logprobs) / len(logprobs)) if logprobs else None,
            no_speech_prob=(max(no_speech) if no_speech else None),
            compression_ratio=(max(ratios) if ratios else None),
        )

    async def transcribe(self, audio: bytes, source_language: str = "ar") -> AsrResult:
        if not audio:
            return AsrResult(text="", language=source_language, confidence=None)
        wav = _wav_bytes(audio, self._sample_rate, self._channels)
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._transcribe_sync, wav, source_language),
                timeout=self._timeout,
            )
        except asyncio.TimeoutError as exc:
            raise ProviderUnavailableError(
                PROVIDER_NAME,
                f"transcription exceeded {self._timeout}s "
                f"(model '{self._model_name}' may be too large for {self._device})",
            ) from exc
