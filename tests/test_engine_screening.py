"""Phase 1 acceptance tests: source and screen (docs/acceptance-tests.md: AT-01 to AT-11, AT-65 to AT-70, AT-72).

Providers are mocks returning synthetic fixtures labelled `is_mock`; the Apify and DataForSEO adapters run against
httpx.MockTransport with payloads shaped like the real responses sampled on 2026-12-08. The model is a ScriptedGateway.
No external service is called.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from decimal import Decimal

import httpx
import pytest
from pydantic import ValidationError

from dentrebair.agents.llm import ScriptedGateway
from dentrebair.config import ROOT
from dentrebair.engine.budget import BudgetRefused, EngineBudget, Spend
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.enums import BudgetLevel, Stage
from dentrebair.engine.evidence import EvidenceIn, from_place, job_matches
from dentrebair.engine.gateway import ProviderGateway
from dentrebair.engine.identity import canonical_domain, names_match
from dentrebair.engine.providers.apify import (ApifyClient, ApifyJobs, ApifyPlaces, check_maps_input, maps_input,
                                               place_from_item)
from dentrebair.engine.providers.base import (JobPosting, Jobs, JobsRequest, Place, PlaceIds, Places, PlacesSearch, Review,
                                              ReviewBatch, ReviewsRequest, SearchHit, SearchPage, SearchRequest, StarCounts)
from dentrebair.engine.providers.dataforseo import DataForSEOReviews
from dentrebair.engine.providers.mocks import FIXED_DAY, MockSearch, _Mock
from dentrebair.engine.registry import load_registry
from dentrebair.engine.repo import create_campaign
from dentrebair.engine.runtime import build_engine
from dentrebair.engine.scoring import ScreeningOutput, compute
from dentrebair.engine.screening import google_reviews_wanted
from dentrebair.engine.sourcing import import_csv, ingest_place, maps_search_task
from dentrebair.engine.tasks import enqueue, run_one, start_campaign
from dentrebair.integrations.search.fetch import FetchedPage, FetchRefused

pytestmark = [pytest.mark.critical, pytest.mark.usefixtures("web_search_on")]   # these test the search code (D-074 turned it off by default)

TODAY = dt.date(2026, 12, 1)                 # FIXED_DAY (2026-11-20) is inside the 90-day window
OLD_DAY = dt.date(2025, 6, 1)


# ---------------------------------------------------------------- fixture providers
def place(n: int, *, name: str | None = None, website: str | None = "auto", city: str = "Dubai", reviews: int = 12,
          one: int = 1, two: int = 0, closed: bool = False, phone: str | None = None, review_day=FIXED_DAY) -> Place:
    return Place(place_id=f"fixture-place-{n}", name=name or f"Synthetic Freight {n} LLC", categories=["Freight forwarding service"],
                 description="Synthetic: sea and air freight, customs clearance, warehousing (FIXTURE)", address=f"{n} Example St, {city}",
                 city=city, country="AE", latitude=25.2, longitude=55.3, phone=phone,
                 website=f"https://synthetic-freight-{n}.example" if website == "auto" else website, maps_url=None, rating=4.2,
                 review_count=reviews, stars=StarCounts(one=one, two=two, three=1, four=3, five=max(reviews - one - two - 4, 0)),
                 review_tags=["customs", "delivery"], permanently_closed=closed,
                 newest_reviews=[Review(published_at=review_day, rating=2, text="Synthetic: shipment updates came late.")],
                 is_mock=True)


class FakePlaces(_Mock):
    name = "fake_places"
    unit_cost = Decimal("0.01")

    def __init__(self, places: list[Place]):
        super().__init__()
        self.places = places

    def estimate_usd(self, operation, request):
        return self.unit_cost * (request.max_places if isinstance(request, PlacesSearch) else len(request.place_ids))

    def search(self, request: PlacesSearch):
        self.behaviour.enter(self.name, "search", request)
        return self._priced(Places(places=self.places[: request.max_places], is_mock=True), self.unit_cost * len(self.places))

    def by_place_ids(self, request: PlaceIds):
        self.behaviour.enter(self.name, "by_place_ids", request)
        found = [p for p in self.places if p.place_id in request.place_ids]
        return self._priced(Places(places=found, is_mock=True), self.unit_cost * len(found))


class FakeJobs(_Mock):
    name = "fake_jobs"
    unit_cost = Decimal("0.002")

    def __init__(self, jobs_for=None, supported=True):
        super().__init__()
        self.jobs_for = jobs_for or (lambda req: [])
        self.supported = supported

    def by_company(self, request: JobsRequest):
        self.behaviour.enter(self.name, "by_company", request)
        return self._priced(Jobs(jobs=self.jobs_for(request), supported=self.supported, is_mock=True), self.unit_cost)


class FakeReviews(_Mock):
    name = "fake_reviews"
    unit_cost = Decimal("0.00075")

    def fetch(self, request: ReviewsRequest):
        self.behaviour.enter(self.name, "fetch", request)
        reviews = [Review(published_at=FIXED_DAY, rating=1, text=f"Synthetic {request.source} review: nobody called back.")]
        return self._priced(ReviewBatch(source=request.source, total=12, rating=3.9, reviews=reviews, is_mock=True), self.unit_cost)


class FakeFetcher:
    def __init__(self, pages: dict[str, str] | None = None):
        self.pages = pages or {}
        self.calls: list[str] = []

    def fetch(self, url: str) -> FetchedPage:
        self.calls.append(url)
        if url not in self.pages:
            raise FetchRefused("ERROR", f"{url} unreachable (fixture)")
        return FetchedPage(url, url, "Home", self.pages[url], None, "FIXTURE")


HOMEPAGE = ("Synthetic Freight is a freight forwarder in Dubai handling sea freight, air freight, customs clearance and "
            "warehousing for importers in the GCC. Request a quote online. (FIXTURE)")


def job(employer: str, city: str | None = "Dubai", country: str | None = "AE", day=FIXED_DAY) -> JobPosting:
    return JobPosting(title="Operations Coordinator (FIXTURE)", employer=employer, location=city, country=country, posted_at=day,
                      url=f"https://jobs.example/{abs(hash((employer, city))) % 10**8}", description_excerpt="Synthetic: manual "
                      "shipment tracking and customer updates.", is_mock=True)


# ---------------------------------------------------------------- scripted model
def labels_by_type(user: str) -> dict[str, list[tuple[str, str]]]:
    """From the payload's 'Sources:' line: source type -> [(label, date or 'undated')]."""
    line = next(l for l in user.splitlines() if l.startswith("Sources: "))
    out: dict[str, list[tuple[str, str]]] = {}
    for label, kind, when in re.findall(r"(E\d+) (\w+) (\S+?)(?:;|$)", line[len("Sources: "):]):
        out.setdefault(kind, []).append((label, when))
    return out


def dim(score, evidence, why="synthetic rationale"):
    return {"score": score, "rationale": why, "evidence": evidence}


def answer(v=None, c=None, m=None, *, momentum_from="maps_review", signal=None, query=None, extra=None):
    """A scripted screening answer citing real labels: viability and complexity cite the Maps listing."""
    def respond(user: str) -> dict:
        by = labels_by_type(user)
        listing = [l for l, _ in by.get("maps_listing", [])] or [l for ls in by.values() for l, _ in ls][:1]
        mom = [l for l, _ in by.get(momentum_from, [])]
        out = {"commercial_viability": dim(v, listing if v is not None else []),
               "operational_complexity": dim(c, listing if c is not None else []),
               "momentum": dim(m, mom if m is not None else []),
               "promising_signal": signal, "promising_signal_evidence": listing if signal else [], "targeted_query": query}
        out.update(extra or {})
        return out
    return respond


# ---------------------------------------------------------------- engine fixture
@pytest.fixture
def cfg():
    return EngineConfig.load()


def make_engine(db, *, places=None, jobs=None, reviews=None, search=None, fetcher=None, answers=None):
    if isinstance(answers, list):                       # one scripted answer per model call, in order
        queue = list(answers)
        answers = lambda user: queue.pop(0)(user)        # noqa: E731
    llm = ScriptedGateway({"engine_screening": answers or answer(7, 6)})
    rt = build_engine(db, llm=llm, places=[places] if places else [], jobs=[jobs] if jobs else [], reviews=[reviews] if reviews else [],
                      search=[search] if search else [], fetcher=fetcher or FakeFetcher(), today=lambda: TODAY)
    cid = create_campaign(db, "Phase 1 test (FIXTURE)", rt.cfg, actor="test")
    start_campaign(db, cid, "test")
    return rt, cid, llm


def drain(db, rt, limit=50):
    outs = []
    for _ in range(limit):
        out = run_one(db, rt.gateway, rt.handlers, owner="test-worker", lease_seconds=rt.cfg.lease_seconds)
        if out is None:
            return outs
        outs.append(out)
    raise AssertionError("queue did not drain")


def screen_one(db, p: Place, **kw):
    """Source one place through the real sourcing handler, then run every queued task."""
    rt, cid, llm = make_engine(db, places=FakePlaces([p]), **kw)
    enqueue(db, maps_search_task(cid, term="freight forwarder", city=p.city or "Dubai", country="AE", max_places=1))
    drain(db, rt)
    co = db.one("SELECT * FROM engine_companies WHERE place_id=%s", (p.place_id,))
    a = db.one("SELECT * FROM engine_company_assessments WHERE company_id=%s ORDER BY version DESC LIMIT 1", (co["id"],))
    return rt, cid, llm, co, a


def evidence_types(db, company_id) -> list[str]:
    return [r["source_type"] for r in db.all("SELECT source_type FROM engine_evidence WHERE company_id=%s ORDER BY source_type",
                                             (company_id,))]


# ================================================================ schema, config, registry
def check_values(db, constraint: str) -> set[str]:
    """Values allowed by a CHECK constraint as migrated (later migrations may redefine it, e.g. 017)."""
    d = db.one("SELECT pg_get_constraintdef(oid) AS d FROM pg_constraint WHERE conname=%s", (constraint,))["d"]
    return set(re.findall(r"'([a-z_]+)'", d))


def test_sql_check_lists_match_code(db):
    sql = (ROOT / "migrations" / "013_engine_screening.sql").read_text()

    def values(after: str) -> set[str]:
        block = sql[sql.index(after):]
        return set(re.findall(r"'([a-z_]+)'", block[: block.index(")")]))

    assert check_values(db, "engine_evidence_source_type_check") == set(EvidenceIn.model_fields["source_type"].annotation.__args__)
    from dentrebair.engine.screening import ROUTE_STATE
    assert values("route             text NOT NULL CHECK (route IN") == set(ROUTE_STATE)


def test_registry_is_labelled_assumption_and_matches_categories():
    reg = load_registry()
    assert reg.basis == "industry_assumption" and len(reg.industries) == 18
    assert all(i.maps_terms for i in reg.industries.values())
    assert reg.match_industry(["Freight forwarding service"]) == "freight_forwarding"
    assert reg.match_industry(["Bakery"]) is None


def test_screening_config_rejects_unknown_dimensions(cfg):
    from dentrebair.engine.config import ScreeningConfig
    data = cfg.screening.to_json()
    data["weights"] = {**data["weights"], "solution_fit": 10}
    with pytest.raises(ValidationError):
        ScreeningConfig.parse_json(data)


# ================================================================ scoring and routing (AT-01..AT-07, AT-65, AT-66)
def test_at02_score_is_null_when_nothing_is_assessed(cfg):
    score, coverage = compute({d: {"score": None} for d in ("commercial_viability", "operational_complexity", "momentum")},
                              cfg.screening)
    assert score is None and coverage == 0


def test_at03_score_65_with_viability_and_complexity_proceeds_to_research(db):
    _, _, _, co, a = screen_one(db, place(1), answers=answer(7, 6))
    assert a["score"] == Decimal("65.0") and a["coverage"] == Decimal("0.727") and a["route"] == "research"
    assert co["state"] == "screened"


def test_at04_score_55_is_deprioritised_with_reason_and_no_further_work(db):
    _, _, _, co, a = screen_one(db, place(1), answers=answer(6, 5))
    assert a["score"] == Decimal("55.0") and a["route"] == "deprioritised"
    assert (co["state"], co["termination_reason"]) == ("rejected", "deprioritised")
    assert db.one("SELECT count(*) AS n FROM engine_research_tasks WHERE status='queued'")["n"] == 0


def test_at01_unknowns_stay_null_and_uncited_scores_are_ignored(db):
    # viability is scored but cites nothing; complexity is null: neither counts against the company
    def respond(user):
        out = answer(None, None)(user)
        out["commercial_viability"] = dim(9, [])
        out["operational_complexity"] = dim(8, ["E999"])                 # a label that does not exist
        return out
    _, _, _, co, a = screen_one(db, place(1), answers=respond)
    dims = a["dimensions"]
    assert dims["commercial_viability"]["score"] is None and dims["operational_complexity"]["score"] is None
    assert a["score"] is None and a["coverage"] == 0                      # null, never a low score
    assert any("cited no evidence" in n for n in a["notes"]) and any("E999" in n for n in a["notes"])


def test_at06_missing_dimension_without_signal_is_insufficient_evidence(db):
    _, _, _, co, a = screen_one(db, place(1), answers=answer(7, None))
    assert a["route"] == "insufficient_evidence"
    assert (co["state"], co["termination_reason"]) == ("rejected", "insufficient_evidence")
    assert db.one("SELECT count(*) AS n FROM engine_research_tasks WHERE kind='screen_followup'")["n"] == 0


def test_at05_promising_signal_gets_exactly_one_search_then_research(db):
    search = MockSearch()
    answers = [answer(7, None, signal="The listing names customs clearance and warehousing", query="Synthetic Freight 1 warehouse"),
               answer(7, 6)]
    rt, cid, llm, co, a = screen_one(db, place(1), search=search, answers=answers)
    first = db.one("SELECT * FROM engine_company_assessments WHERE company_id=%s AND version=1", (co["id"],))
    assert first["route"] == "targeted_search"
    follow = db.one("SELECT * FROM engine_research_tasks WHERE kind='screen_followup'")
    assert follow["stage"] == "research" and follow["status"] == "completed"
    assert len(search.behaviour.calls) == 1                                # exactly one targeted search
    assert a["version"] == 2 and a["route"] == "research" and co["state"] == "screened"
    searches = EngineBudget(db).spent(cid, company_id=str(co["id"]), kind="searches")
    assert searches == 1


def test_at05_still_missing_after_search_goes_to_monitor_with_review_date(db, cfg):
    answers = [answer(None, 6, signal="Listing mentions a second branch", query="Synthetic Freight 1 branch"), answer(None, 6)]
    _, _, _, co, a = screen_one(db, place(1), search=MockSearch(), answers=answers)
    assert a["route"] == "monitor"
    assert (co["state"], co["termination_reason"]) == ("monitor", "insufficient_evidence")
    assert co["review_on"] == TODAY + dt.timedelta(days=cfg.screening.monitor_review_days)


def test_signal_without_cited_evidence_or_query_is_ignored(db):
    def respond(user):
        out = answer(7, None)(user)
        out.update(promising_signal="sounds big", promising_signal_evidence=[], targeted_query="anything")
        return out
    _, _, _, co, a = screen_one(db, place(1), answers=respond)
    assert a["route"] == "insufficient_evidence"


def test_at65_momentum_without_recent_dated_evidence_is_null_and_company_still_proceeds(db):
    # momentum cites the undated Maps listing, and the only review is old: null, not low
    p = place(1, review_day=OLD_DAY)
    _, _, _, co, a = screen_one(db, p, answers=answer(7, 6, m=9, momentum_from="maps_listing"))
    assert a["dimensions"]["momentum"]["score"] is None
    assert a["route"] == "research" and a["score"] == Decimal("65.0")


def test_momentum_counts_with_recent_dated_evidence(db):
    _, _, _, co, a = screen_one(db, place(1), answers=answer(7, 6, m=8, momentum_from="maps_review"))
    assert a["dimensions"]["momentum"]["score"] == 8
    assert a["coverage"] == Decimal("1.000")
    assert a["score"] == Decimal(str(round((0.7 * 20 + 0.6 * 20 + 0.8 * 15) / 55 * 100, 1)))


def test_at66_extra_screening_dimensions_are_rejected_by_the_schema(db):
    base = {"commercial_viability": dim(7, ["E1"]), "operational_complexity": dim(6, ["E1"]), "momentum": dim(None, []),
            "promising_signal": None, "promising_signal_evidence": [], "targeted_query": None}
    for extra in ("solution_fit", "existing_expenditure", "buyer_accessibility"):
        with pytest.raises(ValidationError):
            ScreeningOutput.parse_json({**base, extra: dim(8, ["E1"])})
    _, _, _, co, a = screen_one(db, place(1), answers=answer(7, 6, extra={"solution_fit": dim(9, ["E1"])}))
    t = db.one("SELECT status, termination_reason FROM engine_research_tasks WHERE kind='screen'")
    assert (t["status"], t["termination_reason"]) == ("failed", "invalid_model_output")
    assert a is None and co["state"] == "new"


def test_at07_review_count_and_site_quality_do_not_change_the_score(db):
    _, _, _, _, few = screen_one(db, place(1, reviews=2, one=0, website=None), answers=answer(7, 6))
    _, _, _, _, many = screen_one(db, place(2, reviews=400, one=0), answers=answer(7, 6))
    assert few["score"] == many["score"] == Decimal("65.0")
    text = (ROOT / "prompts" / "engine_screening.md").read_text()
    assert "number of reviews" in text and "polished" in text


def test_permanently_closed_is_rejected_inactive_without_paid_calls(db):
    jobs, reviews = FakeJobs(), FakeReviews()
    _, _, llm, co, a = screen_one(db, place(1, closed=True), jobs=jobs, reviews=reviews)
    assert a["route"] == "inactive" and (co["state"], co["termination_reason"]) == ("rejected", "inactive")
    assert llm.calls == [] and jobs.behaviour.calls == [] and reviews.behaviour.calls == []


# ================================================================ evidence collection (AT-08, AT-09, AT-11, AT-67, AT-70, AT-72)
def test_at08_google_low_reviews_pulled_only_with_ten_reviews_and_a_low_star(cfg):
    m = cfg.screening.google_reviews_min_count
    assert google_reviews_wanted(place(1, reviews=12, one=1), m)[0] is True
    assert google_reviews_wanted(place(1, reviews=12, one=0, two=1), m)[0] is True
    assert google_reviews_wanted(place(1, reviews=12, one=0, two=0), m)[0] is False
    assert google_reviews_wanted(place(1, reviews=9, one=1), m)[0] is False


def test_at08_reviews_calls_follow_the_rule_in_the_handler(db):
    reviews = FakeReviews()
    _, _, _, co, _ = screen_one(db, place(1, reviews=12, one=1), reviews=reviews)
    assert sorted(r.source for _, r in reviews.behaviour.calls) == ["google_lowest", "trustpilot"]
    assert {"google_review", "trustpilot_review"} <= set(evidence_types(db, co["id"]))
    reviews2 = FakeReviews()
    screen_one(db, place(2, reviews=12, one=0), reviews=reviews2)
    assert [r.source for _, r in reviews2.behaviour.calls] == ["trustpilot"]


def test_at09_screening_makes_no_web_search(db, cfg):
    search = MockSearch()
    rt, cid, _, co, a = screen_one(db, place(1), search=search, jobs=FakeJobs(), reviews=FakeReviews(),
                                   fetcher=FakeFetcher({"https://synthetic-freight-1.example": HOMEPAGE}))
    assert search.behaviour.calls == []
    assert EngineBudget(db).spent(cid, company_id=str(co["id"]), stage=Stage.SCREENING, kind="searches") == 0
    # and the ledger refuses one if code ever tried (screening ceiling 0)
    tid = db.one("SELECT id FROM engine_research_tasks WHERE kind='screen'")["id"]
    with pytest.raises(BudgetRefused) as e:
        rt.gateway.call(Spend(cid, Stage.SCREENING, str(co["id"]), str(tid)), "screening", "search",
                        SearchRequest(query="x y", max_results=1), SearchPage, [search])
    assert e.value.level == BudgetLevel.STAGE_SEARCHES


def test_at11_unreachable_homepage_is_never_stored(db):
    fetcher = FakeFetcher({})                                             # every URL refused
    _, _, _, co, a = screen_one(db, place(1), fetcher=fetcher)
    assert fetcher.calls == ["https://synthetic-freight-1.example"]
    assert "homepage" not in evidence_types(db, co["id"])
    assert any(n.startswith("homepage: not fetched") for n in a["notes"])


def test_homepage_is_stored_when_fetched(db):
    _, _, _, co, _ = screen_one(db, place(1), fetcher=FakeFetcher({"https://synthetic-freight-1.example": HOMEPAGE}))
    row = db.one("SELECT * FROM engine_evidence WHERE company_id=%s AND source_type='homepage'", (co["id"],))
    assert row["retrieval_status"] == "fetched" and row["published_at"] is None and row["is_mock"] is True


def test_at11_evidence_needs_a_real_url():
    with pytest.raises(ValidationError):
        EvidenceIn(source_type="homepage", url="synthetic-freight.example", retrieval_status="fetched", excerpt="x", is_mock=True)
    with pytest.raises(ValidationError):
        EvidenceIn(source_type="homepage", url="https://a.example", retrieval_status="fetched", excerpt="", is_mock=True)


def test_at67_only_employer_and_location_matches_are_kept():
    name = "Synthetic Freight 1 LLC"
    assert job_matches(job("Synthetic Freight 1"), company=name, city="Dubai", country="AE")
    assert not job_matches(job("Other Logistics"), company=name, city="Dubai", country="AE")             # other employer
    assert not job_matches(job("Synthetic Freight 1", city="Abu Dhabi"), company=name, city="Dubai", country="AE")
    assert not job_matches(job("Synthetic Freight 1", city="Dubai", country="US"), company=name, city="Dubai", country="AE")
    assert not job_matches(job("Synthetic Freight 1", city=None), company=name, city="Dubai", country="AE")


def test_at67_handler_stores_only_matched_jobs(db):
    jobs = FakeJobs(lambda req: [job("Synthetic Freight 1"), job("Other Logistics"), job("Synthetic Freight 1", city="Riyadh",
                                                                                         country="SA")])
    _, _, _, co, a = screen_one(db, place(1), jobs=jobs)
    assert evidence_types(db, co["id"]).count("job_posting") == 1
    assert any("1 of 3 postings matched" in n for n in a["notes"])
    assert jobs.behaviour.calls[0][1].company_name == "Synthetic Freight 1 LLC"


def test_at70_unsupported_country_is_unknown_not_an_error(db):
    _, _, _, co, a = screen_one(db, place(1), jobs=FakeJobs(supported=False))
    assert any("does not cover AE" in n for n in a["notes"]) and a["route"] == "research"
    t = db.one("SELECT status FROM engine_research_tasks WHERE kind='screen'")
    assert t["status"] == "completed"


def test_at72_maps_items_never_keep_reviewer_identities():
    item = {"placeId": "p1", "title": "Synthetic Co", "categories": ["Freight forwarding service"], "countryCode": "AE",
            "location": {"lat": 25.1, "lng": 55.2}, "reviewsCount": 12, "url": "https://www.google.com/maps/place/?q=place_id:p1",
            "reviewsDistribution": {"oneStar": 1, "twoStar": 0, "threeStar": 1, "fourStar": 4, "fiveStar": 6},
            "reviews": [{"name": "Jane Reviewer", "reviewerId": "123", "reviewerUrl": "https://maps/u/123",
                         "reviewerPhotoUrl": "https://x/photo.jpg", "text": "Synthetic: slow replies", "stars": 2,
                         "publishedAtDate": "2026-11-02T10:00:00.000Z"}]}
    p = place_from_item(item, is_mock=True)
    dumped = json.dumps(p.to_json())
    assert "Jane" not in dumped and "123" not in dumped and "photo" not in dumped
    assert set(Review.model_fields) == {"published_at", "rating", "text"}
    assert all("Jane" not in e.excerpt for e in from_place(p))


# ================================================================ sourcing, identity, dedupe (AT-10), CSV
def test_sourcing_creates_companies_with_evidence_and_charges_the_sourcing_pool(db):
    rt, cid, _ = make_engine(db, places=FakePlaces([place(1), place(2)]))
    enqueue(db, maps_search_task(cid, term="freight forwarder", city="Dubai", country="AE", max_places=2))
    out = run_one(db, rt.gateway, rt.handlers, owner="w")
    t = db.one("SELECT * FROM engine_research_tasks WHERE id=%s", (out[0],))
    assert t["status"] == "completed" and t["result"]["created"] == 2 and t["result"]["queued_for_screening"] == 2
    co = db.one("SELECT * FROM engine_companies WHERE place_id='fixture-place-1'")
    assert co["industry"] == "freight_forwarding" and co["canonical_domain"] == "synthetic-freight-1.example"
    assert co["maps_record"]["place_id"] == "fixture-place-1" and co["is_mock"] is True
    assert {"maps_listing", "maps_review"} <= set(evidence_types(db, co["id"]))
    b = EngineBudget(db)
    assert b.spent(cid, stage=Stage.SOURCING) == Decimal("0.02")
    assert b.spent(cid, company_id=str(co["id"])) == 0                    # sourcing is outside the company budget


def test_at10_duplicates_by_place_id_and_domain_are_linked_not_created(db):
    rt, cid, _ = make_engine(db)
    reg = load_registry()
    a, o1 = ingest_place(db, cid, place(1), country="AE", search_term=None, discovery_mode="maps", task_id=None, registry=reg)
    b, o2 = ingest_place(db, cid, place(1), country="AE", search_term=None, discovery_mode="maps", task_id=None, registry=reg)
    same_domain = place(9, name="Totally Different Name", website="https://www.synthetic-freight-1.example/contact")
    c, o3 = ingest_place(db, cid, same_domain, country="AE", search_term=None, discovery_mode="maps", task_id=None, registry=reg)
    assert (o1, o2, o3) == ("created", "duplicate", "duplicate") and a == b == c
    assert db.one("SELECT count(*) AS n FROM engine_companies")["n"] == 1


def test_at10_similar_name_in_same_city_goes_to_manual_review_and_is_not_screened(db):
    rt, cid, _ = make_engine(db, places=FakePlaces([place(1, name="Synthetic Freight LLC", phone="+971 4 123 4567"),
                                                    place(2, name="Synthetic Freight L.L.C.", website=None)]))
    enqueue(db, maps_search_task(cid, term="freight forwarder", city="Dubai", country="AE", max_places=2))
    run_one(db, rt.gateway, rt.handlers, owner="w")
    second = db.one("SELECT * FROM engine_companies WHERE place_id='fixture-place-2'")
    assert second["identity_status"] == "needs_review" and "similar name" in second["identity_note"]
    assert db.one("SELECT count(*) AS n FROM engine_research_tasks WHERE kind='screen' AND company_id=%s", (second["id"],))["n"] == 0
    drain(db, rt)
    assert db.one("SELECT state FROM engine_companies WHERE id=%s", (second["id"],))["state"] == "new"


def test_identity_helpers():
    assert canonical_domain("https://WWW.Acme.example/path") == "acme.example"
    assert canonical_domain("https://facebook.com/acme") is None
    assert canonical_domain("https://fasttrack.netlify.app") == "fasttrack.netlify.app"
    assert names_match("GloboHub | Freight Forwarding Company", "Globohub LLC")
    assert not names_match("Acme Freight", "Acme Foods")


def test_csv_import_validates_rows_and_queues_work(db):
    rt, cid, _ = make_engine(db, places=FakePlaces([place(5)]))
    text = ("name,country,website,city,place_id\n"
            "Synthetic Web Co,AE,https://synthetic-web.example,Dubai,\n"
            "Unreachable Co,AE,https://does-not-resolve.example,Dubai,\n"
            "No Identity Co,AE,,Dubai,\n"
            "Maps Co,AE,,,fixture-place-5\n"
            "Bad Country,UAE,https://x.example,,\n")
    report = import_csv(db, cid, text, resolve=lambda d: d == "synthetic-web.example", is_mock=True)
    assert report.created == 1 and report.maps_lookups == 1 and len(report.tasks) == 1
    reasons = dict(report.rejected)
    assert "does not resolve" in reasons[3] and "place_id or a company website" in reasons[4] and "invalid row" in reasons[6]
    drain(db, rt)
    assert db.one("SELECT discovery_mode FROM engine_companies WHERE place_id='fixture-place-5'")["discovery_mode"] == "csv"
    assert db.one("SELECT count(*) AS n FROM engine_company_assessments")["n"] == 2
    with pytest.raises(ValueError):
        import_csv(db, cid, "name,email\nX,x@y.example\n")


# ================================================================ provider adapters on MockTransport (AT-68, AT-69, AT-70)
def apify_run(status, charged=None):
    return {"data": {"id": "run1", "status": status, "defaultDatasetId": "ds1", "chargedEventCounts": charged or {},
                     "usageTotalUsd": 0, "pricingInfo": {"pricingPerEvent": {"actorChargeEvents": {
                         "actor-start": {"eventPriceUsd": 0.00005}, "place-scraped": {"eventPriceUsd": 0.004},
                         "details-scraped": {"eventPriceUsd": 0.002}}}}}}


def test_at68_apify_waits_for_a_terminal_status_and_prices_from_charged_events():
    seen: list[str] = []
    polls = iter([apify_run("RUNNING"), apify_run("SUCCEEDED", {"actor-start": 1, "place-scraped": 2, "details-scraped": 2})])
    item = {"placeId": "p1", "title": "Synthetic Co", "categories": ["Cargo agent"], "countryCode": "AE"}

    def handler(req: httpx.Request):
        seen.append(f"{req.method} {req.url.path}")
        assert "token" not in str(req.url) and req.headers["authorization"] == "Bearer fixture-token"
        if req.method == "POST":
            body = json.loads(req.content)
            assert body["scrapeReviewsPersonalData"] is False and body["maximumLeadsEnrichmentRecords"] == 0
            return httpx.Response(201, json=apify_run("READY"))
        if req.url.path.endswith("/actor-runs/run1"):
            return httpx.Response(200, json=next(polls))
        return httpx.Response(200, json=[item])

    places = ApifyPlaces(ApifyClient("fixture-token", transport=httpx.MockTransport(handler), sleep=lambda s: None))
    out = places.search(PlacesSearch(term="cargo agent", city="Dubai", country="AE", max_places=2))
    assert seen == ["POST /v2/acts/compass~crawler-google-places/runs", "GET /v2/actor-runs/run1", "GET /v2/actor-runs/run1",
                    "GET /v2/datasets/ds1/items"]
    assert out.cost_usd == Decimal("0.012050") and out.value.places[0].place_id == "p1"


def test_at69_paid_maps_addons_are_refused_before_the_run():
    ok = maps_input(search=PlacesSearch(term="x y", city="Dubai", country="AE", max_places=1))
    for change in ({"maximumLeadsEnrichmentRecords": 5}, {"verifyLeadsEnrichmentEmails": True},
                   {"scrapeSocialMediaProfiles": {"facebooks": True}}, {"scrapeReviewsPersonalData": True}):
        with pytest.raises(ValueError):
            check_maps_input({**ok, **change})


def test_at70_indeed_maps_gb_to_uk_and_skips_unsupported_countries():
    bodies: list[dict] = []

    def handler(req: httpx.Request):
        if req.method == "POST":
            bodies.append(json.loads(req.content))
            return httpx.Response(201, json={"data": {"id": "r", "status": "SUCCEEDED", "defaultDatasetId": "d", "usageTotalUsd": 0.0011}})
        return httpx.Response(200, json=[])

    jobs = ApifyJobs(ApifyClient("t", transport=httpx.MockTransport(handler), sleep=lambda s: None))
    out = jobs.by_company(JobsRequest(company_name="Synthetic Accountants", country="GB", city="London"))
    assert bodies[0]["country"] == "uk" and bodies[0]["location"] == "London" and out.value.supported
    none = jobs.by_company(JobsRequest(company_name="Synthetic Co", country="ZZ"))
    assert none.value.supported is False and none.cost_usd == 0 and len(bodies) == 1


def test_dataforseo_google_request_has_location_and_drops_reviewer_names():
    calls: list[tuple[str, dict | None]] = []
    gets = iter([{"tasks": [{"status_code": 40602, "cost": 0}]},
                 {"tasks": [{"status_code": 20000, "cost": 0, "result": [{"reviews_count": 12, "rating": {"value": 3.9}, "items": [
                     {"review_text": "Synthetic: no answer", "rating": {"value": 1}, "timestamp": "2026-11-02 10:00:00 +00:00",
                      "profile_name": "Jane Reviewer"}]}]}]}])

    def handler(req: httpx.Request):
        assert req.headers["authorization"].startswith("Basic ")
        if req.method == "POST":
            calls.append((req.url.path, json.loads(req.content)[0]))
            return httpx.Response(200, json={"tasks": [{"id": "t1", "status_code": 20100, "cost": 0.00075}]})
        calls.append((req.url.path, None))
        return httpx.Response(200, json=next(gets))

    p = DataForSEOReviews("login", "pw", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    out = p.fetch(ReviewsRequest(source="google_lowest", place_id="p1", latitude=25.1, longitude=55.2, limit=10))
    assert calls[0][1]["location_coordinate"] == "25.1000000,55.2000000,200" and calls[0][1]["sort_by"] == "lowest_rating"
    assert out.cost_usd == Decimal("0.00075") and out.value.reviews[0].rating == 1
    assert "Jane" not in json.dumps(out.value.to_json())
