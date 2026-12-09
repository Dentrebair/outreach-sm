"""Stages, states and termination reasons. The SQL CHECK lists in migrations/012 mirror these (pinned by a test)."""
from __future__ import annotations

from enum import StrEnum


class Stage(StrEnum):
    SOURCING = "sourcing"
    SCREENING = "screening"
    RESEARCH = "research"
    PLAYBOOK = "playbook"
    VERIFICATION = "verification"
    BUYER = "buyer"


class CampaignStatus(StrEnum):
    DRAFT = "draft"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPED = "stopped"
    COMPLETED = "completed"


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    STOPPED_BUDGET = "stopped_budget"
    STOPPED_NO_PROGRESS = "stopped_no_progress"
    NEEDS_PRIVATE_INFO = "needs_private_info"
    FAILED = "failed"
    DEAD_LETTER = "dead_letter"
    CANCELLED = "cancelled"


class TerminationReason(StrEnum):
    """Why a research task stopped. Every non-queued, non-running task has one (CR-001 §16)."""

    COMPLETED = "completed"
    COMPANY_BUDGET_EXHAUSTED = "company_budget_exhausted"
    CAMPAIGN_BUDGET_EXHAUSTED = "campaign_budget_exhausted"
    SOURCING_BUDGET_EXHAUSTED = "sourcing_budget_exhausted"
    STAGE_SEARCH_CEILING = "stage_search_ceiling"
    COMPANY_SEARCH_LIMIT = "company_search_limit"
    CAMPAIGN_NOT_RUNNING = "campaign_not_running"
    NO_PROGRESS = "no_progress"
    NEEDS_PRIVATE_INFO = "needs_private_info"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    INVALID_MODEL_OUTPUT = "invalid_model_output"
    MAX_ATTEMPTS_EXCEEDED = "max_attempts_exceeded"
    CANCELLED_BY_OPERATOR = "cancelled_by_operator"


class CompanyState(StrEnum):
    NEW = "new"
    SCREENED = "screened"
    RESEARCHED = "researched"
    MONITOR = "monitor"
    REJECTED = "rejected"


class CompanyReason(StrEnum):
    """Why a company was rejected or put on monitor (D-042)."""

    DEPRIORITISED = "deprioritised"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    INACTIVE = "inactive"
    DUPLICATE = "duplicate"
    EXCLUDED = "excluded"


class BudgetLevel(StrEnum):
    """Which limit refused a reservation. Campaign and company limits are checked before stage ceilings,
    so the global search and money limits win (D-025)."""

    CAMPAIGN = "campaign"
    SOURCING = "sourcing"
    COMPANY = "company"
    COMPANY_SEARCHES = "company_searches"
    STAGE_SEARCHES = "stage_searches"


BUDGET_TERMINATION = {
    BudgetLevel.CAMPAIGN: TerminationReason.CAMPAIGN_BUDGET_EXHAUSTED,
    BudgetLevel.SOURCING: TerminationReason.SOURCING_BUDGET_EXHAUSTED,
    BudgetLevel.COMPANY: TerminationReason.COMPANY_BUDGET_EXHAUSTED,
    BudgetLevel.COMPANY_SEARCHES: TerminationReason.COMPANY_SEARCH_LIMIT,
    BudgetLevel.STAGE_SEARCHES: TerminationReason.STAGE_SEARCH_CEILING,
}


class Lens(StrEnum):
    """The eight operational lenses (FR-04, CR-001 §5)."""

    MONEY = "money"
    INFORMATION = "information"
    WORK = "work"
    DECISIONS = "decisions"
    CUSTOMERS = "customers"
    EXCEPTIONS = "exceptions"
    CAPACITY = "capacity"
    COMPLIANCE = "compliance"


class Classification(StrEnum):
    """Claim types (D-041): an unknown is an empty field and a contradiction is a claim-evidence relation."""

    VERIFIED_FACT = "verified_fact"
    REPORTED_CLAIM = "reported_claim"
    INFERENCE = "inference"
    HYPOTHESIS = "hypothesis"
    ESTIMATE = "estimate"


class Basis(StrEnum):
    """What kind of source a claim rests on; set by code from the cited evidence, never by the model."""

    COMPANY_STATEMENT = "company_statement"
    CUSTOMER_EXPERIENCE = "customer_experience"
    ADVERTISED_HIRING = "advertised_hiring"
    THIRD_PARTY = "third_party"
    INDUSTRY_ASSUMPTION = "industry_assumption"
    MIXED = "mixed"


class OpportunityCategory(StrEnum):
    PROBLEM_RESOLUTION = "problem_resolution"
    REVENUE_RECOVERY = "revenue_recovery"
    COST_OPTIMIZATION = "cost_optimization"
    CAPACITY_EXPANSION = "capacity_expansion"
    CAPABILITY_UNLOCK = "capability_unlock"
    RISK_REDUCTION = "risk_reduction"
    REQUIREMENT_FULFILMENT = "requirement_fulfilment"
    CUSTOMER_EXPERIENCE = "customer_experience"
    DECISION_ACCELERATION = "decision_acceleration"
    INVESTMENT_OPTIMIZATION = "investment_optimization"


class OpportunityState(StrEnum):
    CANDIDATE = "candidate"
    READY_FOR_REVIEW = "ready_for_review"
    APPROVED = "approved"
    SENT = "sent"
    CLOSED = "closed"
    MONITOR = "monitor"
    REJECTED = "rejected"


class GapSeverity(StrEnum):
    CRITICAL = "critical"
    MATERIAL = "material"
    OPTIONAL = "optional"
    PRIVATE = "private"


class GapKind(StrEnum):
    """What a missing piece of intelligence is about (D-048). Code routes it to a playbook through the routing table."""

    PROBLEM_AWARENESS = "problem_awareness"
    RECENT_CHANGE = "recent_change"
    DEADLINE = "deadline"
    ROOT_CAUSE = "root_cause"
    PROOF_OF_CAPABILITY = "proof_of_capability"
    REVENUE_IMPACT = "revenue_impact"
    ECONOMIC_JUSTIFICATION = "economic_justification"
    CURRENT_PROCESS = "current_process"
    COMPANY_EVIDENCE = "company_evidence"
    EXISTING_SOLUTIONS = "existing_solutions"
    FEASIBILITY = "feasibility"
    BUYER_ROLE = "buyer_role"
    ECONOMIC_BOTTLENECK = "economic_bottleneck"            # D-054: EM-02
    EXISTING_EXPENDITURE = "existing_expenditure"          # EM-03
    UNDERUTILIZED_RESOURCES = "underutilized_resources"    # EM-04
    PURCHASING_WINDOW = "purchasing_window"                # UM-01


class PlaybookId(StrEnum):
    PB01 = "PB-01"
    PB02 = "PB-02"
    PB03 = "PB-03"
    PB04 = "PB-04"
    PB05 = "PB-05"
    PB06 = "PB-06"
    PB07 = "PB-07"
    PB08 = "PB-08"          # D-054: EM-02 Economic flow mapping
    PB09 = "PB-09"          # EM-03 Substitute the substitute
    PB10 = "PB-10"          # EM-04 Stranded assets
    PB11 = "PB-11"          # UM-01 Contract renewal


class OutcomeCategory(StrEnum):
    """Commercial outcomes (PRD amendment v2 §4, D-054). An opportunity has one to three."""

    REVENUE_IMPROVEMENT = "revenue_improvement"
    COST_OPTIMIZATION = "cost_optimization"
    CAPACITY_EXPANSION = "capacity_expansion"
    CAPABILITY_EXPANSION = "capability_expansion"
    RISK_REDUCTION = "risk_reduction"
    ASSET_UTILIZATION = "asset_utilization"


class Intervention(StrEnum):
    """Value-first interventions (amendment v2 §5E). Always proposed; a case study must exist in the registry."""

    SOLUTION_MAPPING = "cross_industry_solution_mapping"
    PROCESS_ASSESSMENT = "process_assessment"
    SAMPLE_WORKFLOW = "sample_workflow"
    ECONOMIC_COMPARISON = "economic_comparison"
    REVERSIBLE_PILOT = "reversible_pilot"
    CASE_STUDY = "case_study"
    SCOPED_OFFER = "scoped_offer"


class Verdict(StrEnum):
    """Verification verdicts (CR-001 §11, D-041: "requires additional validation" folded into the others)."""

    SUPPORTED = "supported"
    VALIDATION_FIRST = "validation_first"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    CONTRADICTED = "contradicted"


VERDICT_RANK = {Verdict.CONTRADICTED: 0, Verdict.INSUFFICIENT_EVIDENCE: 1, Verdict.VALIDATION_FIRST: 2, Verdict.SUPPORTED: 3}


class ClaimCheck(StrEnum):
    CONFIRMED = "confirmed"
    OVERSTATED = "overstated"
    UNSUPPORTED = "unsupported"
    CONTRADICTED = "contradicted"


class SolutionOption(StrEnum):
    """Cheapest first: a simpler sufficient option always beats AI (CR-001 §12)."""

    NO_CHANGE = "no_change"
    PROCESS_REDESIGN = "process_redesign"
    EXISTING_SOFTWARE = "existing_software"
    CONVENTIONAL_AUTOMATION = "conventional_automation"
    AI = "ai"


class OpportunityReason(StrEnum):
    """Why an opportunity was rejected or put on monitor."""

    CONTRADICTED = "contradicted"
    ADEQUATE_SOLUTION = "adequate_solution"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    NO_CHANGE_NEEDED = "no_change_needed"
    OPERATOR_REJECTED = "operator_rejected"


class Readiness(StrEnum):
    """Outreach readiness (CR-001 §10), set by evidence gates in code, never by a score alone."""

    L1 = "L1"          # validation-first: a hypothesis or question
    L2 = "L2"          # evidence-supported value proposition
    L3 = "L3"          # high conviction: direct commercial proposal


class DraftStatus(StrEnum):
    READY = "ready"            # passes every check; awaits human approval
    BLOCKED = "blocked"        # fails a check (AT-43); cannot be approved until edited
    APPROVED = "approved"      # a human approved this exact content hash
    REJECTED = "rejected"
    SENT = "sent"              # the provider accepted it, or the operator recorded sending it elsewhere (D-053)


class Outcome(StrEnum):
    """FR-13 outcomes, plus the two the mailbox reports. Only the operator records one; a reply may suggest it."""

    NO_RESPONSE = "no_response"          # not proof of no demand (FR-13)
    POSITIVE_RESPONSE = "positive_response"
    PROBLEM_CONFIRMED = "problem_confirmed"
    PROBLEM_DENIED = "problem_denied"
    ALREADY_SOLVED = "already_solved"
    NO_BUDGET = "no_budget"
    WRONG_CONTACT = "wrong_contact"
    LATER_TIMING = "later_timing"
    MEETING = "meeting"
    PILOT = "pilot"
    CLOSED_DEAL = "closed_deal"
    OPTED_OUT = "opted_out"
    BOUNCED = "bounced"
