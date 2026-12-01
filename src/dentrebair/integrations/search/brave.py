"""Brave Web Search API adapter.

Verified from Brave's API documentation (2026-11): GET https://api.search.brave.com/res/v1/web/search,
header `X-Subscription-Token`, query params `q`, `count`, `country`, `freshness`.
Response field mapping (web.results[].title/url/description/page_age) must be confirmed against one
live response with `dentrebair check search` before a campaign is run; see docs/integrations.md.
"""
from __future__ import annotations

import httpx

from dentrebair.integrations.search.base import SearchProvider, SearchQuery, SearchResponse, SearchResult
from dentrebair.orchestrator.tools import RetryableToolError

URL = "https://api.search.brave.com/res/v1/web/search"


class BraveSearch(SearchProvider):
    name = "brave"
    is_live = True

    def __init__(self, api_key: str, timeout_s: float = 20.0, transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(timeout=timeout_s, transport=transport,
                                  headers={"X-Subscription-Token": api_key, "Accept": "application/json"})

    def raw(self, q: SearchQuery) -> dict:
        params: dict[str, str | int] = {"q": q.query, "count": q.count}
        if q.country and len(q.country) == 2:
            params["country"] = q.country.upper()
        if q.freshness:
            params["freshness"] = q.freshness
        resp = self._http.get(URL, params=params)
        if resp.status_code in (429, 500, 502, 503, 504):
            raise RetryableToolError(f"brave {resp.status_code}")
        resp.raise_for_status()
        return resp.json()

    def search(self, q: SearchQuery) -> SearchResponse:
        data = self.raw(q)
        results = [
            SearchResult(title=r.get("title", ""), url=r["url"], snippet=r.get("description", ""),
                         page_age=r.get("page_age") or r.get("age"))
            for r in (data.get("web") or {}).get("results", []) if r.get("url")
        ]
        return SearchResponse(query=q.query, provider=self.name, results=results)
