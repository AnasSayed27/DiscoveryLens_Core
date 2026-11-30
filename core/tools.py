"""Guarded Tavily web search wrapper enforcing ASI01, ASI02, and ASI10 controls."""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable
from typing import Any, Literal

import httpx
from pydantic import HttpUrl, ValidationError

from core.config import Settings
from core.schemas import SearchResultItem, SearchToolResult

_TAVILY_URL = "https://api.tavily.com/search"
_WS_RE = re.compile(r"\s+")
SearchFn = Callable[[str, int], list[dict[str, Any]]]
NonceFn = Callable[[], str]


class TavilySearchError(RuntimeError):
    """Raised when Tavily search input or upstream call fails."""


def normalize_query(query: str) -> str:
    """Normalize whitespace and casing for exact ASI10 query deduplication."""
    return _WS_RE.sub(" ", query.strip()).casefold()


def wrap_untrusted_web_text(text: str, nonce: str) -> str:
    """Escape XML delimiters inside untrusted text and wrap in <web_{nonce}> tags."""
    if not nonce.strip():
        raise ValueError("Nonce must be non-empty")
    escaped = text.replace("<", "&lt;").replace(">", "&gt;")
    return f"<web_{nonce}>\n{escaped}\n</web_{nonce}>"


class GuardedTavilyClient:
    """Per-run budgeted and deduplicated Tavily search client with ASI01 XML isolation."""

    def __init__(
        self,
        settings: Settings,
        *,
        budget: int,
        search_fn: SearchFn | None = None,
        nonce_fn: NonceFn | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        if budget < 1 or budget > 6:
            raise ValueError("Tavily search budget must be between 1 and 6")
        self._api_key = settings.tavily_api_key.get_secret_value()
        self._budget, self._used = budget, 0
        self._seen: set[str] = set()
        self._search_fn = search_fn or self._http_search
        self._nonce_fn = nonce_fn or (lambda: secrets.token_hex(8))
        self._timeout = timeout_seconds

    @classmethod
    def for_stage(
        cls, settings: Settings, *, stage: Literal[1, 2],
        search_fn: SearchFn | None = None, nonce_fn: NonceFn | None = None,
    ) -> GuardedTavilyClient:
        """Create a stage-scoped client using Stage 1 (6) or Stage 2 (4) cap."""
        cap = settings.stage1_search_cap if stage == 1 else settings.stage2_search_cap
        return cls(settings, budget=cap, search_fn=search_fn, nonce_fn=nonce_fn)

    @property
    def budget(self) -> int:
        """Return total search calls allowed for this client."""
        return self._budget

    @property
    def remaining_budget(self) -> int:
        """Return remaining search calls before ASI02 cap triggers."""
        return max(0, self._budget - self._used)

    def search(self, query: str, max_results: int = 5) -> SearchToolResult:
        """Execute a budgeted, deduplicated search with nonce-delimited web snippets."""
        cleaned = query.strip()
        norm = normalize_query(cleaned)
        if not norm:
            raise TavilySearchError("Search query must not be empty")
        if norm in self._seen:
            return SearchToolResult(
                status="DUPLICATE_STOP", query=cleaned, normalized_query=norm,
                remaining_budget=self.remaining_budget, message="DUPLICATE_STOP",
            )
        if self._used >= self._budget:
            return SearchToolResult(
                status="BUDGET_EXCEEDED", query=cleaned, normalized_query=norm,
                remaining_budget=0, message="BUDGET_EXCEEDED",
            )
        self._used += 1
        self._seen.add(norm)
        try:
            raw_rows = self._search_fn(cleaned, max_results)
        except Exception as exc:
            safe_msg = str(exc).replace(self._api_key, "[REDACTED]")
            raise TavilySearchError(f"Tavily failed: {safe_msg}") from exc

        nonce = self._nonce_fn().strip()
        items: list[SearchResultItem] = []
        for row in raw_rows:
            url_raw = str(row.get("url") or "").strip()
            content = str(row.get("content") or row.get("snippet") or "").strip()
            if not url_raw or not content:
                continue
            title = (str(row.get("title") or "Untitled").strip() or "Untitled")[:250]
            raw_snippet = content[:1800]
            body = f"Title: {title}\nURL: {url_raw}\nSnippet: {raw_snippet}"
            try:
                items.append(SearchResultItem(
                    url=HttpUrl(url_raw), title=title, raw_snippet=raw_snippet,
                    wrapped_snippet=wrap_untrusted_web_text(body, nonce),
                ))
            except ValidationError:
                continue
        return SearchToolResult(
            status="OK", query=cleaned, normalized_query=norm, nonce=nonce,
            results=items, remaining_budget=self.remaining_budget,
        )

    def _http_search(self, query: str, max_results: int) -> list[dict[str, Any]]:
        payload = {"api_key": self._api_key, "query": query, "max_results": max_results}
        with httpx.Client(timeout=self._timeout) as client:
            resp = client.post(_TAVILY_URL, json=payload)
            resp.raise_for_status()
            results = resp.json().get("results")
        return list(results) if isinstance(results, list) else []
