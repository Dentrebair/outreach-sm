"""Downstream-impact analysis: find the earliest upstream failure behind an observed problem.

Failure points are ordered by pipeline position. An operator (or evaluator) marks which points
failed; categories also imply their usual chain. The earliest marked point is where the
improvement belongs, e.g.
  missed existing ERP -> wrong process map -> overstated automation scope -> redundant proposal
is fixed by better technology investigation, not by better email wording.
"""
from __future__ import annotations

from dataclasses import dataclass

# (key, stage, improvement target) in pipeline order
FAILURE_POINTS: list[tuple[str, str, str]] = [
    ("company_relevance", "discovery", "RESEARCH_STRATEGY:discovery_query_planner"),
    ("identity_verification", "discovery", "PROMPT:discovery_identity_verifier"),
    ("source_selection", "investigation", "SOURCE_PRIORITY:research"),
    ("evidence_extraction", "investigation", "PROMPT:evidence_extractor"),
    ("temporal_status", "investigation", "PROMPT:evidence_extractor"),
    ("technology_investigation", "investigation", "RESEARCH_STRATEGY:research_planner"),
    ("challenge_interpretation", "investigation", "PROMPT:investigator"),
    ("process_reconstruction", "investigation", "PROMPT:process_reconstructor"),
    ("root_cause", "investigation", "PROMPT:process_reconstructor"),
    ("solution_selection", "qualification", "PROMPT:solution_designer"),
    ("algorithm_selection", "qualification", "PROMPT:solution_designer"),
    ("workload_estimate", "qualification", "PROMPT:solution_designer"),
    ("contact_relevance", "contacts", "PROMPT:contact_identifier"),
    ("contact_email", "contacts", "CONFIG:enrichment_provider"),
    ("message_wording", "outreach", "PROMPT:outreach_drafter"),
    ("evaluation_miss", "outreach", "PROMPT:outreach_evaluator"),
    ("timing", "outcome", "NONE"),
]
ORDER = {k: i for i, (k, _, _) in enumerate(FAILURE_POINTS)}
INFO = {k: (stage, target) for k, stage, target in FAILURE_POINTS}

# Feedback categories and the failure chain they usually imply (earliest first).
CATEGORY_CHAINS: dict[str, list[str]] = {
    "MISSED_EXISTING_AUTOMATION": ["technology_investigation", "process_reconstruction", "workload_estimate", "solution_selection", "message_wording"],
    "FACTUAL_ERROR": ["evidence_extraction", "message_wording"],
    "HISTORICAL_PRESENTED_AS_CURRENT": ["temporal_status", "challenge_interpretation", "message_wording"],
    "INVALID_PROCESS_ASSUMPTION": ["process_reconstruction", "workload_estimate"],
    "WRONG_QUALIFICATION": ["workload_estimate"],
    "MISINTERPRETED_CHALLENGE": ["challenge_interpretation", "solution_selection", "message_wording"],
    "IRRELEVANT_COMPANY": ["company_relevance"],
    "CONTACT_ERROR": ["contact_relevance"],
    "EMAIL_INVALID": ["contact_email"],
    "MESSAGING": ["message_wording"],
    "OPERATOR_EDIT": ["message_wording"],
    "TIMING": ["timing"],
}


@dataclass
class Attribution:
    earliest: str
    stage: str
    improvement_target: str
    chain: list[str]

    def as_dict(self) -> dict:
        return {"earliest": self.earliest, "stage": self.stage, "improvement_target": self.improvement_target, "chain": self.chain}


def attribute(category: str | None = None, marked_points: list[str] | None = None) -> Attribution | None:
    points = set(marked_points or [])
    if not points and category:
        points = set(CATEGORY_CHAINS.get(category, []))
    points = {p for p in points if p in ORDER}
    if not points:
        return None
    chain = sorted(points, key=ORDER.__getitem__)
    stage, target = INFO[chain[0]]
    return Attribution(chain[0], stage, target, chain)
