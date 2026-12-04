"""Room WebSocket broker (BAYAAN_MASTER_SPEC.md §55, §135, §188).

Per-room connection registry with caption history replay. Sends are
fire-and-broadcast: dead connections are dropped, never allowed to stall
the live pipeline (§107 reliability).
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Deque, Dict, Set

from fastapi import WebSocket

from bayaan_server.config import Settings
from bayaan_server.logging_setup import get_logger
from bayaan_server.metrics import MetricsRegistry

logger = get_logger(__name__)

# §80/§88: how many of the most recent spoken `audio` events to buffer per room
# for replay to (re)connecting clients. Kept small and deliberately SEPARATE from
# the caption history ring so large base64 payloads stay bounded and never bloat
# the caption replay. Real voiced lines are 0.5-2s each, so ~8 entries covers the
# client-side staleness window (8s): a phone that re-connects mid-line still gets
# the current line's audio, while anything older is dropped by the client (§88).
AUDIO_HISTORY_SIZE = 8


@dataclass(eq=False)  # identity-based: instances must be set-members
class Connection:
    websocket: WebSocket
    language: str
    address: str
    session_id: uuid.UUID | None = None


class RoomBroker:
    def __init__(self, settings: Settings, metrics: MetricsRegistry) -> None:
        self._settings = settings
        self._metrics = metrics
        self._rooms: Dict[uuid.UUID, Set[Connection]] = defaultdict(set)
        self._history: Dict[uuid.UUID, Deque[dict]] = defaultdict(
            lambda: deque(maxlen=settings.realtime.history_size)
        )
        # §80/§88: bounded per-room ring of the most recent spoken audio events,
        # replayed to a (re)connecting client so a phone that drops/joins the WS
        # mid-line still hears the current spoken line (captions already replay;
        # audio now does too, within the client-side staleness window). Stored as
        # (born_epoch_ms, event) so stale entries can be pruned by age; the ring
        # deliberately SURVIVES the room emptying (unlike caption history, BUG-017)
        # because the critical case is a single phone that drops and reconnects.
        self._audio_history: Dict[uuid.UUID, Deque[tuple[float, dict]]] = defaultdict(
            lambda: deque(maxlen=AUDIO_HISTORY_SIZE)
        )
        self._peaks: Dict[uuid.UUID, int] = defaultdict(int)
        # §188: last time each room's history was touched, so an empty room's
        # caption replay survives a reconnect grace period (not forever).
        self._history_seen: Dict[uuid.UUID, float] = {}
        # Track every language gauge ever published so zeroing works when the
        # last listener of a language leaves or switches languages (N9).
        self._known_languages: Set[str] = set()

    def _refresh_language_gauges(self) -> None:
        counts = self.language_counts()
        self._known_languages.update(counts.keys())
        for language in self._known_languages:
            self._metrics.set_gauge(
                f"bayaan_ws_clients_{language}", counts.get(language, 0)
            )

    def _audio_staleness_ms(self) -> float:
        """Client + server agree on the audio staleness window (§80/§88)."""
        return self._settings.tts.max_staleness_ms

    def subscribe(self, room_id: uuid.UUID, conn: Connection) -> None:
        self._prune_history()
        self._rooms[room_id].add(conn)
        self._history_seen[room_id] = time.time() * 1000.0
        self._metrics.incr("bayaan_ws_connections_total")
        self._metrics.set_gauge("bayaan_ws_clients_current", self.client_count())
        self._refresh_language_gauges()
        self._peaks[room_id] = max(self._peaks[room_id], len(self._rooms[room_id]))
        self._metrics.set_gauge("bayaan_ws_peak_clients", max(self._peaks.values()))

    def set_connection_language(self, conn: Connection, language: str) -> None:
        """Update a connection's active language and refresh global gauges."""
        if conn.language == language:
            return
        self._known_languages.add(conn.language)
        conn.language = language
        self._refresh_language_gauges()

    def unsubscribe(self, room_id: uuid.UUID, conn: Connection) -> None:
        self._rooms[room_id].discard(conn)
        if not self._rooms[room_id]:
            del self._rooms[room_id]
            # §188: KEEP caption history for a bounded grace period so the LAST
            # phone can drop and reconnect (or reload) without losing captions.
            # It is cleared by ``release_room`` when the session ends, or by TTL.
            # The audio ring is age-pruned separately (bounded).
            self._history_seen[room_id] = time.time() * 1000.0
        self._metrics.set_gauge("bayaan_ws_clients_current", self.client_count())
        self._refresh_language_gauges()

    def client_count(self) -> int:
        return sum(len(conns) for conns in self._rooms.values())

    def language_counts(self) -> dict[str, int]:
        """§135 privacy-friendly analytics: language_count only, no identity."""
        counts: Dict[str, int] = defaultdict(int)
        for conns in self._rooms.values():
            for conn in conns:
                counts[conn.language] += 1
        return dict(counts)

    def room_language_counts(self, room_id: uuid.UUID) -> dict[str, int]:
        """Per-room listener language counts (used by TTS service)."""
        counts: Dict[str, int] = defaultdict(int)
        for conn in self._rooms.get(room_id, ()):
            counts[conn.language] += 1
        return dict(counts)

    async def publish(
        self, room_id: uuid.UUID, event: dict, *, language: str | None = None
    ) -> None:
        """Broadcast ``event`` to a room's connections.

        Pre-serializes JSON once per broadcast so 100+ phones pay 1x
        ``json.dumps`` instead of Nx (falling back to ``send_json`` for test
        doubles that do not implement ``send_text``).
        """
        connections = list(self._rooms.get(room_id, ()))
        if language is not None:
            connections = [c for c in connections if c.language == language]
        if not connections:
            return
        timeout = self._settings.realtime.send_timeout_ms / 1000.0
        encoded = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        await asyncio.gather(
            *(
                self._send_one(room_id, conn, event, encoded, timeout)
                for conn in connections
            ),
            return_exceptions=True,
        )

    async def _send_one(
        self,
        room_id: uuid.UUID,
        conn: Connection,
        event: dict,
        encoded: str,
        timeout: float,
    ) -> None:
        try:
            ws = conn.websocket
            if hasattr(ws, "send_text"):
                await asyncio.wait_for(ws.send_text(encoded), timeout=timeout)
            else:
                await asyncio.wait_for(ws.send_json(event), timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - dead/slow client must not stall us
            slow = isinstance(exc, asyncio.TimeoutError)
            if slow:
                self._metrics.incr("bayaan_ws_slow_clients_total")
            logger.info(
                "dropping websocket client",
                extra={
                    "event": "ws_slow_drop" if slow else "ws_drop",
                    "data": {"address": conn.address, "error": type(exc).__name__},
                },
            )
            self.unsubscribe(room_id, conn)
            try:
                await conn.websocket.close(code=1013)
            except Exception:  # noqa: BLE001 - socket may already be gone
                pass

    async def publish_caption(self, room_id: uuid.UUID, event: dict) -> None:
        self._history[room_id].append(event)
        self._history_seen[room_id] = time.time() * 1000.0
        await self.publish(room_id, event)

    def _born_ms(self, event: dict, now_ms: float) -> float:
        """Epoch-ms birth time of an audio event (falls back to now)."""
        created_at = event.get("created_at")
        if isinstance(created_at, str) and created_at:
            try:
                from datetime import datetime

                return datetime.fromisoformat(created_at.replace("Z", "+00:00")).timestamp() * 1000.0
            except ValueError:
                pass
        return now_ms

    def _prune_audio(self, room_id: uuid.UUID, now_ms: float) -> None:
        ring = self._audio_history.get(room_id)
        if not ring:
            return
        stale_before = now_ms - self._audio_staleness_ms()
        while ring and ring[0][0] < stale_before:
            ring.popleft()
        if not ring:
            # No fresh audio left: drop the ring entirely so abandoned rooms
            # leave no residue beyond the bounded ring itself.
            self._audio_history.pop(room_id, None)

    def publish_audio(self, room_id: uuid.UUID, event: dict) -> None:
        """Record one spoken-audio event for replay to (re)connecting clients.

        §80/§88: the ring is bounded (AUDIO_HISTORY_SIZE) and age-pruned to the
        client-side staleness window, separate from the caption ring so large
        base64 payloads never bloat caption replay. ``recent_audio`` replays it
        to a (re)connecting client; the live broadcast uses ``publish``.
        """
        now_ms = time.time() * 1000.0
        self._prune_audio(room_id, now_ms)
        self._audio_history[room_id].append((self._born_ms(event, now_ms), event))

    def recent_audio(
        self, room_id: uuid.UUID, *, language: str | None = None
    ) -> list[dict]:
        """Fresh spoken-audio events (oldest first) for connect replay.

        Entries outside the staleness window are pruned (never sent; the room
        client would stale-drop them anyway, §88). Never blocks, never allocates
        beyond the bounded ring.

        D-3 (Phase 0): pass the connection's ``language`` so a reconnecting
        phone receives only the audio it can play, not every language's PCM.
        """
        now_ms = time.time() * 1000.0
        self._prune_audio(room_id, now_ms)
        events = [event for _, event in self._audio_history.get(room_id, ())]
        if language is not None:
            events = [e for e in events if e.get("language") == language]
        return events

    def history(self, room_id: uuid.UUID) -> list[dict]:
        self._prune_history()
        return list(self._history.get(room_id, ()))

    def connection_count(self, room_id: uuid.UUID) -> int:
        """Clients currently attached to one room (used by the hygiene sweep)."""
        return len(self._rooms.get(room_id, ()))

    async def close_room(
        self, room_id: uuid.UUID, status: str = "ENDED", close_code: int = 4405
    ) -> int:
        """End a room for every client, then drop its replay state.

        BUG-END-3: END only published a ``session`` event and forgot the room,
        so worshippers stayed connected to a finished broadcast (the operator
        confirmation promised they would be disconnected) and a phone that
        reloaded rejoined a dead room. Here each client is told WHY, then the
        socket closes with 4405 ("broadcast ended") - a terminal code, so
        ``RoomSocket`` shows the ended state instead of reconnecting forever.

        Returns the number of clients that were notified. Never raises: a dead
        socket must not be able to fail an END.
        """
        connections = list(self._rooms.get(room_id, ()))
        event = {"type": "session", "status": status}
        encoded = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        timeout = self._settings.realtime.send_timeout_ms / 1000.0

        async def _close_one(conn: Connection) -> None:
            ws = conn.websocket
            try:
                if hasattr(ws, "send_text"):
                    await asyncio.wait_for(ws.send_text(encoded), timeout=timeout)
                else:
                    await asyncio.wait_for(ws.send_json(event), timeout=timeout)
            except Exception:  # noqa: BLE001 - a dead client must not fail END
                pass
            try:
                await asyncio.wait_for(ws.close(code=close_code), timeout=timeout)
            except Exception:  # noqa: BLE001 - socket may already be gone
                pass

        if connections:
            await asyncio.gather(
                *(_close_one(conn) for conn in connections),
                return_exceptions=True,
            )
        self._rooms.pop(room_id, None)
        self.release_room(room_id)
        self._metrics.set_gauge("bayaan_ws_clients_current", self.client_count())
        self._refresh_language_gauges()
        if connections:
            self._metrics.incr("bayaan_ws_rooms_closed_total")
        return len(connections)

    def release_room(self, room_id: uuid.UUID) -> None:
        """Drop a finished room's replay state (called on session END/FAILED).

        Connections are NOT closed here: the session route has already stopped
        the ingest producers, and public room clients keep their socket until
        they reconnect or leave. Use :meth:`close_room` when the broadcast is
        over and the clients must be released too.
        """
        self._history.pop(room_id, None)
        self._history_seen.pop(room_id, None)
        self._audio_history.pop(room_id, None)
        self._peaks.pop(room_id, None)

    def _prune_history(self) -> None:
        """Bound memory: drop replay state for empty rooms past the TTL."""
        ttl = self._settings.realtime.history_ttl_ms
        now = time.time() * 1000.0
        stale = [
            rid
            for rid, seen in self._history_seen.items()
            if rid not in self._rooms and (now - seen) > ttl
        ]
        for rid in stale:
            self._history.pop(rid, None)
            self._history_seen.pop(rid, None)
            self._audio_history.pop(rid, None)
            self._peaks.pop(rid, None)