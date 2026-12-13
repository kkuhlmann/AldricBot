"""Web search + content extraction for the local LLM backend.

Wraps DuckDuckGo search + trafilatura content extraction behind a single
`search_web(query, max_results)` function. Results are cached in-memory with a
TTL keyed by a normalized form of the query.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass


# ── Configuration ─────────────────────────────────────────────────────

DEFAULT_CACHE_TTL_SECONDS = int(os.environ.get("ALDRICBOT_LLM_SEARCH_CACHE_TTL", str(6 * 3600)))
MAX_CACHE_ENTRIES = 200
PER_FETCH_TIMEOUT = 5.0
AGGREGATE_BUDGET = 12.0
PER_RESULT_CHAR_CAP = 2000
TOTAL_OUTPUT_CHAR_CAP = 8000
DDG_TIMEOUT = 8.0


# ── Cache ─────────────────────────────────────────────────────────────


_CACHE: "OrderedDict[str, tuple[float, str]]" = OrderedDict()
_CACHE_LOCK = threading.Lock()


def _normalize_query(query: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace, sort tokens."""
    cleaned = re.sub(r"[^\w\s]", " ", query.lower())
    tokens = sorted(cleaned.split())
    return " ".join(tokens)


def _cache_get(key: str) -> str | None:
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry is None:
            return None
        ts, value = entry
        if (time.time() - ts) > DEFAULT_CACHE_TTL_SECONDS:
            _CACHE.pop(key, None)
            return None
        # LRU bump
        _CACHE.move_to_end(key)
        return value


def _cache_put(key: str, value: str) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = (time.time(), value)
        _CACHE.move_to_end(key)
        while len(_CACHE) > MAX_CACHE_ENTRIES:
            _CACHE.popitem(last=False)


def clear_cache() -> None:
    """Drop all cached entries."""
    with _CACHE_LOCK:
        _CACHE.clear()


# ── Result dataclass ──────────────────────────────────────────────────


@dataclass
class SearchResult:
    url: str
    title: str
    excerpt: str = ""
    snippet: str = ""
    error: str | None = None


# ── Fetching ──────────────────────────────────────────────────────────


def _fetch_and_extract(url: str, title: str, snippet: str, timeout: float) -> SearchResult:
    """Fetch a URL, run trafilatura on the body, return a truncated excerpt."""
    try:
        import requests
    except ImportError:
        return SearchResult(url=url, title=title, snippet=snippet, error="requests-missing")

    try:
        resp = requests.get(
            url,
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0 AldricBot/0.1 (+https://github.com/)"},
            allow_redirects=True,
        )
        resp.raise_for_status()
        html = resp.text
    except Exception as e:
        return SearchResult(url=url, title=title, snippet=snippet, error=f"fetch-failed: {type(e).__name__}")

    try:
        import trafilatura
        extracted = trafilatura.extract(
            html,
            include_comments=False,
            include_tables=False,
            favor_recall=True,
            no_fallback=False,
        )
    except Exception:
        extracted = None

    if not extracted:
        # Last-resort: strip tags and collapse whitespace.
        try:
            stripped = re.sub(r"<[^>]+>", " ", html)
            stripped = re.sub(r"\s+", " ", stripped).strip()
            extracted = stripped[:1500]
        except Exception:
            extracted = ""

    excerpt = (extracted or "").strip()[:PER_RESULT_CHAR_CAP]
    if not excerpt:
        return SearchResult(url=url, title=title, snippet=snippet, error="extraction-empty")
    return SearchResult(url=url, title=title, excerpt=excerpt, snippet=snippet)


# ── Search ────────────────────────────────────────────────────────────


def _ddg_search(query: str, max_results: int) -> list[dict]:
    """Run a DuckDuckGo search. Returns [] on any failure."""
    try:
        from ddgs import DDGS
    except ImportError:
        return []

    try:
        with DDGS(timeout=DDG_TIMEOUT) as ddgs:
            results = list(ddgs.text(query, max_results=max_results))
    except Exception:
        return []
    return results or []


def search_web(query: str, max_results: int = 5) -> str:
    """Search the web and return a formatted string suitable for a tool message.

    On any failure (DDG down, all sources fail extraction), returns a clear
    string the model can act on. Never raises.
    """
    if not query or not query.strip():
        return "No relevant results for query: (empty)."

    max_results = max(1, min(8, int(max_results)))
    norm = _normalize_query(query)
    cached = _cache_get(norm)
    if cached is not None:
        return cached

    results = _ddg_search(query, max_results)
    if not results:
        return f"Search unavailable for query: {query!r}. Answer from your existing knowledge."

    fetched: list[SearchResult] = []
    deadline = time.time() + AGGREGATE_BUDGET
    with ThreadPoolExecutor(max_workers=min(len(results), 4)) as pool:
        futures = {
            pool.submit(
                _fetch_and_extract,
                r.get("href") or r.get("url") or "",
                r.get("title") or "",
                (r.get("body") or r.get("snippet") or "")[:300],
                PER_FETCH_TIMEOUT,
            ): i
            for i, r in enumerate(results)
        }
        for fut in as_completed(futures):
            remaining = deadline - time.time()
            if remaining <= 0:
                # Aggregate budget exhausted — report timeouts for the rest.
                for pending, idx in futures.items():
                    if not pending.done():
                        fetched.append(SearchResult(
                            url=results[idx].get("href") or "",
                            title=results[idx].get("title") or "",
                            error="timeout",
                        ))
                        pending.cancel()
                break
            try:
                fetched.append(fut.result(timeout=remaining))
            except Exception as e:
                fetched.append(SearchResult(url="", title="", error=f"future-failed: {type(e).__name__}"))

    if not fetched or all(r.error and not r.excerpt and not r.snippet for r in fetched):
        return f"No relevant results for query: {query!r}."

    # Format output for the tool message body.
    parts: list[str] = []
    for i, r in enumerate(fetched, 1):
        if r.error and not r.excerpt and not r.snippet:
            parts.append(f"Source {i} — {r.title or '(no title)'} ({r.url or 'unknown URL'})\n[unavailable: {r.error}]\n")
            continue
        body = r.excerpt or r.snippet or "(no extract)"
        parts.append(f"Source {i} — {r.title} ({r.url})\n{body}\n")

    output = "\n".join(parts).strip()
    if len(output) > TOTAL_OUTPUT_CHAR_CAP:
        output = output[:TOTAL_OUTPUT_CHAR_CAP].rsplit("\n", 1)[0] + "\n[truncated]"

    _cache_put(norm, output)
    return output
