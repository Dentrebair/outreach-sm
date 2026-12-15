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


class Basis(StrEnum):
    """What kind of source a claim rests on; set by code from the cited evidence, never by the model."""

    COMPANY_STATEMENT = "company_statement"
    CUSTOMER_EXPERIENCE = "customer_experience"
    ADVERTISED_HIRING = "advertised_hiring"
    THIRD_PARTY = "third_party"
    INDUSTRY_ASSUMPTION = "industry_assumption"
    MIXED = "mixed"


class OpportunityState(StrEnum):
    CANDIDATE = "candidate"
    READY_FOR_REVIEW = "ready_for_review"
    APPROVED = "approved"
    SENT = "sent"
    CLOSED = "closed"
    MONITOR = "monitor"
    REJECTED = "rejected"


class Verdict(StrEnum):
    """Verification verdicts (CR-001 §11, D-041: "requires additional validation" folded into the others)."""

    SUPPORTED = "supported"
    VALIDATION_FIRST = "validation_first"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    CONTRADICTED = "contradicted"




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
