"""Stage 3: solution design (LLM) followed by deterministic qualification."""
from __future__ import annotations

from dataclasses import dataclass

from dentrebair.agents.base import combine, compact, evidence_pack, evidence_records, ref_validator, run_worker
from dentrebair.agents.investigation.stage import knowledge_hints
from dentrebair.algorithms.catalogue import describe_catalogue
from dentrebair.config import automation_threshold
from dentrebair.agents.llm import WorkerFailed
from dentrebair.orchestrator import master_config
from dentrebair.orchestrator.budget import Budget, BudgetExceeded
from dentrebair.policies.qualification import QualificationInput, qualify
from dentrebair.schemas.campaign import CampaignParams
from dentrebair.schemas.research import InvestigationReport, ProcessModel, SignalType
from dentrebair.schemas.solution import Decision, QualificationResult, SolutionDesign
from dentrebair.telemetry.tracing import span

DECISION_RANK = {Decision.QUALIFIED: 3, Decision.REVIEW_REQUIRED: 2, Decision.ALGORITHM_ONLY: 1, Decision.REJECT: 0}


def _solution_validator(pm: ProcessModel):
    acts = {a.ref for a in pm.activities}

    def check(sol: SolutionDesign) -> list[str]:
        errs = []
        if sol.challenge_ref != pm.challenge_ref:
            errs.append(f"challenge_ref must be {pm.challenge_ref}")
        for w in sol.workload:
            if w.activity_ref not in acts:
                errs.append(f"workload references unknown activity {w.activity_ref}")
        missing = [a.ref for a in pm.activities if a.is_manual and a.ref not in {w.activity_ref for w in sol.workload}]
        if missing:
            errs.append(f"every manual activity needs a workload estimate (missing {missing}); keep unavoidable manual work in scope")
        for c in sol.automation:
            bad = [r for r in c.activity_refs if r not in acts]
            if bad:
                errs.append(f"automation '{c.name}' references unknown activities {bad}")
        for s in sol.simplification:
            bad = [r for r in s.activity_refs if r not in acts]
            if bad:
                errs.append(f"simplification references unknown activities {bad}")
        return errs
    return check


def _differs_from(first: SolutionDesign):
    """An alternative design must not be the first one again under the same or lightly renamed components."""
    def norm(name: str) -> str:
        return " ".join(name.lower().split())

    def check(sol: SolutionDesign) -> list[str]:
        same_cover = {frozenset(c.activity_refs) for c in sol.automation} == {frozenset(c.activity_refs) for c in first.automation}
        old = {norm(c.name) for c in first.automation}
        repeated = [c.name for c in sol.automation if norm(c.name) in old]
        if same_cover and len(repeated) * 2 >= max(1, len(sol.automation)):
            return [f"this repeats the first design ({', '.join(repeated)}); automate different activities or use a clearly "
                    "different mechanism, with different components"]
        return []
    return check


def _alternative_brief(first: SolutionDesign) -> str:
    comps = "\n".join(f"- {c.name} (activities {', '.join(c.activity_refs)}): {c.description}" for c in first.automation)
    return ("\n\n## Alternative design\nA first design for this process already exists:\n" + comps +
            "\nDesign a materially different approach to the same challenge: automate different activities, or handle the "
            "same ones by a clearly different mechanism (for example document intake instead of a supplier portal). Do not "
            "repeat or rename the components above. Keep estimates exactly as conservative and grounded as before.")


def design_and_qualify(rt, prospect: dict, params: CampaignParams, report: InvestigationReport, pm: ProcessModel,
                       budget: Budget | None, playbook=None,
                       alternative_to: SolutionDesign | None = None) -> tuple[SolutionDesign, QualificationResult]:
    """Design the automation for one process (LLM), then qualify it (code). `alternative_to`: design a different one."""
    records = evidence_records(rt.repo.list_evidence(str(prospect["id"])))
    challenge = next(c for c in report.challenges if c.ref == pm.challenge_ref)
    tech = [t.model_dump(mode="json") for t in report.existing_technology]
    services = master_config.load(rt.repo).services_offered
    payload = (f"Company: {prospect['company_name']} | industry: {params.industry}\n"
               f"Dentrebair offers: {services}. Keep the proposal within these.\n"
               f"Challenge: {compact(challenge)}\n\nProcess model:\n{compact(pm)}\n\nExisting technology:\n{compact(tech)}\n\n"
               f"Algorithm catalogue (choose the simplest that works, or none):\n{describe_catalogue()}\n\n"
               f"Validated automation patterns (hints only):\n{knowledge_hints(rt, params.industry, ['automation_pattern', 'algorithm'])}\n\n"
               f"Evidence pack:\n{evidence_pack(records)}")
    if alternative_to is not None:
        payload += _alternative_brief(alternative_to)
    with span("stage.qualification.design", "CHAIN", challenge_ref=pm.challenge_ref, alternative=alternative_to is not None):
        sol = run_worker(rt, "solution_designer", payload, SolutionDesign, budget, playbook=playbook,
                         semantic=combine(ref_validator(set(records), ["evidence_refs"]), _solution_validator(pm),
                                          _differs_from(alternative_to) if alternative_to is not None else None)).output

    seasonal = any(s.get("type") in (SignalType.SEASONAL_DEMAND.value, SignalType.CAPACITY_CONSTRAINT.value)
                   for s in (prospect.get("growth_signals") or []))
    inp = QualificationInput(company_verified=bool(prospect.get("identity_verified")), investigation=report, challenge=challenge,
                             process=pm, solution=sol, evidence=records, recency_days=params.evidence_recency_days,
                             threshold=automation_threshold(rt.settings, rt.policy), has_seasonal_signal=seasonal)
    with span("stage.qualification.decide", "GUARDRAIL", challenge_ref=pm.challenge_ref) as sp:
        result = qualify(inp, rt.policy)
        sp.set_attribute("dentrebair.decision", result.decision.value)
        sp.set_attribute("dentrebair.scope_conservative", result.scope.conservative_pct or -1)
        sp.set_attribute("dentrebair.scope_central", result.scope.central_pct or -1)
        sp.set_attribute("dentrebair.decision_reasons", result.reasons[:10])
    return sol, result


def persist_qualification(rt, prospect: dict, pm: ProcessModel, pm_artifact_id: str, sol: SolutionDesign,
                          result: QualificationResult, model: str | None = None, variant: str = "primary",
                          playbook_version_id: str | None = None) -> str:
    pid = str(prospect["id"])
    suffix = "" if variant == "primary" else f":{variant}"
    sol_id = rt.repo.save_artifact(pid, f"solution:{pm.challenge_ref}{suffix}", sol, model=model)
    q_id = rt.repo.save_artifact(pid, f"qualification:{pm.challenge_ref}{suffix}", result)
    challenge_text = pm.root_cause.statement
    inv = rt.repo.latest_artifact(pid, "investigation")
    if inv:
        for c in inv["payload"].get("challenges", []):
            if c["ref"] == pm.challenge_ref:
                challenge_text = c["statement"]
    opp_id = rt.repo.create_opportunity(
        prospect_id=pid, challenge_ref=pm.challenge_ref, challenge=challenge_text, decision=result.decision.value,
        reasons=result.reasons, gates=[g.model_dump() for g in result.gates], scope_central=result.scope.central_pct,
        scope_conservative=result.scope.conservative_pct, scope_optimistic=result.scope.optimistic_pct,
        algorithm_qualifies=result.algorithm.qualifies, priority=result.priority, process_artifact_id=pm_artifact_id,
        solution_artifact_id=sol_id, qualification_artifact_id=q_id, design_variant=variant, playbook_version_id=playbook_version_id)
    # lineage: opportunity <- qualification <- solution <- process <- evidence
    rt.repo.link("opportunity", opp_id, "artifact", q_id)
    rt.repo.link("artifact", q_id, "artifact", sol_id)
    rt.repo.link("artifact", sol_id, "artifact", pm_artifact_id)
    ev_ids = {r["ref"]: str(r["id"]) for r in rt.repo.list_evidence(pid)}
    refs = {ref for a in pm.activities for ref in a.evidence_refs} | set(pm.root_cause.evidence_refs)
    for ref in refs:
        if ref in ev_ids:
            rt.repo.link("artifact", pm_artifact_id, "evidence", ev_ids[ref])
    return opp_id


@dataclass
class ScopeDesign:
    process_index: int
    pm: ProcessModel
    variant: str                     # primary | alternative
    solution: SolutionDesign
    result: QualificationResult


def design_plan(n_processes: int, scopes: int) -> list[tuple[int, str]]:
    """One primary design per process, then alternative designs (first process first) until `scopes` designs."""
    plan = [(i, "primary") for i in range(n_processes)]
    plan += [(i, "alternative") for i in range(min(n_processes, max(0, scopes - n_processes)))]
    return plan


def design_scopes(rt, prospect: dict, params: CampaignParams, report: InvestigationReport, processes: list[ProcessModel],
                  budget: Budget | None, playbook=None) -> tuple[list[ScopeDesign], list[str]]:
    """Every design for this company (qualified by code), plus notes on alternatives that could not be made.

    A failed or unaffordable alternative is skipped, not fatal: the company keeps its primary designs.
    """
    scopes = int(rt.policy.get("qualification.scopes_per_company", 1))
    designs: list[ScopeDesign] = []
    notes: list[str] = []
    for i, variant in design_plan(len(processes), scopes):
        pm = processes[i]
        first = next((d.solution for d in designs if d.process_index == i and d.variant == "primary"), None)
        if variant == "alternative":
            if first is None:
                continue
            try:
                sol, result = design_and_qualify(rt, prospect, params, report, pm, budget, playbook, alternative_to=first)
            except (WorkerFailed, BudgetExceeded) as exc:
                notes.append(f"{pm.challenge_ref}: alternative design skipped ({type(exc).__name__}: {str(exc)[:200]})")
                continue
        else:
            sol, result = design_and_qualify(rt, prospect, params, report, pm, budget, playbook)
        designs.append(ScopeDesign(i, pm, variant, sol, result))
    return designs, notes


def best_design(designs: list[ScopeDesign]) -> ScopeDesign | None:
    """Best decision first; among equals, the higher priority (scope, evidence strength, urgency)."""
    if not designs:
        return None
    return max(designs, key=lambda d: (DECISION_RANK[d.result.decision], d.result.priority if d.result.priority is not None else -1))
