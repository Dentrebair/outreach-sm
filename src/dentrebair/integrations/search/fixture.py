"""Offline search + fetch over recorded/labelled sources (evals, replays, development).

Each YAML file in the fixture directory holds one source:
  url, title, published_at (optional), source_type, text, keywords (optional list)
It is never presented as live data: sources fetched this way are stored with fetch_status FIXTURE.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

from dentrebair.integrations.search.base import SearchProvider, SearchQuery, SearchResponse, SearchResult

_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = {"the", "and", "or", "of", "in", "a", "an", "to", "for", "on", "site", "com", "www", "with", "is"}


def _tokens(text: str) -> set[str]:
    return {t for t in _TOKEN.findall(text.lower()) if t not in _STOP and len(t) > 1}


class FixtureCorpus:
    def __init__(self, sources: list[dict]):
        self.sources = sources
        self.by_url = {s["url"].rstrip("/"): s for s in sources}

    @classmethod
    def from_dir(cls, directory: str | Path) -> "FixtureCorpus":
        out: list[dict] = []
        for p in sorted(Path(directory).rglob("*.yaml")):
            data = yaml.safe_load(p.read_text(encoding="utf-8"))
            out.extend(data if isinstance(data, list) else [data])
        return cls(out)

    def get(self, url: str) -> dict | None:
        return self.by_url.get(url.rstrip("/"))


class FixtureSearch(SearchProvider):
    name = "fixture"
    is_live = False

    def __init__(self, corpus: FixtureCorpus):
        self.corpus = corpus

    def search(self, q: SearchQuery) -> SearchResponse:
        # Behaves like a web search engine: quoted phrases must appear, site: restricts the domain.
        # A quoted phrase next to OR is an alternative, not a requirement.
        phrases = [m.group(1).lower() for m in re.finditer(r'"([^"]+)"', q.query)
                   if not q.query[:m.start()].rstrip().endswith(" OR") and not q.query[m.end():].lstrip().startswith("OR ")]
        sites = [s.lower() for s in re.findall(r"site:(\S+)", q.query)]
        qt = _tokens(re.sub(r'site:\S+|"[^"]+"', " ", q.query)) | {t for p in phrases for t in _tokens(p)}
        scored = []
        for s in self.corpus.sources:
            raw = " ".join([s.get("title", ""), s.get("text", "")[:4000], " ".join(s.get("keywords", [])), s["url"]]).lower()
            if any(p not in raw for p in phrases) or (sites and not any(site in s["url"].lower() for site in sites)):
                continue
            hay = _tokens(raw)
            score = len(qt & hay)
            if qt and score >= max(1, len(qt) // 3):
                scored.append((score, s))
        scored.sort(key=lambda x: -x[0])
        results = [SearchResult(title=s.get("title", ""), url=s["url"], snippet=s.get("text", "")[:280],
                                page_age=str(s["published_at"]) if s.get("published_at") else None)
                   for _, s in scored[: q.count]]
        return SearchResponse(query=q.query, provider=self.name, results=results)
