"""Exa search API adapter.

From Exa's API docs (read 2026-12-07: docs.exa.ai/reference/search, rate-limits, error codes, exa.ai/pricing):
  * POST https://api.exa.ai/search, header `x-api-key`.
  * Body: query, type (auto default), numResults (1-100), includeDomains (hostname or hostname/path prefix),
    userLocation (two-letter country), startPublishedDate (ISO 8601), contents.highlights {maxCharacters}.
  * Response: results[] {title, url, publishedDate, author, id, highlights[], text}, costDollars.total, requestId.
  * Errors: {requestId, error, tag}; 402 = out of credits / budget; 429 rate limit; 503 not processed (not billed).
  * Exa asks for domain filters in includeDomains "instead of adding a site: operator to the query", so `site:`
    tokens written by the agent (e.g. site:linkedin.com/in) are moved there. Quoted phrases are kept: they favour,
    but do not guarantee, matching results.
Pricing (docs): $7 / 1k auto searches (up to 10 results) + $1 / 1k pages per content type (highlights).
The mapping must be confirmed against one live response with `dentrebair check search` before a campaign.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import httpx

from dentrebair.integrations.search.base import SearchProvider, SearchQuery, SearchResponse, SearchResult
from dentrebair.orchestrator.tools import RetryableToolError

URL = "https://api.exa.ai/search"
_SITE = re.compile(r"(?<!\S)-?site:(\S+)", re.I)
FRESHNESS_DAYS = {"pd": 1, "pw": 7, "pm": 31, "py": 365}       # Brave-style values used by the agent


class ExaError(Exception):
    pass


def split_sites(query: str) -> tuple[str, list[str]]:
    """Move `site:` operators into a domain list; returns (query without them, domains)."""
    domains = [m.group(1).strip("/").lower() for m in _SITE.finditer(query) if not m.group(0).startswith("-")]
    rest = re.sub(r"\s{2,}", " ", _SITE.sub(" ", query)).strip()
    return rest, list(dict.fromkeys(domains))


class ExaSearch(SearchProvider):
    name = "exa"
    is_live = True

    def __init__(self, api_key: str, timeout_s: float = 30.0, transport: httpx.BaseTransport | None = None,
                 highlight_chars: int = 600):
        self._http = httpx.Client(timeout=timeout_s, transport=transport,
                                  headers={"x-api-key": api_key, "Content-Type": "application/json", "Accept": "application/json"})
        self.highlight_chars = highlight_chars

    def body(self, q: SearchQuery) -> dict:
        text, domains = split_sites(q.query)
        body: dict = {"query": text or q.query, "type": "auto", "numResults": q.count,
                      "contents": {"highlights": {"maxCharacters": self.highlight_chars}}}
        if domains:
            body["includeDomains"] = domains
        if q.country and len(q.country) == 2:
            body["userLocation"] = q.country.upper()
        days = FRESHNESS_DAYS.get((q.freshness or "").lower())
        if days:
            body["startPublishedDate"] = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT00:00:00.000Z")
        return body

    def raw(self, q: SearchQuery) -> dict:
        try:
            resp = self._http.post(URL, json=self.body(q))
        except httpx.HTTPError as exc:
            raise RetryableToolError(f"exa transport error: {exc}")
        if resp.status_code in (429, 500, 502, 503, 504):
            raise RetryableToolError(f"exa {resp.status_code}")
        if resp.status_code != 200:
            try:
                err = resp.json()
                detail = f"{err.get('tag') or ''} {err.get('error') or ''}".strip()
            except ValueError:
                detail = resp.text[:200]
            hint = " (out of Exa credits or over the spending budget)" if resp.status_code == 402 else ""
            raise ExaError(f"exa {resp.status_code}: {detail}{hint}")
        return resp.json()

    def search(self, q: SearchQuery) -> SearchResponse:
        data = self.raw(q)
        results = []
        for r in data.get("results") or []:
            if not r.get("url"):
                continue
            snippet = " … ".join(h.strip() for h in (r.get("highlights") or []) if h) or (r.get("text") or "")[: self.highlight_chars]
            results.append(SearchResult(title=r.get("title") or "", url=r["url"], snippet=snippet, page_age=r.get("publishedDate")))
        cost = (data.get("costDollars") or {}).get("total")
        return SearchResponse(query=q.query, provider=self.name, results=results, cost_usd=float(cost) if cost is not None else None)
