"""Control-panel process management (BUG-PROC-001).

Windows does not kill children when their parent exits, and the old stop path
trusted its Popen handle. The result was orphaned uvicorn processes that kept
serving the OLD ``backend/.env``: the stale instance held ``127.0.0.1:8000``
while the new one bound ``0.0.0.0:8000``, so Windows routed localhost traffic to
the old process and "Start" appeared to ignore every saved setting.

These tests cover the discovery/ownership rules without starting real servers.
"""

from __future__ import annotations

import inspect
import os
import sys
import time
from pathlib import Path

import pytest

from tools import control_panel as cp

NETSTAT = """
Active Connections

  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:8000           0.0.0.0:0              LISTENING       4242
  TCP    127.0.0.1:8000         0.0.0.0:0              LISTENING       5151
  TCP    127.0.0.1:8000         127.0.0.1:51234        ESTABLISHED     4242
  TCP    0.0.0.0:5173           0.0.0.0:0              LISTENING       6262
  TCP    [::]:8000              [::]:0                 LISTENING       4242
"""


def _uvicorn_cmd() -> str:
    return (
        r'"D:\mosque\backend\.venv\Scripts\python.exe" -m uvicorn '
        "bayaan_server.api.app:create_app --factory --host 0.0.0.0 --port 8000"
    )


def _vite_cmd() -> str:
    return f'"C:\\nodejs\\node.exe" "{cp.FRONTEND_DIR}\\node_modules\\vite\\bin\\vite.js"'


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #


def test_parse_netstat_finds_listeners_and_ignores_connections() -> None:
    assert cp._parse_netstat(NETSTAT, 8000) == [4242, 5151]
    assert cp._parse_netstat(NETSTAT, 5173) == [6262]
    assert cp._parse_netstat(NETSTAT, 9999) == []
    assert cp._parse_netstat("", 8000) == []


def test_process_classification_is_conservative() -> None:
    table = {
        1: {"name": "python.exe", "parent": 0, "cmd": _uvicorn_cmd()},
        2: {"name": "node.exe", "parent": 0, "cmd": _vite_cmd()},
        3: {"name": "other.exe", "parent": 0, "cmd": r"C:\other\other.exe --serve"},
        4: {"name": "cmd.exe", "parent": 1, "cmd": "npm run dev"},
    }
    assert cp._is_bayaan_service(1, table) is True
    assert cp._is_bayaan_service(2, table) is True
    assert cp._is_bayaan_service(3, table) is False
    assert cp._is_bayaan_service(999, table) is False
    # A wrapper started BY one of ours is ours too (npm.cmd fallback).
    assert cp._is_ours_or_child_of_ours(4, table) is True
    assert cp._is_ours_or_child_of_ours(3, table) is False


# --------------------------------------------------------------------------- #
# Reaping orphans
# --------------------------------------------------------------------------- #


def test_reap_orphans_kills_a_stale_bayaan_listener(monkeypatch) -> None:
    killed: list[int] = []
    monkeypatch.setattr(cp, "_kill_tree", lambda pid: killed.append(pid) or True)
    monkeypatch.setattr(cp, "port_pids", lambda port: [4242])
    monkeypatch.setattr(
        cp,
        "_windows_process_table",
        lambda: {4242: {"name": "python.exe", "parent": 0, "cmd": _uvicorn_cmd()}},
    )

    proc = cp.ServiceProcess("backend", cp.BACKEND_PORT)
    assert proc.reap_orphans() == [4242]
    assert killed == [4242]


def test_reap_orphans_never_touches_a_foreign_program(monkeypatch) -> None:
    killed: list[int] = []
    monkeypatch.setattr(cp, "_kill_tree", lambda pid: killed.append(pid) or True)
    monkeypatch.setattr(cp, "port_pids", lambda port: [777])
    monkeypatch.setattr(
        cp,
        "_windows_process_table",
        lambda: {777: {"name": "other.exe", "parent": 0, "cmd": "C:\\other\\other.exe"}},
    )

    proc = cp.ServiceProcess("backend", cp.BACKEND_PORT)
    assert proc.reap_orphans() == []
    assert killed == []


# --------------------------------------------------------------------------- #
# Start / stop
# --------------------------------------------------------------------------- #


def test_start_refuses_when_a_foreign_program_owns_the_port(monkeypatch) -> None:
    monkeypatch.setattr(cp, "port_pids", lambda port: [777])
    monkeypatch.setattr(
        cp,
        "_windows_process_table",
        lambda: {777: {"name": "other.exe", "parent": 0, "cmd": "C:\\other\\other.exe"}},
    )
    proc = cp.ServiceProcess("backend", cp.BACKEND_PORT)
    ok, err = proc.start([sys.executable, "-c", "pass"], Path("."))
    assert ok is False
    assert "already in use" in err and "777" in err
    assert proc.process is None

def test_stop_frees_the_port_even_without_a_tracked_handle(monkeypatch) -> None:
    """The panel may have been restarted: only the port knows the orphan."""
    killed: list[int] = []
    calls = {"n": 0}

    def fake_pids(port: int) -> list[int]:
        calls["n"] += 1
        return [4242] if calls["n"] == 1 else []

    monkeypatch.setattr(cp, "_kill_tree", lambda pid: killed.append(pid) or True)
    monkeypatch.setattr(cp, "port_pids", fake_pids)
    monkeypatch.setattr(
        cp,
        "_windows_process_table",
        lambda: {4242: {"name": "python.exe", "parent": 0, "cmd": _uvicorn_cmd()}},
    )

    proc = cp.ServiceProcess("backend", cp.BACKEND_PORT)
    assert proc.stop() is True
    assert killed == [4242]
    assert proc.last_error == ""


def test_stop_reports_a_port_it_cannot_free(monkeypatch) -> None:
    monkeypatch.setattr(cp, "_kill_tree", lambda pid: True)
    monkeypatch.setattr(cp, "port_pids", lambda port: [777])
    monkeypatch.setattr(
        cp,
        "_windows_process_table",
        lambda: {777: {"name": "other.exe", "parent": 0, "cmd": "C:\\other\\other.exe"}},
    )

    proc = cp.ServiceProcess("backend", cp.BACKEND_PORT)
    assert proc.stop() is False
    assert "not Bayaan" in proc.last_error


def test_stop_is_idempotent_when_nothing_runs(monkeypatch) -> None:
    monkeypatch.setattr(cp, "port_pids", lambda port: [])
    proc = cp.ServiceProcess("frontend", cp.FRONTEND_PORT)
    assert proc.stop() is True
    assert proc.last_error == ""


# --------------------------------------------------------------------------- #
# Panel lifetime
# --------------------------------------------------------------------------- #


@pytest.mark.skipif(os.name != "nt", reason="Job Objects are Windows-only")
def test_kill_on_close_job_is_available() -> None:
    assert cp._kill_on_close_job(), "a KILL_ON_JOB_CLOSE job must be created on Windows"


def test_panel_stops_children_by_default() -> None:
    params = inspect.signature(cp.run_panel).parameters
    assert params["keep_running"].default is False


def test_service_env_strips_inherited_bayaan_values(monkeypatch) -> None:
    """BUG-PROC-002: a stale inherited value must not beat the saved .env."""
    monkeypatch.setenv("BAYAAN_PROVIDERS__TRANSLATION", "mock")
    monkeypatch.setenv("BAYAAN_ENVIRONMENT", "production")
    monkeypatch.setenv("PATH", r"C:\Windows")
    env = cp.service_env()
    assert all(not key.startswith("BAYAAN_") for key in env)
    assert env.get("PATH") == r"C:\Windows"


def test_start_passes_the_clean_env(monkeypatch, tmp_path: Path) -> None:
    captured: dict = {}

    class _FakeProc:
        pid = 1234
        stdout = None

        def poll(self):
            return None

    def fake_popen(cmd, **kwargs):
        captured.update(kwargs)
        return _FakeProc()

    monkeypatch.setattr(cp, "port_pids", lambda port: [])
    monkeypatch.setattr(cp, "subprocess", type("S", (), {"Popen": staticmethod(fake_popen), "DEVNULL": -3, "PIPE": -1, "STDOUT": -2}))
    monkeypatch.setattr(cp, "_kill_on_close_job", lambda: None)
    monkeypatch.setenv("BAYAAN_LIVE_TRANSCRIPT__TRANSLATION_CONCURRENCY", "1")

    proc = cp.ServiceProcess("backend", cp.BACKEND_PORT)
    ok, err = proc.start(["backend-exe"], tmp_path)
    assert ok, err
    env = captured.get("env") or {}
    assert "BAYAAN_LIVE_TRANSCRIPT__TRANSLATION_CONCURRENCY" not in env
    assert "PATH" in env


def test_service_status_explains_a_stale_listener(monkeypatch) -> None:
    monkeypatch.setattr(cp, "port_pids", lambda port: [4242])
    monkeypatch.setattr(
        cp,
        "_windows_process_table",
        lambda: {4242: {"name": "python.exe", "parent": 0, "cmd": _uvicorn_cmd()}},
    )
    monkeypatch.setattr(cp, "backend_ready", lambda: False)
    monkeypatch.setattr(cp, "frontend_ready", lambda: False)
    # ADR-0026: the watched port comes from backend/.env, so pin it - a test must
    # never depend on whether the developer has TLS switched on.
    monkeypatch.setattr(cp, "backend_port", lambda: cp.BACKEND_PORT)
    cp.BACKEND_PROC.last_error = ""
    cp.FRONTEND_PROC.last_error = ""
    status = cp.service_status()
    assert status["backend"]["running"] is False
    assert "Port 8000 is held by" in status["backend"]["error"]
    assert "not answering" in status["backend"]["error"]
    assert status["backend"]["port_pids"] == [4242]


def test_service_status_recognises_a_healthy_server_it_did_not_start(monkeypatch) -> None:
    monkeypatch.setattr(cp, "port_pids", lambda port: [4242])
    monkeypatch.setattr(cp, "_windows_process_table", lambda: {})
    monkeypatch.setattr(cp, "backend_ready", lambda: True)
    monkeypatch.setattr(cp, "frontend_ready", lambda: True)
    monkeypatch.setattr(cp, "backend_port", lambda: cp.BACKEND_PORT)
    cp.BACKEND_PROC.last_error = ""
    cp.FRONTEND_PROC.last_error = ""

    status = cp.service_status()
    assert status["backend"]["running"] is False
    assert "already running on :8000" in status["backend"]["error"]
    assert "Press Start to take it over" in status["backend"]["error"]


# --------------------------------------------------------------------------- #
# Pre-flight port cleanup used by Start Bayaan.bat (BUG-PROC-003)
# --------------------------------------------------------------------------- #


def _fake_netstat(monkeypatch, busy: dict[int, list[int]]) -> dict[int, list[int]]:
    """Replace the netstat probe with a mutable port -> pids map."""
    state = {port: list(pids) for port, pids in busy.items()}
    monkeypatch.setattr(cp, "port_pids", lambda port: list(state.get(port, [])))
    return state


def test_free_ports_stops_a_stale_bayaan_listener(monkeypatch) -> None:
    state = _fake_netstat(monkeypatch, {cp.BACKEND_PORT: [4242]})
    monkeypatch.setattr(
        cp,
        "_windows_process_table",
        lambda: {4242: {"name": "python.exe", "parent": 0, "cmd": _uvicorn_cmd()}},
    )
    killed: list[int] = []

    def _kill(pid: int) -> bool:
        killed.append(pid)
        state[cp.BACKEND_PORT] = [p for p in state[cp.BACKEND_PORT] if p != pid]
        return True

    monkeypatch.setattr(cp, "_kill_tree", _kill)

    report = cp.free_ports(wait_s=0)
    assert killed == [4242]
    assert report["ok"] is True
    assert report["busy"] == {}
    assert any("4242" in note and ":8000" in note for note in report["stopped"])


def test_free_ports_never_kills_a_foreign_program(monkeypatch) -> None:
    _fake_netstat(monkeypatch, {cp.BACKEND_PORT: [999]})
    monkeypatch.setattr(
        cp,
        "_windows_process_table",
        lambda: {999: {"name": "chrome.exe", "parent": 0, "cmd": "chrome.exe"}},
    )
    monkeypatch.setattr(cp, "_kill_tree", lambda pid: pytest.fail("must not kill a foreign program"))

    report = cp.free_ports(wait_s=0)
    assert report["ok"] is False
    assert report["busy"] == {cp.BACKEND_PORT: [999]}
    assert any("chrome.exe" in note for note in report["blocked"])


def test_free_ports_kills_foreign_only_when_the_operator_asks(monkeypatch) -> None:
    state = _fake_netstat(monkeypatch, {cp.BACKEND_PORT: [999]})
    monkeypatch.setattr(
        cp,
        "_windows_process_table",
        lambda: {999: {"name": "old.exe", "parent": 0, "cmd": "old.exe"}},
    )
    killed: list[int] = []

    def _kill(pid: int) -> bool:
        killed.append(pid)
        state[cp.BACKEND_PORT] = []
        return True

    monkeypatch.setattr(cp, "_kill_tree", _kill)

    report = cp.free_ports(kill_foreign=True, wait_s=0)
    assert killed == [999]
    assert report["ok"] is True


def test_free_ports_reports_a_listener_it_cannot_stop(monkeypatch) -> None:
    _fake_netstat(monkeypatch, {cp.BACKEND_PORT: [4242]})
    monkeypatch.setattr(
        cp,
        "_windows_process_table",
        lambda: {4242: {"name": "python.exe", "parent": 0, "cmd": _uvicorn_cmd()}},
    )
    monkeypatch.setattr(cp, "_kill_tree", lambda pid: False)

    report = cp.free_ports(wait_s=0)
    assert report["ok"] is False
    assert report["busy"] == {cp.BACKEND_PORT: [4242]}
    assert any("could not be stopped" in note for note in report["blocked"])


def test_free_ports_ignores_its_own_process(monkeypatch) -> None:
    _fake_netstat(monkeypatch, {cp.PANEL_PORT: [os.getpid()]})
    monkeypatch.setattr(cp, "_windows_process_table", lambda: {})
    monkeypatch.setattr(cp, "_kill_tree", lambda pid: pytest.fail("must not kill itself"))

    report = cp.free_ports(wait_s=0)
    assert report["ok"] is True
    assert report["stopped"] == []


def test_cli_free_ports_reports_success_and_failure(monkeypatch, capsys) -> None:
    ok_report = {
        "ports": [cp.BACKEND_PORT, cp.FRONTEND_PORT, cp.PANEL_PORT],
        "stopped": ["PID 1 (python.exe) on :8000"],
        "blocked": [],
        "busy": {},
        "ok": True,
    }
    monkeypatch.setattr(cp, "free_ports", lambda **kwargs: ok_report)
    assert cp.main(["--free-ports"]) == 0
    out = capsys.readouterr().out
    assert "PID 1 (python.exe) on :8000" in out
    assert "all Bayaan ports are free" in out

    bad_report = {
        "ports": [cp.BACKEND_PORT],
        "stopped": [],
        "blocked": ["PID 9 (chrome.exe) holds :8000"],
        "busy": {cp.BACKEND_PORT: [9]},
        "ok": False,
    }
    monkeypatch.setattr(cp, "free_ports", lambda **kwargs: bad_report)
    assert cp.main(["--free-ports"]) == 2
    out = capsys.readouterr().out
    assert "chrome.exe" in out
    assert "--kill-foreign" in out


def test_cli_free_ports_forwards_kill_foreign(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def _fake_free_ports(**kwargs: object) -> dict:
        seen.update(kwargs)
        return {"ports": [], "stopped": [], "blocked": [], "busy": {}, "ok": True}

    monkeypatch.setattr(cp, "free_ports", _fake_free_ports)
    assert cp.main(["--free-ports", "--kill-foreign"]) == 0
    assert seen == {"kill_foreign": True}


RELATIVE_VITE = (
    '"C:\\Program Files\\nodejs\\node.exe" node_modules\\vite\\bin\\vite.js '
    "--host 0.0.0.0 --port 5173 --strictPort"
)


def test_relative_path_vite_counts_as_ours_only_on_our_frontend_port() -> None:
    """`npm run dev` inside `frontend` names no project path - the port decides."""
    table = {7: {"name": "node.exe", "parent": 0, "cmd": RELATIVE_VITE}}
    assert cp._is_bayaan_service(7, table, cp.FRONTEND_PORT) is True
    assert cp._is_bayaan_service(7, table, cp.BACKEND_PORT) is False
    assert cp._is_bayaan_service(7, table) is False


def test_free_ports_stops_a_relative_path_vite(monkeypatch) -> None:
    state = _fake_netstat(monkeypatch, {cp.FRONTEND_PORT: [7171]})
    monkeypatch.setattr(
        cp,
        "_windows_process_table",
        lambda: {7171: {"name": "node.exe", "parent": 0, "cmd": RELATIVE_VITE}},
    )
    killed: list[int] = []

    def _kill(pid: int) -> bool:
        killed.append(pid)
        state[cp.FRONTEND_PORT] = []
        return True

    monkeypatch.setattr(cp, "_kill_tree", _kill)

    report = cp.free_ports(wait_s=0)
    assert killed == [7171]
    assert report["ok"] is True


def test_backup_prefers_the_live_backend_database(tmp_path: Path, monkeypatch) -> None:
    from tools import control_panel as cp

    live = tmp_path / "backend"
    root = tmp_path / "repo"
    live.mkdir()
    root.mkdir()
    live_db = live / "bayaan_dev.db"
    live_db.write_bytes(b"live-database-bytes" * 100)
    stale_root = root / "bayaan_dev.db"  # the dead 147 456-byte shell, in miniature
    stale_root.write_bytes(b"stale" * 10)
    monkeypatch.setattr(cp, "PROJECT_ROOT", root)
    monkeypatch.setattr(cp, "BACKEND_DIR", live)
    # The effective URL is what the server uses; point it at the live file.
    # Repair R2-R-10: no monkeypatch of the helper — the real resolution path
    # (Settings() -> _configured_database_file) is exercised through the env var.
    monkeypatch.setenv(
        "BAYAAN_DATABASE__URL", f"sqlite+aiosqlite:///{live_db.as_posix()}"
    )

    result = cp.auto_backup_database()
    assert result is not None
    copied = Path(result).read_bytes()
    assert copied == live_db.read_bytes(), "the backup must be the live store"
    assert copied != stale_root.read_bytes(), "the stale root file must never win"


def test_backup_rotation_is_deterministic_by_filename_timestamp(
    tmp_path: Path, monkeypatch
) -> None:
    from tools import control_panel as cp

    live = tmp_path / "backend"
    live.mkdir()
    db_file = live / "bayaan_dev.db"
    db_file.write_bytes(b"live")
    root = tmp_path / "repo"
    root.mkdir()
    backups = root / "backups"
    backups.mkdir()
    # Seven backups, every mtime identical (copy2 preserves mtime), stamps ordered.
    stamps = [
        "20261020_100000",
        "20261021_100000",
        "20261022_100000",
        "20261023_100000",
        "20261024_100000",
        "20261025_100000",
        "20261026_100000",
    ]
    same = time.time()
    for stamp in stamps:
        p = backups / f"bayaan_dev_{stamp}.db"
        p.write_bytes(b"x")
        os.utime(p, (same, same))
    monkeypatch.setattr(cp, "PROJECT_ROOT", root)
    monkeypatch.setattr(cp, "BACKEND_DIR", live)
    monkeypatch.setenv("BAYAAN_DATABASE__URL", f"sqlite+aiosqlite:///{db_file.as_posix()}")

    result = cp.auto_backup_database()
    assert result is not None
    remaining = sorted(p.name for p in backups.glob("bayaan_dev_*.db"))
    assert len(remaining) == 5, remaining
    # The three oldest by filename stamp are gone; the newest survive.
    assert not any(s in " ".join(remaining) for s in stamps[:3]), remaining
    assert stamps[-1] in " ".join(remaining)


def test_retention_orders_by_filename_stamp_not_by_clock(tmp_path: Path, monkeypatch) -> None:
    """Repair R2-R-03: the stamp decides, even when the clock says otherwise.

    Six seeded members (five stamped by *filename* plus one unstamped) and one new
    backup: retention must delete two. The unstamped name goes first (it is not a
    backup), and the next deletion must be the member with the **oldest stamp** —
    which here also carries the **newest mtime**, so a clock-ordered sort would
    delete the wrong file.
    """
    from tools import control_panel as cp

    live = tmp_path / "backend"
    live.mkdir()
    db_file = live / "bayaan_dev.db"
    db_file.write_bytes(b"live")
    root = tmp_path / "repo"
    root.mkdir()
    backups = root / "backups"
    backups.mkdir()

    oldest_stamp = backups / "bayaan_dev_20250101_000000.db"   # oldest stamp, newest clock
    newest_stamp = backups / "bayaan_dev_20260101_000000.db"   # newest stamp here, oldest clock
    middle = [
        backups / "bayaan_dev_20250201_000000.db",
        backups / "bayaan_dev_20250301_000000.db",
        backups / "bayaan_dev_20250401_000000.db",
    ]
    unstamped = backups / "bayaan_dev_notes.db"
    now = time.time()
    for p in [oldest_stamp, newest_stamp, *middle, unstamped]:
        p.write_bytes(b"x")
    os.utime(oldest_stamp, (now, now))
    os.utime(newest_stamp, (now - 172_800, now - 172_800))
    for offset, p in enumerate(middle, start=1):
        os.utime(p, (now - 3_600 * offset, now - 3_600 * offset))
    os.utime(unstamped, (now + 86_400, now + 86_400))

    monkeypatch.setattr(cp, "PROJECT_ROOT", root)
    monkeypatch.setattr(cp, "BACKEND_DIR", live)
    monkeypatch.setenv("BAYAAN_DATABASE__URL", f"sqlite+aiosqlite:///{db_file.as_posix()}")

    result = cp.auto_backup_database()
    assert result is not None
    remaining = sorted(p.name for p in backups.glob("bayaan_dev_*.db"))
    assert len(remaining) == 5, remaining
    assert not unstamped.exists(), "an unstamped name is not a backup and goes first"
    assert not oldest_stamp.exists(), "oldest stamp must be deleted despite the newest clock"
    assert newest_stamp.exists(), "newer stamp survives despite the oldest clock"


def test_retention_families_do_not_consume_each_other(tmp_path: Path, monkeypatch) -> None:
    """Repair R2-R-03/R2-R-09: `bayaan` must not eat `bayaan_dev`'s backups."""
    from tools import control_panel as cp

    live = tmp_path / "backend"
    live.mkdir()
    db_file = live / "bayaan.db"
    db_file.write_bytes(b"live")
    root = tmp_path / "repo"
    root.mkdir()
    backups = root / "backups"
    backups.mkdir()
    # Five backups of the OTHER stem, all newer than the ones this run will see.
    for day in range(1, 6):
        (backups / f"bayaan_dev_2026100{day}_120000.db").write_bytes(b"other")
    # And five of this stem, so the run must rotate its own family only.
    for day in range(1, 6):
        (backups / f"bayaan_2026100{day}_110000.db").write_bytes(b"mine")

    monkeypatch.setattr(cp, "PROJECT_ROOT", root)
    monkeypatch.setattr(cp, "BACKEND_DIR", live)
    monkeypatch.setenv("BAYAAN_DATABASE__URL", f"sqlite+aiosqlite:///{db_file.as_posix()}")

    result = cp.auto_backup_database()
    assert result is not None
    assert len(list(backups.glob("bayaan_dev_*.db"))) == 5, "the other family is untouched"
    assert len(list(backups.glob("bayaan_2*.db"))) == 5, "this family rotated to five"
