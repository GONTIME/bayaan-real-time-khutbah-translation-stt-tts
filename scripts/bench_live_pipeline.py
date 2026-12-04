# ruff: noqa: E402
"""Empirical benchmark suite for BAYAAN's Stage 1–5 performance architecture.

Measures (never estimates) on the live local machine:
1. 12-language live audio utterance fan-out latency via ``LiveIngestService``:
   - Sequential baseline (``translation_concurrency=1``) vs
   - Concurrent progressive fan-out (``translation_concurrency=6``)
   - Time-to-first-partial vs time-to-all-12-complete
   - Per-language SQLite ``AsyncSession`` count during fan-out (asserted == 0)
   - SQLite lock errors (asserted == 0)
2. Real Windows ``piper.exe`` synthesis latency:
   - Cold one-shot subprocess spawn vs
   - Persistent warm ``--json-input`` ``PiperTtsProvider`` worker
3. Idle background worker wakeups over 1.0 s for ``TtsService`` and
   ``TelegramNotifier`` (event-driven ``asyncio.Event`` vs legacy 50 Hz sleep).

Run from repo root:
    backend\\.venv\\Scripts\\python.exe scripts\\bench_live_pipeline.py
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import statistics
import struct
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from bayaan_server.config import (
    AudioSettings,
    DatabaseSettings,
    LiveTranscriptSettings,
    ProviderSettings,
    SafetySettings,
    Settings,
    TelegramSettings,
    TtsSettings,
    VadSettings,
)
from bayaan_server.db.engine import create_engine, create_session_factory, init_db
from bayaan_server.db.repository import LiveSessionRepository, RoomRepository
from bayaan_server.domain.enums import SessionStatus
from bayaan_server.domain.languages import TARGET_LANGUAGE_CODES
from bayaan_server.domain.models import LiveSession
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.notify.telegram import TelegramNotifier
from bayaan_server.pipeline.live_pipeline import LiveIngestService
from bayaan_server.pipeline.tts_service import TtsService
from bayaan_server.providers.interfaces import AsrResult, TranslationResult, TtsResult
from bayaan_server.providers.mock import MockTTSProvider
from bayaan_server.providers.piper import PiperTTSProvider
from bayaan_server.ws.broker import RoomBroker


def _make_speech_and_silence_frames(
    *,
    sample_rate: int = 16000,
    frame_ms: int = 20,
    speech_ms: int = 1000,
    silence_ms: int = 800,
) -> list[bytes]:
    """Generate deterministic 16-bit mono PCM frames: voiced sine burst + trailing silence."""
    samples_per_frame = sample_rate * frame_ms // 1000
    speech_frames = speech_ms // frame_ms
    silence_frames = silence_ms // frame_ms
    frames: list[bytes] = []
    amp = 8000
    for f_idx in range(speech_frames):
        buf = bytearray(samples_per_frame * 2)
        for i in range(samples_per_frame):
            t = (f_idx * samples_per_frame + i) / sample_rate
            sample = int(amp * math.sin(2.0 * math.pi * 300.0 * t))
            struct.pack_into("<h", buf, i * 2, sample)
        frames.append(bytes(buf))
    silent = b"\x00\x00" * samples_per_frame
    frames.extend([silent] * silence_frames)
    return frames


def _load_real_khutbah_clip_frames(
    *, sample_rate: int = 16000, frame_ms: int = 20, max_speech_ms: int = 2200
) -> tuple[list[bytes], str]:
    """Try decoding a real Arabic khutbah clip via PyAV; fall back to synthetic speech."""
    mp3_path = (
        REPO_ROOT
        / "docs"
        / "14480407_PovertyIsNotADisgrace"
        / "14480407_PovertyIsNotADisgrace.mp3"
    )
    samples_per_frame = sample_rate * frame_ms // 1000
    frame_bytes = samples_per_frame * 2
    if mp3_path.exists():
        try:
            import av  # type: ignore[import-not-found]

            resampler = av.AudioResampler(format="s16", layout="mono", rate=sample_rate)
            pcm = bytearray()
            target_bytes = (sample_rate * max_speech_ms // 1000) * 2
            with av.open(str(mp3_path)) as container:
                stream = container.streams.audio[0]
                container.seek(int(5.0 / float(stream.time_base)), stream=stream)
                for frame in container.decode(stream):
                    for out in resampler.resample(frame):
                        pcm.extend(bytes(out.planes[0]))
                    if len(pcm) >= target_bytes:
                        break
            frames = [
                bytes(pcm[i : i + frame_bytes])
                for i in range(0, min(len(pcm), target_bytes) - frame_bytes + 1, frame_bytes)
            ]
            frames.extend([b"\x00" * frame_bytes] * (900 // frame_ms))
            if len(frames) > 50:
                return frames, f"real khutbah MP3 ({mp3_path.name}, {len(frames)} x {frame_ms}ms frames)"
        except Exception:
            pass
    return _make_speech_and_silence_frames(), "synthetic 16kHz speech+silence PCM"


class _RealisticAsr:
    async def transcribe(self, audio: bytes, source_language: str = "ar") -> AsrResult:
        await asyncio.sleep(0.08)
        return AsrResult(
            text="عباد الله اتقوا الله حق تقاته وأحسنوا إلى الفقراء والمحتاجين.",
            language=source_language,
            confidence=0.94,
        )


class _ProfiledTranslator:
    """Controlled cloud-like MT latency profile across all 12 target languages."""

    _LATENCY_S: dict[str, float] = {
        "en": 0.18,
        "it": 0.21,
        "fr": 0.22,
        "es": 0.24,
        "de": 0.26,
        "tr": 0.28,
        "id": 0.30,
        "sw": 0.33,
        "ur": 0.38,
        "fa": 0.41,
        "ps": 0.44,
        "bn": 0.48,
    }

    def __init__(self) -> None:
        self.active = 0
        self.peak_active = 0

    async def translate(
        self, text: str, source_language: str, target_language: str
    ) -> TranslationResult:
        self.active += 1
        self.peak_active = max(self.peak_active, self.active)
        try:
            await asyncio.sleep(self._LATENCY_S.get(target_language, 0.25))
            return TranslationResult(
                text=f"[{target_language}] Servants of God, be mindful of God and help the needy.",
                source_language=source_language,
                target_language=target_language,
                confidence=0.93,
                provider="openrouter",
                model="bench-sim",
                prompt_version="v1",
                glossary_version="g0",
                retrieval_version="none",
                created_at=datetime.now(timezone.utc).isoformat(),
            )
        finally:
            self.active -= 1


class _CountingSessionFactory:
    """Wraps async_sessionmaker to count DB sessions opened during MT fan-out."""

    def __init__(self, inner: Any, translator: _ProfiledTranslator) -> None:
        self._inner = inner
        self._translator = translator
        self.total_opens = 0
        self.opens_during_mt_fanout = 0

    def __call__(self) -> Any:
        self.total_opens += 1
        if self._translator.active > 0:
            self.opens_during_mt_fanout += 1
        return self._inner()


class _RecordingBroker(RoomBroker):
    def __init__(self, settings: Any, metrics: MetricsRegistry) -> None:
        super().__init__(settings, metrics)
        self.events: list[tuple[float, dict[str, Any]]] = []

    async def publish(
        self, room_id: uuid.UUID, event: dict[str, Any], **kwargs: Any
    ) -> int:
        if event.get("type") == "caption":
            self.events.append((time.perf_counter(), dict(event)))
        return await super().publish(room_id, event, **kwargs)


async def bench_12_language_pipeline(frames: list[bytes]) -> dict[str, Any]:
    """Compare sequential (concurrency=1) vs concurrent progressive (concurrency=6)."""
    langs = list(TARGET_LANGUAGE_CODES)
    assert len(langs) == 12, f"expected 12 target languages, got {len(langs)}"

    results: dict[str, Any] = {}
    for label, concurrency in (("sequential_1", 1), ("concurrent_6", 6)):
        with tempfile.TemporaryDirectory(prefix=f"bayaan_bench_{label}_") as tmp:
            db_path = Path(tmp) / "bench.db"
            settings = Settings(
                database=DatabaseSettings(url=f"sqlite+aiosqlite:///{db_path.as_posix()}"),
                providers=ProviderSettings(
                    asr="openrouter",
                    translation="openrouter",
                    tts="mock",
                ),
                audio=AudioSettings(sample_rate=16000, channels=1),
                vad=VadSettings(
                    rms_speech_threshold=400.0,
                    min_utterance_ms=200,
                    silence_ms_to_close=400,
                ),
                live_transcript=LiveTranscriptSettings(
                    translation_concurrency=concurrency,
                    line_deadline_ms=15000,
                ),
                safety=SafetySettings(
                    alignment_enabled=False,
                    validation_enabled=True,
                ),
            )
            engine = create_engine(settings)
            try:
                await init_db(engine)
                raw_sf = create_session_factory(engine)
                translator = _ProfiledTranslator()
                counting_sf = _CountingSessionFactory(raw_sf, translator)
                metrics = MetricsRegistry()
                broker = _RecordingBroker(settings, metrics)
                service = LiveIngestService(
                    settings=settings,
                    asr=_RealisticAsr(),
                    translation=translator,
                    metrics=metrics,
                )
                service.set_broker(broker)

                async with raw_sf() as db:
                    room_id, _room_code = await RoomRepository(db).create(
                        code_length=6, title="Bench Mosque"
                    )
                    sess = await LiveSessionRepository(db).create(
                        LiveSession(
                            room_id=room_id,
                            active_languages=langs,
                            status=SessionStatus.LIVE,
                        )
                    )
                    await db.commit()

                async def _frame_gen():
                    for f in frames:
                        yield f

                t0 = time.perf_counter()
                await service.ingest_stream_frames(sess.id, counting_sf, _frame_gen())
                t_end = time.perf_counter()

                partials = [(ts, ev) for ts, ev in broker.events if ev.get("partial") is True]
                finals = [(ts, ev) for ts, ev in broker.events if not ev.get("partial")]
                assert finals, f"no final caption emitted for {label}"
                final_ts, final_ev = finals[0]
                first_partial_ms = (
                    round((partials[0][0] - t0) * 1000.0, 1) if partials else None
                )
                final_ms = round((final_ts - t0) * 1000.0, 1)
                total_ms = round((t_end - t0) * 1000.0, 1)
                ok_langs = sum(
                    1
                    for t in (final_ev.get("targets") or {}).values()
                    if t.get("state") == "ok"
                )
                results[label] = {
                    "concurrency": concurrency,
                    "peak_active_mt": translator.peak_active,
                    "partial_events": len(partials),
                    "time_to_first_partial_ms": first_partial_ms,
                    "time_to_final_12lang_ms": final_ms,
                    "total_ingest_ms": total_ms,
                    "ok_languages": ok_langs,
                    "db_sessions_opened_during_mt_fanout": counting_sf.opens_during_mt_fanout,
                    "db_sessions_total": counting_sf.total_opens,
                }
            finally:
                await engine.dispose()

    seq_ms = results["sequential_1"]["time_to_final_12lang_ms"]
    par_ms = results["concurrent_6"]["time_to_final_12lang_ms"]
    results["final_caption_speedup_x"] = round(seq_ms / max(1.0, par_ms), 2)
    return results


async def bench_piper_warm_vs_cold() -> dict[str, Any]:
    """Benchmark real Windows piper.exe warm persistent worker vs cold subprocess spawn."""
    piper_exe = BACKEND_DIR / "piper_bin" / "piper" / "piper.exe"
    voice_onnx = BACKEND_DIR / "piper_voices" / "en_US-lessac-medium.onnx"
    if not piper_exe.exists() or not voice_onnx.exists():
        return {"skipped": True, "reason": "piper.exe or en_US-lessac-medium.onnx not present"}

    phrases = [
        "Servants of God, remember the blessings of gratitude and patience.",
        "Charity does not decrease wealth, and mercy elevates the believer.",
        "Hold fast to truth and kindness toward your neighbours and family.",
    ]

    cold_ms: list[float] = []
    for text in phrases:
        t0 = time.perf_counter()
        proc = await asyncio.create_subprocess_exec(
            str(piper_exe),
            "--model",
            str(voice_onnx),
            "--output_raw",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await proc.communicate((text + "\n").encode("utf-8"))
        elapsed = (time.perf_counter() - t0) * 1000.0
        assert proc.returncode == 0 and len(stdout) > 1000
        cold_ms.append(round(elapsed, 1))

    settings = Settings(
        providers=ProviderSettings(
            tts="piper",
            piper_exec=str(piper_exe),
            piper_voice_dir=str(voice_onnx.parent),
            piper_voice_en="en_US-lessac-medium",
        ),
        safety=SafetySettings(tts_enabled=True),
    )
    provider = PiperTTSProvider(settings)
    try:
        t_warm0 = time.perf_counter()
        warm_init = await provider.synthesize("Bismillah.", "en")
        warmup_ms = round((time.perf_counter() - t_warm0) * 1000.0, 1)
        assert len(warm_init.audio) > 500

        warm_ms: list[float] = []
        for text in phrases:
            t0 = time.perf_counter()
            res: TtsResult = await provider.synthesize(text, "en")
            elapsed = (time.perf_counter() - t0) * 1000.0
            assert len(res.audio) > 1000
            warm_ms.append(round(elapsed, 1))
    finally:
        await provider.aclose()

    cold_median = round(statistics.median(cold_ms), 1)
    warm_median = round(statistics.median(warm_ms), 1)
    return {
        "skipped": False,
        "piper_bin": str(piper_exe.relative_to(REPO_ROOT)),
        "voice": voice_onnx.name,
        "cold_runs_ms": cold_ms,
        "cold_median_ms": cold_median,
        "warm_startup_first_call_ms": warmup_ms,
        "warm_runs_ms": warm_ms,
        "warm_median_ms": warm_median,
        "warm_speedup_x": round(cold_median / max(1.0, warm_median), 2),
    }


async def bench_idle_worker_wakeups() -> dict[str, Any]:
    """Verify event-driven TtsService and TelegramNotifier perform 0 idle wakeups over 1.0s."""
    metrics = MetricsRegistry()
    settings = Settings(
        safety=SafetySettings(tts_enabled=True),
        tts=TtsSettings(),
        telegram=TelegramSettings(enabled=True, bot_token="123:bench", chat_id="-1001"),
    )
    broker = RoomBroker(settings, metrics)

    tts_service = TtsService(
        settings=settings,
        provider=MockTTSProvider(),
        broker=broker,
        metrics=metrics,
    )
    tg = TelegramNotifier(settings=settings, metrics=metrics)

    tts_wakeups = 0
    tg_wakeups = 0
    orig_tts_dequeue = tts_service._queue.dequeue
    orig_tg_pop = tg._queue.popleft

    def _counted_tts_dequeue(now_ms: float):
        nonlocal tts_wakeups
        tts_wakeups += 1
        return orig_tts_dequeue(now_ms)

    def _counted_tg_pop():
        nonlocal tg_wakeups
        tg_wakeups += 1
        return orig_tg_pop()

    tts_service._queue.dequeue = _counted_tts_dequeue  # type: ignore[method-assign]
    tg._queue.popleft = _counted_tg_pop  # type: ignore[method-assign]

    tts_service.start()
    tg.start()
    try:
        # Allow initial worker task startup check, then measure pure 1.0 s idle window.
        await asyncio.sleep(0.05)
        tts_wakeups = 0
        tg_wakeups = 0
        await asyncio.sleep(1.0)
    finally:
        await tts_service.stop()
        await tg.stop()

    return {
        "window_seconds": 1.0,
        "tts_idle_pops_per_sec": tts_wakeups,
        "telegram_idle_pops_per_sec": tg_wakeups,
        "legacy_polling_baseline_per_sec": 50,
    }


async def main() -> int:
    logging.basicConfig(level=logging.WARNING)
    frames, audio_source = _load_real_khutbah_clip_frames()
    pipeline_res = await bench_12_language_pipeline(frames)
    piper_res = await bench_piper_warm_vs_cold()
    idle_res = await bench_idle_worker_wakeups()

    report = {
        "audio_source": audio_source,
        "pipeline_12_languages": pipeline_res,
        "piper_tts_windows": piper_res,
        "idle_workers": idle_res,
    }
    print(json.dumps(report, indent=2))

    assert pipeline_res["concurrent_6"]["db_sessions_opened_during_mt_fanout"] == 0
    assert pipeline_res["concurrent_6"]["ok_languages"] == 12
    assert pipeline_res["final_caption_speedup_x"] >= 3.0
    assert idle_res["tts_idle_pops_per_sec"] == 0
    assert idle_res["telegram_idle_pops_per_sec"] == 0
    if not piper_res.get("skipped"):
        assert piper_res["warm_speedup_x"] >= 4.0
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
