"""Room-broker slow-consumer isolation and reconnect history grace (§107/§188).

The old broker awaited every client's send serially, so one stalled phone could
stall the pipeline and every other worshipper. These tests pin the concurrent,
individually-bounded send plus the bounded reconnect history.
"""

from __future__ import annotations

import asyncio
import time
import uuid

from bayaan_server.config import RealtimeSettings, Settings
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.ws.broker import Connection, RoomBroker


class FakeSocket:
    """Minimal WebSocket double: optional delay, optional failure."""

    def __init__(self, delay: float = 0.0, fail: bool = False) -> None:
        self.delay = delay
        self.fail = fail
        self.sent: list[dict] = []
        self.closed: int | None = None

    async def send_json(self, event: dict) -> None:
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("socket dead")
        self.sent.append(event)

    async def close(self, code: int = 1000) -> None:
        self.closed = code


def _broker(**realtime) -> RoomBroker:
    return RoomBroker(
        Settings(realtime=RealtimeSettings(**realtime)), MetricsRegistry()
    )


def test_slow_client_does_not_block_fast_client() -> None:
    broker = _broker(send_timeout_ms=100, history_ttl_ms=60_000)
    rid = uuid.uuid4()
    fast = Connection(websocket=FakeSocket(), language="en", address="fast")
    slow = Connection(websocket=FakeSocket(delay=5.0), language="en", address="slow")
    broker.subscribe(rid, fast)
    broker.subscribe(rid, slow)

    start = time.perf_counter()
    asyncio.run(broker.publish(rid, {"type": "caption", "sequence": 1}))
    elapsed = time.perf_counter() - start

    # The healthy client got the caption; the slow one was cut off at the
    # timeout (not allowed to stall the room for its full 5s delay).
    assert fast.websocket.sent == [{"type": "caption", "sequence": 1}]
    assert slow.websocket.sent == []
    assert slow not in broker._rooms.get(rid, set())
    assert slow.websocket.closed == 1013
    assert elapsed < 2.0


def test_dead_client_is_dropped_without_affecting_others() -> None:
    broker = _broker(send_timeout_ms=500)
    rid = uuid.uuid4()
    good = Connection(websocket=FakeSocket(), language="it", address="good")
    dead = Connection(websocket=FakeSocket(fail=True), language="it", address="dead")
    broker.subscribe(rid, good)
    broker.subscribe(rid, dead)

    asyncio.run(broker.publish(rid, {"type": "caption", "sequence": 7}))

    assert good.websocket.sent == [{"type": "caption", "sequence": 7}]
    assert dead not in broker._rooms.get(rid, set())


def test_history_survives_empty_room_for_reconnect() -> None:
    broker = _broker(history_ttl_ms=60_000)
    rid = uuid.uuid4()
    conn = Connection(websocket=FakeSocket(), language="en", address="a")
    broker.subscribe(rid, conn)
    asyncio.run(broker.publish_caption(rid, {"type": "caption", "sequence": 0}))
    broker.unsubscribe(rid, conn)

    # The last phone left, but the caption is still replayable on reconnect.
    assert broker.history(rid) == [{"type": "caption", "sequence": 0}]
    reconnected = Connection(websocket=FakeSocket(), language="en", address="b")
    broker.subscribe(rid, reconnected)
    assert broker.history(rid) == [{"type": "caption", "sequence": 0}]


def test_release_room_clears_history() -> None:
    broker = _broker(history_ttl_ms=60_000)
    rid = uuid.uuid4()
    conn = Connection(websocket=FakeSocket(), language="en", address="a")
    broker.subscribe(rid, conn)
    asyncio.run(broker.publish_caption(rid, {"type": "caption", "sequence": 0}))
    broker.unsubscribe(rid, conn)
    assert broker.history(rid)

    broker.release_room(rid)
    assert broker.history(rid) == []
    assert broker.recent_audio(rid) == []


def test_history_expires_after_ttl_for_empty_room() -> None:
    broker = _broker(history_ttl_ms=1000)
    rid = uuid.uuid4()
    conn = Connection(websocket=FakeSocket(), language="en", address="a")
    broker.subscribe(rid, conn)
    asyncio.run(broker.publish_caption(rid, {"type": "caption", "sequence": 0}))
    broker.unsubscribe(rid, conn)

    # Pretend the room has been empty for longer than the TTL.
    broker._history_seen[rid] = time.time() * 1000.0 - 60_000.0
    assert broker.history(rid) == []
    assert rid not in broker._history_seen
