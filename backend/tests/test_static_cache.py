"""BUG-CACHE-002: a rebuild must reach the browser that asks for it.

The operator reported that a new room looked identical to the previous one and
suspected the build had not happened. Every static file used to be served with no
Cache-Control at all, so a browser could keep a stale ``index.html`` whose asset
hashes no longer exist. These tests pin the policy that prevents it.
"""

from __future__ import annotations

from bayaan_server.api.app import dist_cache_headers


def test_hashed_assets_are_immutable() -> None:
    headers = dist_cache_headers("assets/index-B9VYGjGo.js")
    assert headers["Cache-Control"] == "public, max-age=31536000, immutable"


def test_index_html_is_never_reused() -> None:
    assert dist_cache_headers("index.html")["Cache-Control"] == "no-cache"


def test_service_worker_is_never_reused() -> None:
    # A cached sw.js keeps an old cache name alive and can serve the old shell.
    assert dist_cache_headers("sw.js")["Cache-Control"] == "no-cache"


def test_manifest_is_revalidated() -> None:
    assert dist_cache_headers("manifest.webmanifest")["Cache-Control"] == "no-cache"


def test_other_public_files_get_a_short_lifetime() -> None:
    assert dist_cache_headers("icon.svg")["Cache-Control"] == "public, max-age=3600"


def test_an_asset_name_must_be_under_assets_not_merely_contain_it() -> None:
    # "assets" as a prefix of a file name must not be mistaken for the folder.
    assert dist_cache_headers("assetsx.js")["Cache-Control"] == "public, max-age=3600"
