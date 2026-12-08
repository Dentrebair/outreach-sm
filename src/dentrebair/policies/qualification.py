"""Deterministic qualification: mandatory gates and decision rules.

Decision rules (spec section 3C):
  * a hard gate fails                          -> REJECT
  * central scope <= threshold, algorithm ok   -> ALGORITHM_ONLY (retained, never contacted automatically)
  * central scope <= threshold, no algorithm   -> REJECT
  * scope uncertain (conservative <= threshold
    < central, or estimate not credible), or a
    gate failed only for lack of information   -> REVIEW_REQUIRED
  * conservative scope > threshold, all gates  -> QUALIFIED

The threshold comparison is strict (>), so exactly 50% never qualifies. The priority score is
computed only after the decision and can never change it.

The recency window is a preference, not a gate: a current, verified problem qualifies whatever the age of its evidence,
but only evidence inside the window earns the +1 priority tier, so every company with recent evidence is handled before
any company whose evidence is older or undated.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from dentrebair.config import PolicyConfig
from dentrebair.policies.algorithm_rubric import evaluate_algorithm
from dentrebair.policies.automation_scope import compute_scope
from dentrebair.policies.evidence import EvidenceRecord, challenge_support
from dentrebair.schemas.common import Basis, Level, TemporalStatus
from dentrebair.schemas.research import Challenge, InvestigationReport, ProcessModel
from dentrebair.schemas.solution import Decision, GateResult, QualificationResult, SolutionDesign

INFORMATION_GATES = {"relevant_company", "meaningful_challenge", "sufficient_evidence"}


@dataclass
class QualificationInput:
    company_verified: bool
    investigation: InvestigationReport
    challenge: Challenge
    process: ProcessModel
    solution: SolutionDesign
    evidence: dict[str, EvidenceRecord]
    recency_days: int | None          # None: no date limit
    threshold: float
    has_seasonal_signal: bool = False
    today: date | None = None


def _gate(name: str, passed: bool, reason: str, review: bool = False) -> GateResult:
    return GateResult(name=name, passed=passed, reason=reason, review=review and not passed)


def qualify(inp: QualificationInput, policy: PolicyConfig) -> QualificationResult:
    ch, ev, sol, proc = inp.challenge, inp.evidence, inp.solution, inp.process
    gates: list[GateResult] = []
    usable_refs = {r for r, e in ev.items() if e.usable}

    # 1. relevant company
    gates.append(_gate("relevant_company", inp.company_verified,
                       "company identity and relevance verified" if inp.company_verified
                       else "company identity/relevance not verified"))

    # 2. meaningful, current, operational challenge
    supported, support_note = challenge_support(ch.classification, ch.evidence_refs, ev)
    resolved_refs = [r for r in ch.resolution_evidence_refs if r in ev and ev[r].excerpt_verified]
    if not ch.is_operational:
        g = _gate("meaningful_challenge", False, "issue reflects a deliberate business choice, not an operational problem")
    elif ch.temporal_status in (TemporalStatus.RESOLVED, TemporalStatus.HISTORICAL) or resolved_refs:
        g = _gate("meaningful_challenge", False,
                  f"challenge is {ch.temporal_status.value.lower()}"
                  + (f"; resolution evidenced by {', '.join(resolved_refs)}" if resolved_refs else ""))
    elif not supported:
        g = _gate("meaningful_challenge", False, f"challenge not established: {support_note}")
    elif ch.temporal_status == TemporalStatus.UNKNOWN:
        g = _gate("meaningful_challenge", False, "cannot tell whether the challenge is still current", review=True)
    else:
        g = _gate("meaningful_challenge", True, f"current operational challenge {support_note}")
    gates.append(g)

    # 3. sufficient, recent evidence
    cited = [ev[r] for r in ch.evidence_refs if r in ev and ev[r].usable]
    current = [e for e in cited if e.temporal_status not in (TemporalStatus.HISTORICAL, TemporalStatus.RESOLVED)]
    recent = [e for e in current if e.is_recent(inp.recency_days, inp.today)]
    fresh = bool(recent)
    if recent:
        g = _gate("sufficient_evidence", True, f"{len(recent)} verified item(s)"
                  + (f" within {inp.recency_days} days" if inp.recency_days else " (no date limit)"))
    elif current:
        g = _gate("sufficient_evidence", True, f"{len(current)} verified item(s), none dated within {inp.recency_days} days: "
                  "qualifies, ranked after companies with recent evidence")
    else:
        g = _gate("sufficient_evidence", False, "no verified, current evidence for the challenge")
    gates.append(g)

    # 4. understandable process
    min_acts = int(policy.get("qualification.min_activities", 3))
    confirmed = [a for a in proc.activities if a.basis == Basis.CONFIRMED and any(r in ev and ev[r].excerpt_verified for r in a.evidence_refs)]
    if len(proc.activities) < min_acts or not proc.objective.strip() or not proc.trigger.strip():
        g = _gate("understandable_process", False, f"process needs objective, trigger and >= {min_acts} activities", review=True)
    elif not confirmed:
        g = _gate("understandable_process", False, "no process activity is confirmed by verified evidence", review=True)
    else:
        g = _gate("understandable_process", True,
                  f"{len(proc.activities)} activities, {len(confirmed)} confirmed by evidence, rest marked as assumptions")
    gates.append(g)

    # 5. feasible solution
    act_refs = {a.ref for a in proc.activities}
    problems: list[str] = []
    if not sol.automation:
        problems.append("no automation proposed")
    for comp in sol.automation:
        bad = [r for r in comp.activity_refs if r not in act_refs]
        if bad:
            problems.append(f"{comp.name}: unknown activities {bad}")
        if comp.uses_ai and not (comp.ai_justification or "").strip():
            problems.append(f"{comp.name}: uses AI without justifying it over deterministic software")
    wl = {w.activity_ref: w for w in sol.workload}
    covered = {r for c in sol.automation for r in c.activity_refs}
    if covered and all(wl.get(r) is not None and wl[r].integration_feasibility == Level.LOW for r in covered):
        problems.append("integration feasibility LOW for every automated activity")
    gates.append(_gate("feasible_solution", not problems, "; ".join(problems) or "solution is feasible"))

    # 6. incremental value beyond existing automation
    redundancy = float(policy.get("qualification.redundancy_already_automated_fraction", 0.8))
    acts = {a.ref: a for a in proc.activities}
    redundant = [c.name for c in sol.automation
                 if c.activity_refs and all(r in acts and acts[r].existing_automation_fraction >= redundancy for r in c.activity_refs)]
    scope = compute_scope(proc, sol, redundancy)
    if scope.newly_automatable_minutes <= 0:
        g = _gate("incremental_value", False, "proposal adds no automation beyond what already exists")
    elif redundant and len(redundant) == len(sol.automation):
        g = _gate("incremental_value", False, f"all components duplicate existing automation: {redundant}")
    else:
        g = _gate("incremental_value", True,
                  "adds automation beyond existing tools" + (f"; dropped redundant components {redundant}" if redundant else ""))
    gates.append(g)

    # 7. automation scope (conservative estimate must exceed threshold)
    t = inp.threshold
    if scope.optimistic_pct is not None and scope.optimistic_pct <= t:
        # Even the best case inside the stated ranges cannot exceed the threshold: more research cannot change this.
        g = _gate("automation_scope", False, f"even the optimistic estimate {scope.optimistic_pct:.1f}% is not above {t:.0f}%")
    elif not scope.credible or scope.central_pct is None or scope.conservative_pct is None:
        g = _gate("automation_scope", False, "automation scope cannot be credibly estimated: " + "; ".join(scope.issues), review=True)
    elif scope.central_pct <= t:
        g = _gate("automation_scope", False, f"central estimate {scope.central_pct:.1f}% is not above {t:.0f}%")
    elif scope.conservative_pct <= t:
        g = _gate("automation_scope", False,
                  f"central {scope.central_pct:.1f}% but conservative {scope.conservative_pct:.1f}% is not above {t:.0f}%; needs research or review",
                  review=True)
    else:
        g = _gate("automation_scope", True, f"conservative {scope.conservative_pct:.1f}% > {t:.0f}% (central {scope.central_pct:.1f}%)")
    gates.append(g)
    scope_gate = g

    # 8. meaningful outcome
    linked = [o for o in sol.expected_outcomes if o.linked_challenge_ref == ch.ref]
    gates.append(_gate("meaningful_outcome", bool(linked),
                       f"{len(linked)} outcome(s) tied to the challenge" if linked else "no expected outcome tied to the challenge"))

    algorithm = evaluate_algorithm(sol.algorithm, usable_refs, policy)

    # ---- decision
    hard = [g for g in gates if not g.passed and not g.review and g.name != "automation_scope"]
    review = [g for g in gates if g.review]
    reasons: list[str] = []
    scope_failed_outright = not scope_gate.passed and not scope_gate.review

    if hard:
        decision = Decision.REJECT
        reasons += [f"{g.name}: {g.reason}" for g in hard]
    elif scope_failed_outright:
        decision = Decision.ALGORITHM_ONLY if algorithm.qualifies else Decision.REJECT
        reasons.append(f"automation_scope: {scope_gate.reason}")
        reasons.append("algorithm qualifies: retained for review, not contacted" if algorithm.qualifies
                       else "algorithm does not qualify: " + "; ".join(algorithm.failures[:3]))
    elif review:
        decision = Decision.REVIEW_REQUIRED
        reasons += [f"{g.name}: {g.reason}" for g in review]
    else:
        decision = Decision.QUALIFIED
        reasons.append(scope_gate.reason)

    priority = None
    if decision == Decision.QUALIFIED:
        w = policy.get("qualification.priority_weights")
        ev_strength = sum(e.confidence for e in cited) / len(cited) if cited else 0.0
        urgency = 1.0 if inp.has_seasonal_signal else 0.5
        priority = round(w["scope"] * (scope.conservative_pct or 0) / 100 + w["evidence"] * ev_strength + w["urgency"] * urgency
                         + (1.0 if fresh else 0.0), 4)      # recent-evidence tier first (weights sum to 1)

    return QualificationResult(challenge_ref=ch.ref, decision=decision, reasons=reasons, gates=gates, scope=scope,
                               algorithm=algorithm, redundant_components=redundant, priority=priority)
