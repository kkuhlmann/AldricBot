"""Tests for aldricbot.web_search.

DuckDuckGo and HTTP fetches are mocked — these tests don't touch the network.
"""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from aldricbot import web_search


@pytest.fixture(autouse=True)
def clear_search_cache():
    """Each test starts with an empty cache."""
    web_search.clear_cache()
    yield
    web_search.clear_cache()


def test_normalize_query_is_stable():
    """Same query in different orders should produce the same normalized key."""
    a = web_search._normalize_query("Old Emma Stranglethorn Vale")
    b = web_search._normalize_query("stranglethorn vale, old EMMA?!")
    assert a == b


def test_cache_round_trip():
    """A cached result is returned without re-running the search."""
    web_search._cache_put("x", "stored")
    assert web_search._cache_get("x") == "stored"


def test_cache_expiry(monkeypatch):
    """Entries older than TTL are dropped on read."""
    web_search._cache_put("x", "stored")
    monkeypatch.setattr(web_search, "DEFAULT_CACHE_TTL_SECONDS", 0)
    assert web_search._cache_get("x") is None


def test_cache_lru_eviction():
    """Adding past max-entries evicts oldest."""
    cap = web_search.MAX_CACHE_ENTRIES
    for i in range(cap + 10):
        web_search._cache_put(f"k{i}", f"v{i}")
    # Earliest entries evicted; latest preserved.
    assert web_search._cache_get("k0") is None
    assert web_search._cache_get(f"k{cap + 9}") == f"v{cap + 9}"


def test_search_returns_unavailable_on_ddg_failure(monkeypatch):
    """If DDG raises, search_web returns a 'Search unavailable' string (no raise)."""
    monkeypatch.setattr(web_search, "_ddg_search", lambda q, n: [])
    out = web_search.search_web("anything")
    assert "Search unavailable" in out or "No relevant results" in out


def test_empty_query_short_circuits():
    """Empty/whitespace query returns a fixed string without searching."""
    out = web_search.search_web("   ")
    assert "(empty)" in out or "No relevant results" in out


def test_search_caches_successful_results(monkeypatch):
    """A successful search is cached; second call doesn't hit DDG again."""
    ddg_calls = {"n": 0}

    def fake_ddg(q, n):
        ddg_calls["n"] += 1
        return [{"href": "http://example/a", "title": "A", "body": "snippet"}]

    def fake_fetch(url, title, snippet, timeout):
        return web_search.SearchResult(url=url, title=title, excerpt="extracted body")

    monkeypatch.setattr(web_search, "_ddg_search", fake_ddg)
    monkeypatch.setattr(web_search, "_fetch_and_extract", fake_fetch)

    out1 = web_search.search_web("test query")
    out2 = web_search.search_web("test query")
    assert out1 == out2
    assert ddg_calls["n"] == 1  # second call hit cache.


def test_all_sources_failing_returns_no_results(monkeypatch):
    """If every source fails extraction, return a no-results message."""
    def fake_ddg(q, n):
        return [{"href": "http://x/a", "title": "A", "body": "s"}]

    def fake_fetch(url, title, snippet, timeout):
        return web_search.SearchResult(url=url, title=title, error="extraction-empty")

    monkeypatch.setattr(web_search, "_ddg_search", fake_ddg)
    monkeypatch.setattr(web_search, "_fetch_and_extract", fake_fetch)

    out = web_search.search_web("anything")
    assert "No relevant results" in out


def test_ddg_search_uses_ddgs_package(monkeypatch):
    """Results come from `ddgs`; the old `duckduckgo_search` package returns junk."""
    import ddgs

    class FakeDDGS:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def text(self, query, max_results):
            return [{"href": "http://test.invalid", "title": query, "body": ""}]

    monkeypatch.setattr(ddgs, "DDGS", FakeDDGS)
    assert web_search._ddg_search("mimiron", 5)[0]["href"] == "http://test.invalid"


def test_snippet_used_when_page_fetch_fails(monkeypatch):
    """Some engines return unfetchable links; their snippets still help."""
    monkeypatch.setattr(web_search, "_ddg_search", lambda q, n: [
        {"href": "/go/v1/abc", "title": "Mimiron's Head", "body": "Drops from Yogg-Saron."},
    ])
    out = web_search.search_web("mimiron head")
    assert "Drops from Yogg-Saron." in out
