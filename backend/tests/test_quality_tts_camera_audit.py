"""Focused regression & integration tests for the ASR/VAD, Neural TTS, Camera, and UI/Watchdog audit fixes."""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest

from bayaan_server.audio.format import PcmFormat
from bayaan_server.audio.vad import EnergyVAD, SileroVAD, build_vad
from bayaan_server.config import (
    AlertsSettings,
    AsrQualitySettings,
    DatabaseSettings,
    FailoverSettings,
    LiveTranscriptSettings,
    ProviderSettings,
    SafetySettings,
    Settings,
    TtsSettings,
    VadSettings,
    ValidationSettings,
)
from bayaan_server.domain.enums import ContentType, SafetyDecision
from bayaan_server.domain.tts import TtsCandidate
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.ops.alerts import AlertBus
from bayaan_server.ops.health import ServiceHealth
from bayaan_server.ops.watchdog import AUDIO_FRAMES_COUNTER, WatchdogService
from bayaan_server.pipeline.asr_quality import assess, estimate_confidence
from bayaan_server.pipeline.live_pipeline import LiveIngestService
from bayaan_server.pipeline.tts_service import TtsService
from bayaan_server.pipeline.validators import Validator
from bayaan_server.providers.edge_tts import EdgeTTSProvider
from bayaan_server.providers.errors import (
    ProviderLanguageUnsupportedError,
    ProviderOutageError,
)
from bayaan_server.providers.failover import CircuitState, build_failover_runners
from bayaan_server.providers.interfaces import TranslationResult, TtsResult
from bayaan_server.providers.kokoro_tts import KokoroTTSProvider
from bayaan_server.providers.registry import build_providers
from bayaan_server.providers.whisper import DEFAULT_WHISPER_PROMPT, WhisperASRProvider

from .conftest import expect_ws_close, make_client


def _pcm_tone(duration_ms: int, amp: int = 8000, rate: int = 16000) -> bytes:
    n = int(rate * duration_ms / 1000)
    t = np.arange(n, dtype=np.float32) / rate
    wave = (amp * np.sin(2.0 * np.pi * 240.0 * t)).astype("<i2")
    return wave.tobytes()


def _pcm_silence(duration_ms: int, rate: int = 16000) -> bytes:
    n = int(rate * duration_ms / 1000)
    return b"\x00\x00" * n


def _cut_frames(pcm: bytes, frame_bytes: int) -> list[bytes]:
    return [pcm[i : i + frame_bytes] for i in range(0, len(pcm) - frame_bytes + 1, frame_bytes)]


# --------------------------------------------------------------------------- #
# 1. VAD (Silero + adaptive EnergyVAD)
# --------------------------------------------------------------------------- #


def test_build_vad_selects_silero_and_energy_cleanly() -> None:
    fmt = PcmFormat(sample_rate=16000, channels=1)
    silero = build_vad(VadSettings(engine="silero"), fmt)
    assert isinstance(silero, SileroVAD)

    energy = build_vad(VadSettings(engine="energy"), fmt)
    assert isinstance(energy, EnergyVAD)


def test_adaptive_energy_vad_snaps_capped_utterance_and_flushes() -> None:
    fmt = PcmFormat(sample_rate=16000, channels=1)
    vad = EnergyVAD(
        VadSettings(
            engine="energy",
            adaptive_noise_floor=True,
            rms_speech_threshold=300,
            max_utterance_ms=1000,
            min_utterance_ms=200,
            snap_window_ms=400,
            post_speech_pad_ms=80,
        ),
        fmt,
    )
    # 200ms background noise -> speech -> dip -> speech until cap triggers
    pcm = (
        _pcm_silence(200)
        + _pcm_tone(650, amp=6000)
        + _pcm_tone(80, amp=1200)
        + _pcm_tone(500, amp=6000)
    )
    emitted = []
    for frame in _cut_frames(pcm, fmt.frame_bytes):
        utt = vad.feed(frame)
        if utt is not None:
            emitted.append(utt)
    tail = vad.flush()
    if tail is not None:
        emitted.append(tail)

    assert len(emitted) >= 1
    assert emitted[0].truncated is True


# --------------------------------------------------------------------------- #
# 2. ASR quality: calibrated confidence & prompt-echo rejection
# --------------------------------------------------------------------------- #


def test_asr_quality_calibrated_confidence_and_prompt_echo() -> None:
    # Mild no_speech_prob <= 0.45 should not crush an otherwise confident decode.
    conf_clean = estimate_confidence(-0.25, no_speech_prob=0.35, compression_ratio=1.2)
    assert conf_clean is not None
    assert conf_clean > 0.72

    # Severe no_speech_prob > 0.45 is still penalized smoothly.
    conf_noisy = estimate_confidence(-0.25, no_speech_prob=0.85, compression_ratio=1.2)
    assert conf_noisy is not None
    assert conf_noisy < conf_clean

    # Verbatim prompt echo on audio must be rejected as hallucination_prompt_echo.
    res = assess(
        DEFAULT_WHISPER_PROMPT,
        duration_ms=800,
        settings=AsrQualitySettings(),
        prompt=DEFAULT_WHISPER_PROMPT,
    )
    assert res.usable is False
    assert res.reason == "hallucination_prompt_echo"


# --------------------------------------------------------------------------- #
# 3. WhisperASRProvider OpenRouter JSON input_audio path
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_whisper_openrouter_uses_json_input_audio_and_caches_minimal_fallback(
    monkeypatch,
) -> None:
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        # Simulate OpenRouter rejecting response_format once -> minimal JSON cached.
        if "response_format" in body:
            return httpx.Response(400, json={"error": "unsupported response_format"})
        return httpx.Response(
            200,
            json={
                "text": "إن الحمد لله نحمده",
                "segments": [{"avg_logprob": -0.2, "no_speech_prob": 0.05}],
            },
        )

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def _client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _client)

    settings = Settings(
        providers=ProviderSettings(
            whisper_endpoint="https://openrouter.ai/api/v1/audio/transcriptions",
            whisper_api_key="or-test-key",
            whisper_model="openai/gpt-4o-mini-transcribe",
        )
    )
    provider = WhisperASRProvider(settings)
    try:
        r1 = await provider.transcribe(_pcm_tone(300), "ar")
        assert r1.text == "إن الحمد لله نحمده"
        assert len(seen_payloads) == 2
        assert "response_format" in seen_payloads[0]
        assert "response_format" not in seen_payloads[1]

        # Second call skips response_format immediately (1 round-trip).
        r2 = await provider.transcribe(_pcm_tone(300), "ar")
        assert r2.text == "إن الحمد لله نحمده"
        assert len(seen_payloads) == 3
        assert seen_payloads[2]["input_audio"]["format"] == "wav"
        assert "response_format" not in seen_payloads[2]
    finally:
        await provider.aclose()


# --------------------------------------------------------------------------- #
# 4. EdgeTTSProvider unit contract (mocked stream)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_edge_tts_provider_contracts(monkeypatch) -> None:
    provider = EdgeTTSProvider(Settings())

    async def fake_stream(text: str, voice: str) -> bytes:
        assert voice == "it-IT-ElsaNeural"
        return b"ID3-mock-mp3-payload" * 16

    monkeypatch.setattr(provider, "_stream_mp3", fake_stream)
    res = await provider.synthesize("La pace sia con voi.", "it")
    assert res.audio_format == "audio/mpeg"
    assert res.sample_rate == 24000
    assert res.voice == "it-IT-ElsaNeural"
    assert res.duration_ms >= 100

    with pytest.raises(ProviderLanguageUnsupportedError):
        await provider.synthesize("Hello", "xx")

    async def empty_stream(text: str, voice: str) -> bytes:
        return b""

    monkeypatch.setattr(provider, "_stream_mp3", empty_stream)
    with pytest.raises(ProviderOutageError):
        await provider.synthesize("La pace", "it")


# --------------------------------------------------------------------------- #
# 5 & 6. KokoroTTSProvider + 3-tier TTS failover (edge_tts -> kokoro -> piper)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_kokoro_offline_and_language_skip_leaves_breaker_closed() -> None:
    kokoro_dir = Path(__file__).resolve().parents[1] / "kokoro_voices"
    if not (kokoro_dir / "kokoro-v1.0.int8.onnx").is_file():
        pytest.skip("kokoro_voices ONNX bundle not downloaded")

    provider = KokoroTTSProvider(Settings())
    it_res = await provider.synthesize("La pace sia con voi.", "it")
    assert it_res.audio_format == "pcm_s16le"
    assert it_res.sample_rate == 24000
    assert it_res.voice == "if_sara"
    assert len(it_res.audio) > 4000

    en_res = await provider.synthesize("Peace be upon you.", "en")
    assert en_res.audio_format == "pcm_s16le"
    assert en_res.sample_rate == 24000

    with pytest.raises(ProviderLanguageUnsupportedError):
        await provider.synthesize("السلام عليكم", "ar")


@pytest.mark.asyncio
async def test_three_tier_tts_failover_chain_and_unsupported_language_handling() -> None:
    class _FailingEdge:
        name = "edge_tts"

        async def synthesize(self, text: str, target_language: str) -> TtsResult:
            raise ProviderOutageError("edge_tts", "offline")

    class _MockKokoro:
        name = "kokoro"

        async def synthesize(self, text: str, target_language: str) -> TtsResult:
            if target_language == "ar":
                raise ProviderLanguageUnsupportedError("kokoro", "ar")
            return TtsResult(
                audio=b"\x10\x00" * 240,
                audio_format="pcm_s16le",
                voice="if_sara",
                sample_rate=24000,
                duration_ms=10,
            )

    class _MockPiper:
        name = "piper"

        async def synthesize(self, text: str, target_language: str) -> TtsResult:
            return TtsResult(
                audio=b"\x20\x00" * 220,
                audio_format="pcm_s16le",
                voice=f"piper-{target_language}",
                sample_rate=22050,
                duration_ms=10,
            )

    settings = Settings(
        failover=FailoverSettings(failure_threshold=1),
        providers=ProviderSettings(
            asr="mock",
            translation="mock",
            tts="edge_tts",
            tts_fallback="kokoro",
            tts_secondary_fallback="piper",
        ),
    )
    metrics = MetricsRegistry()
    alerts = AlertBus(settings.alerts, metrics)
    runners = build_failover_runners(
        settings,
        alerts,
        metrics,
        factories={
            "asr": {"mock": lambda s: build_providers(Settings()).asr},
            "translation": {"mock": lambda s: build_providers(Settings()).translation},
            "tts": {
                "edge_tts": lambda s: _FailingEdge(),
                "kokoro": lambda s: _MockKokoro(),
                "piper": lambda s: _MockPiper(),
            },
        },
    )
    tts_runner = runners["tts"]

    # Edge outage + Italian -> served by Kokoro (tier 2)
    it_out = await tts_runner.call(lambda p: p.synthesize("Ciao", "it"))
    assert it_out.voice == "if_sara"

    # Arabic unsupported by Kokoro -> delegated to Piper (tier 3), Kokoro circuit stays CLOSED!
    ar_out = await tts_runner.call(lambda p: p.synthesize("السلام", "ar"))
    assert ar_out.voice == "piper-ar"

    kokoro_route = [r for r in tts_runner._routes if r.name == "kokoro"][0]
    assert kokoro_route.breaker.state is CircuitState.CLOSED


# --------------------------------------------------------------------------- #
# 7. /ws/rooms/{code}/camera binary WS auth + credit pacing
# --------------------------------------------------------------------------- #


def _start_live_room(client) -> tuple[str, str, str]:
    login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin"})
    assert login.status_code == 200
    op_tok = login.json()["access_token"]
    started = client.post(
        "/api/v1/rooms/start",
        json={"active_languages": ["it"]},
        headers={"Authorization": f"Bearer {op_tok}"},
    ).json()
    sid = started["session_id"]
    code = started["code"]
    client.post(f"/api/v1/sessions/{sid}/status", json={"status": "READY"})
    client.post(f"/api/v1/sessions/{sid}/status", json={"status": "LIVE"})
    info = client.get(f"/api/v1/rooms/{code}").json()
    return op_tok, sid, info["visitor_token"] if "visitor_token" in info else "", code


def test_room_camera_ws_auth_credit_pacing_and_cleanup(tmp_path) -> None:
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/cam_ws.db"),
    )
    jpeg1 = b"\xff\xd8" + b"frame-one" + b"\xff\xd9"
    jpeg2 = b"\xff\xd8" + b"frame-two" + b"\xff\xd9"
    jpeg3 = b"\xff\xd8" + b"frame-three" + b"\xff\xd9"

    with make_client(settings) as client:
        login = client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": "admin"}
        )
        op_tok = login.json()["access_token"]
        headers = {"Authorization": f"Bearer {op_tok}"}
        started = client.post(
            "/api/v1/rooms/start",
            json={"active_languages": ["it"]},
            headers=headers,
        ).json()
        sid = started["session_id"]
        code = started["code"]
        assert client.post(
            f"/api/v1/sessions/{sid}/status", json={"status": "READY"}, headers=headers
        ).status_code == 200
        assert client.post(
            f"/api/v1/sessions/{sid}/status", json={"status": "LIVE"}, headers=headers
        ).status_code == 200
        room_info = client.get(f"/api/v1/rooms/{code}").json()
        vtok = room_info["visitor_token"]

        # Invalid visitor token rejected with 4401.
        with client.websocket_connect(
            f"/ws/rooms/{code}/camera?token=bad-token"
        ) as bad_ws:
            expect_ws_close(bad_ws, 4401)

        with client.websocket_connect(
            f"/ws/sessions/{sid}/camera?token={op_tok}"
        ) as pub_ws, client.websocket_connect(
            f"/ws/rooms/{code}/camera?token={vtok}"
        ) as view_ws:
            pub_ws.send_bytes(jpeg1)
            assert view_ws.receive_bytes() == jpeg1

            pub_ws.send_bytes(jpeg2)
            assert view_ws.receive_bytes() == jpeg2

            # Initial 2 credits exhausted -> send ack "1" to unlock frame 3.
            view_ws.send_text("1")
            pub_ws.send_bytes(jpeg3)
            assert view_ws.receive_bytes() == jpeg3


# --------------------------------------------------------------------------- #
# 8. Watchdog audio counter init & raw_arabic hamza preservation
# --------------------------------------------------------------------------- #


def test_live_pipeline_initializes_audio_counter_for_watchdog_and_preserves_hamza(
    tmp_path,
) -> None:
    metrics = MetricsRegistry()
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/pipe.db"),
        alerts=AlertsSettings(enabled=True, min_severity="info"),
        failover=FailoverSettings(heartbeat_timeout_ms=15_000, watchdog_interval_ms=5_000),
        live_transcript=LiveTranscriptSettings(line_deadline_ms=6_000),
        providers=ProviderSettings(asr="mock", translation="mock", tts="mock"),
    )
    alerts = AlertBus(settings.alerts, metrics)
    providers = build_providers(settings, alerts=alerts, metrics=metrics)
    LiveIngestService(
        settings,
        asr=providers.asr,
        translation=providers.translation,
        metrics=metrics,
        alerts=alerts,
    )

    # Initializing LiveIngestService must pre-register bayaan_audio_frames_total = 0.0
    # so WatchdogService stays FULL on idle / demo-line sessions.
    assert metrics.snapshot()["counters"].get(AUDIO_FRAMES_COUNTER) == 0.0

    now = [1000.0]
    health = ServiceHealth(settings, alerts=alerts, metrics=metrics, now_ms=lambda: now[0])
    watchdog = WatchdogService(
        settings,
        health,
        alerts,
        {"translation": SimpleNamespace(reset=lambda: None, state=CircuitState.CLOSED)},
        metrics,
        now_ms=lambda: now[0],
    )
    watchdog.tick()
    now[0] += 30_000.0
    watchdog.tick()
    assert watchdog.tripped == set()
    assert health.mode.value == "full"

    # raw_arabic preserves hamzas on broadcast caption payloads via the real room WS!
    with make_client(settings) as client:
        login = client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": "admin"}
        )
        op_tok = login.json()["access_token"]
        headers = {"Authorization": f"Bearer {op_tok}"}
        started = client.post(
            "/api/v1/rooms/start",
            json={"active_languages": ["en"]},
            headers=headers,
        ).json()
        sid = started["session_id"]
        code = started["code"]
        assert client.post(
            f"/api/v1/sessions/{sid}/status", json={"status": "READY"}, headers=headers
        ).status_code == 200
        assert client.post(
            f"/api/v1/sessions/{sid}/status", json={"status": "LIVE"}, headers=headers
        ).status_code == 200
        vtok = client.get(f"/api/v1/rooms/{code}").json()["visitor_token"]

        with client.websocket_connect(f"/ws/rooms/{code}?token={vtok}") as room_ws:
            hello = room_ws.receive_json()
            assert hello["type"] == "hello"

            post = client.post(
                f"/api/v1/sessions/{sid}/transcript",
                json={
                    "arabic": "الأمانة عظيمة في الإسلام",
                    "client_utterance_id": str(uuid.uuid4()),
                },
                headers=headers,
            )
            assert post.status_code in (200, 201), post.text

            caption_ev = None
            for _ in range(10):
                msg = room_ws.receive_json()
                if msg.get("type") == "caption" and not msg.get("partial"):
                    caption_ev = msg
                    break
            assert caption_ev is not None
            assert caption_ev["arabic"] == "الأمانة عظيمة في الإسلام"


# --------------------------------------------------------------------------- #
# 9. Control Panel Enum choices & option descriptions
# --------------------------------------------------------------------------- #


def test_control_panel_enum_select_and_complete_descriptions() -> None:
    backend_root = Path(__file__).resolve().parents[1]
    if str(backend_root) not in sys.path:
        sys.path.insert(0, str(backend_root))
    from tools import control_panel

    vp_field = SafetySettings.model_fields["verification_profile"]
    kind, choices = control_panel._option_type(vp_field)
    assert kind == "select"
    assert choices == ["full_verification", "general_speech_without_mt_score"]

    opts = control_panel.build_options()
    missing = [o["key"] for o in opts if not o["description"]]
    assert missing == [], f"Options missing description: {missing}"


# --------------------------------------------------------------------------- #
# 10. English TTS delivery, unexpected_addition slack, & concurrent synthesis
# --------------------------------------------------------------------------- #


def test_short_arabic_to_english_translation_not_flagged_as_unexpected_addition() -> None:
    validator = Validator(ValidationSettings())
    src = "الحمد لله رب العالمين، الرحمن الرحيم"
    en_faithful = (
        "All praise is due to Allah, Lord of the worlds, "
        "the Most Gracious, the Most Merciful."
    )
    verdict = validator.validate(src, en_faithful, "en")
    assert verdict.decision is SafetyDecision.ALLOW
    assert verdict.warnings == []

    # Genuinely inflated commentary still triggers unexpected_addition.
    bloated = (
        "All praise is due to Allah and please remember to listen carefully "
        "to this very long extra commentary sentence that was definitely added "
        "by the translator even though it was never said in Arabic."
    )
    bloated_verdict = validator.validate(src, bloated, "en")
    assert any(w.code == "unexpected_addition" for w in bloated_verdict.warnings)


@pytest.mark.asyncio
async def test_tts_service_synthesizes_it_and_en_concurrently_preserving_per_lang_order() -> None:
    class _LangTimingProvider:
        async def synthesize(self, text: str, target_language: str) -> TtsResult:
            if target_language == "it":
                await asyncio.sleep(0.25)
            else:
                await asyncio.sleep(0.01)
            return TtsResult(
                audio=b"\x10\x00" * 160,
                audio_format="pcm_s16le",
                voice=f"voice-{target_language}",
                sample_rate=24000,
                duration_ms=10,
            )

    class _SpyBroker:
        def __init__(self) -> None:
            self.published: list[tuple[int, str]] = []

        async def publish(
            self, room_id, event: dict, *, language: str | None = None
        ) -> None:
            self.published.append((event["sequence"], event["language"]))

        def language_counts(self) -> dict[str, int]:
            return {}

    settings = Settings(
        safety=SafetySettings(tts_enabled=True),
        tts=TtsSettings(require_translation_confidence=False),
    )
    broker = _SpyBroker()
    service = TtsService(settings, _LangTimingProvider(), broker, MetricsRegistry())
    room_id = uuid.uuid4()

    def _cand(lang: str) -> TtsCandidate:
        return TtsCandidate(
            text="hello",
            language=lang,
            content_type=ContentType.GENERAL,
            safety_decision=SafetyDecision.ALLOW,
            validation_decision=SafetyDecision.ALLOW,
            translation_confidence=None,
            age_ms=0,
        )

    await service.enqueue_for_room(room_id, 1, _cand("it"))
    await service.enqueue_for_room(room_id, 1, _cand("en"))
    await service.enqueue_for_room(room_id, 2, _cand("en"))
    service.start()
    try:
        for _ in range(100):
            if len(broker.published) >= 3:
                break
            await asyncio.sleep(0.02)
    finally:
        await service.stop()

    assert len(broker.published) == 3
    # Both English events finish before slow Italian finishes!
    assert broker.published[0] == (1, "en")
    assert broker.published[1] == (2, "en")
    assert broker.published[2] == (1, "it")


def test_english_and_italian_tts_both_deliver_audio_on_default_demo_line(
    tmp_path, monkeypatch
) -> None:
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/en_it_tts.db"),
        safety=SafetySettings(tts_enabled=True),
        tts=TtsSettings(require_translation_confidence=False),
        providers=ProviderSettings(asr="mock", translation="mock", tts="mock"),
    )

    with make_client(settings) as client:
        async def _fake_translate(text: str, source_language: str, target_language: str):
            out = (
                "All praise is due to Allah, Lord of the worlds, the Most Gracious, the Most Merciful."
                if target_language == "en"
                else "Lode ad Allah, Signore dei mondi, il Compassionevole, il Misericordioso"
            )
            return TranslationResult(
                text=out,
                source_language=source_language,
                target_language=target_language,
                confidence=None,
                provider="test",
                model="test-mt",
                prompt_version="1",
                glossary_version="1",
                retrieval_version="none",
                created_at="2026-12-04T00:00:00Z",
            )

        monkeypatch.setattr(client.app.state.service.ingest_service._translation, "translate", _fake_translate)

        login = client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": "admin"}
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        started = client.post(
            "/api/v1/rooms/start",
            json={"active_languages": ["it", "en"]},
            headers=headers,
        ).json()
        sid = started["session_id"]
        code = started["code"]
        assert (
            client.post(
                f"/api/v1/sessions/{sid}/status",
                json={"status": "READY"},
                headers=headers,
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/v1/sessions/{sid}/status",
                json={"status": "LIVE"},
                headers=headers,
            ).status_code
            == 200
        )
        vtok = client.get(f"/api/v1/rooms/{code}").json()["visitor_token"]

        with (
            client.websocket_connect(f"/ws/rooms/{code}?lang=en&token={vtok}") as ws_en,
            client.websocket_connect(f"/ws/rooms/{code}?lang=it&token={vtok}") as ws_it,
        ):
            assert ws_en.receive_json()["type"] == "hello"
            assert ws_it.receive_json()["type"] == "hello"

            post = client.post(
                f"/api/v1/sessions/{sid}/demo-line",
                json={"arabic": "الحمد لله رب العالمين، الرحمن الرحيم"},
                headers=headers,
            )
            assert post.status_code in (200, 201), post.text

            en_caption = None
            en_audio = None
            for _ in range(15):
                ev = ws_en.receive_json()
                if ev.get("type") == "caption" and not ev.get("partial"):
                    en_caption = ev
                elif ev.get("type") == "audio":
                    en_audio = ev
                if en_caption and en_audio:
                    break

            it_caption = None
            it_audio = None
            for _ in range(15):
                ev = ws_it.receive_json()
                if ev.get("type") == "caption" and not ev.get("partial"):
                    it_caption = ev
                elif ev.get("type") == "audio":
                    it_audio = ev
                if it_caption and it_audio:
                    break

            assert en_caption is not None
            assert en_caption["targets"]["en"]["speak"] is True
            assert en_caption["targets"]["it"]["speak"] is True
            assert en_audio is not None and en_audio["language"] == "en"
            assert it_audio is not None and it_audio["language"] == "it"
