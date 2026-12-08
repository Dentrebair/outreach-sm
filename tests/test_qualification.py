"""Stage 3 deterministic qualification: regression scenarios 2-9 plus scope-maths properties."""
from __future__ import annotations

from dentrebair.schemas.campaign import CampaignParams

import itertools
import random

import pytest

from dentrebair.algorithms.scheduling import Job, compare_against_baseline, optimal_dp, weighted_tardiness
from dentrebair.policies.automation_scope import compute_scope
from dentrebair.policies.evidence import EvidenceRecord
from dentrebair.policies.qualification import QualificationInput, qualify
from dentrebair.schemas.common import Basis, EvidenceClass, Level, TemporalStatus
from dentrebair.schemas.solution import Decision
from tests.helpers import (activity, challenge, component, days_ago, no_algorithm, process, report, solution, strong_algorithm,
                           workload)


def ev(ref="E1", *, verified=True, cls=EvidenceClass.REPORTED_EXPERIENCE, temporal=TemporalStatus.CURRENT, age_days=30):
    return EvidenceRecord(ref=ref, url=f"https://example.com/{ref}", claim="c", excerpt="quote", classification=cls, temporal_status=temporal,
                          observed_date=days_ago(age_days) if age_days is not None else None, confidence=0.8, excerpt_verified=verified)


def world(f1, *, algo=None, f1_range=None, review=(0, 0, 0), ch=None, evidence=None, components=None, acts=None, wls=None,
          credibility=Level.MEDIUM):
    """A1 (900 min/month, automatable f1) + A2 (100 min/month, unavoidable) + A3 (system step). Scope = 0.9 * f1."""
    acts = acts or [activity("A1", "Order entry", basis=Basis.CONFIRMED, refs=["E1"]), activity("A2", "Customer negotiation"),
                    activity("A3", "ERP posting", manual=False)]
    wls = wls or [workload("A1", 90, 10, auto=f1_range or (f1, f1, f1), review=review), workload("A2", 10, 10, auto=(0, 0, 0))]
    pm = process(acts)
    sol = solution(wls, components or [component("Order intake", ["A1"])], algorithm=algo, credibility=credibility)
    c = ch or challenge()
    inp = QualificationInput(company_verified=True, investigation=report([c]), challenge=c, process=pm, solution=sol,
                             evidence=evidence or {"E1": ev()}, recency_days=365, threshold=50.0)
    return inp


def decide(policy, inp):
    return qualify(inp, policy)


# ---------------------------------------------------------------- scope thresholds
@pytest.mark.critical
def test_scenario_6_scope_35_percent_is_not_contacted(policy):
    r = decide(policy, world(35 / 90))
    assert r.scope.central_pct == pytest.approx(35.0)
    assert r.decision == Decision.REJECT
    assert any("automation_scope" in x for x in r.reasons)


def test_scenario_6_with_qualifying_algorithm_is_algorithm_only(policy):
    r = decide(policy, world(35 / 90, algo=strong_algorithm()))
    assert r.algorithm.qualifies
    assert r.decision == Decision.ALGORITHM_ONLY


@pytest.mark.critical
def test_scenario_7_central_70_conservative_40_requires_review(policy):
    r = decide(policy, world(0, f1_range=(40 / 90, 70 / 90, 70 / 90)))
    assert r.scope.central_pct == pytest.approx(70.0)
    assert r.scope.conservative_pct == pytest.approx(40.0)
    assert r.decision == Decision.REVIEW_REQUIRED


@pytest.mark.critical
def test_scenario_8_exactly_50_percent_does_not_qualify(policy):
    r = decide(policy, world(50 / 90))
    assert r.scope.central_pct == pytest.approx(50.0)
    assert r.decision != Decision.QUALIFIED


@pytest.mark.critical
def test_scenario_9_80_percent_without_algorithm_qualifies(policy):
    r = decide(policy, world(80 / 90))
    assert r.scope.conservative_pct == pytest.approx(80.0)
    assert not r.algorithm.qualifies
    assert r.decision == Decision.QUALIFIED, r.reasons
    assert r.priority is not None


def test_review_fraction_reduces_scope(policy):
    r = decide(policy, world(0.9, review=(0.3, 0.3, 0.3)))
    assert r.scope.central_pct == pytest.approx(0.9 * 0.9 * 0.7 * 100)


def test_missing_workload_for_manual_activity_is_not_credible(policy):
    inp = world(0.9, wls=[workload("A1", 90, 10, auto=(0.9, 0.9, 0.9))])   # A2 omitted: denominator would be narrowed
    r = decide(policy, inp)
    assert not r.scope.credible
    assert r.decision == Decision.REVIEW_REQUIRED


def test_fully_automatable_boundary_is_suspicious(policy):
    wls = [workload("A1", 90, 10, auto=(1, 1, 1)), workload("A2", 10, 10, auto=(1, 1, 1))]
    r = decide(policy, world(1, wls=wls, components=[component("All", ["A1", "A2"])]))
    assert not r.scope.credible and r.decision == Decision.REVIEW_REQUIRED


def test_low_credibility_estimate_goes_to_review(policy):
    assert decide(policy, world(0.9, credibility=Level.LOW)).decision == Decision.REVIEW_REQUIRED


def test_ranking_never_overrides_failed_gate(policy):
    inp = world(0.95, evidence={"E1": ev(verified=False)})
    r = decide(policy, inp)
    assert r.decision == Decision.REJECT and r.priority is None


# ---------------------------------------------------------------- challenge interpretation
@pytest.mark.llm_scenario
def test_scenario_2_ethical_order_rejection_is_not_an_operational_problem(policy):
    r = decide(policy, world(0.9, ch=challenge(operational=False)))
    assert r.decision == Decision.REJECT
    assert any("deliberate business choice" in x for x in r.reasons)


@pytest.mark.llm_scenario
def test_scenario_3_resolved_problem_is_not_presented_as_current(policy):
    r = decide(policy, world(0.9, ch=challenge(temporal=TemporalStatus.RESOLVED)))
    assert r.decision == Decision.REJECT


@pytest.mark.llm_scenario
def test_scenario_3_resolution_evidence_overrides_current_label(policy):
    evidence = {"E1": ev(), "E2": ev("E2", cls=EvidenceClass.VERIFIED_FACT)}
    r = decide(policy, world(0.9, ch=challenge(resolution=["E2"]), evidence=evidence))
    assert r.decision == Decision.REJECT


def test_old_evidence_still_qualifies_but_ranks_after_recent(policy):
    """The window (365 in this world, 30 by default) ranks; it never rejects a current, verified problem."""
    old = decide(policy, world(0.9, evidence={"E1": ev(age_days=900)}))
    new = decide(policy, world(0.9, evidence={"E1": ev(age_days=10)}))
    assert old.decision == new.decision == Decision.QUALIFIED
    assert new.priority >= 1.0 > old.priority                 # every recent-evidence company comes first
    gate = next(g for g in old.gates if g.name == "sufficient_evidence")
    assert gate.passed and "ranked after" in gate.reason


def test_historical_evidence_cannot_support_current_challenge(policy):
    r = decide(policy, world(0.9, evidence={"E1": ev(temporal=TemporalStatus.HISTORICAL)}))
    assert r.decision == Decision.REJECT


def test_undated_evidence_qualifies_in_second_tier(policy):
    r = decide(policy, world(0.9, evidence={"E1": ev(age_days=None)}))
    assert r.decision == Decision.QUALIFIED and r.priority < 1.0


def test_unverified_quote_cannot_establish_challenge(policy):
    r = decide(policy, world(0.9, evidence={"E1": ev(verified=False)}))
    assert r.decision == Decision.REJECT
    assert any("no verified fact or reported experience" in x for x in r.reasons)


# ---------------------------------------------------------------- existing automation (scenario 4)
@pytest.mark.llm_scenario
def test_scenario_4_existing_po_matching_and_tracking_not_proposed(policy):
    acts = [activity("A1", "PO matching", existing=1.0, basis=Basis.CONFIRMED, refs=["E1"], tech=["ERP"]),
            activity("A2", "Shipment tracking", existing=1.0, tech=["TMS"]),
            activity("A3", "Supplier follow-up calls")]
    wls = [workload("A1", 100, 10), workload("A2", 100, 10), workload("A3", 20, 10, auto=(0, 0, 0))]
    comps = [component("PO matching automation", ["A1"]), component("Shipment tracking", ["A2"])]
    r = decide(policy, world(0, acts=acts, wls=wls, components=comps))
    assert set(r.redundant_components) == {"PO matching automation", "Shipment tracking"}
    assert r.decision == Decision.REJECT
    assert any("incremental_value" in x for x in r.reasons)
    assert all(a.newly_automatable == 0 for a in r.scope.activities if a.activity_ref in ("A1", "A2"))


def test_scenario_4_incremental_work_still_counts(policy):
    acts = [activity("A1", "PO matching", existing=1.0, basis=Basis.CONFIRMED, refs=["E1"]),
            activity("A2", "Exception triage of mismatched invoices"), activity("A3", "Supplier negotiation")]
    wls = [workload("A1", 100, 10), workload("A2", 90, 10, auto=(0.9, 0.9, 0.9)), workload("A3", 10, 10, auto=(0, 0, 0))]
    comps = [component("PO matching automation", ["A1"]), component("Exception triage", ["A2"], ai=True)]
    r = decide(policy, world(0, acts=acts, wls=wls, components=comps))
    assert r.redundant_components == ["PO matching automation"]
    assert r.scope.central_pct == pytest.approx(81.0)
    assert r.decision == Decision.QUALIFIED


def test_ai_without_justification_fails_feasibility(policy):
    comp = component("LLM order reader", ["A1"])
    comp.uses_ai = True
    r = decide(policy, world(0.9, components=[comp]))
    assert r.decision == Decision.REJECT and any("without justifying" in x for x in r.reasons)


# ---------------------------------------------------------------- scenario 1 (deterministic part)
@pytest.mark.llm_scenario
def test_scenario_1_supplier_shortage_and_approval_delay_qualifies(policy):
    acts = [activity("A1", "Check supplier stock by phone", basis=Basis.CONFIRMED, refs=["E1"]),
            activity("A2", "Route purchase approval by email", basis=Basis.CONFIRMED, refs=["E1"]),
            activity("A3", "Approve purchase (manager judgement)"), activity("A4", "Update customer on delay")]
    wls = [workload("A1", 120, 8, auto=(0.75, 0.85, 0.9)), workload("A2", 120, 6, auto=(0.8, 0.9, 0.95)),
           workload("A3", 120, 2, auto=(0, 0, 0)), workload("A4", 40, 5, auto=(0.6, 0.7, 0.8))]
    comps = [component("Supplier stock sync", ["A1"]), component("Approval routing rules", ["A2"]), component("Delay notices", ["A4"])]
    r = decide(policy, world(0, acts=acts, wls=wls, components=comps))
    assert r.decision == Decision.QUALIFIED, r.reasons
    assert r.scope.conservative_pct > 50


# ---------------------------------------------------------------- scenario 5: optimisation vs simpler baseline
def test_scenario_5_optimisation_beats_simple_rule_on_constrained_schedule():
    jobs = [Job("big", 10, 10, 1), Job("rush1", 1, 11, 10), Job("rush2", 1, 11, 10)]
    cmp = compare_against_baseline(jobs)
    assert cmp.baseline_cost == 10 and cmp.optimised_cost == 2
    assert cmp.justifies_optimisation()


def test_scenario_5_no_optimisation_when_simple_rule_is_already_optimal():
    jobs = [Job("a", 2, 50), Job("b", 3, 50), Job("c", 1, 50)]
    assert not compare_against_baseline(jobs).justifies_optimisation()


def test_scenario_5_rubric_requires_evidence_for_high_scores(policy):
    with_ev = decide(policy, world(35 / 90, algo=strong_algorithm(["E1"])))
    no_ev = decide(policy, world(35 / 90, algo=strong_algorithm([])))
    assert with_ev.algorithm.qualifies
    assert not no_ev.algorithm.qualifies
    assert any("capped" in f for f in no_ev.algorithm.failures)


def test_exact_scheduler_matches_brute_force():
    rng = random.Random(7)
    for _ in range(25):
        jobs = [Job(str(i), rng.randint(1, 9), rng.randint(1, 30), rng.randint(1, 5)) for i in range(rng.randint(2, 6))]
        brute = min(weighted_tardiness(list(p)) for p in itertools.permutations(jobs))
        assert weighted_tardiness(optimal_dp(jobs)) == brute


# ---------------------------------------------------------------- scope properties
def test_conservative_estimate_is_exact_minimum_over_ranges():
    rng = random.Random(11)
    for _ in range(40):
        n = rng.randint(2, 6)
        acts = [activity(f"A{i}", f"act{i}") for i in range(n)]
        wls, comps = [], []
        for i in range(n):
            fl, fh = sorted(rng.uniform(1, 100) for _ in range(2))
            ml, mh = sorted(rng.uniform(1, 30) for _ in range(2))
            al, ah = sorted(rng.uniform(0, 1) for _ in range(2))
            wls.append(workload(f"A{i}", freq_range=(fl, (fl + fh) / 2, fh), min_range=(ml, (ml + mh) / 2, mh), auto=(al, (al + ah) / 2, ah)))
        comps.append(component("x", [f"A{i}" for i in range(n)]))
        r = compute_scope(process(acts), solution(wls, comps))
        lows = [(w.frequency_per_month.low * w.minutes_per_occurrence.low, w.frequency_per_month.high * w.minutes_per_occurrence.high,
                 w.automatable_fraction.low) for w in wls]
        brute = min(sum(f * (hi if pick else lo) for (lo, hi, f), pick in zip(lows, picks)) /
                    sum(hi if pick else lo for (lo, hi, _), pick in zip(lows, picks))
                    for picks in itertools.product([0, 1], repeat=n))
        assert r.conservative_pct == pytest.approx(brute * 100, abs=0.02)
        assert r.conservative_pct <= r.central_pct + 1e-6 <= r.optimistic_pct + 2e-6


def test_simplification_is_counted_separately_from_automation():
    from dentrebair.schemas.solution import SimplificationStep
    acts = [activity("A1", "Duplicate data entry"), activity("A2", "Review")]
    sol = solution([workload("A1", 100, 10, auto=(0.5, 0.5, 0.5)), workload("A2", 100, 10, auto=(0, 0, 0))], [component("x", ["A1"])])
    sol.simplification = [SimplificationStep(stage="ELIMINATE", activity_refs=["A1"], description="remove duplicate entry", elimination_fraction=0.5)]
    r = compute_scope(process(acts), sol)
    assert r.baseline_manual_minutes == 2000
    assert r.eliminated_minutes == 500
    assert r.remaining_manual_minutes == 1500
    assert r.newly_automatable_minutes == 250
    assert r.central_pct == pytest.approx(250 / 1500 * 100, abs=0.01)


def test_already_automated_work_not_counted_as_new():
    acts = [activity("A1", "Order entry", existing=0.5), activity("A2", "Other")]
    r = compute_scope(process(acts), solution([workload("A1", 100, 10, auto=(1, 1, 1)), workload("A2", 50, 10, auto=(0, 0, 0))],
                                              [component("x", ["A1"])]))
    assert r.baseline_manual_minutes == 500 + 500
    assert r.newly_automatable_minutes == 500


def test_no_algorithm_assessment_does_not_qualify(policy):
    r = decide(policy, world(0.9, algo=no_algorithm()))
    assert not r.algorithm.qualifies


def test_inferred_challenge_backed_by_verified_reports_qualifies(policy):
    """A challenge synthesised from a verified review + job post is a SUPPORTED_INFERENCE and still established."""
    ch = challenge(refs=("E1",))
    ch.classification = EvidenceClass.SUPPORTED_INFERENCE
    r = decide(policy, world(0.9, ch=ch))
    assert r.decision == Decision.QUALIFIED, r.reasons


def test_hypothesis_challenge_is_rejected_even_with_evidence(policy):
    ch = challenge(refs=("E1",))
    ch.classification = EvidenceClass.HYPOTHESIS
    r = decide(policy, world(0.9, ch=ch))
    assert r.decision == Decision.REJECT and any("labelled hypothesis" in x for x in r.reasons)


def test_inferred_challenge_with_only_unverified_support_is_rejected(policy):
    ch = challenge(refs=("E1",))
    ch.classification = EvidenceClass.SUPPORTED_INFERENCE
    assert decide(policy, world(0.9, ch=ch, evidence={"E1": ev(verified=False)})).decision == Decision.REJECT


def test_low_credibility_with_optimistic_below_threshold_is_rejected_not_reviewed(policy):
    r = decide(policy, world(0, f1_range=(0.05, 0.12, 0.35), credibility=Level.LOW))
    assert r.scope.optimistic_pct <= 50
    assert r.decision == Decision.REJECT and any("optimistic" in x for x in r.reasons)


def test_no_date_limit_counts_old_and_undated_evidence(policy):
    """Small businesses get few reviews: with no window (the default), age alone never rejects; resolved problems still do."""
    for age in (900, None):
        w = world(0.9, evidence={"E1": ev(age_days=age)})
        w.recency_days = None
        r = decide(policy, w)
        gate = next(g for g in r.gates if g.name == "sufficient_evidence")
        assert gate.passed and "no date limit" in gate.reason, gate.reason
        assert r.decision == Decision.QUALIFIED, r.reasons
    w = world(0.9, evidence={"E1": ev(age_days=900, temporal=TemporalStatus.RESOLVED)})
    w.recency_days = None
    assert decide(policy, w).decision == Decision.REJECT


def test_campaign_default_prefers_30_days():
    from dentrebair.orchestrator.master_config import MasterConfig
    assert CampaignParams(industry="x").evidence_recency_days == 30
    assert MasterConfig().research_days == 30 and MasterConfig().timeframe() == "prefer evidence from the last 30 days"
    assert MasterConfig(research_days="").timeframe() == "no date preference"
