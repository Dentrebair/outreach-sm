"""Phase 4 acceptance tests: verification, solution engineering and economics (AT-31 to AT-37; D-050).

Models are scripted and providers are mocks labelled FIXTURE; nothing external is called.
"""
from __future__ import annotations

import re
from decimal import Decimal

import pytest
from pydantic import ValidationError

from dentrebair.config import ROOT
from dentrebair.engine import economics as econ
from dentrebair.engine.capabilities import load_capabilities
from dentrebair.engine.config import CostRange
from dentrebair.engine.enums import Basis, ClaimCheck, Classification, OpportunityReason, Stage, Verdict
from dentrebair.engine.providers.base import SearchHit
from dentrebair.engine.providers.mocks import FIXED_DAY
from dentrebair.engine.verification import ClaimInfo, decide, select_opportunity
from tests.test_engine_playbooks import (ELIGIBLE, QUOTE, gap, gaps_of, opportunity, pb_answer, pipeline,  # noqa: F401
                                         playbook_tasks, research_with, work)
from tests.test_engine_research import (REVIEW_TEXT, FakeSearch, answer, claim, dims, make, opp, ref,  # noqa: F401
                                        sources_by_type)

pytestmark = [pytest.mark.critical, pytest.mark.usefixtures("web_search_on")]   # these test the search code (D-074 turned it off by default)

REVIEW_QUOTE = "nobody told me where my shipment was for a week"


# ---------------------------------------------------------------- scripted models
def k_labels(user):
    return re.findall(r"^(K\d+) \[", user, re.M)


def e_label(user, needle):
    """The E label of the wrapped source whose text contains `needle`."""
    for block in user.split("</untrusted_source>"):
        m = re.search(r"\n(E\d+) \| ", block)
        if m and needle in block:
            return m.group(1)
    raise AssertionError(f"no source containing {needle!r}")


def verifier(*, checks=None, contradictions=(), existing=("none_found", ()), verdict="supported", feasibility="feasible",
             non_ai="insufficient", echo=None):
    """checks: K-label -> status (default confirmed). contradictions/existing evidence: (needle, quote, claims) tuples."""
    def fn(user):
        oid = re.search(r"^opportunity_id: (\S+)$", user, re.M).group(1)
        ks = k_labels(user)
        return {"opportunity_id": echo or oid,
                "claim_checks": [{"claim": k, "status": (checks or {}).get(k, "confirmed"), "note": ""} for k in ks],
                "contradictions": [{"source": e_label(user, n), "quote": q, "about": "synthetic", "claims": list(cl)}
                                   for n, q, cl in contradictions],
                "existing_solution": {"status": existing[0], "note": "",
                                      "evidence": [{"source": e_label(user, n), "quote": q} for n, q in existing[1]]},
                "better_explanation": None, "non_ai_alternative": {"status": non_ai, "note": ""},
                "feasibility": {"status": feasibility, "note": ""}, "urgency": {"status": "unknown", "note": ""},
                "economics": {"status": "unknown", "note": ""}, "verdict": verdict, "reason": "synthetic"}
    return fn


def option(kind, sufficient=None):
    return {"kind": kind, "description": f"synthetic {kind}", "sufficient": sufficient, "why": "synthetic"}


def solution(*, options=None, recommended="conventional_automation", capabilities=("workflow_automation",), trust=(),
             inputs=(), figures=None, echo=None):
    def fn(user):
        oid = re.search(r"^opportunity_id: (\S+)$", user, re.M).group(1)
        return {"opportunity_id": echo or oid, "current_process": "Quotes typed by hand from emails.",
                "proposed_process": "Quote requests captured in a form and priced from a rate table.",
                "eliminated_work": ["retyping emails"], "outcome": "Same-day quotes.",
                "steps": {"question_requirements": "Is every field needed?", "unnecessary_work": ["retyping"],
                          "simplify": "one form", "accelerate": "rate table", "automate": "draft the quote"},
                "options": options or [option("no_change", False), option("process_redesign", False),
                                       option("conventional_automation", True), option("ai", True)],
                "recommended": recommended, "capabilities": list(capabilities), "human_judgment": "staff approve each quote",
                "integrations": [], "data": [], "exceptions": [], "security": [], "dependencies": [],
                "validation_questions": ["How many quotes a week?"], "trust": list(trust), "economics_inputs": list(inputs),
                "model_figures": figures}
    return fn


def review_research(user):
    """One opportunity resting on a single customer review (reported claim), eligible by its scores."""
    rv = sources_by_type(user)["maps_review"][0]
    return answer([claim("C1", [ref(rv, REVIEW_QUOTE)], cls="reported_claim", text="A customer was not told where a shipment was")],
                  [opp("O1", ["C1"], d=dims(evidence_quality=(8, ["C1"]), commercial_value=(7, ["C1"])), gaps=[])])


@pytest.fixture
def flow(db, make):
    """Research (no playbook) -> verify queued; returns a runner for the remaining tasks."""
    def _go(*, research=None, verify=None, sol=None, search=None, gaps=None):
        rt, cid, co, llm = make(research=research or research_with((ELIGIBLE, gaps or [])), search=search)
        llm.responses.update({"engine_verification": verify or verifier(), "engine_solution": sol or solution()})
        from tests.test_engine_research import run as run_research
        t = run_research(db, rt, cid, co)
        return rt, cid, co, llm, t
    return _go


def task_of(db, co, kind):
    return db.one("SELECT * FROM engine_research_tasks WHERE company_id=%s AND kind=%s ORDER BY created_at DESC LIMIT 1", (co, kind))


def verification(db, co):
    return db.one("SELECT v.* FROM engine_verifications v WHERE company_id=%s ORDER BY created_at DESC LIMIT 1", (co,))


def solution_row(db, co):
    return db.one("SELECT * FROM engine_solutions WHERE company_id=%s ORDER BY created_at DESC LIMIT 1", (co,))


def ci(role="current_state", cls=Classification.REPORTED_CLAIM, basis=Basis.CUSTOMER_EXPERIENCE, ev="e1"):
    return ClaimInfo("id-" + ev, role, "synthetic", cls, basis, False, True,
                     [{"evidence_id": ev, "label": "E1", "relation": "supports", "quote": "q"}])


C = ClaimCheck.CONFIRMED


# ================================================================ schema and registry
def test_sql_check_lists_match_enums(db):
    sql = (ROOT / "migrations" / "016_engine_verification.sql").read_text()

    def values(after):
        block = sql[sql.index(after):]
        return set(re.findall(r"'([a-z_]+)'", block[: block.index(")")]))
    assert values("verdict            text NOT NULL CHECK (verdict IN") == {v.value for v in Verdict}
    from tests.test_engine_screening import check_values
    assert check_values(db, "engine_opportunities_termination_check") == {r.value for r in OpportunityReason}
    assert values("verification text CHECK (verification IN") == {c.value for c in ClaimCheck}


def test_registry_holds_only_site_proof_with_links():
    reg = load_capabilities()
    assert set(reg.case_studies) == {"infinity-realty-telegram-leads", "westinghouse-dental-scheduling",
                                     "stenstrom-consulting-knowledge-base", "d2c-technologies-competitor-monitoring",
                                     "mimo-hospitality-kitchen-planning"}
    assert all(c.url.startswith("https://dentrebair.com/case-studies/") for c in reg.case_studies.values())
    assert reg.case_studies["stenstrom-consulting-knowledge-base"].stats[0].value == "10 days → 16 hrs"
    assert reg.capability_defaults.operator_confirmed is False and reg.capability_defaults.limitations is None
    # D-051: services are plain labels, not linked to case studies or guides
    assert all(isinstance(label, str) for label in reg.capabilities.values())
    assert "proof" not in reg.summary() and "Westinghouse" in reg.summary()


# ================================================================ code's verdict (AT-31 to AT-33)
def test_at33_no_contradiction_found_is_not_proof():
    d = decide({"K1": ci()}, {"K1": C}, [], ("none_found", 0), "feasible", Verdict.SUPPORTED)
    assert d.verdict == Verdict.VALIDATION_FIRST


def test_at33_nothing_confirmed_is_insufficient_whatever_the_model_says():
    d = decide({"K1": ci()}, {}, [], ("none_found", 0), "feasible", Verdict.SUPPORTED)
    assert (d.verdict, d.reason) == (Verdict.INSUFFICIENT_EVIDENCE, OpportunityReason.INSUFFICIENT_EVIDENCE)


def test_supported_needs_a_company_statement_or_two_independent_sources():
    stmt = ci(cls=Classification.VERIFIED_FACT, basis=Basis.COMPANY_STATEMENT)
    assert decide({"K1": stmt}, {"K1": C}, [], ("none_found", 0), "feasible", Verdict.SUPPORTED).verdict == Verdict.SUPPORTED
    two = {"K1": ci(ev="e1"), "K2": ci(ev="e2")}
    assert decide(two, {"K1": C, "K2": C}, [], ("none_found", 0), "feasible", Verdict.SUPPORTED).verdict == Verdict.SUPPORTED
    same = {"K1": ci(ev="e1"), "K2": ci(ev="e1")}
    assert decide(same, {"K1": C, "K2": C}, [], ("none_found", 0), "feasible", Verdict.SUPPORTED).verdict == Verdict.VALIDATION_FIRST


def test_hypotheses_supporting_claims_and_industry_assumptions_never_confirm():
    claims = {"K1": ci(cls=Classification.HYPOTHESIS), "K2": ci(role="supporting", ev="e2"),
              "K3": ci(basis=Basis.INDUSTRY_ASSUMPTION, ev="e3")}
    d = decide(claims, {k: C for k in claims}, [], ("none_found", 0), "feasible", Verdict.SUPPORTED)
    assert d.verdict == Verdict.INSUFFICIENT_EVIDENCE


def test_model_can_lower_but_not_raise_and_cannot_reject_without_evidence():
    stmt = {"K1": ci(cls=Classification.VERIFIED_FACT, basis=Basis.COMPANY_STATEMENT)}
    assert decide(stmt, {"K1": C}, [], ("none_found", 0), "feasible", Verdict.VALIDATION_FIRST).verdict == Verdict.VALIDATION_FIRST
    d = decide(stmt, {"K1": C}, [], ("none_found", 0), "feasible", Verdict.CONTRADICTED)
    assert d.verdict == Verdict.INSUFFICIENT_EVIDENCE and any("quoted no contradicting source" in r for r in d.reasons)


def test_doubtful_feasibility_caps_at_validation_first():
    stmt = {"K1": ci(cls=Classification.VERIFIED_FACT, basis=Basis.COMPANY_STATEMENT)}
    assert decide(stmt, {"K1": C}, [], ("none_found", 0), "doubtful", Verdict.SUPPORTED).verdict == Verdict.VALIDATION_FIRST


def test_at31_adequate_existing_solution_needs_evidence_to_reject():
    stmt = {"K1": ci(cls=Classification.VERIFIED_FACT, basis=Basis.COMPANY_STATEMENT)}
    d = decide(stmt, {"K1": C}, [], ("adequate", 1), "feasible", Verdict.SUPPORTED)
    assert (d.verdict, d.reason) == (Verdict.CONTRADICTED, OpportunityReason.ADEQUATE_SOLUTION)
    assert decide(stmt, {"K1": C}, [], ("adequate", 0), "feasible", Verdict.SUPPORTED).verdict == Verdict.VALIDATION_FIRST


def test_at32_contradicted_core_claim_rejects_weaker_contradictions_cap():
    stmt = ci(cls=Classification.VERIFIED_FACT, basis=Basis.COMPANY_STATEMENT)
    claims = {"K1": stmt, "K2": ci(ev="e2"), "K3": ci(role="supporting", ev="e3")}
    # disproved (judged contradicted and a grounded quote names it) with no core claim left confirmed: rejected
    gone = decide(claims, {"K1": ClaimCheck.UNSUPPORTED, "K2": ClaimCheck.CONTRADICTED}, [{"claims": ["K2"]}],
                  ("none_found", 0), "feasible", Verdict.SUPPORTED)
    assert (gone.verdict, gone.reason) == (Verdict.CONTRADICTED, OpportunityReason.CONTRADICTED)
    # live case 2026-12-08 (2nd run): one core claim disproved while others stand confirmed is validation-first, not
    # rejected; the disproved claim itself is downgraded by the caller and never used in outreach
    partly = decide(claims, {"K1": C, "K2": ClaimCheck.CONTRADICTED}, [{"claims": ["K2"]}], ("none_found", 0), "feasible",
                    Verdict.SUPPORTED)
    assert (partly.verdict, partly.reason) == (Verdict.VALIDATION_FIRST, None)
    assert any("contradicts core claims K2" in w for w in partly.reasons)
    # a quote against a different claim does not disprove K2
    elsewhere = decide(claims, {"K1": ClaimCheck.UNSUPPORTED, "K2": ClaimCheck.CONTRADICTED}, [{"claims": ["K3"]}],
                       ("none_found", 0), "feasible", Verdict.SUPPORTED)
    assert elsewhere.verdict == Verdict.INSUFFICIENT_EVIDENCE and elsewhere.reason == OpportunityReason.INSUFFICIENT_EVIDENCE
    # the verifier's own "contradicted", backed by a grounded quote, rejects even with core claims confirmed
    judged = decide(claims, {"K1": C}, [{"claims": ["K3"]}], ("none_found", 0), "feasible", Verdict.CONTRADICTED)
    assert (judged.verdict, judged.reason) == (Verdict.CONTRADICTED, OpportunityReason.CONTRADICTED)
    # live case 2026-12-08: a quote cited against a core claim the verifier only judged overstated weakens, not disproves
    weakened = decide(claims, {"K1": C, "K2": ClaimCheck.OVERSTATED}, [{"claims": ["K2"]}], ("none_found", 0), "feasible",
                      Verdict.VALIDATION_FIRST)
    assert (weakened.verdict, weakened.reason) == (Verdict.VALIDATION_FIRST, None)
    side = decide(claims, {"K1": C}, [{"claims": ["K3"]}], ("none_found", 0), "feasible", Verdict.SUPPORTED)
    assert side.verdict == Verdict.VALIDATION_FIRST
    no_quote = decide(claims, {"K1": C, "K2": ClaimCheck.CONTRADICTED}, [], ("none_found", 0), "feasible", Verdict.SUPPORTED)
    assert no_quote.verdict == Verdict.VALIDATION_FIRST                        # K1 alone: a contradicted claim needs a quote to reject


# ================================================================ verification task
def test_eligible_opportunity_without_a_playbook_is_verified_and_gets_a_solution(db, flow):
    rt, cid, co, llm, t = flow()
    assert t["result"]["playbook"]["verification"]["queued"] is True
    v = work(db, rt)
    assert (v["kind"], v["status"]) == ("verify", "completed"), v["last_error"]
    ver = verification(db, co)
    assert ver["verdict"] == "supported"                                    # the homepage states it: verified fact
    assert opportunity(db, co, "Opportunity 1")["verdict"] == "supported"
    s = work(db, rt)
    assert (s["kind"], s["status"]) == ("solution", "completed"), s["last_error"]
    assert solution_row(db, co)["verification_id"] == ver["id"]
    assert [c["worker"] for c in llm.calls if c["worker"].startswith("engine_v")] == ["engine_verification"]


def test_verifier_runs_on_a_different_model_family(db, flow):
    rt, cid, co, llm, t = flow()
    work(db, rt)
    call = next(c for c in llm.calls if c["worker"] == "engine_verification")
    assert call["tier"] == "verifier" == rt.cfg.verification.model_tier
    from dentrebair.config import get_policy
    assert not any(m.startswith("anthropic/") for m in get_policy().get("models.verifier"))


def test_engine_prompts_state_the_field_limits_the_grammar_drops(db, flow):
    """D-050: `relax_schema` removes maxLength/maxItems from the provider grammar and no schema is in the system
    message, so the limits must be written out or the model cannot keep to them."""
    from dentrebair.engine.llm import limits_note
    from dentrebair.engine.verification import VerifierOutput
    note = limits_note(VerifierOutput)
    assert "- claim_checks[].note: at most 300 characters" in note                # nested through a $ref
    assert "- existing_solution.evidence: at most 3 items" in note
    assert "- better_explanation: at most 400 characters" in note                 # through anyOf (nullable)
    assert "- reason: at most 500 characters" in note
    rt, cid, co, llm, t = flow()
    work(db, rt)
    call = next(c for c in llm.calls if c["worker"] == "engine_verification")
    assert note in call["system"] and note not in call["user"]


def test_at33_single_review_is_validation_first_even_when_the_verifier_says_supported(db, flow):
    rt, cid, co, llm, t = flow(research=review_research)
    work(db, rt)
    ver = verification(db, co)
    assert (ver["verdict"], ver["model_verdict"]) == ("validation_first", "supported")
    assert task_of(db, co, "solution")["status"] == "queued"


def test_insufficient_evidence_goes_to_monitor_and_gets_no_solution(db, flow):
    rt, cid, co, llm, t = flow(verify=verifier(checks={"K1": "unsupported"}))
    work(db, rt)
    o = opportunity(db, co, "Opportunity 1")
    assert (o["state"], o["termination_reason"], o["verdict"]) == ("monitor", "insufficient_evidence", "insufficient_evidence")
    c = db.one("SELECT * FROM engine_claims WHERE company_id=%s", (co,))
    assert (c["verification"], c["outreach_eligible"]) == ("unsupported", False)            # never used in outreach
    assert task_of(db, co, "solution") is None


def test_at31_adequate_existing_solution_found_by_search_rejects_the_opportunity(db, flow):
    hits = [SearchHit(url="https://synthetic-freight-1.example/portal", title="Synthetic Freight 1 LLC online quote portal",
                      snippet="Instant online freight quotes for every customer (FIXTURE).", published_at=FIXED_DAY)]
    search = FakeSearch(hits)
    rt, cid, co, llm, t = flow(search=search, verify=verifier(
        existing=("adequate", [("online quote portal", "Instant online freight quotes for every customer")]),
        verdict="contradicted"))
    work(db, rt)
    assert len(search.behaviour.calls) == 1                                       # one contradiction-focused search
    o = opportunity(db, co, "Opportunity 1")
    assert (o["state"], o["termination_reason"]) == ("rejected", "adequate_solution")
    assert verification(db, co)["existing_solution"]["evidence"][0]["url"] == "https://synthetic-freight-1.example/portal"
    assert task_of(db, co, "solution") is None


def test_verification_search_uses_the_existing_solutions_gap_query(db, flow):
    search = FakeSearch()
    rt, cid, co, llm, t = flow(search=search, gaps=[gap("current tools", "material", "existing_solutions", "quote software")])
    work(db, rt)
    [(_, req)] = search.behaviour.calls
    assert req.query == '"Synthetic Freight 1 LLC" quote software'
    assert rt.budget.spent(cid, company_id=co, stage=Stage.VERIFICATION, kind="searches") == 1


def test_at32_grounded_contradiction_rejects_and_ungrounded_is_ignored(db, flow):
    hits = [SearchHit(url="https://news.example/sf1", title="Synthetic Freight 1 LLC launches instant quotes",
                      snippet="Quotes are now generated automatically in seconds for Dubai importers (FIXTURE).", published_at=FIXED_DAY)]
    rt, cid, co, llm, t = flow(search=FakeSearch(hits), verify=verifier(
        checks={"K1": "contradicted"}, contradictions=[("launches instant quotes", "Quotes are now generated automatically", ["K1"])],
        verdict="contradicted"))
    work(db, rt)
    o = opportunity(db, co, "Opportunity 1")
    assert (o["state"], o["termination_reason"]) == ("rejected", "contradicted")
    [contra] = verification(db, co)["contradictions"]
    assert contra["quote"] == "Quotes are now generated automatically"


def test_invented_contradiction_quote_does_not_reject(db, flow):
    rt, cid, co, llm, t = flow(verify=verifier(contradictions=[(QUOTE, "we already automated all quotes", ["K1"])],
                                               verdict="contradicted"))
    work(db, rt)
    ver = verification(db, co)
    assert ver["contradictions"] == [] and ver["verdict"] == "insufficient_evidence"
    assert any("quote not found" in n for n in ver["notes"])


def test_verifier_echoing_another_opportunity_is_rejected(db, flow):
    rt, cid, co, llm, t = flow(verify=verifier(echo="00000000-0000-0000-0000-000000000000"))
    v = work(db, rt)
    assert (v["status"], v["termination_reason"]) == ("failed", "invalid_model_output")
    assert verification(db, co) is None


@pytest.mark.usefixtures("threshold_70")          # its below-threshold fixture scores 45 (D-076 lowered the threshold to 40)
def test_playbook_opportunity_is_verified_after_its_playbook(db, pipeline):
    below = dict(evidence_quality=(5, ["C1"]), commercial_value=(4, ["C1"]))
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("tools", "material", "existing_solutions")]),
                                   (below, [gap("root cause", "critical", "root_cause")]))
    act = t["result"]["playbook"]["activated"]
    assert (act["opportunity"], act["tier"]) == ("Opportunity 2", "auto_exception")
    assert task_of(db, co, "verify") is None                                    # verification waits for the playbook
    done = work(db, rt)
    assert done["kind"] == "playbook" and done["result"]["verification"]["opportunity"] == "Opportunity 2"
    assert str(select_opportunity(db, cid, co)["id"]) == act["opportunity_id"]   # enriched beats the higher-scored eligible


def test_verification_is_not_queued_while_a_playbook_waits(db, pipeline):
    rt, cid, co, llm, t = pipeline((ELIGIBLE, [gap("root cause", "critical", "root_cause")]))
    assert playbook_tasks(db, co)[0]["status"] == "queued"
    from dentrebair.engine.verification import queue_verification
    assert queue_verification(db, cid, co) == {"queued": False, "reason": "a playbook is still queued"}   # e.g. `engine verify`
    assert task_of(db, co, "verify") is None


@pytest.mark.usefixtures("threshold_70")          # its below-threshold fixture scores 45 (D-076 lowered the threshold to 40)
def test_no_eligible_or_exception_opportunity_means_no_verification(db, flow):
    below = dict(evidence_quality=(5, ["C1"]), commercial_value=(4, ["C1"]))
    rt, cid, co, llm, t = flow(research=research_with((below, [gap("tools", "material", "existing_solutions")])))
    assert t["result"]["playbook"]["verification"] == {"queued": False, "reason": "no eligible, enriched or exception opportunity"}


# ================================================================ economics (AT-34, AT-35)
def inp(key, base, basis="assumption", claim=None, low=None, high=None):
    return econ.EconInput(key=key, low=low, base=base, high=high, basis=basis, claim=claim, note="synthetic")


def test_at35_code_computes_every_figure():
    inputs, _ = econ.check_inputs([inp("volume_per_month", 400), inp("minutes_saved_per_item", 9),
                                   inp("loaded_hourly_cost_usd", 12), inp("cash_cost_removed_per_month_usd", 300),
                                   inp("recurring_cost_per_month_usd", 50), inp("oversight_hours_per_month", 5),
                                   inp("error_handling_cost_per_month_usd", 10), inp("affected_opportunities_per_month", 20),
                                   inp("recoverable_fraction", 0.25), inp("conversion_probability", 0.5),
                                   inp("average_transaction_value_usd", 800)], {})
    r = econ.compute(inputs, {"low": None, "base": Decimal("1500"), "high": None})
    b = r["scenarios"]["base"]
    assert b["time_saved_hours_per_month"] == "60.00" and b["time_value_per_month_not_cash"] == "720.00"
    assert b["operating_cost_per_month"] == "120.00" and b["net_cash_per_month"] == "180.00"
    assert b["payback_months"] == "8.33"                                        # 1500 / 180; time value is not cash
    assert b["revenue_recovery_per_month_potential"] == "2000.00"
    # D-056: figures resting on assumed inputs are E2 scenarios, never a computed return (E3)
    assert r["roi"].startswith("scenario only: assumed cash_cost_removed_per_month_usd") and r["basis"] == "assumption-based"
    assert r["scenarios"]["low"]["payback_months"] is None                      # unknown low inputs stay unknown


def test_at34_unknown_financial_data_gives_no_figures_and_blocks_roi():
    inputs, _ = econ.check_inputs([inp("volume_per_month", 400), inp("minutes_saved_per_item", None)], {})
    r = econ.compute(inputs, None)
    assert all(v is None for v in r["scenarios"]["base"].values())
    assert r["roi"].startswith("blocked: unknown") and "implementation_cost" in r["roi"]


def test_at35_model_arithmetic_is_discarded_and_unsupported_roi_noted():
    inputs, _ = econ.check_inputs([inp("cash_cost_removed_per_month_usd", 300)], {})
    r = econ.compute(inputs, None)
    notes = econ.compare_model(r, econ.ModelFigures(monthly_cash_benefit_usd=5000, payback_months=1))
    assert len(notes) == 2 and all("not used" in n or "discarded" in n for n in notes)
    assert r["scenarios"]["base"]["payback_months"] is None


def test_evidenced_input_must_be_stated_by_a_usable_claim():
    claims = {"K1": {"usable": True, "text": "We handle 1,200 shipments a month"}, "K2": {"usable": False, "text": "300 quotes"}}
    inputs, notes = econ.check_inputs([inp("volume_per_month", 1200, "evidenced", "K1"),
                                       inp("affected_opportunities_per_month", 300, "evidenced", "K2"),
                                       inp("average_transaction_value_usd", 950, "evidenced", "K1")], claims)
    assert inputs["volume_per_month"]["basis"] == "evidenced"
    assert inputs["affected_opportunities_per_month"]["basis"] == "assumption"
    assert inputs["average_transaction_value_usd"]["basis"] == "assumption" and len(notes) == 2


def test_impossible_fraction_is_unknown_and_negative_inputs_are_refused():
    inputs, notes = econ.check_inputs([inp("conversion_probability", 1.7)], {})
    assert inputs["conversion_probability"]["base"] is None and notes
    with pytest.raises(ValidationError):
        inp("volume_per_month", -5)


def test_running_cost_above_cash_saved_means_no_payback():
    inputs, _ = econ.check_inputs([inp("cash_cost_removed_per_month_usd", 40), inp("recurring_cost_per_month_usd", 50),
                                   inp("oversight_hours_per_month", 0), inp("loaded_hourly_cost_usd", 10),
                                   inp("error_handling_cost_per_month_usd", 0)], {})
    r = econ.compute(inputs, {"low": Decimal(1), "base": Decimal(1), "high": Decimal(1)})
    assert r["scenarios"]["base"]["payback_months"] is None and r["roi"].startswith("no payback")


# ================================================================ solution (AT-36, AT-37, bias checks)
def run_solution(db, rt):
    v = work(db, rt)
    assert v["kind"] == "verify" and v["status"] == "completed", v["last_error"]
    s = work(db, rt)
    assert s["kind"] == "solution" and s["status"] == "completed", s["last_error"]
    return s


def test_at36_only_registry_proof_is_cited_with_its_link(db, flow):
    trust = [{"kind": "case_study", "key": "stenstrom-consulting-knowledge-base", "description": "x", "relevance": "knowledge work"},
             {"kind": "case_study", "key": "acme-freight-90-percent", "description": "x", "relevance": "x"},
             {"kind": "guide", "key": "compare-truck-quotes", "description": "x", "relevance": "quotes"}]
    rt, cid, co, llm, t = flow(sol=solution(trust=trust))
    run_solution(db, rt)
    sol = solution_row(db, co)
    assert [x["registry"]["key"] for x in sol["trust"]] == ["stenstrom-consulting-knowledge-base", "compare-truck-quotes"]
    assert sol["trust"][0]["registry"]["url"] == "https://dentrebair.com/case-studies/stenstrom-consulting-knowledge-base"
    assert sol["trust"][0]["registry"]["stats"][0] == {"value": "10 days → 16 hrs", "label": "to deliver to a client"}
    assert any("acme-freight-90-percent" in n and "never claimed" in n for n in sol["notes"])


def test_at37_artifacts_not_yet_created_are_labelled_proposed(db, flow):
    trust = [{"kind": "sample_workflow", "key": None, "description": "a sample quote workflow", "relevance": "x"},
             {"kind": "working_demonstration", "key": None, "description": "our live quoting demo", "relevance": "x"}]
    rt, cid, co, llm, t = flow(sol=solution(trust=trust))
    run_solution(db, rt)
    assert [x["status"] for x in solution_row(db, co)["trust"]] == ["proposed", "proposed"]


def test_capabilities_outside_the_listed_services_are_kept_and_marked_unlisted(db, flow):
    """D-051: a solution may need more than Dentrebair's listed services; nothing is dropped, and anything unlisted is
    marked so it is never presented as an established service."""
    rt, cid, co, llm, t = flow(sol=solution(capabilities=("workflow_automation", "Shared ticket queue setup",
                                                          "Workflow automation")))
    run_solution(db, rt)
    sol = solution_row(db, co)
    assert [(c["key"], c["label"], c["listed"]) for c in sol["capabilities"]] == [
        ("workflow_automation", "Workflow automation", True), (None, "Shared ticket queue setup", False)]
    assert all(c["operator_confirmed"] is False for c in sol["capabilities"])
    assert any("not one of Dentrebair's listed services" in n for n in sol["notes"])


def test_ai_is_not_recommended_when_a_simpler_option_is_sufficient(db, flow):
    opts = [option("no_change", False), option("process_redesign", True), option("ai", True)]
    rt, cid, co, llm, t = flow(sol=solution(options=opts, recommended="ai"))
    run_solution(db, rt)
    assert solution_row(db, co)["recommended"] == "process_redesign"


def test_verifier_sufficient_non_ai_alternative_overrides_ai(db, flow):
    opts = [option("no_change", False), option("existing_software"), option("ai", True)]
    rt, cid, co, llm, t = flow(verify=verifier(non_ai="sufficient"), sol=solution(options=opts, recommended="ai"))
    run_solution(db, rt)
    assert solution_row(db, co)["recommended"] == "existing_software"


def test_no_change_sufficient_rejects_the_opportunity(db, flow):
    opts = [option("no_change", True), option("ai", True)]
    rt, cid, co, llm, t = flow(sol=solution(options=opts, recommended="ai"))
    run_solution(db, rt)
    o = opportunity(db, co, "Opportunity 1")
    assert (o["state"], o["termination_reason"]) == ("rejected", "no_change_needed")


def test_no_change_is_always_compared(db, flow):
    rt, cid, co, llm, t = flow(sol=solution(options=[option("process_redesign", False), option("ai", True)], recommended="ai"))
    run_solution(db, rt)
    sol = solution_row(db, co)
    assert sol["options"][0]["kind"] == "no_change" and sol["recommended"] == "ai"


def test_solution_economics_are_computed_by_code_and_implementation_cost_is_the_operators(db, flow):
    inputs = [{"key": "cash_cost_removed_per_month_usd", "low": None, "base": 300, "high": None, "basis": "assumption",
               "claim": None, "note": "x"}]
    rt, cid, co, llm, t = flow(sol=solution(inputs=inputs, figures={"monthly_cash_benefit_usd": 9999, "payback_months": 0.5}))
    run_solution(db, rt)
    sol = solution_row(db, co)
    assert sol["economics"]["roi"].startswith("blocked") and "implementation_cost (operator setting)" in sol["economics"]["roi"]
    assert any("discarded" in n or "not used" in n for n in sol["notes"])
    rt.cfg.solutions.implementation_cost_usd = CostRange(low=Decimal(1), base=Decimal(2), high=Decimal(3))   # setting exists


def test_solution_echoing_another_opportunity_is_rejected(db, flow):
    rt, cid, co, llm, t = flow(sol=solution(echo="00000000-0000-0000-0000-000000000000"))
    work(db, rt)
    s = work(db, rt)
    assert (s["kind"], s["status"], s["termination_reason"]) == ("solution", "failed", "invalid_model_output")
    assert solution_row(db, co) is None
