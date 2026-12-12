"""Playbook Intelligence Upgrade v2 (docs/prd-amendment-playbooks-v2.md, D-054).

Mapping is not execution: an opportunity may map many patterns and modules, but research stays one model call and at
most one playbook runs per company. Industry priorities guide and never become company facts. The model is scripted
and every provider is a mock labelled FIXTURE; nothing external is called.
"""
from __future__ import annotations

import re
from decimal import Decimal

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from dentrebair.agents.prompts import load_file_prompt
from dentrebair.config import ROOT
from dentrebair.engine.config import EngineConfig, PlaybookConfig
from dentrebair.engine.enums import Basis, Classification, GapKind, Lens, PlaybookId, Stage
from dentrebair.engine.intelligence import load_taxonomy
from dentrebair.engine.opportunities import (GroundedClaim, OpportunityOut, ResearchOutput, ground_mapping,
                                             ground_opportunities, ground_outcomes, parse_dimensions)
from dentrebair.engine.playbooks import load_playbooks, prompt_sha
from dentrebair.engine.providers.base import SearchHit
from dentrebair.engine.providers.mocks import FIXED_DAY
from dentrebair.engine.registry import PATH as REGISTRY_PATH, Registry, load_registry
from dentrebair.engine.research import industry_priorities_line
from dentrebair.engine.sales import provisional
from tests.test_engine_playbooks import (ELIGIBLE, QUOTE, FakeSearch, finding, gap, gaps_of, pb_answer,  # noqa: F401
                                         pipeline, playbook_tasks, runs, work)
from tests.test_engine_research import (answer, claim, dims, make, opp, opps, ref, research_row, run,  # noqa: F401
                                        sources_by_type)

pytestmark = [pytest.mark.critical, pytest.mark.usefixtures("web_search_on")]   # these test the search code (D-074 turned it off by default)

JOB_QUOTE = "the coordinator tracks every shipment in spreadsheets"


def r_labels(user: str) -> list[str]:
    m = re.search(r"^Industry assumption sources: (.*)$", user, re.M)
    return re.findall(r"R\d+", m.group(1)) if m else []


def mapped_research(*, gaps=None, extra=None):
    """One opportunity with discovery, mappings and an intervention. The company is a freight forwarder, whose industry
    priorities are DP-07, DP-08, DP-09, EM-01, EM-02, UM-02 and UM-03."""
    def fn(user):
        by = sources_by_type(user)
        home, job, r1 = by["homepage"][0], by["job_posting"][0], r_labels(user)[0]
        o = opp("O1", ["C1"], d=dims(evidence_quality=(8, ["C1"]), commercial_value=(7, ["C1"]), urgency=(6, ["C1"])),
                gaps=gaps)
        o.update({
            "outcomes": ["revenue_improvement", "capacity_expansion"],
            "discovery": ["PB-01: C1", "PB-02"],
            "mappings": ["DP-08: C2",            # evidence
                         "DP-07",                # industry priority, no claims -> prior
                         "DP-04",                # unsupported and not a priority -> dropped
                         "EM-03: C3",            # rests only on the industry registry, not a priority -> dropped
                         "EM-01: C3",            # registry only, but a priority -> prior
                         "UM-02 - C1",           # evidence (a dash separator is accepted too)
                         "DP-08",                # duplicate without evidence -> evidence version kept
                         "DP-10: C1"],           # not in the taxonomy -> dropped
            "intervention": "sample_workflow: a sample quote workflow built from one real request",
            **(extra or {})})
        return answer([claim("C1", [ref(home, QUOTE)]),
                       claim("C2", [ref(job, JOB_QUOTE)], cls="reported_claim"),
                       claim("C3", [ref(r1, "Industry assumption about")], cls="hypothesis")], [o])
    return fn


# ================================================================ taxonomy and IDs (amendment §5, §13.1)
def test_existing_playbook_ids_keep_their_meaning_and_new_modules_get_tags():
    tax = load_taxonomy()
    assert {k: tax.tag(k) for k in ("PB-05", "PB-06", "PB-07", "PB-08", "PB-09", "PB-10", "PB-11")} == {
        "PB-05": "EM-01", "PB-06": "UM-03", "PB-07": "UM-02", "PB-08": "EM-02", "PB-09": "EM-03", "PB-10": "EM-04",
        "PB-11": "UM-01"}
    assert [tax.tag(k) for k in ("PB-01", "PB-02", "PB-03", "PB-04")] == [None] * 4
    assert set(tax.discovery) == {PlaybookId.PB01, PlaybookId.PB02, PlaybookId.PB03} and set(tax.value_first) == {PlaybookId.PB04}
    assert len(tax.patterns) == 9 and all(m.playbook is None for m in tax.patterns.values())     # patterns never run
    books = load_playbooks()
    assert all(m.playbook in books for m in [*tax.economic.values(), *tax.urgency.values()])
    assert [books[p].version for p in ("PB-01", "PB-02", "PB-04", "PB-05", "PB-06", "PB-07")] == ["1.0.0"] * 6   # history kept
    assert books[PlaybookId.PB03].version == "1.1.0"                                     # PB-03 now takes patterns


AMENDMENT_NAMES = {"Freight forwarding": "freight_forwarding", "Customs brokerage": "customs_brokerage",
                   "Accounting": "accounting", "Insurance brokers": "insurance_brokerage", "Equipment rental": "equipment_rental",
                   "Facility management": "facility_management", "Construction subcontractors": "construction_subcontracting",
                   "Testing laboratories": "testing_laboratories", "Certification agencies": "certification",
                   "Medical billing": "medical_billing", "Agricultural exporters": "agricultural_exports",
                   "Property management": "property_management", "Legal firms": "legal_services",
                   "Security services": "security_services", "Travel management": "travel_management",
                   "Waste management": "waste_management", "Market research": "market_research",
                   "Franchise operators": "franchise_operators"}


def test_industry_registry_matches_the_amendment_table():
    doc = (ROOT / "docs" / "prd-amendment-playbooks-v2.md").read_text()
    section = doc[doc.index("## 6."):doc.index("## 7.")]
    rows = re.findall(r"^\| ([A-Z][^|]+?) \| (DP[^|]+?) \| (EM[^|]+?) \| (UM[^|]+?) \|$", section, re.M)
    assert len(rows) == 18
    reg = load_registry()
    split = lambda s: [x.strip() for x in s.split(",")]                                  # noqa: E731
    for name, dp, em, um in rows:
        pri = reg.priorities(AMENDMENT_NAMES[name])
        assert (pri.patterns, pri.economic, pri.urgency) == (split(dp), split(em), split(um)), name


def test_registry_rejects_a_module_of_the_wrong_kind_and_unknown_industries_have_no_priorities():
    raw = yaml.safe_load(REGISTRY_PATH.read_text(encoding="utf-8"))
    raw["industries"]["accounting"]["intelligence"]["patterns"] = ["EM-01"]
    with pytest.raises(ValidationError):
        Registry.parse_json(raw)
    raw["industries"]["accounting"]["intelligence"]["patterns"] = ["DP-99"]
    with pytest.raises(ValidationError):
        Registry.parse_json(raw)
    del raw["industries"]["accounting"]["intelligence"]                             # additional industries may omit it
    assert Registry.parse_json(raw).priorities("accounting").modules() == []
    assert load_registry().priorities(None).modules() == [] and load_registry().priorities("bakery").modules() == []
    assert industry_priorities_line(load_registry(), None).endswith(": none")


def test_routing_config_allows_the_new_searching_module_only():
    data = EngineConfig.load().playbooks.to_json()
    assert data["searching"] == ["PB-01", "PB-02", "PB-06", "PB-11"]
    with pytest.raises(ValidationError):
        PlaybookConfig.parse_json({**data, "searching": [*data["searching"], "PB-08"]})
    with pytest.raises(ValidationError):                                                 # order must list all 11
        PlaybookConfig.parse_json({**data, "order": [p for p in data["order"] if p != "PB-10"]})


def test_opportunity_schema_is_compact_and_code_drops_unknown_values():
    base = opp("O1", ["C1"])
    OpportunityOut.parse_json(base)
    for bad in ({"outcomes": []}, {"outcomes": ["revenue_improvement"] * 4},
                {"mappings": [{"module": "DP-01", "claims": []}]}, {"dimensions": [{"name": "urgency", "score": 5}]}):
        with pytest.raises(ValidationError):                                 # objects are not accepted: strings only
            OpportunityOut.parse_json({**base, **bad})
    o = OpportunityOut.parse_json({**base, "outcomes": ["growth", "Revenue_Improvement"], "mappings": ["PB-01: C1", "hello"],
                                   "discovery": ["PB-05: C1"], "intervention": "free_lunch: on us"})
    discovery, mappings, iv, notes = ground_mapping(o, {"C1": gc("C1")}, priors=set(), taxonomy=load_taxonomy(), case_studies=True)
    assert (discovery, mappings, iv) == ([], [], None) and len(notes) == 4
    assert ground_outcomes(o) == (["revenue_improvement"], ["O1 outcomes: ['growth'] are not commercial outcomes, dropped"])
    none = OpportunityOut.parse_json({**base, "outcomes": ["growth"]})
    assert ground_outcomes(none)[0] == [] and "left unclassified" in ground_outcomes(none)[1][-1]


def test_dimension_strings_are_parsed_and_checked_by_code():
    o = OpportunityOut.parse_json({**opp("O1", ["C1"]), "dimensions": [
        "evidence_quality: 8 | C1, C2 | two sources", "urgency: null | | no dated reason", "commercial_value: 11 | C1 | too high",
        "evidence_quality: 2 | C9 | duplicate", "mood: 5 | C1 | not a dimension", "trust_potential = 4 | C3"]})
    d, notes = parse_dimensions(o)
    assert d["evidence_quality"] == {"score": 8, "rationale": "two sources", "claims": ["C1", "C2"]}
    assert d["urgency"]["score"] is None and d["commercial_value"]["score"] is None
    assert d["trust_potential"] == {"score": 4, "rationale": "", "claims": ["C3"]}
    assert d["reusable_potential"] == {"score": None, "rationale": "", "claims": []}                 # missing -> unknown
    assert any("'11' is not 0-10" in n for n in notes) and any("listed twice" in n for n in notes)
    assert any("not a dimension" in n for n in notes)


# ================================================================ grounding (amendment §6, §7)
def gc(key, basis=Basis.COMPANY_STATEMENT, contradicted=False):
    return GroundedClaim(key, "synthetic", Lens.WORK, Classification.INFERENCE, basis, contradicted, True, [])


def test_mapping_needs_company_evidence_or_an_industry_priority():
    claims = {"C1": gc("C1"), "C2": gc("C2", Basis.INDUSTRY_ASSUMPTION), "C3": gc("C3", contradicted=True)}
    o = OpportunityOut.parse_json({**opp("O1", ["C1"]), "mappings": [
        "EM-02: C2",                  # registry only, not a priority -> dropped
        "EM-01: C3, C9",              # contradicted or missing claims, but a priority -> industry prior
        "DP-03: C1"]})                # evidenced
    discovery, mappings, iv, notes = ground_mapping(o, claims, priors={"EM-01"}, taxonomy=load_taxonomy(), case_studies=True)
    assert [(m["module"], m["basis"], m["claims"]) for m in mappings] == [("DP-03", "evidence", ["C1"]),
                                                                          ("EM-01", "industry_prior", [])]
    assert any("EM-02: dropped" in n for n in notes)


def test_a_case_study_is_proposed_only_when_the_registry_has_one():
    o = OpportunityOut.parse_json({**opp("O1", ["C1"]), "intervention": "case_study: our freight case"})
    assert ground_mapping(o, {"C1": gc("C1")}, priors=set(), taxonomy=load_taxonomy(), case_studies=False)[2] is None
    assert ground_mapping(o, {"C1": gc("C1")}, priors=set(), taxonomy=load_taxonomy(), case_studies=True)[2] == {
        "type": "case_study", "note": "our freight case", "status": "proposed"}


def test_opportunities_with_the_same_constraint_and_a_shared_outcome_are_consolidated():
    cfg = EngineConfig.load().research
    d = dims(evidence_quality=(8, ["C1"]), commercial_value=(7, ["C1"]))
    a = {**opp("O1", ["C1"], d=d, category="capacity_expansion"), "outcomes": ["revenue_improvement"],
         "mappings": ["DP-09"]}
    b = {**opp("O2", ["C1"], d=d, category="revenue_recovery", desired="a different target state entirely"),
         "outcomes": ["revenue_improvement", "cost_optimization"],
         "mappings": ["DP-09: C1", "EM-01: C1"]}
    out = ResearchOutput.parse_json(answer([], [a, b]))
    [m], _ = ground_opportunities(out, {"C1": gc("C1")}, archetypes=set(), cfg=cfg, priors={"DP-09"})
    assert m.outcomes == ["revenue_improvement", "cost_optimization"]
    assert [(x["module"], x["basis"]) for x in m.mappings] == [("DP-09", "evidence"), ("EM-01", "evidence")]
    c = {**b, "key": "O2", "outcomes": ["risk_reduction"]}                               # no shared outcome: kept apart
    assert len(ground_opportunities(ResearchOutput.parse_json(answer([], [a, c])), {"C1": gc("C1")}, archetypes=set(),
                                    cfg=cfg)[0]) == 2


# ================================================================ research: one call, many mappings
def test_research_maps_many_modules_in_one_model_call_and_runs_nothing(db, make):
    rt, cid, co, llm = make(research=mapped_research())
    t = run(db, rt, cid, co)
    assert [c["worker"] for c in llm.calls].count("engine_research") == 1                # mapping is not execution
    assert playbook_tasks(db, co) == [] and t["result"]["playbook"]["activated"] is None
    [o] = opps(db, co)
    claim_of = {str(r["id"]): r for r in db.all("SELECT * FROM engine_claims WHERE company_id=%s", (co,))}
    assert o["outcomes"] == ["revenue_improvement", "capacity_expansion"]
    assert [(m["module"], m["kind"], m["basis"]) for m in o["mappings"]] == [
        ("DP-08", "pattern", "evidence"), ("UM-02", "urgency", "evidence"),
        ("DP-07", "pattern", "industry_prior"), ("EM-01", "economic", "industry_prior")]
    assert all(claim_of[c]["basis"] != "industry_assumption" for m in o["mappings"] for c in m["claims"])
    assert [d["playbook"] for d in o["discovery"]] == ["PB-01"] and set(o["discovery"][0]["claims"]) <= set(claim_of)
    assert o["intervention"] == {"type": "sample_workflow", "note": "a sample quote workflow built from one real request",
                                 "status": "proposed"}
    notes = research_row(db, co)["notes"]
    for dropped in ("mapping DP-04: dropped", "mapping EM-03: dropped", "'DP-10: C1': dropped", "discovery PB-02: dropped"):
        assert any(dropped in n for n in notes), dropped


def test_research_request_carries_the_industry_priorities_and_the_taxonomy(db, make):
    rt, cid, co, llm = make(research=mapped_research())
    run(db, rt, cid, co)
    call = next(c for c in llm.calls if c["worker"] == "engine_research")
    line = next(l for l in call["user"].splitlines() if l.startswith("Industry research priorities"))
    assert "never a company fact" in line and "company evidence overrides them" in line
    assert "DP-07 Exception economics" in line and "UM-03 Deadline-driven" in line and "EM-04" not in line
    assert "DP-05 Competitive asymmetry" in call["system"] and "UM-01 Contract renewal" in call["system"]
    text = load_file_prompt("engine_research").text
    assert load_file_prompt("engine_research").version == "v5"
    assert "Look beyond reported problems" in text and "Listing a module runs nothing" in text


def test_an_industry_prior_never_becomes_a_claim(db, make):
    rt, cid, co, llm = make(research=mapped_research())
    run(db, rt, cid, co)
    rows = db.all("SELECT * FROM engine_claims WHERE company_id=%s", (co,))
    assert [r["basis"] for r in rows if r["outreach_eligible"]] and all(
        not r["outreach_eligible"] for r in rows if r["basis"] == "industry_assumption")
    assert {r["classification"] for r in rows if r["basis"] == "industry_assumption"} == {"hypothesis"}


# ================================================================ routing (amendment §8)
@pytest.mark.parametrize("kind, pb, mode", [("economic_bottleneck", "PB-08", "template"),
                                            ("existing_expenditure", "PB-09", "template"),
                                            ("underutilized_resources", "PB-10", "template"),
                                            ("purchasing_window", "PB-11", "search")])
def test_new_gap_kinds_route_to_the_new_modules(db, pipeline, kind, pb, mode):
    search = FakeSearch()
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("the gap", "material", kind, query="fleet contract renewal")]), search=search)
    [task] = playbook_tasks(db, co)
    assert (task["scope"]["playbook_id"], task["scope"]["mode"]) == (pb, mode)
    done = work(db, rt)
    assert done["status"] == "completed", done["last_error"]
    assert (len(search.behaviour.calls) > 0) is (mode == "search")


def test_many_routable_gaps_still_run_one_playbook(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("spend", "critical", "existing_expenditure"),
                                               gap("assets", "critical", "underutilized_resources"),
                                               gap("flow", "material", "economic_bottleneck"),
                                               gap("renewal", "material", "purchasing_window", "contract renewal")]))
    assert len(playbook_tasks(db, co)) == 1
    assert len(gaps_of(db, co)) == 4


@pytest.mark.parametrize("url, resolved", [("https://news.example/tender", False), ("https://tenders.gov.ae/award-1", True)])
def test_purchasing_window_needs_an_official_or_company_source(db, pipeline, url, resolved):
    hits = [SearchHit(url=url, title="Synthetic Freight 1 LLC logistics contract with the port authority ends in March 2027",
                      snippet="Dubai tender to be reissued (FIXTURE).", published_at=FIXED_DAY)]

    def findings(user):
        label = sources_by_type(user)["search_result"][0]
        return [finding("C1", label, "logistics contract with the port authority ends in March 2027", cls="reported_claim")]
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("contract end date", "critical", "purchasing_window", "contract renewal")]),
                                   search=FakeSearch(hits), playbook=pb_answer(findings=findings))
    done = work(db, rt)
    assert done["status"] == "completed", done["last_error"]
    assert (gaps_of(db, co)[0]["status"] == "resolved") is resolved, runs(db, co)[0]["notes"]


def test_pb03_receives_the_mapped_patterns_and_hashes_them(db, make):
    rt, cid, co, llm = make(research=mapped_research(gaps=[gap("why quotes are slow", "critical", "root_cause")]))
    llm.responses["engine_playbook"] = pb_answer()
    run(db, rt, cid, co)
    done = work(db, rt)
    assert done["status"] == "completed", done["last_error"]
    system = next(c["system"] for c in llm.calls if c["worker"] == "engine_playbook")
    assert "DIAGNOSTIC PATTERNS mapped on this opportunity" in system
    assert "DP-08 Coordination tax" in system and "(supported by recorded claims)" in system
    assert "DP-07 Exception economics" in system and "(industry prior, not a company fact)" in system
    assert "EM-01" not in system.split("DIAGNOSTIC PATTERNS")[1]                         # only patterns go to PB-03
    [r] = runs(db, co)
    book = load_playbooks()[PlaybookId.PB03]
    assert r["playbook_id"] == "PB-03" and r["prompt_sha256"] != prompt_sha(load_file_prompt("engine_playbook").text, book)


def test_other_playbooks_get_no_pattern_block(db, make):
    rt, cid, co, llm = make(research=mapped_research(gaps=[gap("lost revenue", "critical", "revenue_impact")]))
    llm.responses["engine_playbook"] = pb_answer()
    run(db, rt, cid, co)
    work(db, rt)
    system = next(c["system"] for c in llm.calls if c["worker"] == "engine_playbook")
    assert "DIAGNOSTIC PATTERNS" not in system and "PLAYBOOK PB-05" in system


# ================================================================ provisional Desire, Urgency and Trust (amendment §9)
def test_provisional_assessment_never_invents_urgency_or_proof():
    o = {"value_hypothesis": "faster quotes", "outcomes": ["revenue_improvement"], "intervention": None, "mappings": [],
         "dimensions": {"commercial_value": {"score": 7, "claims": ["a"]}, "urgency": {"score": 6, "claims": ["x"], "rationale": "r"}}}
    p = provisional(o, evidenced={"a"})
    assert p["provisional"] and p["urgency"]["status"] == "unknown" and p["trust"]["status"] == "none"
    assert provisional(o, evidenced={"a", "x"})["urgency"]["status"] == "indicated"
    o2 = {**o, "dimensions": {}, "intervention": {"type": "sample_workflow", "note": "n", "status": "proposed"},
          "mappings": [{"module": "UM-02", "kind": "urgency", "basis": "evidence", "claims": ["a"]},
                       {"module": "UM-01", "kind": "urgency", "basis": "industry_prior", "claims": []}]}
    p2 = provisional(o2, evidenced={"a"})
    assert p2["urgency"] == {"status": "indicated", "modules": ["UM-02"],
                             "note": "an urgency module cites company evidence; not verified"}
    assert p2["trust"]["status"] == "proposed" and p2["urgency"]["status"] != "evidenced"
    assert provisional({**o2, "mappings": o2["mappings"][1:]}, evidenced={"a"})["urgency"]["status"] == "unknown"


# ================================================================ opportunity page (amendment §13.7)
@pytest.fixture
def client(db, policy):
    from dentrebair.api.app import create_app
    from tests.conftest import make_settings
    from tests.helpers import make_rt
    return TestClient(create_app(make_rt(db, make_settings(), policy)))


def test_page_shows_mapped_versus_executed_and_the_other_opportunities(db, make, client):
    second = {**opp("O2", ["C1"], d=dims(evidence_quality=(4, ["C1"]), commercial_value=(3, ["C1"])),
                    title="Shipment status updates", category="customer_experience", process="telling customers where shipments are",
                    constraint="a coordinator phones each customer"), "outcomes": ["capacity_expansion"]}

    def research(user):
        out = mapped_research(gaps=[gap("why quotes are slow", "critical", "root_cause")])(user)
        out["opportunities"].append(second)
        return out
    rt, cid, co, llm = make(research=research)
    llm.responses["engine_playbook"] = pb_answer()
    run(db, rt, cid, co)
    work(db, rt)
    [best, other] = opps(db, co)
    r = client.get(f"/engine/opportunities/{best['id']}")
    assert r.status_code == 200, r.text[:300]
    page = r.text
    assert "Intelligence mapping" in page and "Revenue improvement, Capacity expansion" in page
    assert "DP-08 Coordination tax" in page and "Company evidence" in page and "Guidance in the PB-03 run" in page
    assert "Industry priority, not a company fact" in page and "EM-01 Revenue leakage" in page
    assert "(PB-05)" in page and "Not run" in page                                     # mapped, never executed
    assert "PB-03 Diagnostic, version 1.1.0" in page                                    # executed
    assert "Proposed: Sample workflow" in page and "Provisional: from research only" in page
    assert "Other opportunities at" in page and "Shipment status updates" in page and "Provisional" in page


def test_page_still_renders_an_opportunity_stored_before_mapping_existed(db, make, client):
    rt, cid, co, llm = make()
    run(db, rt, cid, co)
    [o] = opps(db, co)
    db.run("UPDATE engine_opportunities SET outcomes='[]', discovery='[]', mappings='[]', intervention=NULL WHERE id=%s", (o["id"],))
    page = client.get(f"/engine/opportunities/{o['id']}").text
    assert "Not classified (researched before this field existed)" in page
    assert "No modules mapped (researched before mapping existed)." in page and "No playbook has run" in page


def test_old_gap_kinds_and_runs_stay_valid(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]))
    work(db, rt)
    [r] = runs(db, co)
    assert r["playbook_id"] == "PB-03" and {k.value for k in GapKind} >= {"root_cause", "deadline", "revenue_impact"}
    assert Decimal(r["cost_usd"]) >= 0 and rt.budget.spent(cid, company_id=co, stage=Stage.PLAYBOOK, kind="searches") == 0
