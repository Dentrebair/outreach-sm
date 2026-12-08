"""Mock providers: synthetic, deterministic, labelled `is_mock`. For tests and offline development only.

Each mock can be told to fail its next N calls, so retry, alternative and budget paths can be exercised.
Costs follow the measured live prices (D-040) so budget tests behave like real runs.
"""
from __future__ import annotations

import datetime as dt
import hashlib
from dataclasses import dataclass, field
from decimal import Decimal

from dentrebair.engine.base import StrictModel
from dentrebair.engine.providers.base import (JobPosting, Jobs, JobsRequest, Place, PlaceIds, Places, PlacesSearch, Priced,
                                              ProviderError, Review, ReviewBatch, ReviewsRequest, SearchHit, SearchPage,
                                              SearchRequest, StarCounts)

FIXED_DAY = dt.date(2026, 11, 20)


def _slug(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:10]


@dataclass
class MockBehaviour:
    fail_next: int = 0                  # fail this many calls, then succeed
    retryable: bool = True
    failure_cost_usd: Decimal | None = None
    report_cost: bool = True            # False: behave like a provider that reports no cost
    calls: list[tuple[str, StrictModel]] = field(default_factory=list)

    def enter(self, provider: str, operation: str, request: StrictModel) -> None:
        self.calls.append((operation, request))
        if self.fail_next > 0:
            self.fail_next -= 1
            raise ProviderError(provider, "mock failure", retryable=self.retryable, cost_usd=self.failure_cost_usd)


class _Mock:
    name = "mock"
    is_mock = True
    counts_as_search = False
    unit_cost = Decimal("0")

    def __init__(self, behaviour: MockBehaviour | None = None, name: str | None = None):
        self.behaviour = behaviour or MockBehaviour()
        if name:
            self.name = name

    def estimate_usd(self, operation: str, request: StrictModel) -> Decimal:
        return self.unit_cost

    def _priced(self, value, cost: Decimal):
        return Priced(value, cost if self.behaviour.report_cost else None)


class MockPlaces(_Mock):
    name = "mock_places"
    unit_cost = Decimal("0.008")        # place + details + contacts per place (D-040)

    def estimate_usd(self, operation: str, request: StrictModel) -> Decimal:
        n = request.max_places if isinstance(request, PlacesSearch) else len(request.place_ids)  # type: ignore[attr-defined]
        return self.unit_cost * n

    def _place(self, key: str, city: str, country: str) -> Place:
        pid = f"mock-place-{_slug(key)}"
        return Place(place_id=pid, name=f"Synthetic Business {pid[-4:]} (FIXTURE)", categories=["Courier service"],
                     address=f"1 Example Road, {city}", city=city, country=country, phone=None, website=f"https://{pid}.example",
                     rating=4.1, review_count=12, stars=StarCounts(one=1, two=0, three=1, four=4, five=6),
                     newest_reviews=[Review(published_at=FIXED_DAY, rating=2, text="Synthetic review: parcel arrived late.")],
                     is_mock=True)

    def search(self, request: PlacesSearch) -> Priced[Places]:
        self.behaviour.enter(self.name, "search", request)
        places = [self._place(f"{request.term}|{request.city}|{i}", request.city, request.country) for i in range(request.max_places)]
        return self._priced(Places(places=places, is_mock=True), self.estimate_usd("search", request))

    def by_place_ids(self, request: PlaceIds) -> Priced[Places]:
        self.behaviour.enter(self.name, "by_place_ids", request)
        places = [self._place(pid, "Bengaluru", "IN") for pid in request.place_ids]
        return self._priced(Places(places=places, is_mock=True), self.estimate_usd("by_place_ids", request))


class MockJobs(_Mock):
    name = "mock_jobs"
    unit_cost = Decimal("0.002")

    def by_company(self, request: JobsRequest) -> Priced[Jobs]:
        self.behaviour.enter(self.name, "by_company", request)
        job = JobPosting(title="Operations Executive (FIXTURE)", employer=request.company_name, location="Bengaluru",
                         posted_at=FIXED_DAY, url=f"https://jobs.example/{_slug(request.company_name)}",
                         description_excerpt="Synthetic posting: manual order entry and dispatch updates.", is_mock=True)
        return self._priced(Jobs(jobs=[job], is_mock=True), self.unit_cost)


class MockReviews(_Mock):
    name = "mock_reviews"
    unit_cost = Decimal("0.003")

    def fetch(self, request: ReviewsRequest) -> Priced[ReviewBatch]:
        self.behaviour.enter(self.name, "fetch", request)
        reviews = [Review(published_at=FIXED_DAY, rating=1, text="Synthetic review: nobody answered the phone.")][: request.limit]
        return self._priced(ReviewBatch(source=request.source, total=12, rating=3.9, reviews=reviews, is_mock=True), self.unit_cost)


class MockSearch(_Mock):
    name = "mock_search"
    counts_as_search = True
    unit_cost = Decimal("0.017")        # Exa auto search with highlights (config budgets.search_cost_per_query)

    def search(self, request: SearchRequest) -> Priced[SearchPage]:
        self.behaviour.enter(self.name, "search", request)
        hits = [SearchHit(url=f"https://example.com/{_slug(request.query, str(i))}", title=f"Synthetic result {i} (FIXTURE)",
                          snippet="Synthetic snippet.", published_at=FIXED_DAY) for i in range(request.max_results)]
        return self._priced(SearchPage(query=request.query, hits=hits, is_mock=True), self.unit_cost)
