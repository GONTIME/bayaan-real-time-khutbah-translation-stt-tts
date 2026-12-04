"""Feature 1 — room titles: a name for the room, the URL unchanged.

The operator's request: *"allow user to give a title to the URL not changing it,
also use this title as the name of the room in telegram messages."*

A room is identified by its **code** on five surfaces (discovery, QR, join URL,
projector, room WebSocket) and the visitor token is scoped to it. The title is
display text layered on top: the code stays the only identifier, no URL changes,
and nothing looks a room up by title. What this file pins:

* the untitled path is unchanged (no title in, no title stored, same 8-char code);
* both create routes accept a title, and it is normalised by one rule;
* every rule violation is 422 naming the rule;
* titles may repeat and **can never address a room** (404 when used as a code);
* the title persists on the room and survives a fresh app instance (restart);
* the migration is additive and idempotent (``init_db`` twice);
* the Telegram mirror uses the title as the room's name, with the exact wording
  for both cases and a clean fallback.
"""

from __future__ import annotations

import uuid

import pytest

from bayaan_server.config import (
    DatabaseSettings,
    ProviderSettings,
    Settings,
    TelegramSettings,
)
from bayaan_server.domain.models import ROOM_TITLE_MAX_LENGTH, RoomTitleError, normalise_room_title
from bayaan_server.metrics import MetricsRegistry
from bayaan_server.notify.telegram import TelegramNotifier

from .conftest import make_client


def _settings(tmp_path, *, db_name: str | None = None) -> Settings:
    db = db_name or uuid.uuid4().hex
    return Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/{db}.db"),
        providers=ProviderSettings(
            mock_asr_text="مرحبا بكم في مسجدنا",
            mock_asr_confidence=0.99,
            mock_translation_confidence=0.99,
        ),
    )


# --------------------------------------------------------------------------- #
# The untitled path is unchanged
# --------------------------------------------------------------------------- #


def test_a_room_without_a_title_is_unchanged(tmp_path) -> None:
    with make_client(_settings(tmp_path)) as client:
        started = client.post("/api/v1/rooms/start", json={})
        assert started.status_code == 201, started.text
        body = started.json()
        assert body["title"] is None
        assert len(body["code"]) == 8  # the generated code, exactly as before
        assert body["join_url"].endswith(f"/r/{body['code']}")

        discovery = client.get(f"/api/v1/rooms/{body['code']}").json()
        assert discovery["title"] is None
        assert discovery["room_code"] == body["code"]


# --------------------------------------------------------------------------- #
# A title is accepted, normalised and displayed
# --------------------------------------------------------------------------- #


def test_a_title_is_accepted_on_both_create_routes(tmp_path) -> None:
    with make_client(_settings(tmp_path)) as client:
        started = client.post("/api/v1/rooms/start", json={"title": "  Eid   al-Fitr "})
        assert started.status_code == 201, started.text
        assert started.json()["title"] == "Eid al-Fitr"

        plain = client.post("/api/v1/rooms", json={"title": "Jumuah Khutbah"})
        assert plain.status_code == 201, plain.text
        assert plain.json()["title"] == "Jumuah Khutbah"

        # discovery carries it, and the code is untouched by the title
        discovery = client.get(f"/api/v1/rooms/{plain.json()['code']}").json()
        assert discovery["title"] == "Jumuah Khutbah"
        assert discovery["room_code"] == plain.json()["code"]


def test_the_title_rule_alone_decides(tmp_path) -> None:
    """Normalisation is the same function the routes use (one rule, one place)."""
    assert normalise_room_title("  Eid   al-Fitr ") == "Eid al-Fitr"
    assert normalise_room_title(None) is None
    for bad, reason in (
        ("", "empty"),
        ("   ", "empty"),
        ("line\nbreak", "characters"),
        ("tab\there", "characters"),
        ("x" * (ROOM_TITLE_MAX_LENGTH + 1), "length"),
    ):
        with pytest.raises(RoomTitleError) as exc:
            normalise_room_title(bad)
        assert exc.value.reason == reason


@pytest.mark.parametrize(
    ("title", "rule"),
    [
        ("", "empty"),
        ("   ", "empty"),
        ("line\nbreak", "characters"),
        ("x" * (ROOM_TITLE_MAX_LENGTH + 1), "length"),
    ],
)
def test_a_rejected_title_is_422_naming_the_rule(tmp_path, title: str, rule: str) -> None:
    with make_client(_settings(tmp_path)) as client:
        response = client.post("/api/v1/rooms", json={"title": title})
    assert response.status_code == 422, response.text
    assert f"rule: {rule}" in response.json()["detail"]


def test_titles_may_repeat_and_are_not_identifiers(tmp_path) -> None:
    """Two rooms may share a title; each keeps its own generated code."""
    with make_client(_settings(tmp_path)) as client:
        first = client.post("/api/v1/rooms", json={"title": "Jumuah"}).json()
        second = client.post("/api/v1/rooms", json={"title": "Jumuah"}).json()
        assert first["title"] == second["title"] == "Jumuah"
        assert first["code"] != second["code"]
        assert first["id"] != second["id"]


def test_a_title_may_equal_another_rooms_code(tmp_path) -> None:
    """A title that spells an existing code is legal display text and changes no
    lookup: the string still resolves the room whose CODE it is, not the titled
    room. (F-08: the identity contract from the other direction.)"""
    with make_client(_settings(tmp_path)) as client:
        first = client.post("/api/v1/rooms", json={}).json()
        titled = client.post("/api/v1/rooms", json={"title": first["code"]})
        assert titled.status_code == 201, titled.text
        assert titled.json()["code"] != first["code"]
        assert titled.json()["title"] == first["code"]
        found = client.get(f"/api/v1/rooms/{first['code']}").json()
        assert found["room_code"] == first["code"]
        assert found["title"] is None


def test_bidi_format_characters_are_refused(tmp_path) -> None:
    """F-04: U+202E (RIGHT-TO-LEFT OVERRIDE) would reorder the Telegram header."""
    for title in ("Eid\u202eFitr", "\u200bEid", "Eid\u200f"):
        with pytest.raises(RoomTitleError) as exc:
            normalise_room_title(title)
        assert exc.value.reason == "characters"
        assert "bidi" in str(exc.value)
    with make_client(_settings(tmp_path)) as client:
        response = client.post("/api/v1/rooms", json={"title": "Eid\u202eFitr"})
    assert response.status_code == 422, response.text
    assert "rule: characters" in response.json()["detail"]


def test_the_start_route_applies_the_same_characters_rule(tmp_path) -> None:
    """F-08: the rule is exercised on /rooms/start too, not only on /rooms."""
    with make_client(_settings(tmp_path)) as client:
        response = client.post("/api/v1/rooms/start", json={"title": "line\nbreak"})
    assert response.status_code == 422, response.text
    assert "rule: characters" in response.json()["detail"]


def test_a_title_at_the_maximum_length_is_accepted(tmp_path) -> None:
    """F-08: the boundary is accepted, not off by one."""
    exact = "E" * ROOM_TITLE_MAX_LENGTH
    with make_client(_settings(tmp_path)) as client:
        response = client.post("/api/v1/rooms", json={"title": exact})
    assert response.status_code == 201, response.text
    assert response.json()["title"] == exact


def test_a_title_can_never_address_a_room(tmp_path) -> None:
    """The title is not a lookup key: every route still answers by code only."""
    with make_client(_settings(tmp_path)) as client:
        room = client.post("/api/v1/rooms/start", json={"title": "Eid al-Fitr"}).json()
        # the title, URL-encoded and raw, is not a code
        assert client.get("/api/v1/rooms/Eid%20al-Fitr").status_code == 404
        assert client.get("/api/v1/rooms/Eid al-Fitr").status_code == 404
        assert client.get("/api/v1/rooms/Eid%20al-Fitr/qr.svg").status_code == 404
        # ...while the code still is
        assert client.get(f"/api/v1/rooms/{room['code']}").status_code == 200
        # and the project's own title-shaped 404 body names no room
        assert client.get("/api/v1/rooms/Eid%20al-Fitr").json()["detail"] == "room not found"


# --------------------------------------------------------------------------- #
# Persistence and the migration
# --------------------------------------------------------------------------- #


def test_the_title_survives_a_restart(tmp_path) -> None:
    """The title is on disk and a fresh app instance reads it back.

    The room is not joinable after a restart, and that is *by design*: the §110
    startup hygiene sweep closes a session a dead process left LIVE (the row below
    goes ``LIVE -> FAILED`` and ``rooms.active -> 0``). Survival therefore means
    the title **persisted with the room row** — proven at the file level and by
    reading it through the second instance — not that the dead URL reopens.
    """
    import asyncio
    import sqlite3

    from bayaan_server.db.repository import RoomRepository

    settings = _settings(tmp_path, db_name="restart")
    with make_client(settings) as client:
        created = client.post("/api/v1/rooms/start", json={"title": "Fitr 2026"}).json()
        for status in ("READY", "LIVE"):
            moved = client.post(
                f"/api/v1/sessions/{created['session_id']}/status",
                json={"status": status},
            )
            assert moved.status_code == 200, moved.text
    code = created["code"]

    # 1. the row is on disk with its title (read-only, straight from the file)
    db_path = tmp_path / "restart.db"
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT code, title FROM rooms").fetchall()
    finally:
        con.close()
    assert rows == [(code, "Fitr 2026")]

    # 2. a brand-new app instance reads the same title back
    with make_client(settings) as client:
        state = client.app.state.service

        async def read_back():
            async with state.session_factory() as db:
                room = await RoomRepository(db).get_by_code(code)
                return room.title if room is not None else None

        assert asyncio.run(read_back()) == "Fitr 2026"
        # ...and the room is closed to new joiners because the old session died
        assert client.get(f"/api/v1/rooms/{code}").status_code == 404


def test_the_migration_is_additive_and_idempotent(tmp_path) -> None:
    """init_db twice on one engine is safe; the column is additive/nullable."""
    import asyncio

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from bayaan_server.db.engine import init_db

    url = f"sqlite+aiosqlite:///{tmp_path}/ddl.db"

    async def twice():
        engine = create_async_engine(url)
        await init_db(engine)
        await init_db(engine)  # the guarded ALTER TABLE must not raise
        async with engine.connect() as conn:
            rows = (
                await conn.execute(text("PRAGMA table_info(rooms)"))
            ).all()
            notnull = {r[1]: r[3] for r in rows}
        await engine.dispose()
        return notnull

    columns = asyncio.run(twice())
    assert "title" in columns
    assert columns["title"] == 0, "the title column must be nullable (no backfill)"


def test_the_session_response_exposes_the_title(tmp_path) -> None:
    """The operator dashboard can show the event name beside the code."""
    with make_client(_settings(tmp_path)) as client:
        started = client.post("/api/v1/rooms/start", json={"title": "Isra"}).json()
        for status in ("READY", "LIVE"):
            moved = client.post(
                f"/api/v1/sessions/{started['session_id']}/status",
                json={"status": status},
            )
            assert moved.status_code == 200, moved.text
        session = client.get(f"/api/v1/sessions/{started['session_id']}").json()
        assert session["room_code"] == started["code"]
        assert session["room_title"] == "Isra"
        listed = client.get("/api/v1/sessions/active").json()
        assert any(s["room_title"] == "Isra" for s in listed)


# --------------------------------------------------------------------------- #
# The Telegram mirror
# --------------------------------------------------------------------------- #


def _notifier(tmp_path) -> TelegramNotifier:
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/tg.db"),
        telegram=TelegramSettings(
            enabled=True, bot_token="123:TEST", chat_id="-100", include_room_code=True
        ),
    )
    return TelegramNotifier(settings, MetricsRegistry())


_EVENT = {
    "sequence": 12,
    "arabic": "الحمد لله",
    "targets": {"it": {"state": "ok", "text": "Lode ad Allah"}},
}


def test_the_caption_header_uses_the_title(tmp_path) -> None:
    notifier = _notifier(tmp_path)
    titled = notifier.format_caption(_EVENT, "ABC12345", title="Eid al-Fitr")
    plain = notifier.format_caption(_EVENT, "ABC12345")
    assert titled.splitlines()[0] == "Bayaan · Eid al-Fitr · room ABC12345 · line #12"
    # no title => exactly today's wording
    assert plain.splitlines()[0] == "Bayaan · room ABC12345 · line #12"


def test_both_announcements_include_the_title(tmp_path) -> None:
    notifier = _notifier(tmp_path)
    assert notifier.announce_session_started("ABC12345", "Eid al-Fitr") is True
    assert notifier.announce_session_ended("ABC12345", "Eid al-Fitr") is True
    texts = [job.text for job in notifier._queue]  # noqa: SLF001 - the test owns it
    assert texts[0] == (
        "[BAYAAN] Live Translation Started - Room ABC12345\nTopic: Eid al-Fitr"
    )
    assert texts[1] == (
        "[BAYAAN] Live Translation Ended - Room ABC12345\nTopic: Eid al-Fitr"
    )


def test_the_announcements_fall_back_to_the_code_wording(tmp_path) -> None:
    notifier = _notifier(tmp_path)
    notifier.announce_session_started("ABC12345")
    notifier.announce_session_ended("ABC12345")
    texts = [job.text for job in notifier._queue]  # noqa: SLF001 - the test owns it
    assert texts[0] == "[BAYAAN] Live Translation Started - Room ABC12345"
    assert texts[1] == "[BAYAAN] Live Translation Ended - Room ABC12345"


def test_the_mirror_carries_the_room_title_end_to_end(tmp_path) -> None:
    """A real room with a title: the pipeline hands the mirror the room's name."""
    with make_client(_settings(tmp_path)) as client:
        state = client.app.state.service
        started = client.post("/api/v1/rooms/start", json={"title": "Eid al-Fitr"}).json()

        async def title_from_db():
            async with state.session_factory() as db:
                return await state.ingest_service._room_title(  # noqa: SLF001
                    __import__("uuid").UUID(started["room_id"]), db
                )

        import asyncio

        assert asyncio.run(title_from_db()) == "Eid al-Fitr"

def test_zwnj_is_accepted_because_it_is_orthography() -> None:
    """N-01: U+200C ZWNJ is ordinary Persian/Urdu/Bengali spelling, not a control."""
    for title in ("\u062e\u0637\u0628\u0647\u200c\u06cc \u0639\u06cc\u062f",):
        assert normalise_room_title(title) is not None


def test_zwj_is_accepted_because_it_joins_emoji() -> None:
    """N-01: U+200D ZWJ glues emoji; refusing category Cf wholesale broke this."""
    assert normalise_room_title("\u062e\u0627\u0646\u0648\u0627\u062f\u0647 \U0001f468\u200d\U0001f469\u200d\U0001f467") is not None

def test_a_title_of_only_joiners_is_refused() -> None:
    """Round-3 residual: invisible titles render blank and break the Telegram header."""
    for title in ("\u200c", "\u200d", "\u200c\u200d", "  \u200c  "):
        with pytest.raises(RoomTitleError) as exc:
            normalise_room_title(title)
        assert exc.value.reason == "empty"
