from __future__ import annotations

from abc import ABC, abstractmethod

from pydantic import BaseModel, Field


class SearchQuery(BaseModel):
    query: str = Field(min_length=2, max_length=400)
    count: int = Field(default=10, ge=1, le=20)
    country: str | None = None
    freshness: str | None = None   # provider-specific, e.g. Brave "py" (past year)


class SearchResult(BaseModel):
    title: str
    url: str
    snippet: str = ""
    page_age: str | None = None


class SearchResponse(BaseModel):
    query: str
    provider: str
    results: list[SearchResult]
    cached: bool = False          # served from the local cache: no provider call, not charged to budgets
    cost_usd: float | None = None # cost the provider reported for this call (Exa costDollars.total)


class SearchProvider(ABC):
    name: str
    is_live: bool

    @abstractmethod
    def search(self, q: SearchQuery) -> SearchResponse:
        ...
