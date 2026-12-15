"""Provider interfaces (plan §5). Live adapters come with the phase that first uses them; Phase 0 ships mocks.

Every provider returns strict models and its own cost. Records from a mock carry `is_mock: true` so they can never
be mistaken for live data. Review records hold date, rating and text only: reviewer identities are never stored
(D-040).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal
from typing import Generic, Protocol, TypeVar, runtime_checkable

from pydantic import Field

from dentrebair.engine.base import StrictModel

R = TypeVar("R", bound=StrictModel)


class ProviderError(Exception):
    """A provider call failed. `retryable` is False for errors a retry cannot fix (bad request, auth).
    `cost_usd` is what the provider says the failed call cost, when it says."""

    def __init__(self, provider: str, message: str, *, retryable: bool = True, cost_usd: Decimal | None = None):
        self.provider, self.retryable, self.cost_usd = provider, retryable, cost_usd
        super().__init__(f"{provider}: {message}")


@dataclass(frozen=True)
class Priced(Generic[R]):
    value: R
    cost_usd: Decimal | None        # None: the provider did not report a cost; the estimate is charged


@runtime_checkable
class Provider(Protocol):
    name: str
    is_mock: bool
    counts_as_search: bool          # web searches count toward the search ceilings (D-042)

    def estimate_usd(self, operation: str, request: StrictModel) -> Decimal: ...


# ---------------------------------------------------------------- shared records


# ---------------------------------------------------------------- Places (Apify Google Maps, D-040)


# ---------------------------------------------------------------- Jobs (Apify Indeed, D-040)


# ---------------------------------------------------------------- Reviews (DataForSEO, D-039, D-041)


# ---------------------------------------------------------------- Web search (Exa)
class SearchRequest(StrictModel):
    query: str = Field(min_length=2)
    include_domains: list[str] = Field(default_factory=list)
    max_results: int = Field(ge=1, le=10)


class SearchHit(StrictModel):
    url: str
    title: str
    snippet: str
    published_at: dt.date | None


class SearchPage(StrictModel):
    query: str
    hits: list[SearchHit]
    is_mock: bool


class SearchProvider(Provider, Protocol):
    def search(self, request: SearchRequest) -> Priced[SearchPage]: ...
