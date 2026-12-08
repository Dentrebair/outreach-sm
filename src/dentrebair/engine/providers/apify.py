"""Apify adapters: Google Maps places (`compass~crawler-google-places`) and Indeed jobs (`valig~indeed-jobs-scraper`).

Verified 2026-12-08 against the actors' published input schemas and real runs (samples in exports/samples/apify/):
  * Start: POST /v2/acts/{actor}/runs?maxTotalChargeUsd=… with the input as JSON; token as a Bearer header only.
    Apify refuses a cap below $0.50 on the FREE plan.
  * A new run reports READY or RUNNING; poll GET /v2/actor-runs/{id}?waitForFinish=60 until SUCCEEDED, FAILED,
    ABORTED or TIMED-OUT (AT-68). Items: GET /v2/datasets/{defaultDatasetId}/items?clean=true.
  * Cost: the run's chargedEventCounts × pricingInfo.pricingPerEvent.actorChargeEvents[event].eventPriceUsd. On the
    Maps run this equalled usageTotalUsd ($0.0107); the larger of the two is charged.
  * Maps prices (FREE plan): place $0.004, details $0.002, contacts $0.002, review $0.0005, start $0.00005;
    leads, lead-email verification and social profiles $0.10 each, so they are refused before a run (AT-69).
  * Reviews arrive with reviewer fields null when scrapeReviewsPersonalData is false; only date, stars and text are
    kept (AT-72).
  * Indeed: input country (lowercase; Great Britain is `uk`), title, location, limit; $0.001 per start, $0.0001 per
    item. A company-name search also returns other employers' jobs: filtering happens in screening (AT-67).
"""
from __future__ import annotations

import datetime as dt
import time
from decimal import Decimal
from typing import Any, Callable

import httpx

from dentrebair.engine.base import StrictModel
from dentrebair.engine.providers.base import (JobPosting, Jobs, JobsRequest, OwnerUpdate, Place, PlaceIds, Places, PlacesSearch,
                                              Priced, ProviderError, Review, StarCounts)

API = "https://api.apify.com/v2"
MAPS_ACTOR = "compass~crawler-google-places"
INDEED_ACTOR = "valig~indeed-jobs-scraper"
TERMINAL = {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}
MIN_RUN_CAP_USD = Decimal("0.50")
MAPS_PER_PLACE_USD = Decimal("0.0105")       # place + details + contacts + 5 reviews (prices above)
MAPS_PER_RUN_USD = Decimal("0.0002")
INDEED_PER_RUN_USD = Decimal("0.002")        # start + up to 10 items

# The actor's country enum (input schema, 2026-12-08), keyed by ISO 3166-1 alpha-2.
INDEED_COUNTRIES = {c.upper(): c for c in (
    "ar au at bh be br ca cl cn co cr cz dk ec eg fi fr de gr hk hu in id ie il it jp kw lu my mx ma nl nz ng no om pk pa "
    "pe ph pl pt qa ro sa sg za kr es se ch tw th tr ua ae us uy ve vn").split()}
INDEED_COUNTRIES["GB"] = "uk"                # AT-70

_PAID_ADDONS = "leads enrichment, lead-email verification and social profiles cost $0.10 per result and are never enabled"


def check_maps_input(inp: dict[str, Any]) -> None:
    """Refuse an input that would switch on a paid add-on or collect reviewer identities (AT-69, AT-72)."""
    if int(inp.get("maximumLeadsEnrichmentRecords") or 0) > 0 or inp.get("verifyLeadsEnrichmentEmails"):
        raise ValueError(_PAID_ADDONS)
    if any((inp.get("scrapeSocialMediaProfiles") or {}).values()):
        raise ValueError(_PAID_ADDONS)
    if inp.get("scrapeReviewsPersonalData") is not False:
        raise ValueError("scrapeReviewsPersonalData must be false: reviewer identities are never collected")
    if inp.get("maxImages") or inp.get("maxQuestions") or inp.get("enableCompetitorAnalysis"):
        raise ValueError("images, questions and competitor analysis are not used")


def maps_input(*, search: PlacesSearch | None = None, place_ids: list[str] | None = None) -> dict[str, Any]:
    inp: dict[str, Any] = {
        "language": "en", "scrapePlaceDetailPage": True, "scrapeContacts": True, "maxReviews": 5, "reviewsSort": "newest",
        "scrapeReviewsPersonalData": False, "maximumLeadsEnrichmentRecords": 0, "verifyLeadsEnrichmentEmails": False,
        "maxImages": 0, "maxQuestions": 0, "skipClosedPlaces": True,
    }
    if search is not None:
        inp.update(searchStringsArray=[search.term], city=search.city, countryCode=search.country.lower(),
                   maxCrawledPlacesPerSearch=search.max_places)
    else:
        inp["placeIds"] = list(place_ids or [])
    check_maps_input(inp)
    return inp


def _date(value: Any) -> dt.date | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return dt.date.fromisoformat(value[:10])
    except ValueError:
        return None


def place_from_item(it: dict[str, Any], *, is_mock: bool = False) -> Place | None:
    if not it.get("placeId") or not it.get("title"):
        return None
    dist = it.get("reviewsDistribution") or None
    stars = StarCounts(one=int(dist.get("oneStar") or 0), two=int(dist.get("twoStar") or 0), three=int(dist.get("threeStar") or 0),
                       four=int(dist.get("fourStar") or 0), five=int(dist.get("fiveStar") or 0)) if dist else None
    reviews = []
    for r in it.get("reviews") or []:
        rating = r.get("stars")
        if isinstance(rating, int) and 1 <= rating <= 5:          # never the reviewer's name, ID, URL or photo
            reviews.append(Review(published_at=_date(r.get("publishedAtDate")), rating=rating,
                                  text=(r.get("text") or r.get("textTranslated") or "").strip()))
    loc = it.get("location") or {}
    total = it.get("totalScore")
    return Place(
        place_id=it["placeId"], name=it["title"], categories=[c for c in (it.get("categories") or []) if isinstance(c, str)],
        description=it.get("description") or it.get("ownerDescription") or None,
        address=it.get("address"), city=it.get("city") or it.get("state"), country=it.get("countryCode"),
        latitude=float(loc["lat"]) if isinstance(loc.get("lat"), (int, float)) else None,
        longitude=float(loc["lng"]) if isinstance(loc.get("lng"), (int, float)) else None,
        phone=it.get("phoneUnformatted") or it.get("phone"), website=it.get("website"), maps_url=it.get("url"),
        rating=float(total) if isinstance(total, (int, float)) else None,
        review_count=int(it["reviewsCount"]) if isinstance(it.get("reviewsCount"), int) else None, stars=stars,
        review_tags=[t["title"] for t in (it.get("reviewsTags") or []) if isinstance(t, dict) and t.get("title")][:15],
        owner_updates=[OwnerUpdate(published_at=_date(u.get("date")), text=(u.get("text") or "").strip()[:1500])
                       for u in (it.get("ownerUpdates") or []) if isinstance(u, dict) and u.get("text")][:5],
        permanently_closed=bool(it.get("permanentlyClosed")), temporarily_closed=bool(it.get("temporarilyClosed")),
        newest_reviews=reviews[:5], is_mock=is_mock)


def job_from_item(it: dict[str, Any], *, is_mock: bool = False) -> JobPosting | None:
    employer = (it.get("employer") or {}).get("name")
    if not employer or not it.get("title") or not it.get("url"):
        return None
    loc = it.get("location") or {}
    desc = (it.get("description") or {}).get("text") or ""
    return JobPosting(title=it["title"], employer=employer, location=loc.get("city") or None, country=loc.get("countryCode") or None,
                      posted_at=_date(it.get("datePublished")), expired=bool(it.get("expired")), url=it["url"],
                      description_excerpt=desc.strip()[:1500], is_mock=is_mock)


class ApifyClient:
    def __init__(self, token: str, *, transport: httpx.BaseTransport | None = None, wait_s: int = 60, max_wait_s: int = 900,
                 sleep: Callable[[float], None] = time.sleep):
        self._http = httpx.Client(base_url=API, timeout=wait_s + 30, transport=transport,
                                  headers={"Authorization": f"Bearer {token}"})
        self.wait_s, self.max_wait_s, self.sleep = wait_s, max_wait_s, sleep

    def _json(self, resp: httpx.Response, provider: str) -> dict:
        if resp.status_code in (429, 500, 502, 503, 504):
            raise ProviderError(provider, f"HTTP {resp.status_code}", retryable=True, cost_usd=Decimal("0"))
        if resp.status_code >= 400:
            raise ProviderError(provider, f"HTTP {resp.status_code}: {resp.text[:200]}", retryable=False, cost_usd=Decimal("0"))
        return resp.json()

    @staticmethod
    def run_cost(run: dict) -> Decimal:
        events = ((run.get("pricingInfo") or {}).get("pricingPerEvent") or {}).get("actorChargeEvents") or {}
        charged = run.get("chargedEventCounts") or {}
        total = sum((Decimal(str(n)) * Decimal(str((events.get(k) or {}).get("eventPriceUsd") or 0)) for k, n in charged.items()),
                    Decimal("0"))
        usage = Decimal(str(run.get("usageTotalUsd") or 0))
        return max(total, usage).quantize(Decimal("0.000001"))

    def run(self, actor: str, inp: dict, provider: str, cap_usd: Decimal) -> tuple[list[dict], Decimal]:
        """Start a run, wait for a terminal status, return (items, cost)."""
        try:
            started = self._json(self._http.post(f"/acts/{actor}/runs", json=inp,
                                                 params={"maxTotalChargeUsd": str(max(cap_usd, MIN_RUN_CAP_USD))}), provider)["data"]
            run, waited = started, 0
            while run.get("status") not in TERMINAL:
                if waited >= self.max_wait_s:
                    raise ProviderError(provider, f"run {started['id']} still {run.get('status')} after {waited}s", retryable=False)
                run = self._json(self._http.get(f"/actor-runs/{started['id']}", params={"waitForFinish": self.wait_s}), provider)["data"]
                waited += self.wait_s
            cost = self.run_cost(run)
            if run["status"] != "SUCCEEDED":
                raise ProviderError(provider, f"run {run['id']} ended {run['status']}", retryable=run["status"] == "TIMED-OUT",
                                    cost_usd=cost)
            items = self._json(self._http.get(f"/datasets/{run['defaultDatasetId']}/items", params={"clean": "true"}), provider)
        except httpx.HTTPError as exc:
            raise ProviderError(provider, f"transport error: {exc}", retryable=True)
        return (items if isinstance(items, list) else []), cost


class ApifyPlaces:
    name = "apify_maps"
    is_mock = False
    counts_as_search = False

    def __init__(self, client: ApifyClient):
        self.client = client

    def estimate_usd(self, operation: str, request: StrictModel) -> Decimal:
        n = request.max_places if isinstance(request, PlacesSearch) else len(request.place_ids)  # type: ignore[attr-defined]
        return MAPS_PER_PLACE_USD * n + MAPS_PER_RUN_USD

    def _places(self, inp: dict, request: StrictModel, op: str) -> Priced[Places]:
        items, cost = self.client.run(MAPS_ACTOR, inp, self.name, self.estimate_usd(op, request) * 2)
        places = [p for p in (place_from_item(i) for i in items) if p is not None]
        return Priced(Places(places=places, is_mock=False), cost)

    def search(self, request: PlacesSearch) -> Priced[Places]:
        return self._places(maps_input(search=request), request, "search")

    def by_place_ids(self, request: PlaceIds) -> Priced[Places]:
        return self._places(maps_input(place_ids=request.place_ids), request, "by_place_ids")


class ApifyJobs:
    name = "apify_indeed"
    is_mock = False
    counts_as_search = False

    def __init__(self, client: ApifyClient, limit: int = 10):
        self.client, self.limit = client, limit

    @staticmethod
    def supports(country: str | None) -> bool:
        return bool(country) and country.upper() in INDEED_COUNTRIES

    def estimate_usd(self, operation: str, request: StrictModel) -> Decimal:
        return INDEED_PER_RUN_USD

    def by_company(self, request: JobsRequest) -> Priced[Jobs]:
        code = INDEED_COUNTRIES.get(request.country.upper())
        if code is None:                     # AT-70: unknown, not an error loop
            return Priced(Jobs(jobs=[], supported=False, is_mock=False), Decimal("0"))
        inp: dict[str, Any] = {"country": code, "title": request.company_name, "limit": self.limit}
        if request.city:
            inp["location"] = request.city
        items, cost = self.client.run(INDEED_ACTOR, inp, self.name, INDEED_PER_RUN_USD * 2)
        return Priced(Jobs(jobs=[j for j in (job_from_item(i) for i in items) if j is not None], is_mock=False), cost)
