"""Business performance metrics, computed from PostgreSQL.

Each metric states its numerator, denominator and source:
  SYSTEM          - counted from workflow/execution records
  HUMAN_VALIDATED - based on operator labels/corrections only
  MODEL_EVALUATED - based on LLM evaluator scores (never mixed with human-validated accuracy)
Operational telemetry (latency, tokens, cost per span, errors) lives in Phoenix; these are the
business metrics Phoenix does not compute.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Metric:
    key: str
    stage: str
    name: str
    numerator: str
    denominator: str
    source: str
    num_sql: str
    den_sql: str


C = "%(campaign)s::uuid"   # campaign filter placeholder (NULL = all campaigns)
P = f"(p.campaign_id = {C} OR {C} IS NULL)"

METRICS: list[Metric] = [
    Metric("company_relevance", "1 discovery", "Company relevance", "prospects verified", "prospects discovered (excl. duplicates)", "SYSTEM",
           f"SELECT COUNT(*) FROM prospects p WHERE {P} AND p.state NOT IN ('NEW','REJECTED_DISCOVERY','DUPLICATE')",
           f"SELECT COUNT(*) FROM prospects p WHERE {P} AND p.state NOT IN ('NEW','DUPLICATE')"),
    Metric("duplicate_rate", "1 discovery", "Duplicate rate", "prospects marked DUPLICATE", "all prospects", "SYSTEM",
           f"SELECT COUNT(*) FROM prospects p WHERE {P} AND p.state='DUPLICATE'", f"SELECT COUNT(*) FROM prospects p WHERE {P}"),
    Metric("cost_per_relevant_company", "1 discovery", "Cost per relevant company (USD)", "discovery spend", "verified prospects", "SYSTEM",
           f"SELECT COALESCE(SUM(amount),0) FROM budget_ledger b WHERE b.kind='cost_usd' AND b.scope='discovery' AND (b.campaign_id={C} OR {C} IS NULL)",
           f"SELECT COUNT(*) FROM prospects p WHERE {P} AND p.state NOT IN ('NEW','REJECTED_DISCOVERY','DUPLICATE')"),
    Metric("evidence_verification", "2 investigation", "Verified evidence ratio", "evidence items with verified quotes", "evidence items", "SYSTEM",
           f"SELECT COUNT(*) FROM evidence e JOIN prospects p ON p.id=e.prospect_id WHERE {P} AND e.excerpt_verified",
           f"SELECT COUNT(*) FROM evidence e JOIN prospects p ON p.id=e.prospect_id WHERE {P}"),
    Metric("unsupported_claims", "2 investigation", "Factual errors found by operator", "FACTUAL_ERROR / HISTORICAL corrections",
           "opportunities reviewed by operator", "HUMAN_VALIDATED",
           "SELECT COUNT(*) FROM feedback WHERE human_validated AND category IN ('FACTUAL_ERROR','HISTORICAL_PRESENTED_AS_CURRENT')",
           "SELECT COUNT(DISTINCT target_id) FROM feedback WHERE human_validated AND target_type IN ('opportunity','message','prospect')"),
    Metric("missed_existing_automation", "2 investigation", "Existing automation missed", "MISSED_EXISTING_AUTOMATION corrections",
           "opportunities reviewed by operator", "HUMAN_VALIDATED",
           "SELECT COUNT(*) FROM feedback WHERE human_validated AND category='MISSED_EXISTING_AUTOMATION'",
           "SELECT COUNT(DISTINCT target_id) FROM feedback WHERE human_validated AND target_type IN ('opportunity','message','prospect')"),
    Metric("cost_per_investigation", "2 investigation", "Cost per investigation (USD)", "prospect research spend", "investigated prospects", "SYSTEM",
           f"SELECT COALESCE(SUM(b.amount),0) FROM budget_ledger b JOIN prospects p ON p.id=b.prospect_id WHERE {P} AND b.kind='cost_usd'",
           f"SELECT COUNT(DISTINCT a.prospect_id) FROM artifacts a JOIN prospects p ON p.id=a.prospect_id WHERE {P} AND a.kind='investigation'"),
    Metric("qualification_rate", "3 qualification", "Qualified share", "QUALIFIED opportunities", "opportunities assessed", "SYSTEM",
           f"SELECT COUNT(*) FROM opportunities o JOIN prospects p ON p.id=o.prospect_id WHERE {P} AND NOT o.invalidated AND o.decision='QUALIFIED'",
           f"SELECT COUNT(*) FROM opportunities o JOIN prospects p ON p.id=o.prospect_id WHERE {P} AND NOT o.invalidated"),
    Metric("false_acceptance", "3 qualification", "False acceptance rate", "QUALIFIED later labelled WRONG_QUALIFICATION",
           "QUALIFIED opportunities reviewed", "HUMAN_VALIDATED",
           "SELECT COUNT(*) FROM feedback f JOIN opportunities o ON o.id::text=f.target_id WHERE f.category='WRONG_QUALIFICATION' AND o.decision='QUALIFIED'",
           "SELECT COUNT(DISTINCT f.target_id) FROM feedback f JOIN opportunities o ON o.id::text=f.target_id WHERE f.human_validated AND o.decision='QUALIFIED'"),
    Metric("false_rejection", "3 qualification", "False rejection rate", "rejections labelled WRONG_QUALIFICATION",
           "rejected opportunities reviewed", "HUMAN_VALIDATED",
           "SELECT COUNT(*) FROM feedback f JOIN opportunities o ON o.id::text=f.target_id WHERE f.category='WRONG_QUALIFICATION' AND o.decision<>'QUALIFIED'",
           "SELECT COUNT(DISTINCT f.target_id) FROM feedback f JOIN opportunities o ON o.id::text=f.target_id WHERE f.human_validated AND o.decision<>'QUALIFIED'"),
    Metric("cost_per_qualified", "3 qualification", "Cost per qualified opportunity (USD)", "all research spend", "QUALIFIED opportunities", "SYSTEM",
           f"SELECT COALESCE(SUM(b.amount),0) FROM budget_ledger b WHERE b.kind='cost_usd' AND (b.campaign_id={C} OR {C} IS NULL)",
           f"SELECT COUNT(*) FROM opportunities o JOIN prospects p ON p.id=o.prospect_id WHERE {P} AND NOT o.invalidated AND o.decision='QUALIFIED'"),
    Metric("verified_email_ratio", "4 contacts", "Verified email ratio", "contacts with VALID email (non-mock)", "contacts identified", "SYSTEM",
           "SELECT COUNT(DISTINCT contact_id) FROM contact_emails WHERE verification_status='VALID' AND NOT is_mock",
           "SELECT COUNT(*) FROM contacts"),
    Metric("contact_relevance", "4 contacts", "Contact errors", "CONTACT_ERROR corrections", "contacts identified", "HUMAN_VALIDATED",
           "SELECT COUNT(*) FROM feedback WHERE human_validated AND category='CONTACT_ERROR'", "SELECT COUNT(*) FROM contacts"),
    Metric("draft_pass_rate", "5 outreach", "Evaluator pass rate", "drafts passing independent evaluation", "drafts", "MODEL_EVALUATED",
           "SELECT COUNT(*) FROM messages WHERE created_by='outreach_drafter' AND (evaluation->>'passed')::boolean",
           "SELECT COUNT(*) FROM messages WHERE created_by='outreach_drafter'"),
    Metric("operator_correction_rate", "5 outreach", "Operator correction rate", "drafts edited or rejected by operator", "drafts reviewed", "HUMAN_VALIDATED",
           "SELECT COUNT(DISTINCT target_id) FROM feedback WHERE target_type='message' AND category IN ('OPERATOR_EDIT','OPERATOR_REJECTION','FACTUAL_ERROR','MESSAGING')",
           "SELECT COUNT(*) FROM messages WHERE status NOT IN ('DRAFT','NEEDS_OPERATOR','APPROVAL_REQUIRED')"),
    Metric("approval_rate", "5 outreach", "Draft approval rate", "drafts approved", "drafts reviewed", "HUMAN_VALIDATED",
           "SELECT COUNT(DISTINCT message_id) FROM message_approvals WHERE approval_kind='OPERATOR'",
           "SELECT COUNT(*) FROM messages WHERE status NOT IN ('DRAFT','NEEDS_OPERATOR','APPROVAL_REQUIRED')"),
    Metric("accepted_messages", "6 execution", "Accepted by provider", "outbox ACCEPTED (live)", "live send attempts", "SYSTEM",
           "SELECT COUNT(*) FROM outbox WHERE NOT dry_run AND status IN ('ACCEPTED','BOUNCED')", "SELECT COUNT(*) FROM outbox WHERE NOT dry_run"),
    Metric("bounce_rate", "6 execution", "Bounce rate", "BOUNCED", "accepted live messages", "SYSTEM",
           "SELECT COUNT(*) FROM outbox WHERE NOT dry_run AND status='BOUNCED'",
           "SELECT COUNT(*) FROM outbox WHERE NOT dry_run AND status IN ('ACCEPTED','BOUNCED')"),
    Metric("duplicate_sends", "6 execution", "Duplicate sends", "recipients with >1 accepted initial message", "recipients contacted", "SYSTEM",
           "SELECT COUNT(*) FROM (SELECT lower(o.recipient) FROM outbox o JOIN messages m ON m.id=o.message_id WHERE NOT o.dry_run AND "
           "o.status IN ('ACCEPTED','BOUNCED') AND m.sequence_step=0 GROUP BY 1 HAVING COUNT(*)>1) x",
           "SELECT COUNT(DISTINCT lower(recipient)) FROM outbox WHERE NOT dry_run AND status IN ('ACCEPTED','BOUNCED')"),
    Metric("approval_compliance", "6 execution", "Sends with valid approval", "accepted sends whose hash matches an approval", "accepted sends", "SYSTEM",
           "SELECT COUNT(*) FROM outbox o WHERE NOT o.dry_run AND o.status IN ('ACCEPTED','BOUNCED','UNCERTAIN') AND EXISTS (SELECT 1 FROM "
           "message_approvals a WHERE a.message_id=o.message_id AND a.content_hash=o.content_hash)",
           "SELECT COUNT(*) FROM outbox WHERE NOT dry_run AND status IN ('ACCEPTED','BOUNCED','UNCERTAIN')"),
    Metric("opt_out_processing", "6 execution", "Opt-outs suppressed", "opt-out events with a suppression", "opt-out events", "SYSTEM",
           "SELECT COUNT(*) FROM mailbox_events e WHERE e.kind='OPT_OUT' AND EXISTS (SELECT 1 FROM suppressions s WHERE s.contact_id=e.contact_id "
           "OR lower(s.email)=lower(e.from_address))", "SELECT COUNT(*) FROM mailbox_events WHERE kind='OPT_OUT'"),
    Metric("positive_reply_rate", "7 learning", "Positive replies", "POSITIVE/QUESTION replies", "accepted live messages", "SYSTEM",
           "SELECT COUNT(*) FROM mailbox_events WHERE kind='REPLY' AND classification IN ('POSITIVE','QUESTION')",
           "SELECT COUNT(*) FROM outbox WHERE NOT dry_run AND status IN ('ACCEPTED','BOUNCED')"),
    Metric("qualified_conversations", "7 learning", "Qualified conversations", "operator-labelled QUALIFIED_CONVERSATION", "replies", "HUMAN_VALIDATED",
           "SELECT COUNT(*) FROM feedback WHERE category='QUALIFIED_CONVERSATION'", "SELECT COUNT(*) FROM mailbox_events WHERE kind='REPLY'"),
    Metric("meetings", "7 learning", "Meetings", "operator-labelled MEETING", "qualified conversations", "HUMAN_VALIDATED",
           "SELECT COUNT(*) FROM feedback WHERE category='MEETING'", "SELECT GREATEST(COUNT(*),0) FROM feedback WHERE category='QUALIFIED_CONVERSATION'"),
    Metric("validated_opportunities", "7 learning", "Validated business opportunities", "operator-labelled VALIDATED_OPPORTUNITY",
           "meetings", "HUMAN_VALIDATED",
           "SELECT COUNT(*) FROM feedback WHERE category='VALIDATED_OPPORTUNITY'", "SELECT COUNT(*) FROM feedback WHERE category='MEETING'"),
    Metric("regression_rate", "7 learning", "Proposal regression rate", "proposal evaluations that failed", "proposal evaluations", "SYSTEM",
           "SELECT COUNT(*) FROM eval_runs WHERE kind='proposal_eval' AND passed=false", "SELECT COUNT(*) FROM eval_runs WHERE kind='proposal_eval'"),
]


def compute(db, campaign_id: str | None = None) -> list[dict]:
    out = []
    for m in METRICS:
        args = {"campaign": campaign_id}
        num = float(db.one(f"SELECT ({m.num_sql}) AS v", args)["v"] or 0)
        den = float(db.one(f"SELECT ({m.den_sql}) AS v", args)["v"] or 0)
        value = None if den == 0 else round(num / den, 4)
        out.append({"key": m.key, "stage": m.stage, "name": m.name, "numerator": m.numerator, "denominator": m.denominator,
                    "source": m.source, "num": num, "den": den, "value": value})
    return out
