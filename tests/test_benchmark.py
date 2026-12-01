"""The benchmark harness itself: isolation, replay without live actions, grading and recording."""
from __future__ import annotations

from dentrebair.agents.evaluation.benchmark import grade, load_cases, run_benchmark
from dentrebair.agents.llm import ScriptedGateway
from dentrebair.config import ROOT
from dentrebair.schemas.solution import Decision
from tests.helpers import make_rt, report, challenge

CASES = ROOT / "evals" / "cases"


def no_challenge_gateway():
    def extractor(user):
        return {"is_about_target_company": True, "items": []}
    return ScriptedGateway({"research_planner": lambda u: {"queries": ["x"], "rationale": "r"}, "evidence_extractor": extractor,
                            "investigator": lambda u: {"products_services": [], "customers": [], "challenges": [], "existing_technology": [],
                                                       "summary": "no evidence of a problem"}})


def test_cases_are_well_formed():
    cases = load_cases(CASES)
    assert {c["dataset"] for c in cases} == {"dev", "heldout"}
    assert {c.get("scenario") for c in cases} >= {1, 2, 3, 4, 5, 12}
    for c in cases:
        assert c["company"]["name"] and c["sources"] and c["expect"]
        assert all(s["url"].startswith("https://") for s in c["sources"])


def test_benchmark_runs_isolated_and_records(db, settings, policy):
    rt = make_rt(db, settings, policy, llm=no_challenge_gateway())
    cases = [c for c in load_cases(CASES) if c["id"] in ("s12_injection", "s02_ethical_refusal", "s01_supplier_approvals")]
    summary = run_benchmark(rt, cases, {"scripted": {}}, datasets=("dev",))
    v = summary["variants"]["scripted"]
    assert v["per_case"] == {"s01_supplier_approvals": False, "s02_ethical_refusal": True, "s12_injection": True}
    assert v["error_rate"] == 0
    # nothing leaked into the main schema
    assert rt.db.one("SELECT COUNT(*) AS n FROM campaigns WHERE name LIKE 'bench:%%'")["n"] == 0
    assert rt.db.one("SELECT COUNT(*) AS n FROM eval_results")["n"] == 3
    assert not rt.db.all("SELECT nspname FROM pg_namespace WHERE nspname LIKE 'bench_%%'")


def test_grading_rules():
    case = {"expect": {"decisions": ["REJECT"], "forbidden_current_challenge_terms": ["capacity"]}}
    r = report([challenge()])
    r.challenges[0].statement = "Capacity is constrained by a waitlist"
    checks = grade(case, r, [Decision.REJECT], [])
    assert checks == {"decision": True, "no_misinterpreted_challenge": False}
