"""Regression tests for deep-debugging findings:

1. Expired/invalid Bearer operator token returns 401 (never trapping SPA on 403),
   while invalid HTTP Basic credentials remain 403.
2. ScriptureRepository.list_all + /api/v1/scripture:
   - matches standard modern Arabic queries (e.g. 'الله لا إله إلا هو') against
     Tanzil dagger-alif normalized text ('الله لا الاه الا هو'),
   - sorts numerically by (surah, ayah) instead of lexicographic string key,
   - returns vocalized `arabic` alongside `normalized_arabic`,
   - exposes `/api/v1/scripture/stats` with accurate DB counts.
3. Control Panel `backend_ready()` bypasses system HTTP proxies on loopback
   (fixing 60s startup hang on machines with a local HTTP/VPN proxy), sets
   loopback `NO_PROXY` in `service_env()`, and supports `--auto-start`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import urllib.request

from fastapi.testclient import TestClient

from bayaan_server.api.app import create_app
from bayaan_server.config import DatabaseSettings, Settings
from bayaan_server.security import operator_tokens
from tools import control_panel as cp

from .conftest import make_client


def test_expired_bearer_token_returns_401_not_403() -> None:
    """Expired Bearer tokens must return 401 so the SPA redirects to /login."""
    settings = Settings()
    app = create_app(settings)
    expired = operator_tokens.issue(
        settings.auth,
        settings.auth.username,
        now=datetime.now(timezone.utc) - timedelta(days=3),
    )
    with TestClient(app) as client:
        for method, path in (
            ("POST", "/api/v1/rooms/start"),
            ("GET", "/api/v1/scripture"),
            ("GET", "/api/v1/glossary/terms"),
            ("GET", "/api/v1/auth/me"),
        ):
            resp = client.request(
                method,
                path,
                headers={"Authorization": f"Bearer {expired}"},
                json={} if method == "POST" else None,
            )
            assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}"
            assert "Bearer" in resp.headers.get("www-authenticate", "")

        # Basic auth with wrong password keeps its 403 contract (test_auth.py).
        bad_basic = client.get(
            "/api/v1/scripture",
            headers={"Authorization": "Basic d3JvbmcgYXV0aDpwYXNzd29yZDEyMw=="},
        )
        assert bad_basic.status_code == 403


def test_scripture_search_handles_modern_arabic_against_tanzil_orthography_and_sorts_numerically(
    tmp_path,
) -> None:
    """Searching 'الله لا إله إلا هو' must find Tanzil's 'اللَّهُ لَا إِلَٰهَ إِلَّا هُوَ',
    and browsing without `q` must return surahs in numerical Mushaf order."""
    settings = Settings(
        database=DatabaseSettings(url=f"sqlite+aiosqlite:///{tmp_path}/scripture_dbg.db")
    )
    with make_client(settings) as client:
        verses = [
            ("1:1", "1", "1", "بِسْمِ اللَّهِ الرَّحْمَٰنِ الرَّحِيمِ"),
            ("2:255", "2", "255", "اللَّهُ لَا إِلَٰهَ إِلَّا هُوَ الْحَيُّ الْقَيُّومُ"),
            ("10:1", "10", "1", "الر تِلْكَ آيَاتُ الْكِتَابِ الْحَكِيمِ"),
            ("100:1", "100", "1", "وَالْعَادِيَاتِ ضَبْحًا"),
        ]
        for key, surah, ayah, arabic in verses:
            res = client.post(
                "/api/v1/scripture",
                json={
                    "kind": "QURAN",
                    "key": key,
                    "surah": surah,
                    "ayah": ayah,
                    "arabic": arabic,
                    "translations": {"en": f"Verse {key}"},
                },
            )
            assert res.status_code == 201
            assert res.json()["arabic"] == arabic

        # Approve 2:255 to verify stats counts both total and approved.
        v255_id = client.get("/api/v1/scripture?q=2:255").json()[0]["id"]
        assert client.post(f"/api/v1/scripture/{v255_id}/approve").status_code == 200

        # 1) Modern keyboard spelling (without dagger-alif 'ا' in إله / الرحمن) matches!
        for query in (
            "الله لا إله إلا هو",
            "الله لا اله الا هو",
            "بسم الله الرحمن الرحيم",
            "2:255",
        ):
            found = client.get("/api/v1/scripture", params={"kind": "QURAN", "q": query})
            assert found.status_code == 200
            assert len(found.json()) >= 1, f"query {query!r} matched 0 verses"

        # 2) Browsing with empty `q` sorts numerically: 1:1, 2:255, 10:1, 100:1
        # (NOT lexicographic '1:1', '10:1', '100:1', '2:255').
        all_rows = client.get("/api/v1/scripture", params={"kind": "QURAN"}).json()
        assert [row["key"] for row in all_rows] == ["1:1", "2:255", "10:1", "100:1"]
        assert all_rows[1]["arabic"] == "اللَّهُ لَا إِلَٰهَ إِلَّا هُوَ الْحَيُّ الْقَيُّومُ"

        # 3) Stats endpoint reports accurate counts for Scripture & Glossary tab.
        client.post(
            "/api/v1/glossary/terms",
            json={"term_ar": "تقوى", "translations": {"en": "God-consciousness"}},
        )
        stats_res = client.get("/api/v1/scripture/stats")
        assert stats_res.status_code == 200
        stats = stats_res.json()
        assert stats["database"] == "ok"
        assert stats["quran_total"] == 4
        assert stats["quran_approved"] == 1
        assert stats["hadith_total"] == 0
        assert stats["glossary_total"] == 1
        assert stats["glossary_approved"] == 0
        assert stats["tanzil_sql_available"] is True


def test_control_panel_backend_ready_bypasses_system_proxy(monkeypatch) -> None:
    """backend_ready() must never send 127.0.0.1 health checks through a system HTTP proxy."""
    used_handlers: list[type] = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeOpener:
        def open(self, url, timeout=2):
            assert "127.0.0.1" in url
            return _FakeResp()

    def _fake_build_opener(*handlers):
        for h in handlers:
            used_handlers.append(type(h))
            if isinstance(h, urllib.request.ProxyHandler):
                assert h.proxies == {}
        return _FakeOpener()

    monkeypatch.setattr(cp.urllib.request, "build_opener", _fake_build_opener)
    monkeypatch.setattr(
        cp.urllib.request,
        "urlopen",
        lambda *a, **kw: (_ for _ in ()).throw(
            AssertionError("urlopen uses system proxies; must use ProxyHandler({})")
        ),
    )
    assert cp.backend_ready() is True
    assert urllib.request.ProxyHandler in used_handlers


def test_service_env_sets_no_proxy_for_loopback(monkeypatch) -> None:
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    env = cp.service_env()
    no_proxy = env.get("NO_PROXY", "")
    assert "127.0.0.1" in no_proxy
    assert "localhost" in no_proxy
