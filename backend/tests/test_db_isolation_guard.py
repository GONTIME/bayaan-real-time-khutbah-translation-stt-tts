"""R2 — no test run may write the pilot database, and the backup must follow it.

Two independent defects are pinned here:

* the pilot database was reachable from a test (``test_auth.py`` built a bare
  ``Settings()``, the app lifespan ran ``init_db`` + ``sweep_on_startup``, and the
  store's own audit trail records the scar as ``SESSION_ENDED / hygiene_restart``);
* the Control Panel's automatic backup copied a dead 147 456-byte root file
  instead of the live 28.9 MB database, and rotated by an mtime that ``copy2``
  makes identical for every copy.

The guard is tested three ways because it has three failure modes: too weak (the
pilot path is allowed), too strict (a temporary or ``:memory:`` database is
refused and the suite becomes unrunnable), and unreachable (an explicit URL passed
straight to ``create_app`` slips past an ambient-only check).
"""

from __future__ import annotations

import asyncio
import inspect
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from . import conftest as test_conftest
from bayaan_server.config import DatabaseSettings, Settings

PILOT = (Path(__file__).resolve().parents[1] / "bayaan_dev.db").resolve()


def _pilot_fingerprint() -> tuple[int, int, int]:
    """Size, mtime_ns and audit_log row count of the pilot store (read-only)."""
    stat = PILOT.stat()
    con = sqlite3.connect(f"file:{PILOT.as_posix()}?mode=ro", uri=True)
    try:
        rows = con.execute("select count(*) from audit_log").fetchone()[0]
    finally:
        con.close()
    return stat.st_size, stat.st_mtime_ns, rows


# ---------------------------------------------------------------------------
# The pure refusal decision (AC-R2-1, AC-R2-11)
# ---------------------------------------------------------------------------


def test_guard_refuses_the_pilot_database_path() -> None:
    url = f"sqlite+aiosqlite:///{PILOT.as_posix()}"
    reason = test_conftest._pilot_database_refusal_reason(url)
    assert reason is not None
    assert "REFUSING TO RUN" in reason
    assert str(PILOT) in reason, "the message must name the offending path"
    assert "BAYAAN_DATABASE__URL" in reason, "and the remedy"


def test_guard_refuses_a_non_temporary_path() -> None:
    url = "sqlite+aiosqlite:///./scratch.db"
    reason = test_conftest._pilot_database_refusal_reason(url)
    assert reason is not None
    assert "temporary" in reason
    # And the same path spelled absolutely, inside the repository.
    absolute = f"sqlite+aiosqlite:///{(Path.cwd() / 'scratch.db').as_posix()}"
    assert test_conftest._pilot_database_refusal_reason(absolute) is not None


def test_guard_refuses_repository_paths_that_only_look_temporary() -> None:
    """Repair R2-R-02: "temporary" is a prefix, not a substring.

    Before the fix, any path *containing* ``/tmp/`` counted as temporary, so these
    four repository spellings — all under the repo — were accepted as safe.
    """
    backend = Path(__file__).resolve().parents[1]
    repo = backend.parent
    spellings = [
        backend / "tmp" / "x.db",
        backend / "appdata" / "local" / "temp" / "x.db",
        backend / "var" / "tmp" / "x.db",
        repo / "docs" / "var" / "folders" / "x.db",
    ]
    for path in spellings:
        url = f"sqlite+aiosqlite:///{path.as_posix()}"
        reason = test_conftest._pilot_database_refusal_reason(url)
        assert reason is not None, f"{path} must be refused: it is inside the repository"
        assert "REFUSING TO RUN" in reason
    # Repair R2-R-05: a *relative* URL is anchored by config._anchor_sqlite_url, so
    # these two spellings land in backend/ and must be refused like the absolute
    # ones above. The guard now calls the application's own parser, so the URL the
    # guard judges is the URL the app will open.
    for spelling in (
        "sqlite+aiosqlite:///tmp/x.db",
        "sqlite+aiosqlite:///./tmp/x.db",
    ):
        reason = test_conftest._pilot_database_refusal_reason(spelling)
        assert reason is not None, f"{spelling} must be refused: it anchors into backend/"
        assert "REFUSING TO RUN" in reason
    # ... and a SQLite URL that names no path at all is refused rather than allowed
    # (prefer refuse over allow: the guard cannot show it is temporary).
    unparseable = "sqlite+aiosqlite://"
    reason = test_conftest._pilot_database_refusal_reason(unparseable)
    assert reason is not None, "an unparseable SQLite URL must be refused, not allowed"
    assert "REFUSING TO RUN" in reason
    # ... while another account's temp directory is still allowed (V-R2-1a probes it).
    other = "sqlite+aiosqlite:///C:/Users/x/AppData/Local/Temp/pytest-of-x/scratch.db"
    assert test_conftest._pilot_database_refusal_reason(other) is None


def test_guard_allows_memory_and_temp_paths(tmp_path: Path) -> None:
    assert test_conftest._pilot_database_refusal_reason("sqlite+aiosqlite:///:memory:") is None
    temp_url = f"sqlite+aiosqlite:///{(tmp_path / 'wire.db').as_posix()}"
    assert test_conftest._pilot_database_refusal_reason(temp_url) is None
    # Non-SQLite URLs are not this guard's business (the test suite may use any).
    assert test_conftest._pilot_database_refusal_reason("postgresql+asyncpg://x/y") is None


def test_autouse_guard_is_discovered_by_the_session() -> None:
    """The structural proof that the guard is session-wide (AC-R2-1)."""
    fixture = test_conftest._refuse_the_pilot_database
    marker = getattr(fixture, "_fixture_function_marker", None) or getattr(
        fixture, "_pytestfixturefunction", None
    )
    assert marker is not None, "not a fixture"
    assert marker.autouse is True
    assert marker.scope == "session"
    inner = getattr(fixture, "_fixture_function", fixture)
    source = inspect.getsource(inner)
    assert "Settings().database.url" in source
    assert "AssertionError" in source, "it must fail, never skip"


# ---------------------------------------------------------------------------
# The per-engine guard (AC-R2-2, AC-R2-3)
# ---------------------------------------------------------------------------


def test_create_engine_wrapper_refuses_an_explicit_pilot_url(tmp_path: Path) -> None:
    """An ambient-only guard cannot see ``Settings(database=…)`` built by hand."""
    from bayaan_server.db.engine import create_engine as db_create_engine

    pilot_url = f"sqlite+aiosqlite:///{PILOT.as_posix()}"
    hostile = Settings(database=DatabaseSettings(url=pilot_url))
    with pytest.raises(AssertionError) as excinfo:
        db_create_engine(hostile)
    assert "REFUSING TO RUN" in str(excinfo.value)

    # ... and it delegates: a temporary database is still constructible.
    allowed = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{(tmp_path / 'ok.db').as_posix()}")
    )

    async def _roundtrip() -> None:
        engine = db_create_engine(allowed)
        try:
            async with engine.begin() as conn:
                await conn.exec_driver_sql("create table t (x int)")
        finally:
            await engine.dispose()

    asyncio.run(_roundtrip())
    assert (tmp_path / "ok.db").exists()


def test_settings_resolves_the_pilot_path_by_default() -> None:
    """The hazard, stated as a fact: a bare Settings() is the pilot database."""
    settings = Settings()
    reason = test_conftest._pilot_database_refusal_reason(str(settings.database.url))
    # Under the redirected suite this is already a temp path, which is the fix in
    # action; without the redirect it is the pilot file and must be refused.
    if reason is None:
        assert test_conftest._sqlite_path_from_url(str(settings.database.url)) != PILOT
    else:
        assert "REFUSING TO RUN" in reason


# ---------------------------------------------------------------------------
# The regression test the rules plan asks for (AC-R2-4 evidence, without editing
# test_auth.py — that file is outside this task's scope)
# ---------------------------------------------------------------------------


def test_pilot_database_is_never_touched_by_the_suite(tmp_path: Path) -> None:
    """Run the formerly-offending file in a child session and prove the pilot is untouched."""
    before = _pilot_fingerprint()
    env = dict(os.environ)
    env["BAYAAN_DATABASE__URL"] = (
        f"sqlite+aiosqlite:///{(tmp_path / 'child-auth.db').as_posix()}"
    )
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_auth.py", "-q",
         "-p", "no:cacheprovider"],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    after = _pilot_fingerprint()
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    assert "6 passed" in proc.stdout, proc.stdout[-1000:]
    assert (tmp_path / "child-auth.db").exists(), "the redirect must be honoured"
    assert after == before, (
        "the pilot database changed: size/mtime/audit rows "
        f"{before} -> {after}"
    )


def test_unredirected_session_is_refused_without_touching_the_pilot(
    tmp_path: Path,
) -> None:
    """Fail loudly, open nothing: the guard's whole point (AC-R2-5).

    A child session is pointed *at the pilot path* on purpose. If the guard is
    absent or bypassable, this test is the one that would write it — so the
    precondition is the pure-helper test above, which runs first in this file.
    """
    before = _pilot_fingerprint()
    env = dict(os.environ)
    env["BAYAAN_DATABASE__URL"] = f"sqlite+aiosqlite:///{PILOT.as_posix()}"
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_auth.py", "-q",
         "-p", "no:cacheprovider"],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    after = _pilot_fingerprint()
    assert proc.returncode != 0, proc.stdout[-1500:]
    assert "REFUSING TO RUN" in (proc.stdout + proc.stderr)
    assert after == before, f"the pilot database was touched: {before} -> {after}"


# The two backup-path regressions (AC-R2-6/AC-R2-7) live in
# tests/test_control_panel_process.py, beside the rest of the panel's
# operational behaviour.


def test_backup_of_a_wal_database_includes_uncheckpointed_frames(
    tmp_path: Path, monkeypatch
) -> None:
    """Repair R2-R-01: ``copy2`` loses committed frames that still live in ``-wal``.

    A WAL-mode database with an **open writer** keeps committed rows in the WAL until
    a checkpoint. ``shutil.copy2`` copies the main file only; ``sqlite3.Connection.backup``
    reads a consistent snapshot including the WAL. The second half of the test proves
    the difference by copying the same source the old way.
    """
    import shutil

    from tools import control_panel as cp

    live = tmp_path / "backend"
    live.mkdir()
    db_file = live / "bayaan_dev.db"
    writer = sqlite3.connect(str(db_file))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        writer.executemany(
            "INSERT INTO t (v) VALUES (?)", [(f"row-{i}",) for i in range(50)]
        )
        writer.commit()
        wal = Path(str(db_file) + "-wal")
        assert wal.exists() and wal.stat().st_size > 0, "fixture must hold live WAL frames"

        root = tmp_path / "repo"
        root.mkdir()
        monkeypatch.setattr(cp, "PROJECT_ROOT", root)
        monkeypatch.setattr(cp, "BACKEND_DIR", live)
        monkeypatch.setenv(
            "BAYAAN_DATABASE__URL", f"sqlite+aiosqlite:///{db_file.as_posix()}"
        )

        result = cp.auto_backup_database()
        assert result is not None
        con = sqlite3.connect(f"file:{Path(result).as_posix()}?mode=ro", uri=True)
        try:
            rows = con.execute("SELECT COUNT(*) FROM t").fetchone()[0]
            integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            con.close()
        assert rows == 50, f"the backup lost WAL frames: {rows} rows"
        assert integrity == "ok"

        # The pre-fix behaviour, demonstrated on the same source.
        naive = tmp_path / "naive_copy.db"
        shutil.copy2(db_file, naive)
        con = sqlite3.connect(f"file:{naive.as_posix()}?mode=ro", uri=True)
        try:
            naive_rows = con.execute("SELECT COUNT(*) FROM t").fetchone()[0]
        except sqlite3.DatabaseError:
            naive_rows = None
        finally:
            con.close()
        assert naive_rows != 50, (
            "the fixture checkpointed on its own; the WAL defect is not reachable in this run"
        )
    finally:
        writer.close()
