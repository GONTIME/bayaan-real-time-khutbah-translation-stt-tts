"""PC camera relay (ADR-0015).

The operator's browser captures its webcam via ``getUserMedia`` and pumps JPEG
frames over an operator-authenticated WebSocket (``/ws/sessions/{id}/camera``).
``CameraRelay`` keeps only the latest frame per session in memory (bounded,
§149) and serves it to any number of viewers as a ``multipart/x-mixed-replace``
MJPEG stream through ``api/routes/camera.py``.

Uses an ``asyncio.Condition`` per session slot so multiple concurrent MJPEG
viewers wake cleanly via ``notify_all()`` without missed-clear race conditions.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import AsyncIterator

from bayaan_server.config import CameraSettings


class ViewerLimitError(RuntimeError):
    """Raised when a session's camera viewer cap is already reached."""


@dataclass
class _SessionSlot:
    # Latest complete JPEG frame (b"" until the first frame lands).
    latest: bytes = b""
    # Monotonic frame version: lets viewers skip unchanged frames cheaply.
    version: int = 0
    # Concurrent publisher markers (operator camera WebSockets).
    publishers: int = 0
    # Active viewer markers (current MJPEG HTTP consumers).
    viewers: set[object] = field(default_factory=set)
    # Condition variable bound to the relay's lock for race-free multi-viewer wake.
    cond: asyncio.Condition | None = None


class CameraRelay:
    """Latest-frame relay for the PC camera feed (ADR-0015)."""

    def __init__(self, settings: CameraSettings) -> None:
        self._settings = settings
        self._lock = asyncio.Lock()
        self._slots: dict[uuid.UUID, _SessionSlot] = {}

    @property
    def settings(self) -> CameraSettings:
        return self._settings

    def _new_slot(self) -> _SessionSlot:
        return _SessionSlot(cond=asyncio.Condition(self._lock))

    async def start_stream(self, session_id: uuid.UUID) -> None:
        """Register a camera publisher for the session (WS accept)."""
        async with self._lock:
            slot = self._slots.get(session_id)
            if slot is None:
                slot = self._new_slot()
                self._slots[session_id] = slot
            slot.publishers += 1

    async def stop_stream(self, session_id: uuid.UUID) -> None:
        """Unregister a camera publisher (WS close). The slot (and therefore
        every open MJPEG stream) is dropped when the last publisher leaves."""
        async with self._lock:
            slot = self._slots.get(session_id)
            if slot is None:
                return
            slot.publishers -= 1
            if slot.publishers <= 0:
                self._slots.pop(session_id, None)
                if slot.cond is not None:
                    slot.cond.notify_all()

    async def write_frame(self, session_id: uuid.UUID, jpeg: bytes) -> bool:
        """Store the latest frame for a session."""
        if len(jpeg) > self._settings.max_frame_bytes:
            return False
        async with self._lock:
            slot = self._slots.get(session_id)
            if slot is None:
                return False
            slot.latest = jpeg
            slot.version += 1
            if slot.cond is not None:
                slot.cond.notify_all()
        return True

    async def acquire_viewer(
        self, session_id: uuid.UUID
    ) -> AsyncIterator[bytes] | None:
        """Reserve a viewer slot and return the frame stream for ``session_id``."""
        async with self._lock:
            slot = self._slots.get(session_id)
            if slot is None:
                slot = self._new_slot()
                self._slots[session_id] = slot
            if len(slot.viewers) >= self._settings.max_viewers_per_session:
                return None
            marker = object()
            slot.viewers.add(marker)
        return self._viewer(session_id, marker)

    async def _viewer(
        self, session_id: uuid.UUID, marker: object
    ) -> AsyncIterator[bytes]:
        try:
            last_version = -1
            poll_s = self._settings.viewer_poll_interval_seconds
            while True:
                frame: bytes | None = None
                async with self._lock:
                    slot = self._slots.get(session_id)
                    if slot is None:
                        return
                    if slot.version != last_version and slot.latest:
                        last_version = slot.version
                        frame = slot.latest
                    else:
                        cond = slot.cond
                        if cond is not None:
                            try:
                                await asyncio.wait_for(cond.wait(), timeout=poll_s)
                            except TimeoutError:
                                pass
                if frame is not None:
                    yield frame
        finally:
            # Deliberately lock-free: survives HTTP disconnect cancellation cleanly.
            slot = self._slots.get(session_id)
            if slot is not None:
                slot.viewers.discard(marker)

    async def drop(self, session_id: uuid.UUID) -> None:
        """Remove a session's slot entirely (session end / cleanup)."""
        async with self._lock:
            slot = self._slots.pop(session_id, None)
            if slot is not None and slot.cond is not None:
                slot.cond.notify_all()

    async def active_sessions(self) -> list[uuid.UUID]:
        """Sessions that currently have a relay slot (publisher or viewer)."""
        async with self._lock:
            return list(self._slots.keys())
