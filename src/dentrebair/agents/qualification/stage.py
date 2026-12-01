"""Stage 3: solution design (LLM) followed by deterministic qualification."""
from __future__ import annotations

from dentrebair.agents.base import combine, compact, evidence_pack, evidence_records, ref_validator, run_worker
from dentrebair.agents.investigation.stage import knowledge_hints
from dentrebair.algorithms.catalogue import describe_catalogue
from dentrebair.config import automation_threshold
from dentrebair.orchestrator.budget import Budget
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


def design_and_qualify(rt, prospect: dict, params: CampaignParams, report: InvestigationReport, pm: ProcessModel,
                       budget: Budget) -> tuple[SolutionDesign, QualificationResult]:
    records = evidence_records(rt.repo.list_evidence(str(prospect["id"])))
    challenge = next(c for c in report.challenges if c.ref == pm.challenge_ref)
    tech = [t.model_dump(mode="json") for t in report.existing_technology]
    payload = (f"Company: {prospect['company_name']} | industry: {params.industry}\n"
               f"Challenge: {compact(challenge)}\n\nProcess model:\n{compact(pm)}\n\nExisting technology:\n{compact(tech)}\n\n"
               f"Algorithm catalogue (choose the simplest that works, or none):\n{describe_catalogue()}\n\n"
               f"Validated automation patterns (hints only):\n{knowledge_hints(rt, params.industry, ['automation_pattern', 'algorithm'])}\n\n"
               f"Evidence pack:\n{evidence_pack(records)}")
    with span("stage.qualification.design", "CHAIN", challenge_ref=pm.challenge_ref):
        sol = run_worker(rt, "solution_designer", payload, SolutionDesign, budget,
                         semantic=combine(ref_validator(set(records), ["evidence_refs"]), _solution_validator(pm))).output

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
                          result: QualificationResult, model: str | None = None) -> str:
    pid = str(prospect["id"])
    sol_id = rt.repo.save_artifact(pid, f"solution:{pm.challenge_ref}", sol, model=model)
    q_id = rt.repo.save_artifact(pid, f"qualification:{pm.challenge_ref}", result)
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
        solution_artifact_id=sol_id, qualification_artifact_id=q_id)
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
