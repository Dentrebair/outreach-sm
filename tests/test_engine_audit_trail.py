"""D-056 acceptance tests: model observability, opportunity selection audit, playbook effectiveness, reassessment,
economic levels and buyer relevance. Models are scripted, providers are mocks labelled FIXTURE (except the
OpenRouter client, which talks to an httpx MockTransport); nothing external is called.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from decimal import Decimal

import httpx
import pytest

from dentrebair.agents.llm import OpenRouterGateway
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.config import PolicyConfig
from dentrebair.engine import economics as econ
from dentrebair.engine import selection
from dentrebair.engine.buyers import Person, buyer_choice
from dentrebair.engine.enums import Verdict
from dentrebair.engine.opportunities import ResearchPlan
from dentrebair.engine.playbooks import apply_rescore, parse_unresolved
from dentrebair.engine.sales import rank
from dentrebair.integrations.openrouter.client import OpenRouterClient
from tests.test_engine_playbooks import (BELOW, ELIGIBLE, QUOTE, gap, pb_answer, pipeline, research_with,  # noqa: F401
                                         runs, work)
from tests.test_engine_research import (JOB_TEXT, answer, claim, dims, make, opp, ref, sources_by_type)  # noqa: F401
from tests.test_engine_verification import solution, verifier

TODAY = dt.date(2026, 12, 9)


# ================================================================ 1. model observability
def test_every_engine_model_call_is_logged_without_content(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, []))
    rows = db.all("SELECT * FROM engine_model_calls WHERE company_id=%s ORDER BY created_at", (co,))
    assert [r["worker"] for r in rows] == ["engine_research"]          # D-074: no search allowed, so no search plan
    r = rows[0]
    assert (r["stage"], r["provider"], r["model_requested"], r["outcome"]) == ("research", "scripted", "scripted", "valid")
    assert (r["format_requested"], r["format_used"], r["fallback"], r["fallback_reason"]) == ("json_schema", "json_schema", False, None)
    assert r["prompt_version"] == load_file_prompt("engine_research").version and r["schema_name"] == "ResearchOutput"
    assert re.fullmatch(r"[0-9a-f]{64}", r["schema_sha256"]) and str(r["task_id"]) == str(t["id"])
    assert QUOTE not in json.dumps({k: str(v) for k, v in r.items()})          # no prompt or response text is kept


def _gateway(responses):
    """OpenRouterGateway over a MockTransport replaying `responses` (status, body) for chat calls."""
    seen = []

    def handler(req):
        if req.url.path.endswith("/models"):
            return httpx.Response(404, json={"error": {"message": "not in this test"}})
        seen.append(json.loads(req.content))
        status, body = responses.pop(0)
        return httpx.Response(status, json=body)
    client = OpenRouterClient("key", app_title="Test", transport=httpx.MockTransport(handler), max_retries=0)
    policy = PolicyConfig({"models": {"light": ["m/one", "m/two"], "max_validation_retries": 1}})
    return OpenRouterGateway(client, policy), seen


def _ok(content, model="m/one"):
    return 200, {"id": "g", "model": model, "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.0001}}


def test_schema_fallback_retries_and_escalation_are_recorded_per_attempt():
    plan = json.dumps({"priority_lenses": ["work"], "evidence_sufficient": True, "reason": "x", "queries": []})
    gw, seen = _gateway([(400, {"error": {"message": "compiled grammar is too large"}}), _ok("{not json"), _ok("{}"),
                         _ok(plan, "m/two")])
    events = []
    res = gw.structured(worker="w", system="s", user="u", output_model=ResearchPlan, tier="light", max_tokens=100,
                        prompt_version="v9", observe=events.append)
    assert res.model == "m/two"
    assert [(e["model_requested"], e["outcome"], e["format_used"], e["fallback"]) for e in events] == [
        ("m/one", "provider_error", "json_schema", False),                    # refused: the grammar is too large
        ("m/one", "invalid_output", "none", True),                            # retried without the schema
        ("m/one", "invalid_output", "none", True),                            # validation retry, same model
        ("m/two", "valid", "json_schema", False)]                             # escalated: schema sent again
    assert events[1]["fallback_reason"].startswith("schema_too_complex") and events[0]["error"]
    assert [e["attempt"] for e in events] == [1, 2, 3, 4] and [e["escalation_level"] for e in events] == [0, 0, 0, 1]
    assert events[1]["validation_errors"] and events[3]["cost_usd"] == 0.0001 and events[3]["prompt_version"] == "v9"
    assert "response_format" not in seen[1] and "response_format" in seen[3]


def test_a_broken_observer_never_breaks_the_call():
    plan = json.dumps({"priority_lenses": ["work"], "evidence_sufficient": True, "reason": "x", "queries": []})
    gw, _ = _gateway([_ok(plan)])

    def boom(_):
        raise RuntimeError("log down")
    assert gw.structured(worker="w", system="s", user="u", output_model=ResearchPlan, tier="light", max_tokens=100,
                         prompt_version="v1", observe=boom).model == "m/one"


# ================================================================ 3. dimension definitions and selection audit
def test_research_prompt_defines_every_dimension_from_the_sellers_side():
    text = load_file_prompt("engine_research").text
    for name in ("evidence_quality", "commercial_value", "awareness_intent", "technical_feasibility", "urgency",
                 "trust_potential", "delivery_economics", "reusable_potential"):
        assert f"  - {name}:" in text
    assert "A deadline its clients face is demand for the service" in text
    assert "It is not a rating of the company's own reputation" in text


@pytest.mark.usefixtures("web_search_on")          # routes to a searching playbook (D-074 turned search off)
@pytest.mark.usefixtures("threshold_70")          # its below-threshold fixture scores 45 (D-076 lowered the threshold to 40)
def test_playbook_routing_records_every_opportunity_with_reasons(db, pipeline):
    rt, cid, co, llm, t = pipeline((dict(evidence_quality=(5, ["C1"]), commercial_value=(6, ["C1"]), urgency=(7, ["C1"])),
                                    [gap("Official deadline", "critical", "deadline")]),
                                   (BELOW, [gap("Hours spent chasing documents", "critical", "existing_expenditure")]),
                                   (BELOW, [gap("Owner", "optional", "buyer_role")]))
    sel = db.one("SELECT * FROM engine_opportunity_selections WHERE company_id=%s AND step='playbook_routing'", (co,))
    by_title = {c["title"]: c for c in sel["candidates"]}
    chosen = by_title["Opportunity 1"]
    assert chosen["status"] == "selected" and str(sel["selected_opportunity_id"]) == chosen["opportunity_id"]
    assert "auto_exception" in sel["rationale"] and "margin" in sel["rationale"] and "Score only" in sel["rationale"]
    assert by_title["Opportunity 2"]["status"] == "passed_over"
    assert "best-scoring opportunity with a critical public gap" in by_title["Opportunity 2"]["reason"]
    assert "not eligible for a playbook" in by_title["Opportunity 3"]["reason"]
    assert chosen["evidence"]["usable"] == 1 and chosen["score"] is not None and "coverage" in chosen
    # the reason travels with the task into the run
    work(db, rt, {"playbook"})
    assert runs(db, co)[0]["selection_reason"] == sel["rationale"]


# ================================================================ 4. playbook effectiveness
def test_unresolved_reason_is_a_known_category_or_unstated():
    notes = []
    assert parse_unresolved("official_source_silent: the decree page gives no date", notes) == (
        "official_source_silent", "the decree page gives no date")
    assert parse_unresolved("because reasons", notes) == ("unstated", "because reasons") and notes
    assert parse_unresolved(None, []) == ("unstated", "")


def test_rescore_raises_only_with_this_runs_evidence_and_may_always_lower():
    dims_ = {"urgency": {"score": 7, "rationale": "", "claims": []}, "trust_potential": {"score": None, "rationale": "", "claims": []}}
    notes = []
    new, changes = apply_rescore(["urgency: 2 | | no official source confirms the date",       # lower: allowed
                                  "trust_potential: 6 | | a guess",                             # raise without evidence: no
                                  "evidence_quality: 9 | C1 | the firm states it",              # raise with a finding
                                  "urgency: 9 | C1 | listed twice", "colour: 3 | | not a dimension"],
                                 dims_, {"C1": "claim-1"}, notes)
    assert new["urgency"]["score"] == 2 and new["trust_potential"]["score"] is None
    assert new["evidence_quality"] == {"score": 9, "rationale": "the firm states it", "claims": ["claim-1"]}
    assert [c["dimension"] for c in changes] == ["urgency", "evidence_quality"] and len(notes) == 3


@pytest.mark.usefixtures("web_search_on")          # routes to a searching playbook (D-074 turned search off)
def test_a_playbook_run_records_why_the_gap_stayed_open_and_the_score_change(db, pipeline):
    base = pb_answer(resolved=())

    def playbook(user):
        out = base(user)
        out.update(unresolved_reason="official_source_silent: no regulator page states the date",
                   rescore=["urgency: 2 | | no official source confirms the deadline"], remaining_gaps=["G1"])
        return out
    rt, cid, co, llm, t = pipeline((dict(evidence_quality=(5, ["C1"]), commercial_value=(6, ["C1"]), urgency=(7, ["C1"])),
                                    [gap("Official deadline", "critical", "deadline")]), playbook=playbook)
    assert work(db, rt, {"playbook"})["status"] == "completed"
    r = runs(db, co)[0]
    assert (r["outcome"], r["unresolved_reason"], r["unresolved_note"]) == (
        "unresolved", "official_source_silent", "no regulator page states the date")
    assert r["findings"] and r["resolved_gaps"] == []                         # information found, gap not resolved
    assert r["score_before"] == Decimal("58.0") and r["score_after"] < r["score_before"]
    assert r["rescored"][0]["dimension"] == "urgency" and r["cost_usd"] is not None
    o = db.one("SELECT score, dimensions FROM engine_opportunities WHERE id=%s", (r["opportunity_id"],))
    assert o["score"] == r["score_after"] and o["dimensions"]["urgency"]["score"] == 2


# ================================================================ 5. reassessment after verification
def two_opportunity_research(user):
    """O1: best score, one claim. O2: a little lower, three independent claims (homepage, job posting)."""
    by = sources_by_type(user)
    home, job = by["homepage"][0], by["job_posting"][0]
    claims = [claim("C1", [ref(home, QUOTE)]),
              claim("C2", [ref(job, "tracks every shipment in spreadsheets")], cls="reported_claim",
                    text="Shipments are tracked in spreadsheets"),
              claim("C3", [ref(home, "Customers request quotes by email")], text="Quote requests arrive by email")]
    o1 = opp("O1", ["C1"], d=dims(**ELIGIBLE), gaps=[], title="Opportunity 1")
    o2 = opp("O2", ["C1", "C2", "C3"], d=dims(evidence_quality=(7, ["C1", "C2"]), commercial_value=(7, ["C3"])), gaps=[],
             title="Opportunity 2", process="tracking shipments for customers", constraint="status lives in spreadsheets",
             category="risk_reduction")
    return answer(claims, [o1, o2])


def by_title(verdicts):
    """A verifier whose verdict depends on which opportunity it is shown."""
    def fn(user):
        title = re.search(r"^Opportunity: (.+?) \|", user, re.M).group(1)
        return verifier(verdict=verdicts[title])(user)
    return fn


@pytest.fixture
def reassess_flow(db, make):
    def _go(verdicts, research=two_opportunity_research):
        rt, cid, co, llm = make(research=research)
        llm.responses.update({"engine_verification": by_title(verdicts), "engine_solution": solution()})
        from tests.test_engine_research import run as run_research
        run_research(db, rt, cid, co)
        return rt, cid, co, llm
    return _go


def sel_rows(db, co, step):
    return db.all("SELECT * FROM engine_opportunity_selections WHERE company_id=%s AND step=%s ORDER BY created_at", (co, step))


def title_of(db, oid):
    return db.one("SELECT title FROM engine_opportunities WHERE id=%s", (oid,))["title"]


def test_a_weakened_opportunity_is_replaced_by_a_stronger_existing_one(db, reassess_flow):
    rt, cid, co, llm = reassess_flow({"Opportunity 1": "validation_first", "Opportunity 2": "supported"})
    v1 = work(db, rt, {"verify"})
    assert v1["status"] == "completed" and "solution" not in v1["result"]           # no sunk cost: nothing goes on yet
    re1 = v1["result"]["reassessment"]
    assert re1["queued"] and title_of(db, re1["selected"]) == "Opportunity 2"
    first = sel_rows(db, co, "reassessment")[0]
    reasons = {c["title"]: c["reason"] for c in first["candidates"]}
    assert "weakened by verification (verdict validation_first)" in reasons["Opportunity 1"]
    assert "3 usable claims against 1" in reasons["Opportunity 2"]
    assert sel_rows(db, co, "verification")[0]["rationale"].startswith("the best-scoring enrichment-eligible")
    v2 = work(db, rt, {"verify"})                                                  # the one replacement verification
    assert v2["status"] == "completed" and v2["scope"]["replaces"]
    assert v2["result"]["solution"]["queued"] and title_of(db, v2["result"]["reassessment"]["selected"]) == "Opportunity 2"
    assert "the replacement is stronger" in v2["result"]["reassessment"]["rationale"]
    s = work(db, rt, {"solution"})
    assert s["status"] == "completed" and title_of(db, s["scope"]["opportunity_id"]) == "Opportunity 2"
    assert [r["opportunity"] for r in rank(db, cid, rt.cfg, TODAY)] == ["Opportunity 2"]      # the solved one leads
    assert db.one("SELECT count(*) AS n FROM engine_research_tasks WHERE company_id=%s AND kind='playbook'", (co,))["n"] == 0


def test_ranking_follows_the_latest_reassessment_even_when_both_were_solved(db, reassess_flow):
    # opportunities solved before reassessment existed (KGRN, 2026-12-09) both have solutions; the latest pick leads
    rt, cid, co, llm = reassess_flow({"Opportunity 1": "supported", "Opportunity 2": "supported"})
    work(db, rt, {"verify"})
    work(db, rt, {"solution"})
    o2 = db.one("SELECT id FROM engine_opportunities WHERE company_id=%s AND title='Opportunity 2'", (co,))["id"]
    db.run("UPDATE engine_opportunities SET verdict='supported' WHERE id=%s", (o2,))
    db.run("INSERT INTO engine_solutions(company_id, campaign_id, opportunity_id, verification_id, current_process, "
           "proposed_process, outcome, steps, options, recommended, capabilities, design, validation, trust, economics, notes) "
           "SELECT company_id, campaign_id, %s, verification_id, current_process, proposed_process, outcome, steps, options, "
           "recommended, capabilities, design, validation, trust, economics, notes FROM engine_solutions WHERE company_id=%s",
           (o2, co))
    assert [r["opportunity"] for r in rank(db, cid, rt.cfg, TODAY)] == ["Opportunity 1"]        # higher score
    selection.record(db, campaign_id=cid, company_id=co, step="reassessment", selected=str(o2), rationale="synthetic",
                     summary=[], reasons={})
    assert [r["opportunity"] for r in rank(db, cid, rt.cfg, TODAY)] == ["Opportunity 2"]


def test_when_the_replacement_is_weaker_the_original_goes_on(db, reassess_flow):
    rt, cid, co, llm = reassess_flow({"Opportunity 1": "validation_first", "Opportunity 2": "insufficient_evidence"})
    work(db, rt, {"verify"})
    v2 = work(db, rt, {"verify"})
    assert title_of(db, v2["result"]["reassessment"]["selected"]) == "Opportunity 1"
    assert "the original is stronger" in v2["result"]["reassessment"]["rationale"]
    assert work(db, rt, {"verify"}) is None                                         # never a second replacement
    s = work(db, rt, {"solution"})
    assert title_of(db, s["scope"]["opportunity_id"]) == "Opportunity 1"


def test_a_supported_opportunity_stays_primary(db, reassess_flow):
    rt, cid, co, llm = reassess_flow({"Opportunity 1": "supported", "Opportunity 2": "supported"})
    v1 = work(db, rt, {"verify"})
    assert v1["result"]["solution"]["queued"] and "did not weaken" in v1["result"]["reassessment"]["rationale"]
    assert work(db, rt, {"verify"}) is None


def test_no_replacement_when_the_alternative_has_less_evidence(db, reassess_flow):
    def research(user):
        out = two_opportunity_research(user)
        out["opportunities"][1]["current_state_claims"] = ["C2"]                  # O2 now rests on one claim only
        out["opportunities"][1]["dimensions"] = dims(evidence_quality=(7, ["C2"]), commercial_value=(7, ["C2"]))
        out["opportunities"][0]["current_state_claims"] = ["C1", "C3"]
        return out
    rt, cid, co, llm = reassess_flow({"Opportunity 1": "validation_first", "Opportunity 2": "supported"}, research)
    v1 = work(db, rt, {"verify"})
    assert v1["result"]["solution"]["queued"] and "no existing alternative" in v1["result"]["reassessment"]["rationale"]
    reasons = {c["title"]: c["reason"] for c in sel_rows(db, co, "reassessment")[0]["candidates"]}
    assert reasons["Opportunity 2"].startswith("weaker company evidence")


def test_pick_replacement_respects_the_score_window_and_prefers_evidence():
    def c(oid, score, usable, state="candidate", verdict=None):
        return {"opportunity_id": oid, "title": oid, "score": Decimal(score), "state": state, "verdict": verdict,
                "evidence": {"usable": usable}}
    cur = c("cur", 60, 3, verdict="validation_first")
    alt, reasons = selection.pick_replacement(cur, [cur, c("far", 54, 9), c("near", 56, 3), c("best", 55, 5),
                                                    c("done", 70, 9, verdict="supported")], Decimal(5))
    assert alt["opportunity_id"] == "best"
    assert "more than 5 points below" in reasons["far"] and "another alternative" in reasons["near"]
    assert "not an unverified open candidate" in reasons["done"]
    v = lambda verdict, usable, score: {"verdict": verdict, "evidence": {"usable": usable}, "score": Decimal(score)}  # noqa: E731
    assert selection.stronger(v("supported", 1, 40), v("validation_first", 9, 90))
    assert not selection.stronger(v("validation_first", 3, 50), v("validation_first", 3, 50))      # a tie keeps the original
    assert selection.weakened(Verdict.SUPPORTED, "partial", 1) and not selection.weakened(Verdict.SUPPORTED, "partial", 0)


# ================================================================ 6. economic intelligence levels
def inp(key, base, basis="assumption", claim=None):
    return econ.EconInput(key=key, low=base, base=base, high=base, basis=basis, claim=claim)


def test_economic_levels():
    claims = {"K1": (True, "c1"), "K2": (False, "c2")}
    none = econ.compute({}, None)
    assert econ.assign_level(none, "Fewer clarification rounds free audit staff (K1, K2).", claims) == [
        "economic value cites K2, which is not a usable claim"]
    assert none["level"] == "E1" and none["qualitative"] == {"statement": "Fewer clarification rounds free audit staff (K1, K2).",
                                                             "claims": ["c1"], "supported": True}
    assert none["roi"].startswith("blocked")                                   # the figure is blocked, not the reasoning
    bare = econ.compute({}, None)
    assert econ.assign_level(bare, "It would help.", claims) and bare["level"] is None
    inputs, _ = econ.check_inputs([inp("volume_per_month", 200), inp("minutes_saved_per_item", 6)], {})
    e2 = econ.compute(inputs, None)
    econ.assign_level(e2, "", claims)
    assert e2["level"] == "E2" and e2["basis"] == "assumption-based"
    text = {"K1": {"usable": True, "text": "We remove 300 a month, run at 50, with 5 oversight hours at 12 and 10 for errors"}}
    keys = [("cash_cost_removed_per_month_usd", 300), ("recurring_cost_per_month_usd", 50), ("oversight_hours_per_month", 5),
            ("loaded_hourly_cost_usd", 12), ("error_handling_cost_per_month_usd", 10)]
    verified, _ = econ.check_inputs([inp(k, v, "evidenced", "K1") for k, v in keys], text)
    impl = {"low": None, "base": Decimal("1500"), "high": None}
    e3 = econ.compute(verified, impl)
    econ.assign_level(e3, "", claims)
    assert (e3["roi"], e3["level"]) == ("computed", "E3")
    assumed, _ = econ.check_inputs([inp(k, v) for k, v in keys], text)
    e2b = econ.compute(assumed, impl)
    econ.assign_level(e2b, "", claims)
    assert e2b["roi"].startswith("scenario only: assumed") and e2b["level"] == "E2"
    assert e2b["scenarios"]["base"]["payback_months"] is not None             # the scenario is still shown to the operator


def test_solution_stores_the_level_and_drafts_get_only_the_qualitative_value(db, reassess_flow):
    rt, cid, co, llm = reassess_flow({"Opportunity 1": "supported", "Opportunity 2": "supported"})
    base = solution()

    def sol(user):
        out = base(user)
        k = re.search(r"^(K\d+) \[usable", user, re.M).group(1)
        out["economic_value"] = f"Same-day quotes would free coordinator time ({k})."
        return out
    llm.responses["engine_solution"] = sol
    work(db, rt, {"verify"})
    assert work(db, rt, {"solution"})["result"]["economic_level"] == "E1"
    s = db.one("SELECT economics FROM engine_solutions WHERE company_id=%s", (co,))
    assert s["economics"]["qualitative"]["supported"] and s["economics"]["roi"].startswith("blocked")
    from dentrebair.engine.drafts import _value_line
    assert _value_line(s["economics"]) == "Same-day quotes would free coordinator time."


# ================================================================ 7. buyer relevance
def person(name, role, fit="adjacent", closeness=None):
    return Person(name, role, "company_site", [], None, None, fit, "", closeness)


def test_buyer_is_the_closest_role_not_the_first_listed():
    # KGRN: all three adjacent; Audit came first in the model's list, Tax runs the affected process
    best, why = buyer_choice([person("Ravi", "Director - Audit and Assurance", closeness=2),
                              person("Vineeth", "Director - Tax and Accounting", closeness=4),
                              person("Gopu", "Founder & Managing Partner", closeness=5)])
    assert best.name == "Vineeth" and "closeness 4/5" in why and "nobody named owns" in why
    owner, why = buyer_choice([person("A", "Ops lead", closeness=5), person("B", "Finance manager", "owner_of_outcome", 2)])
    assert owner.name == "B" and why.startswith("owns the affected outcome")
    founder, why = buyer_choice([person("C", "Co-founder", closeness=3)])
    assert founder.name == "C" and "only because no one else qualifies" in why
    assert buyer_choice([]) == (None, "nobody named owns or influences the outcome")


# ================================================================ operator page
@pytest.fixture
def client(db, policy):
    from fastapi.testclient import TestClient

    from dentrebair.api.app import create_app
    from tests.conftest import make_settings
    from tests.helpers import make_rt
    return TestClient(create_app(make_rt(db, make_settings(), policy)))


def test_page_explains_the_selection_and_the_economic_level(db, reassess_flow, client):
    rt, cid, co, llm = reassess_flow({"Opportunity 1": "validation_first", "Opportunity 2": "supported"})
    work(db, rt, {"verify"})
    work(db, rt, {"verify"})
    work(db, rt, {"solution"})
    o1 = db.one("SELECT id FROM engine_opportunities WHERE company_id=%s AND title='Opportunity 1'", (co,))["id"]
    o2 = db.one("SELECT id FROM engine_opportunities WHERE company_id=%s AND title='Opportunity 2'", (co,))["id"]
    page = client.get(f"/engine/opportunities/{o1}").text
    assert "Why this opportunity" in page and "Reassessment" in page and "Weakened by verification" in page   # D-093: shown as a sentence
    page2 = client.get(f"/engine/opportunities/{o2}").text
    assert "the replacement is stronger" in page2 and "Economic level" in page2 and "No supported statement of value" in page2
