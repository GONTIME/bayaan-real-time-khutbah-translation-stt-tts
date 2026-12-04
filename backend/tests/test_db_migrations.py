"""Database migration regressions for legacy live-segment sequences.

The original schema allowed two concurrent ingests to persist the same
``(session_id, sequence)``. A one-time repair must renumber only unambiguous
legacy rows, then the unique index must exist so future races are rejected.
"""

from __future__ import annotations

import asyncio
import sqlite3
import uuid

import pytest
from sqlalchemy import text

from bayaan_server.config import DatabaseSettings, Settings
from bayaan_server.db.engine import create_engine, init_db


def _create_legacy_tables(path, *, with_target: bool = False) -> None:
    con = sqlite3.connect(path)
    con.execute(
        """
        CREATE TABLE live_segments (
            id CHAR(32) NOT NULL PRIMARY KEY,
            session_id CHAR(32) NOT NULL,
            sequence INTEGER NOT NULL,
            raw_arabic VARCHAR NOT NULL,
            normalized_arabic VARCHAR NOT NULL,
            content_type VARCHAR(32) NOT NULL,
            source_segment_id CHAR(32),
            asr_confidence FLOAT NOT NULL,
            alignment_confidence FLOAT NOT NULL,
            created_at DATETIME
        )
        """
    )
    session_id = uuid.uuid4().hex
    for index in range(2):
        con.execute(
            "INSERT INTO live_segments VALUES (?, ?, 0, ?, ?, ?, NULL, ?, ?, ?)",
            (
                uuid.uuid4().hex,
                session_id,
                f"خط {index}",
                f"خط {index}",
                "UNKNOWN",
                0.99,
                0.0,
                f"2026-10-25 10:00:0{index}",
            ),
        )
    if with_target:
        con.execute(
            """
            CREATE TABLE caption_targets (
                id CHAR(32) NOT NULL PRIMARY KEY,
                session_id CHAR(32) NOT NULL,
                sequence INTEGER NOT NULL,
                lang VARCHAR(16) NOT NULL,
                text VARCHAR NOT NULL,
                state VARCHAR(24) NOT NULL,
                route VARCHAR(64) NOT NULL,
                speak BOOLEAN NOT NULL,
                created_at DATETIME
            )
            """
        )
        con.execute(
            "INSERT INTO caption_targets VALUES (?, ?, 0, 'en', 'hello', 'ok', '', 0, NULL)",
            (uuid.uuid4().hex, session_id),
        )
    con.commit()
    con.close()


def _run_init(path):
    async def run():
        settings = Settings(
            database=DatabaseSettings(
                url=f"sqlite+aiosqlite:///{path.as_posix()}"
            )
        )
        engine = create_engine(settings)
        try:
            await init_db(engine)
            async with engine.connect() as conn:
                return {
                    "journal_mode": (
                        await conn.execute(text("PRAGMA journal_mode"))
                    ).scalar(),
                    "busy_timeout": (
                        await conn.execute(text("PRAGMA busy_timeout"))
                    ).scalar(),
                    "duplicates": (
                        await conn.execute(
                            text(
                                "SELECT COUNT(*) FROM ("
                                "SELECT session_id, sequence FROM live_segments "
                                "GROUP BY session_id, sequence HAVING COUNT(*) > 1)"
                            )
                        )
                    ).scalar(),
                    "rows": (
                        await conn.execute(text("SELECT COUNT(*) FROM live_segments"))
                    ).scalar(),
                    "sequences": (
                        await conn.execute(
                            text("SELECT sequence FROM live_segments ORDER BY sequence")
                        )
                    ).scalars().all(),
                    "indexes": set(
                        (
                            await conn.execute(
                                text(
                                    "SELECT name FROM sqlite_master "
                                    "WHERE type='index' AND tbl_name='live_segments'"
                                )
                            )
                        ).scalars().all()
                    ),
                }
        finally:
            await engine.dispose()

    return asyncio.run(run())


def test_legacy_duplicate_sequences_are_repaired_before_unique_index(tmp_path) -> None:
    path = tmp_path / "legacy.db"
    _create_legacy_tables(path)

    result = _run_init(path)

    assert result["duplicates"] == 0
    assert result["rows"] == 2
    assert result["sequences"] == [0, 1]
    assert "uq_live_segments_session_sequence" in result["indexes"]
    assert result["journal_mode"] == "wal"
    assert result["busy_timeout"] == 15000


def test_repair_refuses_when_a_duplicate_sequence_has_exported_captions(
    tmp_path,
) -> None:
    path = tmp_path / "legacy-target.db"
    _create_legacy_tables(path, with_target=True)

    with pytest.raises(RuntimeError, match="caption targets"):
        _run_init(path)
