"""Provider interfaces (plan §5). Live adapters come with the phase that first uses them; Phase 0 ships mocks.

Every provider returns strict models and its own cost. Records from a mock carry `is_mock: true` so they can never
be mistaken for live data. Review records hold date, rating and text only: reviewer identities are never stored
(D-040).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal
from typing import Generic, Literal, Protocol, TypeVar, runtime_checkable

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
class Review(StrictModel):
    published_at: dt.date | None
    rating: int = Field(ge=1, le=5)
    text: str


class StarCounts(StrictModel):
    one: int = Field(ge=0)
    two: int = Field(ge=0)
    three: int = Field(ge=0)
    four: int = Field(ge=0)
    five: int = Field(ge=0)


# ---------------------------------------------------------------- Places (Apify Google Maps, D-040)
class PlacesSearch(StrictModel):
    term: str = Field(min_length=2)
    city: str = Field(min_length=2)
    country: str = Field(min_length=2, max_length=2)
    max_places: int = Field(ge=1, le=50)


class PlaceIds(StrictModel):
    place_ids: list[str] = Field(min_length=1, max_length=50)


class OwnerUpdate(StrictModel):
    published_at: dt.date | None
    text: str


class Place(StrictModel):
    place_id: str
    name: str
    categories: list[str]
    description: str | None = None
    address: str | None
    city: str | None
    country: str | None
    latitude: float | None = None
    longitude: float | None = None
    phone: str | None
    website: str | None
    maps_url: str | None = None
    rating: float | None
    review_count: int | None
    stars: StarCounts | None
    review_tags: list[str] = Field(default_factory=list)
    owner_updates: list[OwnerUpdate] = Field(default_factory=list)
    permanently_closed: bool = False
    temporarily_closed: bool = False
    newest_reviews: list[Review] = Field(max_length=5)
    is_mock: bool


class Places(StrictModel):
    places: list[Place]
    is_mock: bool


class PlacesProvider(Provider, Protocol):
    def search(self, request: PlacesSearch) -> Priced[Places]: ...
    def by_place_ids(self, request: PlaceIds) -> Priced[Places]: ...


# ---------------------------------------------------------------- Jobs (Apify Indeed, D-040)
class JobsRequest(StrictModel):
    company_name: str = Field(min_length=2)
    country: str = Field(min_length=2, max_length=2)
    city: str | None = None


class JobPosting(StrictModel):
    title: str
    employer: str
    location: str | None                # city
    country: str | None = None
    posted_at: dt.date | None
    expired: bool = False
    url: str
    description_excerpt: str
    is_mock: bool


class Jobs(StrictModel):
    jobs: list[JobPosting]
    supported: bool = True              # False: the provider does not cover this country (AT-70)
    is_mock: bool


class JobsProvider(Provider, Protocol):
    def by_company(self, request: JobsRequest) -> Priced[Jobs]: ...


# ---------------------------------------------------------------- Reviews (DataForSEO, D-039, D-041)
class ReviewsRequest(StrictModel):
    source: Literal["google_lowest", "trustpilot"]
    place_id: str | None = None
    latitude: float | None = None       # DataForSEO needs a location even with a place ID (checked live 2026-12-08)
    longitude: float | None = None
    domain: str | None = None
    limit: int = Field(ge=1, le=50)


class ReviewBatch(StrictModel):
    source: Literal["google_lowest", "trustpilot"]
    total: int | None
    rating: float | None
    reviews: list[Review]
    is_mock: bool


class ReviewsProvider(Provider, Protocol):
    def fetch(self, request: ReviewsRequest) -> Priced[ReviewBatch]: ...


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
