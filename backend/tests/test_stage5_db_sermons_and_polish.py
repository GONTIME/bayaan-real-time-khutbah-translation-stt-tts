"""Stage 5 regression tests: DB indexes/portability, concurrent sermon prep,
bulk review panels, audio device resolution, CameraRelay Condition, pure ASGI
SecurityHeadersMiddleware, and hermetic bare pytest DB auto-isolation.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from bayaan_server.api.app import create_app
from bayaan_server.api.middleware import SecurityHeadersMiddleware
from bayaan_server.audio.sources import DeviceAudioSource
from bayaan_server.camera.relay import CameraRelay
from bayaan_server.config import CameraSettings, Settings
from bayaan_server.db.engine import create_engine, create_session_factory, init_db
from bayaan_server.db.repository import (
    CaptionTargetRepository,
    GlossaryRepository,
    LiveSessionRepository,
    SermonRepository,
)
from bayaan_server.domain.enums import ContentType, SermonStatus
from bayaan_server.domain.models import LiveSession
from bayaan_server.domain.sermon import SermonSegment, TranslationDraft
from bayaan_server.providers.errors import ProviderOutageError
from bayaan_server.providers.interfaces import TranslationResult
from bayaan_server.sermon.preparation import PreparationService


@pytest.mark.asyncio
async def test_db_indexes_and_idempotent_caption_targets(tmp_path: Path) -> None:
    db_file = tmp_path / "stage5_idx.db"
    engine = create_engine(Settings(database={"url": f"sqlite+aiosqlite:///{db_file.as_posix()}"}))
    try:
        await init_db(engine)
        # Re-running init_db must be idempotent.
        await init_db(engine)

        async with engine.connect() as conn:
            idx_rows = (
                await conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type = 'index'")
                )
            ).scalars().all()
        idx_names = set(idx_rows)
        assert "ix_audit_log_timestamp" in idx_names
        assert "ix_live_sessions_status" in idx_names
        assert "ix_rooms_session_id" in idx_names

        sf = create_session_factory(engine)
        async with sf() as db:
            session_repo = LiveSessionRepository(db)
            sess = await session_repo.create(
                LiveSession(
                    room_id=uuid.uuid4(),
                    active_languages=["en", "fr"],
                    sermon_version_id=None,
                )
            )
            cap_repo = CaptionTargetRepository(db)
            await cap_repo.add_many(
                sess.id,
                0,
                {
                    "en": {"text": "First", "state": "ok", "route": "mt", "speak": True},
                    "fr": {"text": "Premier", "state": "ok", "route": "mt", "speak": False},
                },
            )
            # Re-writing the same (session, sequence, lang) must update in place,
            # never raise IntegrityError or duplicate rows.
            await cap_repo.add_many(
                sess.id,
                0,
                {
                    "en": {"text": "Updated", "state": "ok", "route": "mt", "speak": True},
                },
            )
            await db.commit()

        async with sf() as db:
            cap_repo = CaptionTargetRepository(db)
            en_rows = await cap_repo.list_for_session(sess.id, "en")
            fr_rows = await cap_repo.list_for_session(sess.id, "fr")
            assert len(en_rows) == 1
            assert en_rows[0].text == "Updated"
            assert len(fr_rows) == 1
            assert fr_rows[0].text == "Premier"
    finally:
        await engine.dispose()


class _ConcurrentRecordingTranslator:
    """Mock translator recording peak concurrency and optionally failing on a trigger."""

    def __init__(self, *, delay: float = 0.04, fail_on_lang: str | None = None) -> None:
        self._delay = delay
        self._fail_on_lang = fail_on_lang
        self.active = 0
        self.peak_active = 0
        self.calls = 0

    async def translate(
        self,
        text_in: str,
        source_language: str,
        target_language: str,
    ) -> TranslationResult:
        self.calls += 1
        self.active += 1
        self.peak_active = max(self.peak_active, self.active)
        try:
            await asyncio.sleep(self._delay)
            if self._fail_on_lang and target_language == self._fail_on_lang:
                raise ProviderOutageError("mock", "simulated 503 outage")
            return TranslationResult(
                text=f"[{target_language}] {text_in}",
                source_language=source_language,
                target_language=target_language,
                confidence=0.95,
                provider="mock",
                model="mock-v1",
                prompt_version="v1",
                glossary_version="g0",
                retrieval_version="none",
                created_at=datetime.now(timezone.utc).isoformat(),
            )
        finally:
            self.active -= 1


@pytest.mark.asyncio
async def test_generate_drafts_runs_concurrently_and_rolls_back_atomically_on_failure(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "stage5_prep.db"
    settings = Settings(
        database={"url": f"sqlite+aiosqlite:///{db_file.as_posix()}"},
        languages={"target_languages": ["en", "fr", "de"]},
    )
    engine = create_engine(settings)
    try:
        await init_db(engine)
        sf = create_session_factory(engine)
        async with sf() as db:
            repo = SermonRepository(db)
            sermon = await repo.create_sermon(
                title="Friday Khutbah", source_file_name="khutbah.txt"
            )
            ver = await repo.create_version(sermon.id, content_hash="h1", status=SermonStatus.DRAFT)
            lines = [
                "الحمد لله رب العالمين والصلاة والسلام على رسوله.",
                "اتقوا الله حق تقاته في السر والعلن.",
                "الصدق منجاة والكذب مهلكة في الدنيا والآخرة.",
            ]
            await repo.add_segments(
                ver.id,
                [
                    SermonSegment(
                        sermon_version_id=ver.id,
                        segment_order=i,
                        arabic=line,
                        normalized_arabic=line,
                        content_type=ContentType.GENERAL,
                    )
                    for i, line in enumerate(lines)
                ],
            )
            await db.commit()

        # 1. Failing translator must persist ZERO drafts atomically.
        failing_mt = _ConcurrentRecordingTranslator(delay=0.02, fail_on_lang="fr")
        async with sf() as db:
            prep = PreparationService(
                settings,
                SermonRepository(db),
                GlossaryRepository(db),
                failing_mt,
            )
            with pytest.raises(ProviderOutageError):
                await prep.generate_drafts(ver.id)
            await db.commit()

        async with sf() as db:
            existing_after_fail = await SermonRepository(db).list_drafts_for_version(ver.id)
            assert existing_after_fail == {}

        # 2. Succeeding translator runs multiple MT calls concurrently and bulk-saves all 9 drafts.
        ok_mt = _ConcurrentRecordingTranslator(delay=0.04)
        async with sf() as db:
            prep = PreparationService(
                settings,
                SermonRepository(db),
                GlossaryRepository(db),
                ok_mt,
            )
            result = await prep.generate_drafts(ver.id)
            await db.commit()

        assert result.created == 9
        assert result.skipped == 0
        assert ok_mt.peak_active >= 2

        # 3. approve_all_for_version updates all drafts via single bulk UPDATE.
        async with sf() as db:
            repo = SermonRepository(db)
            assert await repo.count_unapproved_drafts(ver.id) == 9
            approved_count = await repo.approve_all_for_version(ver.id, "imam")
            await db.commit()
            assert approved_count == 9
            assert await repo.count_unapproved_drafts(ver.id) == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bulk_review_version_panels_endpoint_and_warning_dedup(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "stage5_bulk_review.db"
    settings = Settings(
        database={"url": f"sqlite+aiosqlite:///{db_file.as_posix()}"},
        languages={"target_languages": ["en", "fr"]},
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        state = app.state.service
        async with state.session_factory() as db:
            repo = SermonRepository(db)
            sermon = await repo.create_sermon(
                title="Bulk Review Sermon", source_file_name="bulk.txt"
            )
            ver = await repo.create_version(
                sermon.id, content_hash="bulk-h1", status=SermonStatus.DRAFT
            )
            s0 = SermonSegment(
                sermon_version_id=ver.id,
                segment_order=0,
                arabic="اتقوا الله في 5 أمور.",
                normalized_arabic="اتقوا الله في 5 أمور.",
                content_type=ContentType.GENERAL,
            )
            s1 = SermonSegment(
                sermon_version_id=ver.id,
                segment_order=1,
                arabic="الرحمة أساس المجتمع المسلم.",
                normalized_arabic="الرحمة أساس المجتمع المسلم.",
                content_type=ContentType.GENERAL,
            )
            await repo.add_segments(ver.id, [s0, s1])
            await repo.save_drafts_bulk(
                ver.id,
                [
                    TranslationDraft(
                        segment_id=s0.id,
                        language="en",
                        text="Fear God in all matters.",
                        provider="mock",
                        model="mock-v1",
                        prompt_version="v1",
                        glossary_version="g0",
                        retrieval_version="none",
                    ),
                    TranslationDraft(
                        segment_id=s1.id,
                        language="en",
                        text="Mercy is the foundation of society.",
                        provider="mock",
                        model="mock-v1",
                        prompt_version="v1",
                        glossary_version="g0",
                        retrieval_version="none",
                    ),
                ],
            )
            await db.commit()

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get(
                f"/api/v1/sermons/versions/{ver.id}/review",
                auth=(settings.auth.username, settings.auth.password),
            )
            assert resp.status_code == 200
            panels = resp.json()
            assert len(panels) == 2
            assert [p["segment_order"] for p in panels] == [0, 1]
            assert panels[0]["segment"]["id"] == str(s0.id)
            assert panels[1]["segment"]["id"] == str(s1.id)
            # Warnings must never contain exact duplicates.
            for p in panels:
                assert len(p["warnings"]) == len(set(p["warnings"]))


def test_device_audio_source_resolves_input_device_cleanly() -> None:
    assert DeviceAudioSource(Settings(audio={"input_device": ""}))._resolved_device() is None
    assert DeviceAudioSource(Settings(audio={"input_device": "default"}))._resolved_device() is None
    assert DeviceAudioSource(Settings(audio={"input_device": "  DEFAULT  "}))._resolved_device() is None
    assert DeviceAudioSource(Settings(audio={"input_device": "2"}))._resolved_device() == 2
    assert (
        DeviceAudioSource(Settings(audio={"input_device": "USB Audio CODEC"}))._resolved_device()
        == "USB Audio CODEC"
    )


@pytest.mark.asyncio
async def test_camera_relay_condition_broadcasts_concurrently_without_races() -> None:
    relay = CameraRelay(CameraSettings())
    sid = uuid.uuid4()
    await relay.start_stream(sid)
    received: list[list[bytes]] = [[], []]

    async def viewer(idx: int) -> None:
        stream = await relay.acquire_viewer(sid)
        assert stream is not None
        async for frame in stream:
            received[idx].append(frame)
            if len(received[idx]) >= 3:
                break

    t1 = asyncio.create_task(viewer(0))
    t2 = asyncio.create_task(viewer(1))
    await asyncio.sleep(0.02)

    jpeg_a = b"\xff\xd8\xff\xe0frame-a\xff\xd9"
    jpeg_b = b"\xff\xd8\xff\xe0frame-b\xff\xd9"
    jpeg_c = b"\xff\xd8\xff\xe0frame-c\xff\xd9"
    for frame in (jpeg_a, jpeg_b, jpeg_c):
        await relay.write_frame(sid, frame)
        await asyncio.sleep(0.02)

    await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2.0)
    assert received[0] == [jpeg_a, jpeg_b, jpeg_c]
    assert received[1] == [jpeg_a, jpeg_b, jpeg_c]
    await relay.drop(sid)


@pytest.mark.asyncio
async def test_pure_asgi_security_headers_middleware() -> None:
    sent_http: list[dict[str, Any]] = []
    ws_called = False

    async def dummy_app(scope, receive, send):
        nonlocal ws_called
        if scope["type"] == "websocket":
            ws_called = True
            return
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = SecurityHeadersMiddleware(dummy_app)

    async def noop_receive():
        return {"type": "http.request", "body": b""}

    async def capture_send(msg):
        sent_http.append(msg)

    await mw({"type": "http", "path": "/api/v1/health"}, noop_receive, capture_send)
    start_msg = next(m for m in sent_http if m["type"] == "http.response.start")
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start_msg["headers"]}
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert headers["referrer-policy"] == "no-referrer"
    assert "content-security-policy" in headers

    # Docs route omits strict CSP so Swagger UI renders cleanly.
    sent_http.clear()
    await mw({"type": "http", "path": "/docs"}, noop_receive, capture_send)
    docs_start = next(m for m in sent_http if m["type"] == "http.response.start")
    docs_headers = {k.decode("latin-1").lower() for k, _ in docs_start["headers"]}
    assert "content-security-policy" not in docs_headers
    assert "x-content-type-options" in docs_headers

    # WebSocket scope passes straight through with zero wrapping.
    await mw({"type": "websocket", "path": "/ws/rooms/TEST"}, noop_receive, capture_send)
    assert ws_called is True


def test_bare_pytest_auto_isolates_without_env_var() -> None:
    """Running bare `pytest` without BAYAAN_DATABASE__URL must succeed and stay off bayaan_dev.db."""
    backend_dir = Path(__file__).resolve().parent.parent
    pilot_db = backend_dir / "bayaan_dev.db"
    mtime_before = pilot_db.stat().st_mtime_ns if pilot_db.exists() else None

    env = os.environ.copy()
    env.pop("BAYAAN_DATABASE__URL", None)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "tests/test_stage5_db_sermons_and_polish.py",
            "-k",
            "test_device_audio_source_resolves_input_device_cleanly",
        ],
        cwd=str(backend_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"bare pytest failed:\n{proc.stdout}\n{proc.stderr}"
    if mtime_before is not None:
        assert pilot_db.stat().st_mtime_ns == mtime_before
