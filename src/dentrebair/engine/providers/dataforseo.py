"""DataForSEO reviews: Google lowest-rated reviews and Trustpilot reviews by domain (D-039, D-041).

Verified 2026-12-08 against the docs and real tasks (samples in exports/samples/dataforseo_*.json):
  * HTTP Basic auth. POST /v3/business_data/{google|trustpilot}/reviews/task_post with a one-task array, then
    GET …/task_get/{id} until the task leaves 40601/40602 (handed / in queue).
  * Google needs a location even with a place ID (40501 "Invalid Field: 'location_name'" without one), so the
    place's coordinates are sent as location_coordinate "lat,lng,200". depth 10, sort_by lowest_rating.
  * Trustpilot takes the bare domain (aramex.com and www.aramex.com both returned the listing); depth 20, recency.
    A domain without a listing returns 20000 with items_count 0.
  * Each task cost $0.00075 at task_post (the top-level and task `cost`); task_get cost 0.
  * Items carry reviewer names and profile links; only date, rating and text are kept (AT-72).
"""
from __future__ import annotations

import datetime as dt
import time
from decimal import Decimal
from typing import Any, Callable

import httpx

from dentrebair.engine.base import StrictModel
from dentrebair.engine.providers.base import Priced, ProviderError, Review, ReviewBatch, ReviewsRequest

API = "https://api.dataforseo.com/v3/business_data/"
PER_TASK_USD = Decimal("0.00075")
QUEUED = {40601, 40602}


def _review(item: dict[str, Any], with_title: bool) -> Review | None:
    rating = (item.get("rating") or {}).get("value")
    if not isinstance(rating, (int, float)) or not 1 <= round(rating) <= 5:
        return None
    text = (item.get("review_text") or item.get("original_review_text") or "").strip()
    if with_title and item.get("title"):
        text = f"{item['title'].strip()}. {text}".strip()
    ts = item.get("timestamp")
    try:
        published = dt.date.fromisoformat(ts[:10]) if isinstance(ts, str) else None
    except ValueError:
        published = None
    return Review(published_at=published, rating=int(round(rating)), text=text[:2000])


def batch_from_result(source: str, result: dict[str, Any] | None) -> ReviewBatch:
    result = result or {}
    items = [r for r in (_review(i, source == "trustpilot") for i in (result.get("items") or [])) if r is not None]
    rating = (result.get("rating") or {}).get("value")
    return ReviewBatch(source=source, total=result.get("reviews_count") if isinstance(result.get("reviews_count"), int) else None,
                       rating=float(rating) if isinstance(rating, (int, float)) else None, reviews=items, is_mock=False)


class DataForSEOReviews:
    name = "dataforseo"
    is_mock = False
    counts_as_search = False

    def __init__(self, login: str, password: str, *, transport: httpx.BaseTransport | None = None, poll_s: float = 10,
                 max_wait_s: float = 600, sleep: Callable[[float], None] = time.sleep):
        self._http = httpx.Client(timeout=60, transport=transport, auth=(login, password))
        self.poll_s, self.max_wait_s, self.sleep = poll_s, max_wait_s, sleep

    def estimate_usd(self, operation: str, request: StrictModel) -> Decimal:
        return PER_TASK_USD

    def _call(self, method: str, url: str, **kw) -> dict:
        try:
            resp = self._http.request(method, url, **kw)
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"transport error: {exc}", retryable=True)
        if resp.status_code in (429, 500, 502, 503, 504):
            raise ProviderError(self.name, f"HTTP {resp.status_code}", retryable=True, cost_usd=Decimal("0"))
        if resp.status_code >= 400:
            raise ProviderError(self.name, f"HTTP {resp.status_code}", retryable=False, cost_usd=Decimal("0"))
        return resp.json()

    def fetch(self, request: ReviewsRequest) -> Priced[ReviewBatch]:
        if request.source == "google_lowest":
            if not request.place_id or request.latitude is None or request.longitude is None:
                raise ProviderError(self.name, "google reviews need a place ID and coordinates", retryable=False, cost_usd=Decimal("0"))
            path = "google/reviews"
            task = {"place_id": request.place_id, "location_coordinate": f"{request.latitude:.7f},{request.longitude:.7f},200",
                    "language_code": "en", "depth": min(request.limit, 10), "sort_by": "lowest_rating"}
        else:
            if not request.domain:
                raise ProviderError(self.name, "trustpilot needs a domain", retryable=False, cost_usd=Decimal("0"))
            path = "trustpilot/reviews"
            task = {"domain": request.domain, "depth": 20, "sort_by": "recency"}
        posted = self._call("POST", API + path + "/task_post", json=[task])
        t = (posted.get("tasks") or [{}])[0]
        cost = Decimal(str(t.get("cost") or 0))
        if t.get("status_code") != 20100:
            raise ProviderError(self.name, f"task_post {t.get('status_code')}: {t.get('status_message')}", retryable=False, cost_usd=cost)
        waited = 0.0
        while True:
            self.sleep(self.poll_s)
            waited += self.poll_s
            got = (self._call("GET", API + path + f"/task_get/{t['id']}").get("tasks") or [{}])[0]
            code = got.get("status_code")
            if code in QUEUED:
                if waited >= self.max_wait_s:
                    raise ProviderError(self.name, f"task {t['id']} still queued after {waited:.0f}s", retryable=False, cost_usd=cost)
                continue
            cost += Decimal(str(got.get("cost") or 0))
            source = "google_lowest" if request.source == "google_lowest" else "trustpilot"
            if code == 40102:                    # no results
                return Priced(ReviewBatch(source=source, total=None, rating=None, reviews=[], is_mock=False), cost)
            if code != 20000:
                raise ProviderError(self.name, f"task_get {code}: {got.get('status_message')}", retryable=False, cost_usd=cost)
            batch = batch_from_result("trustpilot" if source == "trustpilot" else "google_lowest", (got.get("result") or [None])[0])
            return Priced(batch.model_copy(update={"reviews": batch.reviews[: request.limit]}), cost)
