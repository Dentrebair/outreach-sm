"""Phase 3 acceptance tests: optional playbook (docs/acceptance-tests.md AT-22 to AT-30, AT-54, AT-59, AT-60; D-048).

The model is scripted and every provider is a mock labelled FIXTURE; nothing external is called.
"""
from __future__ import annotations

import re
from decimal import Decimal

import pytest
from pydantic import ValidationError

from dentrebair.agents.prompts import load_file_prompt
from dentrebair.config import ROOT
from dentrebair.engine.budget import BudgetRefused, Spend
from dentrebair.engine.config import EngineConfig, PlaybookConfig
from dentrebair.engine.enums import BudgetLevel, GapKind, PlaybookId, Stage
from dentrebair.engine.playbooks import PlaybookOutput, load_playbooks, mark_exception, official_source, prompt_sha, route
from dentrebair.engine.providers.base import SearchHit
from dentrebair.engine.providers.mocks import FIXED_DAY
from dentrebair.engine.tasks import TaskSpec, enqueue, run_one
from tests.test_engine_research import (FakeSearch, answer, claim, dims, make, opp, ref, run,  # noqa: F401  (make is a fixture)
                                        sources_by_type)

pytestmark = [pytest.mark.critical, pytest.mark.usefixtures("web_search_on")]   # these test the search code (D-074 turned it off by default)

QUOTE = "our team prepares each quote manually"
ELIGIBLE = dict(evidence_quality=(8, ["C1"]), commercial_value=(7, ["C1"]))          # 75: enrichment eligible
BELOW = dict(evidence_quality=(5, ["C1"]), commercial_value=(4, ["C1"]))             # 45: below the threshold


PROCESSES = ["preparing freight quotes", "invoicing shipments", "tracking customs documents"]
CONSTRAINTS = ["rates are typed from emails", "invoices wait for proof of delivery", "papers are checked by hand"]


def gap(item, severity, kind, query=None):
    return {"item": item, "severity": severity, "reason": "synthetic", "kind": kind, "query": query}


def research_with(*opps_spec, recommended=None):
    """opps_spec: (scores, gaps) per opportunity, in order O1, O2, ..."""
    def fn(user):
        home = sources_by_type(user)["homepage"][0]
        out = []
        for i, (scores, gaps) in enumerate(opps_spec, 1):
            o = opp(f"O{i}", ["C1"], d=dims(**scores), gaps=gaps, title=f"Opportunity {i}",
                    process=PROCESSES[i - 1], constraint=CONSTRAINTS[i - 1],
                    category=["capacity_expansion", "revenue_recovery", "risk_reduction"][i - 1])
            if recommended:
                o["recommended_playbook"] = recommended
            out.append(o)
        return answer([claim("C1", [ref(home, QUOTE)])], out)
    return fn


def ids(user):
    pb = re.search(r"^playbook_id: (\S+)$", user, re.M).group(1)
    oid = re.search(r"^opportunity_id: (\S+)$", user, re.M).group(1)
    return pb, oid


def finding(key, label, quote, gaps=("G1",), cls="inference"):
    return {**claim(key, [ref(label, quote)], cls=cls, text="Synthetic finding about the company"), "gaps": list(gaps),
            "confidence": "medium", "reasoning": "synthetic"}


def pb_answer(*, findings=None, resolved=("G1",), private=False, echo=None, unrelated=()):
    """A playbook output built from the request, citing the homepage unless told otherwise."""
    def fn(user):
        pb, oid = ids(user)
        if echo:
            pb, oid = echo(pb, oid)
        home = sources_by_type(user)["homepage"][0]
        return {"playbook_id": pb, "opportunity_id": oid, "research_question": "synthetic question",
                "findings": findings(user) if findings else [finding("C1", home, QUOTE)],
                "alternative_explanations": [], "assumptions": ["synthetic assumption"], "resolved_gaps": list(resolved),
                "remaining_gaps": [], "needs_private_info": private, "private_info": "internal volumes" if private else None,
                "recommended_next_actions": [], "unrelated_signals": list(unrelated)}
    return fn


@pytest.fixture
def pipeline(db, make):
    def _go(*opps_spec, playbook=None, search=None, recommended=None, before_research=None):
        rt, cid, co, llm = make(research=research_with(*opps_spec, recommended=recommended), search=search)
        llm.responses["engine_playbook"] = playbook or pb_answer()
        if before_research:
            before_research(rt, cid, co)
        t = run(db, rt, cid, co)
        return rt, cid, co, llm, t
    return _go


def work(db, rt, kinds=None):
    handlers = {k: h for k, h in rt.handlers.items() if kinds is None or k in kinds}
    out = run_one(db, rt.gateway, handlers, owner="test-worker", lease_seconds=600)
    return db.one("SELECT * FROM engine_research_tasks WHERE id=%s", (out[0],)) if out else None


def playbook_tasks(db, co):
    return db.all("SELECT * FROM engine_research_tasks WHERE company_id=%s AND stage='playbook' ORDER BY created_at", (co,))


def runs(db, co):
    return db.all("SELECT * FROM engine_playbook_runs WHERE company_id=%s ORDER BY created_at", (co,))


def gaps_of(db, co):
    return db.all("SELECT g.* FROM engine_intelligence_gaps g JOIN engine_opportunities o ON o.id=g.opportunity_id "
                  "WHERE o.company_id=%s ORDER BY g.seq", (co,))


def opportunity(db, co, title):
    return db.one("SELECT * FROM engine_opportunities WHERE company_id=%s AND title=%s", (co, title))


# ================================================================ schema and configuration
def test_sql_check_lists_match_enums():
    sql = (ROOT / "migrations" / "019_engine_intelligence.sql").read_text()      # D-054 replaced 015's list
    block = sql[sql.index("engine_intelligence_gaps_kind_check CHECK"):]
    assert set(re.findall(r"'([a-z_]+)'", block[: block.index(");")])) == {k.value for k in GapKind}


def test_routing_table_is_config_and_validated():
    cfg = EngineConfig.load()
    assert {k.value: v.value for k, v in cfg.playbooks.routing.items()} == {
        "problem_awareness": "PB-01", "recent_change": "PB-02", "deadline": "PB-06", "root_cause": "PB-03",
        "proof_of_capability": "PB-04", "revenue_impact": "PB-05", "economic_justification": "PB-07",
        "economic_bottleneck": "PB-08", "existing_expenditure": "PB-09", "underutilized_resources": "PB-10",
        "purchasing_window": "PB-11"}                                                     # D-054
    data = cfg.playbooks.to_json()
    with pytest.raises(ValidationError):                                   # only PB-01, PB-02, PB-06, PB-11 may search
        PlaybookConfig.parse_json({**data, "searching": ["PB-01", "PB-03"]})
    with pytest.raises(ValidationError):                                   # unknown gap kind
        PlaybookConfig.parse_json({**data, "routing": {**data["routing"], "gossip": "PB-01"}})
    with pytest.raises(ValidationError):                                   # order must list every playbook once
        PlaybookConfig.parse_json({**data, "order": ["PB-01", "PB-02"]})


def test_playbook_output_is_strict():
    with pytest.raises(ValidationError):
        PlaybookOutput.parse_json({"playbook_id": "PB-03", "opportunity_id": "x", "research_question": "q", "needs_private_info": False,
                                   "findings": [], "activate": "PB-01"})


# ================================================================ AT-22 existing evidence
def test_at22_no_gap_left_means_zero_activations(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("nice-to-know detail", "optional", "root_cause")]))
    assert playbook_tasks(db, co) == [] and t["result"]["playbook"]["activated"] is None


def test_at22_gap_already_resolved_is_not_researched_again(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("why quotes are slow", "critical", "root_cause")]))
    [task] = playbook_tasks(db, co)
    db.run("UPDATE engine_intelligence_gaps SET status='resolved'")
    t2 = work(db, rt)
    assert (t2["status"], t2["termination_reason"]) == ("stopped_no_progress", "no_progress")
    assert [c for c in llm.calls if c["worker"] == "engine_playbook"] == [] and runs(db, co) == []
    rt.cfg.playbooks.max_activations = 2                                  # even with room for another activation
    assert route(db, rt.budget, rt.cfg, cid, co)["activated"] is None


# ================================================================ AT-23 most severe public gap
@pytest.mark.parametrize("gaps, expected", [
    ([gap("is the problem known", "material", "problem_awareness"), gap("root cause", "critical", "root_cause")], "PB-03"),
    ([gap("root cause", "critical", "root_cause"), gap("lost revenue", "critical", "revenue_impact"),
      gap("abandoned quotes", "critical", "revenue_impact")], "PB-05"),                     # more critical gaps
    ([gap("is the problem known", "critical", "problem_awareness"), gap("root cause", "critical", "root_cause")], "PB-03"),  # cheaper
    ([gap("economics", "critical", "economic_justification"), gap("root cause", "critical", "root_cause")], "PB-03"),       # order
    ([gap("current tools", "critical", "existing_solutions"), gap("is the problem known", "material", "problem_awareness")], "PB-01"),
])
def test_at23_most_severe_public_gap_chooses_the_playbook(db, pipeline, gaps, expected):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, gaps))
    [task] = playbook_tasks(db, co)
    assert task["scope"]["playbook_id"] == expected and t["result"]["playbook"]["activated"]["tier"] == "eligible"


# ================================================================ AT-24 nothing worth running
def test_at24_only_optional_or_private_gaps_run_nothing(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("detail", "optional", "root_cause"),
                                               gap("weekly quote volume", "private", "revenue_impact", "quote volume")]))
    assert playbook_tasks(db, co) == []


def test_at24_no_budget_left_runs_nothing(db, pipeline):
    def spend(rt, cid, co):                       # leave $0.01 before the reserve: below the $0.02 template estimate
        r = rt.budget.reserve(Spend(cid, Stage.RESEARCH, co), Decimal("0.19"))
        rt.budget.settle(r, Decimal("0.19"))
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]), before_research=spend)
    assert playbook_tasks(db, co) == []
    assert any("left before the reserve" in n for n in t["result"]["playbook"]["notes"])


# ================================================================ AT-25 analysis templates never search
@pytest.mark.parametrize("kind, pb", [("root_cause", "PB-03"), ("proof_of_capability", "PB-04"),
                                      ("revenue_impact", "PB-05"), ("economic_justification", "PB-07")])
def test_at25_templates_run_on_existing_evidence_with_zero_searches(db, pipeline, kind, pb):
    search = FakeSearch()
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("the gap", "critical", kind, query="freight quote software")]), search=search)
    done = work(db, rt)
    assert done["status"] == "completed", done["last_error"]
    [r] = runs(db, co)
    assert (r["playbook_id"], r["mode"], r["queries"]) == (pb, "template", [])
    assert search.behaviour.calls == [] and rt.budget.spent(cid, company_id=co, stage=Stage.PLAYBOOK, kind="searches") == 0


def test_searching_playbook_searches_within_its_limit_and_grounds_results(db, pipeline):
    hits = [SearchHit(url="https://news.example/quotes", title="Synthetic Freight 1 LLC customers complain about slow quotes",
                      snippet="Dubai importers say quotes take days (FIXTURE).", published_at=FIXED_DAY),
            SearchHit(url="https://elsewhere.example/x", title="Unrelated freight firm", snippet="Houston (FIXTURE).", published_at=None)]
    search = FakeSearch(hits)

    def findings(user):
        news = sources_by_type(user)["search_result"][0]
        return [finding("C1", news, "customers complain about slow quotes", cls="reported_claim")]
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("is the problem known", "critical", "problem_awareness", "slow quotes"),
                                               gap("do customers notice", "material", "problem_awareness", "quote complaints"),
                                               gap("third", "material", "problem_awareness", "third query")]),
                                   search=search, playbook=pb_answer(findings=findings))
    done = work(db, rt)
    assert done["status"] == "completed", done["last_error"]
    assert len(search.behaviour.calls) == 2                                        # max_searches, though three queries exist
    assert all(c[1].query.startswith('"Synthetic Freight 1 LLC"') for c in search.behaviour.calls)
    [r] = runs(db, co)
    assert r["mode"] == "search" and r["outcome"] == "partially_resolved"
    urls = {x["url"] for x in db.all("SELECT url FROM engine_evidence WHERE company_id=%s AND source_type='search_result'", (co,))}
    assert urls == {"https://news.example/quotes"}                                 # ungrounded result not stored (AT-61)
    [cl] = db.all("SELECT * FROM engine_claims WHERE playbook_run_id=%s", (r["id"],))
    assert (cl["classification"], cl["basis"]) == ("reported_claim", "third_party")


# ================================================================ AT-26 one activation per company
def test_at26_second_activation_is_refused_by_code(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]),
                                   (BELOW, [gap("economics", "critical", "economic_justification")]))
    assert len(playbook_tasks(db, co)) == 1
    other = opportunity(db, co, "Opportunity 2")
    decision = mark_exception(db, rt.budget, rt.cfg, str(other["id"]), "operator wants this too", actor="test")
    assert "pilot limit" in decision["refused"] and len(playbook_tasks(db, co)) == 1
    assert route(db, rt.budget, rt.cfg, cid, co)["refused"]


# ================================================================ AT-27 the model recommends, code decides
def test_at27_model_recommendation_is_stored_but_never_activates(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]), recommended="PB-07")
    o = opportunity(db, co, "Opportunity 1")
    assert o["recommended_playbook"] == "PB-07"
    assert [x["scope"]["playbook_id"] for x in playbook_tasks(db, co)] == ["PB-03"]


def test_at27_recommendation_without_a_routable_gap_activates_nothing(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("tools", "critical", "existing_solutions")]), recommended="PB-01")
    assert playbook_tasks(db, co) == []


def test_at27_gap_without_a_kind_is_never_routed(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [{"item": "root cause", "severity": "critical", "reason": "synthetic"}]))
    assert gaps_of(db, co)[0]["kind"] is None and playbook_tasks(db, co) == []


# ================================================================ AT-28 private gaps
def test_at28_private_gap_gets_validation_required_and_no_public_research(db, pipeline):
    search = FakeSearch()
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("monthly shipments", "private", "problem_awareness", "shipments per month")]),
                                   search=search)
    [g] = gaps_of(db, co)
    assert (g["status"], g["query"]) == ("validation_required", None)
    assert playbook_tasks(db, co) == [] and search.behaviour.calls == []


def test_at28_playbook_that_needs_private_information_stops_with_a_reason(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]),
                                   playbook=pb_answer(findings=lambda u: [], resolved=(), private=True))
    done = work(db, rt)
    assert (done["status"], done["termination_reason"]) == ("needs_private_info", "needs_private_info")
    [r] = runs(db, co)
    assert (r["status"], r["outcome"]) == ("needs_private_info", "needs_private_info")
    assert [g["status"] for g in gaps_of(db, co)] == ["validation_required"]


# ================================================================ AT-29 drift
def test_at29_mismatched_ids_are_rejected(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]),
                                   playbook=pb_answer(echo=lambda pb, oid: ("PB-01", oid)))
    done = work(db, rt)
    assert (done["status"], done["termination_reason"]) == ("failed", "invalid_model_output")
    [r] = runs(db, co)
    assert r["status"] == "rejected" and r["outcome"] is None
    assert db.all("SELECT * FROM engine_claims WHERE playbook_run_id IS NOT NULL") == []
    assert [g["status"] for g in gaps_of(db, co)] == ["open"]


def test_at29_wrong_opportunity_id_is_rejected(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]),
                                   playbook=pb_answer(echo=lambda pb, oid: (pb, "00000000-0000-0000-0000-000000000000")))
    assert work(db, rt)["termination_reason"] == "invalid_model_output"


def test_at29_unrelated_findings_are_queued_separately_not_stored_as_claims(db, pipeline):
    def findings(user):
        home = sources_by_type(user)["homepage"][0]
        return [finding("C1", home, QUOTE), finding("C2", home, "sea freight, air freight", gaps=()),
                finding("C3", home, "customs clearance", gaps=("G9",))]
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]),
                                   playbook=pb_answer(findings=findings, unrelated=[{"text": "They may open a new branch", "source": None}]))
    assert work(db, rt)["status"] == "completed"
    [r] = runs(db, co)
    assert len(db.all("SELECT * FROM engine_claims WHERE playbook_run_id=%s", (r["id"],))) == 1
    signals = db.all("SELECT * FROM engine_unrelated_signals WHERE playbook_run_id=%s ORDER BY created_at, id", (r["id"],))
    assert len(signals) == 3 and all(s["status"] == "queued" for s in signals)
    assert sorted(s["evidence_id"] is None for s in signals) == [False, False, True]   # model's own signal names no source


# ================================================================ AT-30 fresh results are reused
def test_at30_repeated_fresh_task_reuses_the_prior_result(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]))
    [task] = playbook_tasks(db, co)
    assert work(db, rt)["status"] == "completed"
    spent = rt.budget.spent(cid, company_id=co, stage=Stage.PLAYBOOK)
    calls = len(llm.calls)
    again = TaskSpec(campaign_id=cid, company_id=co, stage=Stage.PLAYBOOK, kind="playbook", objective=task["objective"],
                     scope=task["scope"], limits=task["limits"], idempotency_key="playbook:repeat")
    enqueue(db, again)
    done = work(db, rt, kinds=("playbook",))                              # verification of the first run is queued too
    [r] = runs(db, co)
    assert (done["result"]["reused"], done["result"]["outcome"]) == (str(r["id"]), "resolved")
    assert len(llm.calls) == calls and rt.budget.spent(cid, company_id=co, stage=Stage.PLAYBOOK) == spent


def test_at30_router_skips_a_playbook_with_a_fresh_run(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause"),
                                               gap("pays back?", "material", "economic_justification")]),
                                   playbook=pb_answer(resolved=()))
    assert work(db, rt)["status"] == "completed"
    rt.cfg.playbooks.max_activations = 2                                  # beyond the pilot limit, to reach the freshness check
    decision = route(db, rt.budget, rt.cfg, cid, co)
    assert decision["activated"]["playbook"] == "PB-07"
    assert any("fresh run" in n for n in decision["notes"])


# ================================================================ resolution rules
def test_hypothesis_or_industry_assumption_does_not_resolve_a_gap(db, pipeline):
    def findings(user):
        home = sources_by_type(user)["homepage"][0]
        return [finding("C1", home, QUOTE, cls="hypothesis")]
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]), playbook=pb_answer(findings=findings))
    work(db, rt)
    [r] = runs(db, co)
    assert r["outcome"] == "unresolved" and any("left open" in n for n in r["notes"])
    assert [g["status"] for g in gaps_of(db, co)] == ["open"]


@pytest.mark.parametrize("url, resolved", [("https://news.example/deadline", False), ("https://mof.gov.ae/einvoicing", True)])
def test_deadline_needs_an_official_source(db, pipeline, url, resolved):
    hits = [SearchHit(url=url, title="Synthetic Freight 1 LLC and other Dubai firms must adopt e-invoicing by July 2027",
                      snippet="Applies to Dubai freight companies (FIXTURE).", published_at=FIXED_DAY)]

    def findings(user):
        label = sources_by_type(user)["search_result"][0]
        return [finding("C1", label, "must adopt e-invoicing by July 2027", cls="reported_claim")]
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("e-invoicing deadline", "critical", "deadline", "e-invoicing deadline")]),
                                   search=FakeSearch(hits), playbook=pb_answer(findings=findings))
    work(db, rt)
    assert (gaps_of(db, co)[0]["status"] == "resolved") is resolved


def test_official_source_heuristic():
    assert official_source("https://www.mohre.gov.ae/en/x") and official_source("https://www.gov.uk/guidance")
    assert official_source("https://eur-lex.europa.eu/x") and official_source("https://www.irs.gov/")
    assert not official_source("https://govtech-news.example/x") and not official_source("https://news.example/gov")


# ================================================================ D-048 exceptions
@pytest.mark.usefixtures("threshold_70")          # its below-threshold fixture scores 45 (D-076 lowered the threshold to 40)
def test_d048_operator_exception_lets_a_below_threshold_opportunity_get_a_playbook(db, pipeline):
    rt, cid, co, llm, t = pipeline((BELOW, [gap("pays back?", "material", "economic_justification")]))
    assert playbook_tasks(db, co) == []                         # material only: no automatic exception
    o = opportunity(db, co, "Opportunity 1")
    decision = mark_exception(db, rt.budget, rt.cfg, str(o["id"]), "strong referral", actor="test-operator")
    assert decision["activated"]["tier"] == "operator_exception" and decision["activated"]["playbook"] == "PB-07"
    o = opportunity(db, co, "Opportunity 1")
    assert (o["exception_by"], o["exception_reason"]) == ("operator", "strong referral")


@pytest.mark.usefixtures("threshold_70")          # its below-threshold fixture scores 45 (D-076 lowered the threshold to 40)
def test_d048_best_below_threshold_with_a_critical_public_gap_is_tried_automatically(db, pipeline):
    low = dict(evidence_quality=(3, ["C1"]), commercial_value=(3, ["C1"]))
    rt, cid, co, llm, t = pipeline((low, [gap("root cause", "critical", "root_cause")]),
                                   (BELOW, [gap("lost revenue", "critical", "revenue_impact")]))
    act = t["result"]["playbook"]["activated"]
    assert (act["tier"], act["opportunity"], act["playbook"]) == ("auto_exception", "Opportunity 2", "PB-05")
    o = opportunity(db, co, "Opportunity 2")
    assert o["exception_by"] == "engine" and "human review" in o["exception_reason"]
    assert opportunity(db, co, "Opportunity 1")["exception_by"] is None


def test_d048_eligible_opportunity_goes_before_exceptions(db, pipeline):
    rt, cid, co, llm, t = pipeline((BELOW, [gap("lost revenue", "critical", "revenue_impact")]),
                                   (ELIGIBLE, [gap("pays back?", "material", "economic_justification")]))
    act = t["result"]["playbook"]["activated"]
    assert (act["tier"], act["opportunity"]) == ("eligible", "Opportunity 2")


@pytest.mark.usefixtures("threshold_70")          # its below-threshold fixture scores 45 (D-076 lowered the threshold to 40)
def test_auto_exception_can_be_switched_off(db, pipeline):
    def off(rt, cid, co):
        rt.cfg.playbooks.auto_exception = False
    rt, cid, co, llm, t = pipeline((BELOW, [gap("root cause", "critical", "root_cause")]), before_research=off)
    assert playbook_tasks(db, co) == []


# ================================================================ AT-54 reserve
def test_at54_playbook_stage_cannot_spend_the_verification_and_buyer_reserve(db, make):
    rt, cid, co, llm = make()
    pb, ver = Spend(cid, Stage.PLAYBOOK, co), Spend(cid, Stage.VERIFICATION, co)
    r = rt.budget.reserve(pb, Decimal("0.20"))                              # $0.25 company budget minus $0.05 reserve
    rt.budget.settle(r, Decimal("0.20"))
    with pytest.raises(BudgetRefused) as exc:
        rt.budget.reserve(pb, Decimal("0.01"))
    assert exc.value.level == BudgetLevel.COMPANY and exc.value.limit == Decimal("0.20")
    assert rt.budget.company_headroom(cid, co, Stage.PLAYBOOK) == 0
    r = rt.budget.reserve(ver, Decimal("0.05"))                             # verification may use the reserve
    rt.budget.settle(r, Decimal("0.05"))
    with pytest.raises(BudgetRefused):
        rt.budget.reserve(Spend(cid, Stage.BUYER, co), Decimal("0.01"))      # and the company limit still holds


def test_reserve_must_be_smaller_than_the_company_budget():
    data = EngineConfig.load().budgets.to_json()
    with pytest.raises(ValidationError):
        type(EngineConfig.load().budgets).parse_json({**data, "company_reserve_usd": data["company_usd"]})


# ================================================================ AT-59 every stop has a reason
def test_at59_every_playbook_stop_records_a_termination_reason(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]),
                                   playbook=pb_answer(echo=lambda pb, oid: ("PB-09", oid)))
    work(db, rt)
    rows = db.all("SELECT status, termination_reason FROM engine_research_tasks WHERE company_id=%s", (co,))
    assert rows and all(r["termination_reason"] for r in rows if r["status"] not in ("queued", "running"))


def test_campaign_not_running_cancels_the_playbook_with_a_reason(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]))
    [task] = playbook_tasks(db, co)
    db.run("UPDATE engine_research_campaigns SET status='stopped' WHERE id=%s", (cid,))
    assert work(db, rt) is None                                         # a stopped campaign's tasks are not claimed
    assert db.one("SELECT status FROM engine_research_tasks WHERE id=%s", (task["id"],))["status"] == "queued"


# ================================================================ AT-60 versions
def test_at60_runs_store_the_playbook_version_and_the_exact_text_hash(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]))
    work(db, rt)
    [r] = runs(db, co)
    book = load_playbooks()[PlaybookId.PB03]
    assert r["playbook_version"] == book.version
    assert r["prompt_sha256"] == prompt_sha(load_file_prompt("engine_playbook").text, book)
    system = next(c["system"] for c in llm.calls if c["worker"] == "engine_playbook")
    assert book.guidance.strip()[:60] in system and f"version {book.version}" in system


def test_at60_every_playbook_is_defined_with_a_semantic_version():
    books = load_playbooks()
    assert set(books) == set(PlaybookId)
    assert all(re.fullmatch(r"\d+\.\d+\.\d+", b.version) for b in books.values())


def test_at60_a_task_queued_for_an_older_version_does_not_run_newer_text(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]))
    [task] = playbook_tasks(db, co)
    db.run("UPDATE engine_research_tasks SET scope = jsonb_set(scope, '{playbook_version}', '\"0.9.0\"') WHERE id=%s", (task["id"],))
    done = work(db, rt)
    assert (done["status"], done["termination_reason"]) == ("failed", "no_progress")
    assert runs(db, co) == []


# ================================================================ the whole path
def test_resolved_run_links_findings_to_the_opportunity_and_records_app_telemetry(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]))
    done = work(db, rt)
    assert done["result"]["outcome"] == "resolved"
    [r] = runs(db, co)
    [g] = gaps_of(db, co)
    assert (g["status"], str(g["resolved_by"])) == ("resolved", str(r["id"]))
    assert r["cost_usd"] == done["cost_usd"] and r["duration_ms"] is not None and r["findings"][0]["confidence"] == "medium"
    roles = {x["role"] for x in db.all("SELECT role FROM engine_opportunity_claims")}
    assert roles == {"current_state", "playbook"}
    [c] = db.all("SELECT * FROM engine_claims WHERE playbook_run_id=%s", (r["id"],))
    assert c["research_id"] is None and c["classification"] == "inference"
