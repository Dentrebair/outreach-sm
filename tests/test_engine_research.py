"""Phase 2 acceptance tests: research and opportunities (docs/acceptance-tests.md: AT-12 to AT-21, AT-61, AT-63, AT-64).

Companies, evidence and provider answers are synthetic fixtures labelled `is_mock` / "(FIXTURE)". The model is a
ScriptedGateway whose answers cite the source labels the engine actually assigned. No external service is called.
"""
from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal

import pytest
from pydantic import ValidationError

from dentrebair.agents.llm import ScriptedGateway
from dentrebair.config import ROOT
from dentrebair.engine import evidence as ev
from dentrebair.engine.budget import Spend
from dentrebair.engine.enums import (Basis, Classification, CompanyState, GapSeverity, Lens, OpportunityCategory,
                                     OpportunityState, Stage)
from dentrebair.engine.opportunities import ResearchOutput, ResearchPlan, quote_found, similarity
from dentrebair.engine.providers.base import (JobPosting, Jobs, JobsRequest, Place, Review, ReviewBatch, ReviewsRequest,
                                              SearchHit, SearchPage, SearchRequest, StarCounts)
from dentrebair.engine.providers.mocks import FIXED_DAY, _Mock
from dentrebair.engine.registry import load_registry
from dentrebair.engine.repo import create_campaign
from dentrebair.engine.research import queue_research, research_task, suggested_lenses
from dentrebair.engine.runtime import build_engine
from dentrebair.engine.sourcing import ingest_place
from dentrebair.engine.states import transition_company
from dentrebair.engine.tasks import enqueue, run_one, start_campaign
from dentrebair.integrations.search.fetch import FetchedPage, FetchRefused

pytestmark = [pytest.mark.critical, pytest.mark.usefixtures("web_search_on")]   # these test the search code (D-074 turned it off by default)

TODAY = dt.date(2026, 12, 1)
HOMEPAGE = ("Synthetic Freight handles sea freight, air freight and customs clearance for importers in Dubai. "
            "Customers request quotes by email and our team prepares each quote manually. (FIXTURE)")
JOB_TEXT = "Synthetic: the coordinator tracks every shipment in spreadsheets and calls customers with status updates."
REVIEW_TEXT = "Synthetic: nobody told me where my shipment was for a week."
ARABIC = "نقدم خدمات التخليص الجمركي في دبي لجميع الشحنات"            # synthetic local-language excerpt (FIXTURE)


# ---------------------------------------------------------------- fixtures
def place(n=1, city="Dubai") -> Place:
    return Place(place_id=f"fixture-r-{n}", name=f"Synthetic Freight {n} LLC", categories=["Freight forwarding service"],
                 description="Synthetic forwarding company (FIXTURE)", address=f"{n} Example Street, {city}", city=city, country="AE",
                 latitude=25.2, longitude=55.3, phone="+971 4 555 0101", website=f"https://synthetic-freight-{n}.example",
                 maps_url=None, rating=4.0, review_count=20, stars=StarCounts(one=2, two=1, three=2, four=5, five=10),
                 newest_reviews=[Review(published_at=FIXED_DAY, rating=1, text=REVIEW_TEXT)], is_mock=True)


class FakeSearch(_Mock):
    name = "fake_search"
    counts_as_search = True
    unit_cost = Decimal("0.017")

    def __init__(self, hits=None):
        super().__init__()
        self.hits = hits or []

    def search(self, request: SearchRequest):
        self.behaviour.enter(self.name, "search", request)
        return self._priced(SearchPage(query=request.query, hits=list(self.hits), is_mock=True), self.unit_cost)


class FakeJobs(_Mock):
    name = "fake_jobs"
    unit_cost = Decimal("0.002")

    def by_company(self, request: JobsRequest):
        self.behaviour.enter(self.name, "by_company", request)
        job = JobPosting(title="Shipment Coordinator (FIXTURE)", employer=request.company_name, location="Dubai", country="AE",
                         posted_at=FIXED_DAY, url="https://jobs.example/fresh-1", description_excerpt=JOB_TEXT, is_mock=True)
        return self._priced(Jobs(jobs=[job], is_mock=True), self.unit_cost)


class FakeReviews(_Mock):
    name = "fake_reviews"
    unit_cost = Decimal("0.00075")

    def fetch(self, request: ReviewsRequest):
        self.behaviour.enter(self.name, "fetch", request)
        return self._priced(ReviewBatch(source=request.source, total=0, rating=None, reviews=[], is_mock=True), self.unit_cost)


class FakeFetcher:
    def __init__(self, pages=None):
        self.pages, self.calls = pages or {}, []

    def fetch(self, url):
        self.calls.append(url)
        if url not in self.pages:
            raise FetchRefused("ERROR", "unreachable (fixture)")
        return FetchedPage(url, url, "Home", self.pages[url], None, "FIXTURE")


def sources_by_type(user: str) -> dict[str, list[str]]:
    line = next(l for l in user.splitlines() if l.startswith("Company sources: "))
    out: dict[str, list[str]] = {}
    for label, kind in re.findall(r"(E\d+) (\w+) ", line + " "):
        out.setdefault(kind, []).append(label)
    return out


def ref(label, quote, relation="supports"):
    return {"source": label, "quote": quote, "relation": relation}


def claim(key, refs, *, text="Synthetic claim about the company", lens="work", cls="verified_fact"):
    return {"key": key, "text": text, "lens": lens, "classification": cls, "evidence": refs}


def dims(**scores):
    """scores: name=(score, [claim keys])"""
    names = ("evidence_quality", "commercial_value", "awareness_intent", "technical_feasibility", "urgency", "trust_potential",
             "delivery_economics", "reusable_potential")
    return [f"{n}: {scores[n][0] if scores[n][0] is not None else 'null'} | {', '.join(scores[n][1])} | synthetic"
            for n in names if n in scores]                     # the compact string form the research model returns


def opp(key, current, *, d=None, title="Quote preparation is manual", category="capacity_expansion",
        process="preparing freight quotes for customers", constraint="quotes are assembled manually from emails",
        desired="customers get quotes the same day", gaps=None):
    return {"key": key, "title": title, "category": category, "outcomes": ["capacity_expansion"], "process": process,
            "constraint": constraint,
            "current_state": "Quotes are prepared by hand.", "current_state_claims": current, "desired_state": desired,
            "gap": "turnaround", "awareness": None, "value_hypothesis": "faster quotes win more shipments",
            "alternative_explanations": [], "existing_solutions": [], "non_ai_alternatives": ["a rate card"],
            "archetypes": ["quotation_intensive", "not_an_archetype"], "dimensions": d or dims(evidence_quality=(7, current)),
            "gaps": gaps or [{"item": "quote volume per week", "severity": "private", "reason": "only the company knows"}]}


def answer(claims, opps=(), nothing=None):
    return {"claims": claims, "opportunities": list(opps), "nothing_solid": nothing}


PLAN_ENOUGH = {"priority_lenses": ["work", "customers", "decisions"], "evidence_sufficient": True,
               "reason": "the homepage and reviews show how quotes and updates work", "queries": []}


def plan_search(n=1, site_only=False):
    return {"priority_lenses": ["work", "customers"], "evidence_sufficient": False, "reason": "quoting process unknown",
            "queries": [{"lens": "customers", "question": "how are quotes requested", "query": f"freight quote request {i}",
                         "site_only": site_only} for i in range(n)]}


def default_research(user):
    by = sources_by_type(user)
    home = by["homepage"][0]
    return answer([claim("C1", [ref(home, "our team prepares each quote manually")])],
                  [opp("O1", ["C1"], d=dims(evidence_quality=(8, ["C1"]), commercial_value=(7, ["C1"])))])


@pytest.fixture
def make(db):
    def _make(*, plan=PLAN_ENOUGH, research=default_research, search=None, jobs=None, reviews=None, fetcher=None,
              homepage=True, screen_score=Decimal("65.0")):
        llm = ScriptedGateway({"engine_research_plan": plan, "engine_research": research})
        rt = build_engine(db, llm=llm, places=[], jobs=[jobs] if jobs else [], reviews=[reviews] if reviews else [],
                          search=[search] if search else [], fetcher=fetcher or FakeFetcher(), today=lambda: TODAY)
        cid = create_campaign(db, "Phase 2 test (FIXTURE)", rt.cfg, actor="test")
        start_campaign(db, cid, "test")
        co, outcome = ingest_place(db, cid, place(), country="AE", search_term="freight forwarder", discovery_mode="maps",
                                   task_id=None, registry=load_registry())
        assert outcome == "created"
        with db.tx() as c:
            if homepage:
                ev.store(c, co, None, [ev.EvidenceIn(source_type="homepage", url="https://synthetic-freight-1.example",
                                                     retrieval_status="fetched", excerpt=HOMEPAGE, is_mock=True)])
            ev.store(c, co, None, [ev.EvidenceIn(source_type="job_posting", url="https://jobs.example/old-1", publisher="Indeed",
                                                 published_at=FIXED_DAY, retrieval_status="api", excerpt=JOB_TEXT, is_mock=True)])
            c.execute("INSERT INTO engine_company_assessments(company_id, campaign_id, version, dimensions, score, coverage, route) "
                      "VALUES (%s,%s,1,'{}',%s,0.727,'research')", (co, cid, screen_score))
            transition_company(c, co, CompanyState.SCREENED, actor="test")
        return rt, cid, co, llm
    return _make


def run(db, rt, cid, co):
    enqueue(db, research_task(cid, co))
    out = run_one(db, rt.gateway, rt.handlers, owner="test-worker", lease_seconds=600)
    t = db.one("SELECT * FROM engine_research_tasks WHERE id=%s", (out[0],))
    assert t["status"] == "completed", (t["status"], t["last_error"])
    return t


def company(db, co):
    return db.one("SELECT * FROM engine_companies WHERE id=%s", (co,))


def claims(db, co):
    return db.all("SELECT * FROM engine_claims WHERE company_id=%s ORDER BY created_at, id", (co,))


def opps(db, co):
    return db.all("SELECT * FROM engine_opportunities WHERE company_id=%s ORDER BY score DESC NULLS LAST", (co,))


def research_row(db, co):
    return db.one("SELECT * FROM engine_company_research WHERE company_id=%s ORDER BY version DESC LIMIT 1", (co,))


# ================================================================ schema
def test_sql_check_lists_match_enums():
    sql = (ROOT / "migrations" / "014_engine_research.sql").read_text()

    def values(after: str) -> set[str]:
        block = sql[sql.index(after):]
        return set(re.findall(r"'([a-z_]+)'", block[: block.index(")")]))

    assert values("lens               text NOT NULL CHECK (lens IN") == {l.value for l in Lens}
    assert values("classification     text NOT NULL CHECK (classification IN") == {c.value for c in Classification}
    assert values("basis              text NOT NULL CHECK (basis IN") == {b.value for b in Basis}
    assert values("category                 text NOT NULL CHECK (category IN (") == {c.value for c in OpportunityCategory}
    assert values("state                    text NOT NULL DEFAULT 'candidate' CHECK (state IN") == {s.value for s in OpportunityState}
    assert values("severity        text NOT NULL CHECK (severity IN") == {s.value for s in GapSeverity}


def test_research_schemas_are_strict():
    with pytest.raises(ValidationError):
        ResearchPlan.parse_json({**plan_search(3)})                                         # at most 2 searches
    with pytest.raises(ValidationError):
        ResearchOutput.parse_json({**answer([]), "company_score": 90})                       # unknown field
    with pytest.raises(ValidationError):
        ResearchOutput.parse_json(answer([claim("C1", [ref("E1", "abc")], cls="unknown")]))  # unknown is not a claim type


def test_lenses_start_from_archetypes():
    reg = load_registry()
    lenses = suggested_lenses(["coordination_intensive", "document_intensive", "quotation_intensive"], reg)
    # work, decisions and exceptions each appear in two archetypes (ties keep first-seen order); then information
    assert lenses == [Lens.WORK, Lens.DECISIONS, Lens.EXCEPTIONS, Lens.INFORMATION]


# ================================================================ happy path, reuse and searches (AT-12, AT-13)
def test_research_records_claims_and_opportunities_and_marks_company_researched(db, make):
    rt, cid, co, _ = make()
    run(db, rt, cid, co)
    assert company(db, co)["state"] == "researched"
    [c] = claims(db, co)
    assert (c["classification"], c["basis"], c["outreach_eligible"]) == ("verified_fact", "company_statement", True)
    [o] = opps(db, co)
    assert o["state"] == "candidate" and o["archetypes"] == ["quotation_intensive"]        # unknown archetype dropped
    gap = db.one("SELECT * FROM engine_intelligence_gaps WHERE opportunity_id=%s", (o["id"],))
    assert gap["severity"] == "private"
    link = db.one("SELECT * FROM engine_claim_evidence WHERE claim_id=%s", (c["id"],))
    assert link["quote"] == "our team prepares each quote manually"


def test_at12_at13_fresh_evidence_is_reused_and_no_search_when_sufficient(db, make):
    search, jobs, reviews, fetcher = FakeSearch(), FakeJobs(), FakeReviews(), FakeFetcher()
    plan = {**PLAN_ENOUGH, "queries": plan_search(2)["queries"]}       # queries listed, but evidence declared sufficient
    rt, cid, co, _ = make(plan=plan, search=search, jobs=jobs, reviews=reviews, fetcher=fetcher)
    run(db, rt, cid, co)
    assert search.behaviour.calls == [] and jobs.behaviour.calls == [] and reviews.behaviour.calls == [] and fetcher.calls == []
    assert research_row(db, co)["queries"] == []


def test_searches_stay_within_the_research_ceiling(db, make):
    search = FakeSearch()
    rt, cid, co, _ = make(plan=plan_search(2), search=search)
    # the screening follow-up already used one research search for this company
    r = rt.budget.reserve(Spend(cid, Stage.RESEARCH, co, None), Decimal("0.017"), 1)
    rt.budget.settle(r, Decimal("0.017"))
    run(db, rt, cid, co)
    assert len(search.behaviour.calls) == 1
    assert any("skipped" in n for n in research_row(db, co)["notes"])
    assert search.behaviour.calls[0][1].query.startswith('"Synthetic Freight 1 LLC"')          # queries name the company


def test_site_only_search_is_limited_to_the_company_domain(db, make):
    search = FakeSearch()
    rt, cid, co, _ = make(plan=plan_search(1, site_only=True), search=search)
    run(db, rt, cid, co)
    assert search.behaviour.calls[0][1].include_domains == ["synthetic-freight-1.example"]


# ================================================================ grounding and URL merging (AT-61, AT-63)
def test_at61_results_about_a_same_name_company_elsewhere_are_not_stored(db, make):
    hits = [SearchHit(url="https://news.example/a", title="Synthetic Freight 1 LLC opens a second Dubai warehouse",
                      snippet="The Dubai forwarder expands (FIXTURE).", published_at=FIXED_DAY),
            SearchHit(url="https://news.example/b", title="Synthetic Freight 1 LLC, Houston, Texas", snippet="Trucking firm (FIXTURE).",
                      published_at=FIXED_DAY),
            SearchHit(url="https://synthetic-freight-1.example/services", title="Services", snippet="Customs clearance (FIXTURE).",
                      published_at=None)]
    rt, cid, co, _ = make(plan=plan_search(1), search=FakeSearch(hits))
    run(db, rt, cid, co)
    urls = {r["url"] for r in db.all("SELECT url FROM engine_evidence WHERE company_id=%s AND source_type='search_result'", (co,))}
    assert urls == {"https://news.example/a", "https://synthetic-freight-1.example/services"}
    assert research_row(db, co)["queries"][0]["tied_to_company"] == 2


def test_at63_same_page_under_different_urls_is_stored_once_richest_copy_kept(db, make):
    hits = [SearchHit(url="https://synthetic-freight-1.example/services/?utm_source=x", title="Services", snippet="Short (FIXTURE).",
                      published_at=None),
            SearchHit(url="http://www.synthetic-freight-1.example/services#top", title="Services",
                      snippet="A longer snippet listing sea freight, air freight and customs clearance (FIXTURE).", published_at=None),
            SearchHit(url="https://www.synthetic-freight-1.example/", title="Home", snippet="Snippet of the homepage (FIXTURE).",
                      published_at=None)]
    rt, cid, co, _ = make(plan=plan_search(1), search=FakeSearch(hits))
    run(db, rt, cid, co)
    rows = db.all("SELECT * FROM engine_evidence WHERE company_id=%s AND url_key IS NOT NULL", (co,))
    by_key = {r["url_key"]: r for r in rows}
    assert len(rows) == 2 == len(by_key)
    assert "longer snippet" in by_key["synthetic-freight-1.example/services"]["excerpt"]
    home = by_key["synthetic-freight-1.example"]
    assert home["source_type"] == "homepage" and home["retrieval_status"] == "fetched"    # fetched beats a snippet


def test_url_key_normalisation():
    assert ev.url_key("https://WWW.A.example/x/?utm_medium=e&b=2&a=1#f") == ev.url_key("http://a.example/x?a=1&b=2") == "a.example/x?a=1&b=2"
    assert ev.url_key("https://a.example/") == "a.example"


# ================================================================ claim classification (AT-14, AT-15, AT-16, AT-21)
def test_at14_industry_assumption_is_a_hypothesis_and_never_outreach(db, make):
    def research(user):
        return answer([claim("C1", [ref("R1", "Industry assumption about")], text="They re-key documents by hand")],
                      [opp("O1", ["C1"])])
    rt, cid, co, _ = make(research=research)
    run(db, rt, cid, co)
    [c] = claims(db, co)
    assert (c["classification"], c["basis"], c["outreach_eligible"]) == ("hypothesis", "industry_assumption", False)
    assert opps(db, co) == []                                                  # an opportunity cannot rest on it
    assert company(db, co)["state"] == "monitor"


def test_at15_hiring_post_is_advertised_hiring_not_proof_of_inefficiency(db, make):
    def research(user):
        job = sources_by_type(user)["job_posting"][0]
        return answer([claim("C1", [ref(job, "tracks every shipment in spreadsheets")], text="Manual tracking is inefficient")])
    rt, cid, co, _ = make(research=research)
    run(db, rt, cid, co)
    [c] = claims(db, co)
    assert c["basis"] == "advertised_hiring" and c["classification"] == "reported_claim"


def test_at16_contradiction_is_recorded_and_claim_not_verified(db, make):
    def research(user):
        by = sources_by_type(user)
        return answer([claim("C1", [ref(by["homepage"][0], "sea freight, air freight and customs clearance"),
                                    ref(by["maps_review"][0], "nobody told me where my shipment was", "contradicts")],
                             text="Shipments are handled end to end with updates")])
    rt, cid, co, _ = make(research=research)
    run(db, rt, cid, co)
    [c] = claims(db, co)
    assert c["contradicted"] is True and c["classification"] != "verified_fact" and c["outreach_eligible"] is False
    rels = {r["relation"] for r in db.all("SELECT relation FROM engine_claim_evidence WHERE claim_id=%s", (c["id"],))}
    assert rels == {"supports", "contradicts"}


def test_at21_local_language_quotes_are_verified_in_the_original(db, make):
    hit = SearchHit(url="https://synthetic-freight-1.example/ar", title="Synthetic Freight 1 LLC", snippet=ARABIC, published_at=None)

    def research(user):
        s = sources_by_type(user)["search_result"][0]
        return answer([claim("C1", [ref(s, "خدمات التخليص الجمركي في دبي")], text="Offers customs clearance in Dubai"),
                       claim("C2", [ref(s, "We provide customs clearance in Dubai")], text="Translated quote")])
    rt, cid, co, _ = make(plan=plan_search(1), research=research, search=FakeSearch([hit]))
    run(db, rt, cid, co)
    assert [c["text"] for c in claims(db, co)] == ["Offers customs clearance in Dubai"]
    assert any("C2: quote not found" in n for n in research_row(db, co)["notes"])
    assert quote_found("التخليص  الجمركي", ARABIC)                                          # whitespace-insensitive


def test_invented_quote_or_label_drops_the_claim(db, make):
    def research(user):
        home = sources_by_type(user)["homepage"][0]
        return answer([claim("C1", [ref(home, "we process 500 shipments a day")]), claim("C2", [ref("E99", "anything at all")])])
    rt, cid, co, _ = make(research=research)
    run(db, rt, cid, co)
    assert claims(db, co) == []


# ================================================================ opportunities (AT-17, AT-18, AT-19, AT-64)
def test_at17_high_company_score_with_no_credible_opportunity_gives_zero(db, make):
    nothing = {"closest_signal": "one late-update review", "reason": "a single review is not a process problem"}
    rt, cid, co, _ = make(research=lambda u: answer([], [], nothing), screen_score=Decimal("90.0"))
    run(db, rt, cid, co)
    assert opps(db, co) == []
    assert research_row(db, co)["nothing_solid"] == nothing
    c = company(db, co)
    assert (c["state"], c["termination_reason"]) == ("monitor", "insufficient_evidence") and c["review_on"] is not None


def test_at18_opportunity_scored_on_its_own(db, make):
    def research(user):
        home = sources_by_type(user)["homepage"][0]
        return answer([claim("C1", [ref(home, "our team prepares each quote manually")])],
                      [opp("O1", ["C1"], d=dims(evidence_quality=(8, ["C1"]), commercial_value=(8, ["C1"]),
                                                technical_feasibility=(7, ["C1"])))])
    rt, cid, co, _ = make(research=research, screen_score=Decimal("65.0"))
    run(db, rt, cid, co)
    [o] = opps(db, co)
    assert o["score"] == Decimal("77.3") and o["coverage"] == Decimal("0.550") and o["enrichment_eligible"] is True


def test_opportunity_dimension_without_surviving_claim_is_unknown(db, make):
    def research(user):
        home = sources_by_type(user)["homepage"][0]
        return answer([claim("C1", [ref(home, "our team prepares each quote manually")])],
                      [opp("O1", ["C1"], d=dims(evidence_quality=(9, ["C1"]), commercial_value=(10, []), urgency=(10, ["C7"])))])
    rt, cid, co, _ = make(research=research)
    run(db, rt, cid, co)
    [o] = opps(db, co)
    assert o["dimensions"]["commercial_value"]["score"] is None and o["dimensions"]["urgency"]["score"] is None
    assert o["enrichment_eligible"] is False                                   # commercial value is required


def test_at19_same_process_constraint_and_outcome_are_merged(db, make):
    def research(user):
        home = sources_by_type(user)["homepage"][0]
        c = [claim("C1", [ref(home, "our team prepares each quote manually")]),
             claim("C2", [ref(home, "Customers request quotes by email")], lens="customers")]
        return answer(c, [opp("O1", ["C1"], title="Manual quoting"),
                          opp("O2", ["C2"], title="Slow email quotes", process="preparing freight quotes for customers by email",
                              constraint="quotes are assembled manually from customer emails"),
                          opp("O3", ["C2"], title="Shipment updates", category="customer_experience",
                              process="telling customers where shipments are", constraint="no tracking portal",
                              desired="customers see status themselves")])
    rt, cid, co, _ = make(research=research)
    run(db, rt, cid, co)
    rows = opps(db, co)
    assert len(rows) == 2
    merged = next(o for o in rows if o["title"] == "Manual quoting")
    assert merged["merged_from"] == ["O2: Slow email quotes"]
    roles = db.all("SELECT c.text FROM engine_opportunity_claims oc JOIN engine_claims c ON c.id=oc.claim_id WHERE oc.opportunity_id=%s",
                   (merged["id"],))
    assert len(roles) == 2
    assert similarity("preparing freight quotes", "telling customers where shipments are") < 0.5


def test_at64_thin_evidence_gives_nothing_solid_not_an_invented_opportunity(db, make):
    def research(user):            # the model proposes an opportunity resting only on an industry assumption
        return answer([claim("C1", [ref("R1", "Typical workflows")], cls="hypothesis")], [opp("O1", ["C1"])])
    rt, cid, co, _ = make(research=research, homepage=False)
    run(db, rt, cid, co)
    assert opps(db, co) == []
    ns = research_row(db, co)["nothing_solid"]
    assert ns["reason"] == "every proposed opportunity lacked company evidence"
    assert any("O1" in n and "no company evidence" in n for n in research_row(db, co)["notes"])


# ================================================================ freshness (AT-20)
def test_at20_stale_job_postings_are_revalidated_and_history_kept(db, make):
    jobs = FakeJobs()
    rt, cid, co, _ = make(jobs=jobs)
    db.run("UPDATE engine_evidence SET fresh_until=%s, retrieved_at=now() - interval '20 days' WHERE company_id=%s "
           "AND source_type='job_posting'", (TODAY - dt.timedelta(days=1), co))
    run(db, rt, cid, co)
    assert len(jobs.behaviour.calls) == 1
    rows = db.all("SELECT url, superseded_at FROM engine_evidence WHERE company_id=%s AND source_type='job_posting'", (co,))
    assert {r["url"]: r["superseded_at"] is not None for r in rows} == {"https://jobs.example/old-1": True,
                                                                         "https://jobs.example/fresh-1": False}


def test_at20_stale_evidence_that_cannot_be_revalidated_is_not_used(db, make):
    seen = {}

    def research(user):
        seen["types"] = sources_by_type(user)
        return default_research(user) if "homepage" in seen["types"] else answer([])
    rt, cid, co, _ = make(research=research, fetcher=FakeFetcher({}))           # refetching the homepage fails
    db.run("UPDATE engine_evidence SET fresh_until=%s WHERE company_id=%s AND source_type='homepage'",
           (TODAY - dt.timedelta(days=1), co))
    run(db, rt, cid, co)
    assert "homepage" not in seen["types"]
    assert db.one("SELECT superseded_at FROM engine_evidence WHERE company_id=%s AND source_type='homepage'", (co,))["superseded_at"] is None
    assert any("could not revalidate homepage" in n for n in research_row(db, co)["notes"])


# ================================================================ pipeline
def test_screening_queues_research_for_companies_routed_to_research(db):
    def screen(user):
        line = next(l for l in user.splitlines() if l.startswith("Sources: "))
        listing = re.search(r"(E\d+) maps_listing", line).group(1)
        d = lambda s: {"score": s, "rationale": "synthetic", "evidence": [listing]}     # noqa: E731
        return {"commercial_viability": d(7), "operational_complexity": d(7), "momentum": {"score": None, "rationale": "", "evidence": []},
                "promising_signal": None, "promising_signal_evidence": [], "targeted_query": None}

    def research(user):
        listing = sources_by_type(user)["maps_listing"][0]
        return answer([claim("C1", [ref(listing, "Freight forwarding service")], text="Lists freight forwarding as its category")],
                      [opp("O1", ["C1"])])
    from tests.test_engine_screening import FakePlaces
    llm = ScriptedGateway({"engine_screening": screen, "engine_research_plan": PLAN_ENOUGH, "engine_research": research})
    rt = build_engine(db, llm=llm, places=[FakePlaces([place(7)])], jobs=[], reviews=[], search=[], fetcher=FakeFetcher(),
                      today=lambda: TODAY)
    cid = create_campaign(db, "Phase 2 pipeline (FIXTURE)", rt.cfg, actor="test")
    start_campaign(db, cid, "test")
    from dentrebair.engine.sourcing import maps_search_task
    enqueue(db, maps_search_task(cid, term="freight forwarder", city="Dubai", country="AE", max_places=1))
    kinds = []
    while (out := run_one(db, rt.gateway, rt.handlers, owner="w")) is not None:
        kinds.append((db.one("SELECT kind FROM engine_research_tasks WHERE id=%s", (out[0],))["kind"], out[1].value))
    assert kinds == [("source_maps", "completed"), ("screen", "completed"), ("research", "completed")]
    co = db.one("SELECT * FROM engine_companies WHERE place_id='fixture-r-7'")
    assert co["state"] == "researched"
    spent = rt.budget.spent(cid, company_id=str(co["id"]), stage=Stage.RESEARCH)
    assert spent == 0                                                            # scripted model, no searches: nothing paid


def test_failed_research_is_retried_only_on_request(db, make):
    rt, cid, co, _ = make()
    assert queue_research(db, cid) == {"screened": 1, "queued": 1, "retried": 0}
    db.run("UPDATE engine_research_tasks SET status='failed', termination_reason='invalid_model_output' WHERE company_id=%s", (co,))
    assert queue_research(db, cid) == {"screened": 1, "queued": 0, "retried": 0}
    assert queue_research(db, cid, retry_failed=True) == {"screened": 1, "queued": 0, "retried": 1}
    assert queue_research(db, cid, retry_failed=True)["retried"] == 0          # the new task is queued, not failed
    rows = db.all("SELECT status, idempotency_key FROM engine_research_tasks WHERE company_id=%s ORDER BY created_at", (co,))
    assert [r["status"] for r in rows] == ["failed", "queued"] and rows[1]["idempotency_key"].endswith(":retry-1")
    out = run_one(db, rt.gateway, rt.handlers, owner="w", lease_seconds=600)
    assert db.one("SELECT status FROM engine_research_tasks WHERE id=%s", (out[0],))["status"] == "completed"
    assert company(db, co)["state"] == "researched"
