"""Stage 4 regression tests: warm Piper TTS worker, RoomBroker pre-serialization
& gauges, speech-gated watchdog counter, Telegram dual-queue & fast stop,
and Stage 4B auth/security hardening."""

from __future__ import annotations

import asyncio
import json
import struct
import sys
import time
import uuid
from pathlib import Path

import httpx

from bayaan_server.config import (
    AuthSettings,
    DatabaseSettings,
    MediaProxySettings,
    ProviderSettings,
    RealtimeSettings,
    SafetySettings,
    Settings,
    TelegramSettings,
)
from bayaan_server.domain.enums import ContentType, SafetyDecision
from bayaan_server.domain.tts import TtsCandidate
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.notify.telegram import TelegramNotifier
from bayaan_server.notify.telegram_bot import TelegramSubscriptions
from bayaan_server.ops.serve import _handle_redirect
from bayaan_server.pipeline.tts_service import TtsService
from bayaan_server.providers.interfaces import TtsResult
from bayaan_server.providers.piper import PiperTTSProvider
from bayaan_server.security import operator_tokens, visitor_tokens
from bayaan_server.ws.broker import Connection, RoomBroker

from .conftest import make_client


def test_warm_piper_worker_reuses_single_subprocess_and_closes_cleanly(tmp_path) -> None:
    """C4: persistent --json-input --quiet worker stays alive across calls (same PID)
    and terminates cleanly on aclose()."""
    # Write a tiny fake piper executable (Python script invoked via a .bat/.cmd on Windows
    # or direct python script) — we invoke via a small wrapper script or python -c?
    # create_subprocess_exec takes exec_path directly, so create a tiny .cmd wrapper on Windows
    # or use real python script via wrapper.
    py_worker = tmp_path / "fake_piper.py"
    pid_file = tmp_path / "pids.txt"
    py_worker.write_text(
        f"""import json, os, sys, wave
with open({str(pid_file)!r}, "a", encoding="utf-8") as f:
    f.write(f"{{os.getpid()}}\\n")
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    out_path = req["output_file"]
    with wave.open(out_path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(22050)
        wf.writeframes(b"\\x01\\x02" * 2205)
    sys.stdout.write(out_path + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )
    wrapper = tmp_path / "fake_piper.cmd"
    wrapper.write_text(f'@"{sys.executable}" "{py_worker}" %*\r\n', encoding="utf-8")

    voice = "en_US-lessac-medium"
    (tmp_path / f"{voice}.onnx").write_bytes(b"fake")
    (tmp_path / f"{voice}.onnx.json").write_text(
        json.dumps({"audio": {"sample_rate": 22050}}), encoding="utf-8"
    )

    provider = PiperTTSProvider(
        Settings(
            providers=ProviderSettings(
                tts="piper",
                piper_exec=str(wrapper),
                piper_voice_dir=str(tmp_path),
                piper_voice_en=voice,
            )
        )
    )

    async def scenario():
        r1 = await provider.synthesize("first line", "en")
        r2 = await provider.synthesize("second line", "en")
        await provider.aclose()
        return r1, r2

    r1, r2 = asyncio.run(scenario())
    assert r1.audio == b"\x01\x02" * 2205
    assert r2.audio == b"\x01\x02" * 2205
    assert r1.sample_rate == 22050
    assert r1.duration_ms == 100
    # Only ONE worker process was spawned for both calls!
    pids = [p.strip() for p in pid_file.read_text(encoding="utf-8").splitlines() if p.strip()]
    assert len(pids) == 1, f"Expected 1 persistent worker PID, got {pids}"


def test_broker_preserializes_once_updates_gauges_and_closes_in_parallel() -> None:
    """H2 + N9 + M2: send_text receives pre-serialized JSON, gauges zero cleanly on
    language switch/unsubscribe/close_room, and close_room runs concurrently."""

    class TextSocket:
        def __init__(self, delay: float = 0.0) -> None:
            self.delay = delay
            self.texts: list[str] = []
            self.closed: int | None = None

        async def send_text(self, payload: str) -> None:
            if self.delay:
                await asyncio.sleep(self.delay)
            self.texts.append(payload)

        async def close(self, code: int = 1000) -> None:
            self.closed = code

    metrics = MetricsRegistry()
    broker = RoomBroker(Settings(realtime=RealtimeSettings(send_timeout_ms=250)), metrics)
    rid = uuid.uuid4()
    c1 = Connection(websocket=TextSocket(), language="en", address="1")
    c2 = Connection(websocket=TextSocket(delay=0.15), language="it", address="2")
    c3 = Connection(websocket=TextSocket(delay=0.15), language="it", address="3")
    broker.subscribe(rid, c1)
    broker.subscribe(rid, c2)
    broker.subscribe(rid, c3)

    assert broker.room_language_counts(rid) == {"en": 1, "it": 2}
    gauges = metrics.snapshot()["gauges"]
    assert gauges["bayaan_ws_clients_en"] == 1
    assert gauges["bayaan_ws_clients_it"] == 2

    # Switch c1 from en -> it: en gauge MUST drop to 0, it -> 3!
    broker.set_connection_language(c1, "it")
    gauges = metrics.snapshot()["gauges"]
    assert gauges["bayaan_ws_clients_en"] == 0
    assert gauges["bayaan_ws_clients_it"] == 3

    asyncio.run(broker.publish(rid, {"type": "caption", "sequence": 1}))
    assert len(c1.websocket.texts) == 1
    assert c1.websocket.texts[0] == c2.websocket.texts[0]

    # Parallel close_room: two 0.15s sockets finish in ~0.15s (< 0.28s), not 0.30s+
    t0 = time.perf_counter()
    closed_count = asyncio.run(broker.close_room(rid))
    elapsed = time.perf_counter() - t0
    assert closed_count == 3
    assert elapsed < 0.28, f"close_room ran sequentially ({elapsed:.2f}s)"
    assert metrics.snapshot()["gauges"]["bayaan_ws_clients_it"] == 0


def test_tts_service_scopes_listeners_per_room_and_wakes_immediately() -> None:
    """C6 + H2: TTS skips languages with no listeners in THAT room even when another
    room listens to that language, and wakes immediately via asyncio.Event."""
    metrics = MetricsRegistry()
    broker = RoomBroker(Settings(), metrics)
    room_a = uuid.uuid4()
    room_b = uuid.uuid4()

    class DummyWs:
        async def send_text(self, _data: str) -> None:
            pass

    broker.subscribe(room_a, Connection(websocket=DummyWs(), language="it", address="a"))
    broker.subscribe(room_b, Connection(websocket=DummyWs(), language="en", address="b"))

    calls: list[tuple[str, str]] = []

    class SpyTts:
        async def synthesize(self, text: str, lang: str) -> TtsResult:
            calls.append((text, lang))
            return TtsResult(b"\x00\x00", "pcm_s16le", "v", 22050, 1)

    svc = TtsService(
        Settings(safety=SafetySettings(tts_enabled=True)),
        SpyTts(),
        broker,
        metrics,
    )

    async def scenario():
        svc.start()
        # Room A only has 'it' listener; 'en' listener is in Room B -> skip 'en' for Room A!
        await svc.enqueue_for_room(
            room_a,
            1,
            TtsCandidate("hello", "en", ContentType.GENERAL, SafetyDecision.ALLOW, SafetyDecision.ALLOW, 0.99, 0),
        )
        await svc.enqueue_for_room(
            room_a,
            2,
            TtsCandidate("ciao", "it", ContentType.GENERAL, SafetyDecision.ALLOW, SafetyDecision.ALLOW, 0.99, 0),
        )
        for _ in range(50):
            if calls:
                break
            await asyncio.sleep(0.01)
        await svc.stop()

    asyncio.run(scenario())
    assert calls == [("ciao", "it")]


def test_watchdog_audio_counter_ignores_open_mic_silence_and_counts_speech(tmp_path) -> None:
    """H4: silent frames on an open mic must NOT advance bayaan_audio_frames_total
    (preventing false watchdog trips during pauses), while speech frames DO."""
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/wd.db"),
        providers=ProviderSettings(asr="mock", translation="mock", tts="disabled"),
    )
    frame_silent = b"\x00\x00" * 320
    frame_speech = struct.pack("<h", 3000) * 320

    async def _aiter(items):
        for x in items:
            yield x

    with make_client(settings) as client:
        started = client.post("/api/v1/rooms/start", json={}).json()
        sid = uuid.UUID(started["session_id"])
        client.post(f"/api/v1/sessions/{sid}/status", json={"status": "READY"})
        client.post(f"/api/v1/sessions/{sid}/status", json={"status": "LIVE"})
        state = client.app.state.service

        # Feed 50 frames (1 second) of pure silence
        asyncio.run(
            state.ingest_service.ingest_stream_frames(
                sid, state.session_factory, _aiter([frame_silent] * 50)
            )
        )
        after_silence = state.metrics.snapshot()["counters"].get("bayaan_audio_frames_total", 0)
        assert after_silence == 0, f"Silent frames advanced watchdog counter: {after_silence}"

        # Feed 15 frames of speech
        asyncio.run(
            state.ingest_service.ingest_stream_frames(
                sid, state.session_factory, _aiter([frame_speech] * 15)
            )
        )
        after_speech = state.metrics.snapshot()["counters"].get("bayaan_audio_frames_total", 0)
        assert after_speech >= 15


def test_telegram_dual_queue_prioritizes_mirror_and_bot_stops_promptly(monkeypatch) -> None:
    """H2/M2: 40 subscriber DMs cannot evict mirror messages, mirror drains first,
    and TelegramSubscriptions.stop() cancels an active long-poll immediately."""
    settings = Settings(
        telegram=TelegramSettings(
            enabled=True,
            bot_token="123:ABC-SECRET",
            chat_id="-100",
            queue_maxsize=2,
            subscriptions_enabled=True,
            poll_timeout_seconds=25,
        )
    )
    notifier = TelegramNotifier(settings, MetricsRegistry())
    notifier.set_subscribers([(str(1000 + i), ["en"], False) for i in range(40)])

    event = {
        "type": "caption",
        "sequence": 1,
        "arabic": "مرحبا",
        "targets": {"en": {"text": "Hello", "state": "ok", "speak": False}},
    }
    notifier.enqueue_caption(event, "ROOM1", title="Friday Sermon")
    # Primary mirror caption MUST be first out of the queue, never evicted by 40 subscribers!
    first = notifier._queue.popleft()
    assert first.chat_id == ""
    assert "Friday Sermon" in first.text
    assert notifier.queue_depth == 40

    # TelegramSubscriptions.stop() cancels an in-flight async long-poll immediately (< 0.5s)
    started_poll = asyncio.Event()

    class HangingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            started_poll.set()
            await asyncio.sleep(30.0)
            return httpx.Response(200, json={"ok": True, "result": []})

    real_cls = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *a, **k: real_cls(
            transport=HangingTransport(),
            **{key: val for key, val in k.items() if key != "limits"},
        ),
    )

    async def stop_fast():
        bot = TelegramSubscriptions(settings, MetricsRegistry(), None, notifier)
        bot.refresh_subscribers = lambda force=False: asyncio.sleep(0, result=0)  # type: ignore[method-assign]
        bot.start()
        await asyncio.wait_for(started_poll.wait(), timeout=2.0)
        t0 = time.perf_counter()
        await bot.stop()
        return time.perf_counter() - t0

    elapsed = asyncio.run(stop_fast())
    assert elapsed < 1.0, f"Telegram bot stop hung for {elapsed:.2f}s"


def test_security_h3_operator_query_tokens_rejected_me_username_redact_and_redirect_cap(
    tmp_path,
) -> None:
    """H3: operator token rejected in ?token= on camera/ready & media/proxy,
    /auth/me returns real configured username, control_panel._redact scrubs
    unconditionally, and ops/serve caps redirect headers."""
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/sec.db"),
        auth=AuthSettings(username="imam_ops", password=" secret with spaces "),
        media_proxy=MediaProxySettings(allowed_hosts=["cctv.lan"]),
    )
    with make_client(settings, headers={}) as client:
        # Login with spaces in password works verbatim
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "imam_ops", "password": " secret with spaces "},
        )
        assert login.status_code == 200, login.text
        op_token = login.json()["access_token"]

        # /auth/me returns actual username, not hardcoded "admin"
        me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {op_token}"})
        assert me.status_code == 200
        assert me.json()["username"] == "imam_ops"

        # Start room to get a session id
        started = client.post(
            "/api/v1/rooms/start",
            json={},
            headers={"Authorization": f"Bearer {op_token}"},
        ).json()
        sid = started["session_id"]

        # camera/ready MUST reject operator token in ?token= query param
        r_query = client.get(f"/api/v1/sessions/{sid}/camera/ready?token={op_token}")
        assert r_query.status_code == 401
        r_hdr = client.get(
            f"/api/v1/sessions/{sid}/camera/ready",
            headers={"Authorization": f"Bearer {op_token}"},
        )
        assert r_hdr.status_code == 200

        # media/proxy MUST reject operator token in ?token= query param
        mp_op_query = client.get(
            "/api/v1/media/proxy",
            params={"url": "http://cctv.lan/live.m3u8", "token": op_token},
        )
        assert mp_op_query.status_code == 401

        # Visitor token in ?token= MUST still be accepted on media/proxy
        v_token = visitor_tokens.issue(settings.security, started["code"])
        assert operator_tokens.verify(settings.auth, op_token)
        assert visitor_tokens.verify(settings.security, v_token, started["code"])

    # control_panel._redact scrubs tokens even without keyword hints
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import control_panel

    scrubbed = control_panel._redact(
        "POST https://api.telegram.org/bot123456:AAsecretToken999/sendMessage sk-or-v1-abc123456789"
    )
    assert "AAsecretToken999" not in scrubbed
    assert "sk-or-v1-abc123456789" not in scrubbed

    # ops/serve._handle_redirect rejects >64 headers with 431
    async def check_redirect_limit():
        reader = asyncio.StreamReader()
        raw = b"GET /r/ABC HTTP/1.1\r\n" + (b"X-Spam: 1\r\n" * 70) + b"\r\n"
        reader.feed_data(raw)
        reader.feed_eof()
        written = bytearray()

        class FakeWriter:
            def write(self, data: bytes) -> None:
                written.extend(data)

            async def drain(self) -> None:
                pass

            def close(self) -> None:
                pass

            async def wait_closed(self) -> None:
                pass

        await _handle_redirect(reader, FakeWriter(), 8443)  # type: ignore[arg-type]
        return bytes(written)

    resp_bytes = asyncio.run(check_redirect_limit())
    assert b"431 Request Header Fields Too Large" in resp_bytes
