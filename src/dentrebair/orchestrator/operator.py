"""Operator actions. All go through the state machine and are audited."""
from __future__ import annotations

from dentrebair.execution import messages as msg
from dentrebair.orchestrator.budget import start_new_round
from dentrebair.orchestrator.state import S, resume, transition


def request_more_research(rt, prospect_id: str, actor: str, note: str) -> None:
    """Re-queue a prospect for investigation. Existing evidence is kept; sources already used are not re-fetched."""
    rt.repo.invalidate_opportunities(prospect_id, f"operator requested more research: {note}")
    for m in rt.db.all("SELECT m.id FROM messages m JOIN opportunities o ON o.id=m.opportunity_id WHERE o.prospect_id=%s "
                       "AND m.status IN ('DRAFT','NEEDS_OPERATOR','APPROVAL_REQUIRED','APPROVED')", (prospect_id,)):
        msg.reject(rt.db, str(m["id"]), actor, f"research requested: {note}", category="RESEARCH_REQUESTED", status="RESEARCH_REQUESTED")
    transition(rt.db, prospect_id, S.VERIFIED, reason=f"operator requested more research: {note}", actor=actor)
    p = rt.repo.get_prospect(prospect_id)
    start_new_round(rt.db, str(p["campaign_id"]), prospect_id, actor, f"more research: {note}")
    rt.repo.add_feedback(target_type="prospect", target_id=prospect_id, category="MORE_RESEARCH_REQUESTED", label=None,
                         comment=note, actor=actor)


def reject_prospect(rt, prospect_id: str, actor: str, reason: str, category: str) -> None:
    rt.repo.invalidate_opportunities(prospect_id, f"operator rejected: {reason}")
    transition(rt.db, prospect_id, S.REJECTED, reason=f"operator: {reason}", actor=actor)
    rt.repo.add_feedback(target_type="prospect", target_id=prospect_id, category=category, label="REJECTED", comment=reason, actor=actor)


def close_prospect(rt, prospect_id: str, actor: str, reason: str) -> None:
    transition(rt.db, prospect_id, S.CLOSED, reason=f"operator: {reason}", actor=actor)


def resume_prospect(rt, prospect_id: str, actor: str) -> S:
    p = rt.repo.get_prospect(prospect_id)
    target = resume(rt.db, prospect_id, actor)
    if p["state"] == S.BUDGET_EXHAUSTED.value:
        start_new_round(rt.db, str(p["campaign_id"]), prospect_id, actor, "resumed after budget exhaustion")
    return target


def retry_contacts(rt, prospect_id: str, actor: str) -> None:
    transition(rt.db, prospect_id, S.QUALIFIED, reason="operator requested contact research retry", actor=actor)


def message_ready_for_approval(rt, prospect_id: str, actor: str) -> None:
    """After an operator fixes a NEEDS_OPERATOR draft and it passes evaluation."""
    p = rt.repo.get_prospect(prospect_id)
    if p["state"] == S.DRAFT_NEEDS_OPERATOR.value:
        transition(rt.db, prospect_id, S.AWAITING_APPROVAL, reason="operator-edited draft passed evaluation", actor=actor)
