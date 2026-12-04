"""Shared test fixtures. Uses a temp SQLite DB - no external services needed.

R2 (data safety): **no test run may touch the pilot database.** Two guards live
below, both in this file because a test can build settings in more ways than a
fixture can see:

1. an ``autouse`` session fixture that refuses the session when the *ambient*
   ``Settings().database.url`` resolves to ``backend/bayaan_dev.db`` or to any
   path outside the system temporary directory (AC-R2-1);
2. a wrapper around ``bayaan_server.db.engine.create_engine`` that refuses an
   explicit non-temporary URL at the moment an engine would be created, which is
   the only place that catches a test passing ``Settings(database=…)`` by hand
   (AC-R2-2).

Before this file, ``tests/test_auth.py`` built a bare ``Settings()`` and entered
the ``TestClient`` context manager, so the app lifespan ran ``init_db`` and
``sweep_on_startup`` **against the pilot database**: the store's newest audit row
is a ``SESSION_ENDED / hygiene_restart / previous_status=LIVE`` produced by a
pytest run, and all 15 "FAILED" sessions are that same pollution.

**What these two guards do NOT cover** (recorded so a future test author cannot
assume coverage — repair R2-R-08):

* **A direct ``sqlite3.connect(...)`` in a test is not intercepted.** The wrapper
  covers ``bayaan_server.db.engine.create_engine`` (the production construction
  site); a test that opens the pilot file with the standard library bypasses both
  guards. Wrapping ``sqlite3.connect`` was considered and rejected: detecting
  "write intent" from the call site is unreliable, and a false positive would break
  legitimate read-only fixtures. Route test databases through ``Settings``.
* **A hardlink is not detectable by path.** A hardlink created *in a temp
  directory* pointing at the pilot file has a temporary path, so the path test
  passes; the file it opens is the pilot inode. The guard is a path guard, not an
  inode guard (the same limitation applies to a directory junction, which
  ``Path.resolve()`` does follow — so junctions are caught, hardlinks are not).
* **``pytest --noconftest`` (or a conftest-disabling flag) removes both guards.**
  The invocation is therefore part of the contract: see
  ``docs/TESTING_STRATEGY.md`` §10.3.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bayaan_server.config import _anchor_sqlite_url
from bayaan_server.api.app import create_app
from bayaan_server.config import DatabaseSettings, Settings

BACKEND_DIR = Path(__file__).resolve().parents[1]
PILOT_DB = (BACKEND_DIR / "bayaan_dev.db").resolve()
PILOT_DB_MARKER = "REFUSING TO RUN"

# Admin credentials for test client fixtures (ADR-0004)
# admin:admin base64 encoded
DEFAULT_AUTH_HEADERS = {"Authorization": "Basic YWRtaW46YWRtaW4="}


# ---------------------------------------------------------------------------
# R2 — the refusal decision, as a pure function the reviewer can call directly
# ---------------------------------------------------------------------------


def _temporary_roots() -> tuple[Path, ...]:
    roots: list[Path] = []
    for candidate in (
        tempfile.gettempdir(),
        os.environ.get("TEMP"),
        os.environ.get("TMP"),
    ):
        if not candidate:
            continue
        try:
            resolved = Path(candidate).resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


def _sqlite_path_from_url(url: str) -> Path | None:
    """The filesystem path a SQLite URL points at, or None (memory / non-SQLite).

    Repair R2-R-05. The guard must resolve a URL **the way the application does**,
    or it compares a different file than the one that will be opened. It therefore
    calls ``config._anchor_sqlite_url`` first — the same function the settings use
    (invariant CFG-V4) — and then splits the anchored URL on ``":///"``, exactly
    matching that function's three branches (absolute POSIX / ``:memory:`` /
    Windows drive / relative-to-backend). The previous version split on ``"://"``
    and hand-stripped, which is a second, subtly different parser.

    ``None`` here means "not a SQLite *file*" (memory, non-SQLite, or an
    unparseable tail); ``_unparseable_sqlite_url`` is what tells the two apart so
    the refusal decision can prefer refuse over allow.
    """
    if not url or not url.startswith("sqlite"):
        return None
    try:
        anchored = _anchor_sqlite_url(url)
    except Exception:  # noqa: BLE001 - a broken URL is decided by the caller
        return None
    scheme, sep, rest = anchored.partition(":///")
    if not sep or not scheme.startswith("sqlite"):
        return None
    rest = rest.split("?", 1)[0]
    if not rest or ":memory:" in rest:
        return None
    path_text = rest
    # "sqlite+aiosqlite:///D:/x.db" -> "D:/x.db"; the third slash is a URL
    # artefact, and a Windows drive letter is absolute without it.
    if path_text.startswith("/") and len(path_text) > 2 and path_text[2] == ":":
        path_text = path_text[1:]
    try:
        path = Path(path_text)
    except (OSError, ValueError):
        return None
    if not path.is_absolute():
        path = BACKEND_DIR / path
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return None


def _unparseable_sqlite_url(url: str) -> bool:
    """True when ``url`` claims to be SQLite but names no usable file path.

    Repair R2-R-05: such a URL used to resolve to ``None`` and therefore to
    "allowed" — a hole, because the application would still try to open *something*
    from it. The decision now prefers refuse over allow (see
    ``_pilot_database_refusal_reason``).
    """
    if not url or not url.startswith("sqlite"):
        return False
    if ":memory:" in url:
        return False
    try:
        anchored = _anchor_sqlite_url(url)
    except Exception:  # noqa: BLE001
        return True
    scheme, sep, rest = anchored.partition(":///")
    if not sep or not scheme.startswith("sqlite"):
        return True
    return not rest.split("?", 1)[0].strip()


def _pilot_database_refusal_reason(url: str) -> str | None:
    """Why a test run must not use ``url``, or ``None`` when it is safe.

    Pure and side-effect free: it opens no connection and reads no file, so it can
    be exercised before the guard exists (the contract's V-R2-1a).
    """
    if _unparseable_sqlite_url(url):
        return (
            f"{PILOT_DB_MARKER}: {url!r} claims to be a SQLite database but names no "
            f"file path the guard can resolve, so it cannot be shown to be "
            f"temporary. Refusing rather than allowing (R2-R-05: prefer refuse over "
            f"allow). Use an explicit absolute or backend-relative path."
        )
    path = _sqlite_path_from_url(url)
    if path is None:
        return None
    if path == PILOT_DB:
        return (
            f"{PILOT_DB_MARKER}: the test suite must never open the pilot database. "
            f"Resolved URL {url!r} -> {path}. A bare Settings() reaches this file "
            f"through config.py's backend/ anchor, and the app lifespan then runs "
            f"init_db + sweep_on_startup against it, closing live sessions "
            f"(audit_log: SESSION_ENDED/hygiene_restart). Remedy: run pytest with "
            f"BAYAAN_DATABASE__URL pointed at a temporary file, e.g. "
            f'$env:BAYAAN_DATABASE__URL = "sqlite+aiosqlite:///{_example_temp()}"'
        )
    if _is_temporary(path):
        return None
    return (
        f"{PILOT_DB_MARKER}: the test database must live under a temporary "
        f"directory. Resolved URL {url!r} -> {path} is outside "
        f"{', '.join(str(r) for r in _temporary_roots()) or 'the system temporary directory'}. "
        f"Remedy: run pytest with BAYAAN_DATABASE__URL pointed at a temporary "
        f'file, e.g. $env:BAYAAN_DATABASE__URL = "sqlite+aiosqlite:///{_example_temp()}"'
    )


#: Standard temporary-directory shapes, **anchored at the start of the path**
#: (repair R2-R-02). The old substring test accepted any path that merely *contained*
#: ``/tmp/``, so ``backend/tmp/x.db`` — a repository write — counted as temporary.
#: These patterns describe where a temp directory can be, not a fragment a path can
#: contain. The other-account form (``C:/Users/x/AppData/Local/Temp/...``) stays
#: allowed because V-R2-1a probes exactly that spelling.
_TEMP_PREFIX_RE = re.compile(
    r"^(?:"
    r"[a-z]:/(?:users/[^/]+/)?appdata/(?:local/)?temp/"   # per-user temp, any account
    r"|[a-z]:/tmp/"                                       # drive-root tmp
    r"|/tmp/"                                             # POSIX
    r"|/var/tmp/"                                         # POSIX shared
    r"|/var/folders/"                                     # macOS
    r")",
    re.IGNORECASE,
)


def _is_temporary(path: Path) -> bool:
    """Under the local temp root, or at a standard temporary-directory prefix.

    The contract's V-R2-1a probe uses another account's temp path
    (``C:/Users/x/AppData/Local/Temp/...``), so "is it temporary?" must be a
    property of the path's shape, not only of this process's ``TEMP`` — but the shape
    is a *prefix*, never a substring (see ``_TEMP_PREFIX_RE``). Repository paths,
    including ``backend/tmp/x.db`` and ``./scratch.db``, match nothing here.
    """
    roots = _temporary_roots()
    if roots and any(_is_relative_to(path, root) for root in roots):
        return True
    return bool(_TEMP_PREFIX_RE.match(path.as_posix()))


def _example_temp() -> str:
    return str((Path(tempfile.gettempdir()) / "bayaan-test.db").as_posix())


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def pytest_configure(config: pytest.Config) -> None:
    """Auto-isolate bare ``pytest`` runs to a disposable temporary SQLite DB
    when ``BAYAAN_DATABASE__URL`` is unset.

    If ``BAYAAN_DATABASE__URL`` IS explicitly set (e.g. pointing at the pilot
    DB), we deliberately leave it alone so ``_refuse_the_pilot_database`` fails
    loudly (AC-R2-1 / AC-R2-5).
    """
    if not os.environ.get("BAYAAN_DATABASE__URL"):
        tmp_db = Path(tempfile.gettempdir()) / f"bayaan-pytest-{os.getpid()}.db"
        os.environ["BAYAAN_DATABASE__URL"] = f"sqlite+aiosqlite:///{tmp_db.as_posix()}"
        config._bayaan_auto_temp_db = tmp_db  # type: ignore[attr-defined]


def pytest_unconfigure(config: pytest.Config) -> None:
    tmp_db = getattr(config, "_bayaan_auto_temp_db", None)
    if tmp_db is not None:
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(f"{tmp_db}{suffix}").unlink(missing_ok=True)
            except OSError:
                pass


@pytest.fixture(scope="session", autouse=True)
def _refuse_the_pilot_database() -> None:
    """AC-R2-1: abort the session, loudly, before any test can write the pilot DB.

    It fails rather than skips (a skip is a warning nobody reads) and it never
    rewrites the URL (silently redirecting would hide the operator's mistake).
    """
    url = str(Settings().database.url)
    reason = _pilot_database_refusal_reason(url)
    if reason is not None:
        raise AssertionError(reason)


# ---------------------------------------------------------------------------
# R2 — the per-engine guard (AC-R2-2 / AC-R2-3)
# ---------------------------------------------------------------------------


def _install_engine_guard() -> None:
    """Wrap ``create_engine`` wherever a module bound it, before any test import."""
    from bayaan_server.audio import preflight as preflight_module
    from bayaan_server.db import engine as engine_module
    real = getattr(engine_module, "create_engine", None)
    if real is None or getattr(real, "_r2_guarded", False):
        return

    def guarded_create_engine(settings, *args, **kwargs):  # noqa: ANN001, ANN202
        # db.engine.create_engine takes the Settings object, not a URL - read the
        # URL off it so an explicit Settings(database=...) is caught too.
        database = getattr(settings, "database", None)
        url = str(getattr(database, "url", settings))
        reason = _pilot_database_refusal_reason(url)
        if reason is not None:
            raise AssertionError(reason)
        return real(settings, *args, **kwargs)

    guarded_create_engine._r2_guarded = True  # type: ignore[attr-defined]
    guarded_create_engine._r2_real = real  # type: ignore[attr-defined]

    import bayaan_server.api.app as app_module

    for module in (engine_module, app_module, preflight_module):
        if hasattr(module, "create_engine"):
            module.create_engine = guarded_create_engine  # type: ignore[attr-defined]


_install_engine_guard()


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        database=DatabaseSettings(
            url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}", echo_sql=False
        ),
    )


@pytest.fixture
def client(settings: Settings) -> TestClient:
    with TestClient(create_app(settings), headers=DEFAULT_AUTH_HEADERS) as test_client:
        yield test_client


def make_client(settings: Settings, headers: dict[str, str] | None = None) -> TestClient:
    """Factory for tests that need custom configurations."""
    req_headers = DEFAULT_AUTH_HEADERS if headers is None else headers
    return TestClient(create_app(settings), headers=req_headers)


def recv_final_caption(ws, timeout_events: int = 40) -> dict:
    """Receive the FINAL caption event for one line (§55 progressive updates).

    A caption is published progressively: one cumulative event per language as
    soon as that language is routed/validated/gated (BUG-LAT-2), marked
    ``partial: true``, then a final event carrying every target. Clients replace
    a caption with the same ``sequence``, so tests that assert on the complete
    target map must read until the non-partial event.
    """
    for _ in range(timeout_events):
        event = ws.receive_json()
        if event.get("type") != "caption":
            continue
        if not event.get("partial"):
            return event
    raise AssertionError("no final caption event received")


def recv_next_caption(ws, timeout_events: int = 40) -> dict:
    """Receive the first caption event for a line (partial or final)."""
    for _ in range(timeout_events):
        event = ws.receive_json()
        if event.get("type") == "caption":
            return event
    raise AssertionError("no caption event received")


def expect_ws_close(ws, expected_code: int) -> None:
    """Assert the server closed an ACCEPTED socket with ``expected_code``.

    BUG-WS-013: rejections used to ``close()`` before ``accept()``, which
    Starlette turns into an HTTP 403 handshake failure - the browser saw code
    1006 and none of the documented reasons (4400/4401/4404/4409/4429/4430/
    4432). The socket is accepted first now, so the close arrives as a frame.
    """
    message = ws.receive()
    assert message["type"] == "websocket.close", message
    assert message.get("code") == expected_code, message