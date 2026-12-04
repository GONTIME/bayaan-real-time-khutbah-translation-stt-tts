"""Session/room hygiene: no broadcast outlives the process that runs it.

BAYAAN invariants this protects (§110, §188, §197):

* a session row is the operator's claim that a room is live. If the process
  that created it is gone, nothing can be feeding it any more - so after a
  restart every non-terminal row is closed, its room deactivated and its
  clients released. Without this, one closed browser tab left a phantom LIVE
  session that the dashboard kept re-adopting (oldest-first ``list_active``)
  and that counted against ``max_active_sessions``;
* while running, a LIVE session whose room has had no client for
  ``realtime.session_idle_timeout_ms`` is abandoned (the operator console holds
  a room socket while it is open), and a CREATED/READY room older than that was
  never taken live. Both are closed the same way.

Both paths are idempotent, audited, and never raise into the caller: hygiene
must not be able to stop the server from booting or serving captions.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

from bayaan_server.config import Settings
from bayaan_server.db.repository import (
    AuditLogRepository,
    LiveSessionRepository,
    RoomRepository,
)
from bayaan_server.domain.enums import AuditAction, SessionStatus
from bayaan_server.domain.models import LiveSession
from bayaan_server.logging_setup import get_logger
from bayaan_server.metrics import MetricsRegistry

logger = get_logger(__name__)


def _as_utc(value: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; compare them as UTC (§191 timing)."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class SessionHygiene:
    """Closes abandoned sessions/rooms on startup and on a periodic sweep."""

    def __init__(
        self,
        settings: Settings,
        session_factory,
        broker,
        ingest_service,
        metrics: MetricsRegistry,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._broker = broker
        self._ingest = ingest_service
        self._metrics = metrics
        # room_id -> monotonic ms when the room was first seen EMPTY, so the
        # idle timeout measures continuous emptiness (a reconnect resets it).
        self._idle_since: dict = {}
        self._task: asyncio.Task | None = None
        self._closed = False

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._task is None and not self._closed:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        interval = self._settings.realtime.session_sweep_interval_ms / 1000.0
        while not self._closed:
            await asyncio.sleep(interval)
            try:
                await self.sweep_abandoned()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a sweep must never kill the loop
                logger.exception(
                    "session hygiene sweep failed",
                    extra={"event": "session_sweep_error", "data": {}},
                )


    # -- sweeps ------------------------------------------------------------

    async def sweep_on_startup(self) -> int:
        """Close every non-terminal session: they belong to a previous process.

        A fresh process owns no ingest task, no capture task and no browser
        stream for any existing row, so a CREATED/READY/LIVE row is stale by
        definition. Marking it FAILED is the honest state (§0 rule 8).
        """
        try:
            async with self._session_factory() as db:
                stale = await LiveSessionRepository(db).list_non_terminal()
        except Exception:  # noqa: BLE001 - startup must not fail on hygiene
            logger.exception(
                "startup session sweep lookup failed",
                extra={"event": "session_sweep_lookup_error", "data": {}},
            )
            return 0
        if not stale:
            return 0
        closed = await self._close_sessions(stale, reason="restart")
        logger.warning(
            "closed sessions left behind by a previous process",
            extra={
                "event": "session_sweep_startup",
                "data": {"closed": closed},
            },
        )
        return closed

    async def sweep_abandoned(self, now_ms: float | None = None) -> int:
        """Close LIVE rooms nobody is watching and rooms never taken live."""
        idle_ms = self._settings.realtime.session_idle_timeout_ms
        if idle_ms <= 0:
            return 0
        clock = time.monotonic() * 1000.0 if now_ms is None else now_ms
        now = datetime.now(timezone.utc)
        try:
            async with self._session_factory() as db:
                rows = await LiveSessionRepository(db).list_non_terminal()
        except Exception:  # noqa: BLE001 - a failed sweep is retried next tick
            logger.exception(
                "session sweep lookup failed",
                extra={"event": "session_sweep_lookup_error", "data": {}},
            )
            return 0

        idle: list[LiveSession] = []
        for row in rows:
            room_id = row.room_id
            if row.status is SessionStatus.LIVE:
                if room_id is not None and self._broker.connection_count(room_id) > 0:
                    # Someone (operator console or a phone) is still attached.
                    self._idle_since.pop(room_id, None)
                    continue
                key = room_id if room_id is not None else row.id
                since = self._idle_since.setdefault(key, clock)
                if clock - since >= idle_ms:
                    idle.append(row)
                continue
            # CREATED/READY: a room that was never taken live.
            created = _as_utc(row.created_at)
            if created is None:
                continue
            if (now - created).total_seconds() * 1000.0 >= idle_ms:
                idle.append(row)

        if not idle:
            return 0
        closed = await self._close_sessions(idle, reason="abandoned")
        for row in idle:
            self._idle_since.pop(
                row.room_id if row.room_id is not None else row.id, None
            )
        if closed:
            logger.warning(
                "closed abandoned sessions",
                extra={
                    "event": "session_sweep_abandoned",
                    "data": {"closed": closed, "idle_timeout_ms": idle_ms},
                },
            )
        return closed

    # -- internals ---------------------------------------------------------

    async def _close_sessions(self, sessions, reason: str) -> int:
        """Mark FAILED, deactivate the room, release clients. One by one."""
        closed = 0
        for session in sessions:
            room_id = session.room_id
            previous = session.status
            try:
                async with self._session_factory() as db:
                    updated = await LiveSessionRepository(db).update_status(
                        session.id, SessionStatus.FAILED
                    )
                    if updated is None:
                        # Deleted while we were looking at it.
                        continue
                    if room_id is not None:
                        await RoomRepository(db).deactivate(room_id)
                    await AuditLogRepository(db).record(
                        AuditAction.SESSION_ENDED,
                        target_id=session.id,
                        metadata={
                            "status": SessionStatus.FAILED.value,
                            "reason": f"hygiene_{reason}",
                            "previous_status": previous.value,
                        },
                    )
                    await db.commit()
            except Exception:  # noqa: BLE001 - continue with the other rows
                logger.exception(
                    "session hygiene close failed",
                    extra={
                        "event": "session_sweep_close_error",
                        "data": {"session_id": str(session.id)},
                    },
                )
                continue
            # Release producers/caches (no-op when nothing is running).
            try:
                await self._ingest.close_session(session.id)
            except Exception:  # noqa: BLE001
                logger.debug(
                    "ingest close during hygiene failed",
                    extra={"event": "session_sweep_ingest_error"},
                )
            if room_id is not None:
                try:
                    await self._broker.close_room(
                        room_id, status=SessionStatus.FAILED.value
                    )
                except Exception:  # noqa: BLE001 - close_room never raises
                    logger.debug(
                        "room close during hygiene failed",
                        extra={"event": "session_sweep_room_error"},
                    )
            closed += 1
            self._metrics.incr("bayaan_sessions_reaped_total")
        return closed
