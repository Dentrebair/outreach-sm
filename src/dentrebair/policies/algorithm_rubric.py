"""Configurable algorithm-applicability rubric with explicit evidence requirements."""
from __future__ import annotations

from dentrebair.algorithms.catalogue import CATALOGUE
from dentrebair.config import PolicyConfig
from dentrebair.schemas.solution import AlgorithmAssessment, AlgorithmResult

CRITERIA = ("decision_complexity", "frequency_scale", "data_availability",
            "measurable_objective", "identifiable_constraints", "benefit_over_simpler")


def evaluate_algorithm(assessment: AlgorithmAssessment, usable_refs: set[str], policy: PolicyConfig) -> AlgorithmResult:
    cfg = policy.get("qualification.algorithm_rubric")
    cap = int(cfg["max_score_without_evidence"])
    effective: dict[str, int] = {}
    failures: list[str] = []
    total = 0.0
    for name in CRITERIA:
        crit = getattr(assessment, name)
        score = crit.score
        if score > cap and not any(r in usable_refs for r in crit.evidence_refs):
            failures.append(f"{name}: score {score} capped at {cap} (no verified evidence cited)")
            score = cap
        effective[name] = score
        spec = cfg["criteria"][name]
        total += score * float(spec["weight"])
        if score < int(spec["min"]):
            failures.append(f"{name}: {score} below minimum {spec['min']}")

    rec = assessment.recommended_algorithm
    if rec is not None and rec not in CATALOGUE:
        failures.append(f"recommended algorithm '{rec}' is not in the catalogue")
    if rec is None:
        failures.append("no algorithm recommended")
    if not assessment.simpler_baseline:
        failures.append("no simpler baseline stated to compare against")
    if total < float(cfg["qualifying_total"]):
        failures.append(f"weighted total {total:.1f} below {cfg['qualifying_total']}")

    return AlgorithmResult(qualifies=not failures, total=round(total, 2), effective_scores=effective,
                           failures=failures, recommended_algorithm=rec if rec in CATALOGUE else None)
