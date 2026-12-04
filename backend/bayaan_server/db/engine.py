"""Database engine and session management (§117, §187)."""

from __future__ import annotations

from sqlalchemy import event, func, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

from bayaan_server.config import Settings
from bayaan_server.logging_setup import get_logger
from .orm import Base, CaptionTargetRow, LiveSegmentRow

logger = get_logger(__name__)


def create_engine(settings: Settings) -> AsyncEngine:
    url = make_url(settings.database.url)
    is_sqlite = url.get_backend_name() == "sqlite"
    busy_timeout_ms = settings.database.sqlite_busy_timeout_ms
    engine = create_async_engine(
        settings.database.url,
        echo=settings.database.echo_sql,
        future=True,
        # sqlite3's own connection timeout is in seconds. It is the fallback
        # while the explicit PRAGMA below is applied on every new connection.
        connect_args={"timeout": busy_timeout_ms / 1000.0} if is_sqlite else {},
    )
    if is_sqlite:
        @event.listens_for(engine.sync_engine, "connect")
        def _apply_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
            """Make SQLite tolerate a slow translation transaction.

            A live line can hold the single SQLite writer for several seconds
            while remote translation runs. WAL lets room readers keep working,
            and the busy timeout makes a second writer wait instead of failing
            immediately with "database is locked".
            """
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
                if settings.database.sqlite_wal:
                    cursor.execute("PRAGMA journal_mode=WAL")
                    cursor.execute("PRAGMA synchronous=NORMAL")
                cursor.execute("PRAGMA temp_store=MEMORY")
                cursor.execute("PRAGMA foreign_keys=ON")
            finally:
                cursor.close()

    return engine


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def _repair_duplicate_sequences(conn) -> tuple[int, int]:
    """Renumber legacy duplicate ``(session_id, sequence)`` rows once.

    Older databases were written before the unique index existed, so two
    concurrent lines could share a sequence. Renumbering is safe ONLY when the
    affected sequence was never exported: a ``caption_targets`` row for that
    ``(session_id, sequence)`` belongs to the sequence, not to one particular
    segment, so moving the segments would silently attach captions to the
    wrong line. Likewise, a non-null ``client_utterance_id`` is an idempotency
    record and must not be reshuffled.

    If either condition is present the migration stops loudly. Safe legacy
    groups (all audio-ingested rows, no persisted captions) are renumbered
    above the session's current maximum, preserving every row.
    """
    group_stmt = (
        select(
            LiveSegmentRow.session_id,
            LiveSegmentRow.sequence,
            func.count().label("row_count"),
        )
        .group_by(LiveSegmentRow.session_id, LiveSegmentRow.sequence)
        .having(func.count() > 1)
    )
    groups = (await conn.execute(group_stmt)).all()
    if not groups:
        return 0, 0

    repaired_rows = 0
    for session_id, sequence, _row_count in groups:
        target_count = await conn.scalar(
            select(func.count())
            .select_from(CaptionTargetRow)
            .where(
                CaptionTargetRow.session_id == session_id,
                CaptionTargetRow.sequence == sequence,
            )
        )
        if target_count:
            raise RuntimeError(
                "duplicate live_segments sequences overlap persisted caption "
                f"targets (session={session_id}, sequence={sequence}); "
                "refusing to renumber automatically"
            )

        rows = (
            await conn.execute(
                select(
                    LiveSegmentRow.id,
                    LiveSegmentRow.client_utterance_id,
                )
                .where(
                    LiveSegmentRow.session_id == session_id,
                    LiveSegmentRow.sequence == sequence,
                )
                .order_by(LiveSegmentRow.created_at, LiveSegmentRow.id)
            )
        ).all()
        if any(row.client_utterance_id is not None for row in rows):
            raise RuntimeError(
                "duplicate live_segments sequences carry browser-ASR "
                f"idempotency ids (session={session_id}, sequence={sequence}); "
                "refusing to renumber automatically"
            )

        max_sequence = await conn.scalar(
            select(func.max(LiveSegmentRow.sequence)).where(
                LiveSegmentRow.session_id == session_id
            )
        )
        next_sequence = (max_sequence if max_sequence is not None else -1) + 1
        # Keep the first row's original sequence; move every later duplicate
        # above the session maximum. The order is deterministic (oldest first).
        for row in rows[1:]:
            await conn.execute(
                update(LiveSegmentRow)
                .where(LiveSegmentRow.id == row.id)
                .values(sequence=next_sequence)
            )
            next_sequence += 1
            repaired_rows += 1

    return len(groups), repaired_rows


async def init_db(engine: AsyncEngine, *, strict: bool = False) -> None:
    """Phase 0 schema bootstrap with idempotent, savepoint-isolated migrations.

    Each statement runs in its own SAVEPOINT so a caught duplicate-column or
    duplicate-data error never aborts the outer transaction (critical on
    PostgreSQL). ``strict`` (production) turns duplicate DATA that blocks a
    unique index into a startup failure; development logs a loud warning so a
    legacy local DB can still boot while it is cleaned up.
    """

    async def _ddl(
        sql: str,
        *,
        duplicate_markers: tuple[str, ...] = ("duplicate column", "already exists"),
        event: str,
    ) -> None:
        try:
            async with conn.begin_nested():
                await conn.exec_driver_sql(sql)
        except (OperationalError, ProgrammingError) as exc:
            msg = str(exc).lower()
            if not any(marker in msg for marker in duplicate_markers):
                raise
            logger.debug("schema DDL already applied", extra={"event": event})

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Idempotent additive column migrations (SQLite + PostgreSQL compatible).
        await _ddl(
            "ALTER TABLE rooms ADD COLUMN title VARCHAR(128)",
            event="schema_room_title",
        )
        await _ddl(
            "ALTER TABLE live_segments ADD COLUMN asr_scored BOOLEAN",
            event="schema_asr_scored",
        )
        await _ddl(
            "ALTER TABLE live_sessions ADD COLUMN video_feed_url VARCHAR(512)",
            event="schema_video_feed_url",
        )
        await _ddl(
            "ALTER TABLE live_sessions ADD COLUMN video_feed_kind VARCHAR(32)",
            event="schema_video_feed_kind",
        )
        # ADR-0015: DEFAULT FALSE is accepted by both SQLite 3.23+ and PostgreSQL.
        await _ddl(
            "ALTER TABLE live_sessions ADD COLUMN video_feed_mobile "
            "BOOLEAN NOT NULL DEFAULT FALSE",
            event="schema_video_feed_mobile",
        )
        await _ddl(
            "ALTER TABLE live_segments ADD COLUMN client_utterance_id UUID",
            event="schema_client_utterance_id",
        )
        # Missing query indexes for existing databases (idempotent on both engines).
        for idx_sql, idx_event in (
            (
                "CREATE INDEX IF NOT EXISTS ix_audit_log_timestamp "
                "ON audit_log (timestamp)",
                "schema_idx_audit_log_timestamp",
            ),
            (
                "CREATE INDEX IF NOT EXISTS ix_live_sessions_status "
                "ON live_sessions (status)",
                "schema_idx_live_sessions_status",
            ),
            (
                "CREATE INDEX IF NOT EXISTS ix_rooms_session_id "
                "ON rooms (session_id)",
                "schema_idx_rooms_session_id",
            ),
        ):
            await _ddl(idx_sql, event=idx_event)

        # One-time legacy data repair BEFORE the unique indexes. A pre-index DB
        # may contain duplicate sequences from concurrent ingests; the guard in
        # the helper refuses ambiguous rows (exported captions or idempotency
        # ids) instead of silently reattaching them.
        repaired_groups, repaired_rows = await _repair_duplicate_sequences(conn)
        if repaired_rows:
            logger.warning(
                "renumbered legacy duplicate live_segments sequences",
                extra={
                    "event": "schema_duplicate_sequences_repaired",
                    "data": {
                        "groups": repaired_groups,
                        "rows": repaired_rows,
                    },
                },
            )

        # BUG-018 + browser-ASR idempotency: unique indexes. A failure here means
        # duplicate DATA already exists, not that the index is already present.
        for sql, event in (
            (
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "uq_live_segments_session_sequence "
                "ON live_segments (session_id, sequence)",
                "schema_duplicate_sequences",
            ),
            (
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "uq_live_segments_session_client_utterance "
                "ON live_segments (session_id, client_utterance_id)",
                "schema_duplicate_client_utterance",
            ),
        ):
            try:
                async with conn.begin_nested():
                    await conn.exec_driver_sql(sql)
            except IntegrityError:
                if strict:
                    raise
                logger.warning(
                    "existing duplicate live_segments rows prevent a unique "
                    "index; clean the database before production",
                    extra={"event": event},
                )