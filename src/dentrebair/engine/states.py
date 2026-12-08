"""The only place engine task and company states change (plan §4). Model output never changes state."""
from __future__ import annotations

import datetime as dt
from typing import Any

import psycopg

from dentrebair.engine.enums import (CompanyReason, CompanyState, OpportunityReason, OpportunityState, TaskStatus,
                                     TerminationReason)
from dentrebair.persistence.db import J

T = TaskStatus
TASK_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    T.QUEUED: frozenset({T.RUNNING, T.CANCELLED}),
    T.RUNNING: frozenset({T.QUEUED, T.COMPLETED, T.STOPPED_BUDGET, T.STOPPED_NO_PROGRESS, T.NEEDS_PRIVATE_INFO,
                          T.FAILED, T.DEAD_LETTER, T.CANCELLED}),
}
TERMINAL_TASK = frozenset(set(TaskStatus) - {T.QUEUED, T.RUNNING})

C = CompanyState
COMPANY_TRANSITIONS: dict[CompanyState, frozenset[CompanyState]] = {
    C.NEW: frozenset({C.SCREENED, C.MONITOR, C.REJECTED}),        # new -> monitor: still unevidenced after the targeted search (D-046)
    C.SCREENED: frozenset({C.RESEARCHED, C.MONITOR, C.REJECTED}),
    C.RESEARCHED: frozenset({C.MONITOR, C.REJECTED}),
    C.MONITOR: frozenset({C.SCREENED}),
}

O = OpportunityState
OPPORTUNITY_TRANSITIONS: dict[OpportunityState, frozenset[OpportunityState]] = {   # plan §4 (D-042)
    O.CANDIDATE: frozenset({O.READY_FOR_REVIEW, O.MONITOR, O.REJECTED}),
    O.READY_FOR_REVIEW: frozenset({O.APPROVED, O.REJECTED}),
    O.APPROVED: frozenset({O.SENT, O.REJECTED, O.READY_FOR_REVIEW}),   # an edit after approval voids it (AT-44)
    O.SENT: frozenset({O.CLOSED}),
    O.MONITOR: frozenset({O.CANDIDATE, O.REJECTED}),
}


class InvalidTransition(Exception):
    pass


def check_task(current: TaskStatus, target: TaskStatus, reason: TerminationReason | None) -> None:
    if target not in TASK_TRANSITIONS.get(current, frozenset()):
        raise InvalidTransition(f"task {current} -> {target} is not allowed")
    if target in TERMINAL_TASK and reason is None:
        raise InvalidTransition(f"task -> {target} needs a termination reason")


def check_company(current: CompanyState, target: CompanyState, reason: CompanyReason | None) -> None:
    if target not in COMPANY_TRANSITIONS.get(current, frozenset()):
        raise InvalidTransition(f"company {current} -> {target} is not allowed")
    if target in (C.REJECTED, C.MONITOR) and reason is None:
        raise InvalidTransition(f"company -> {target} needs a reason")


def audit(conn: psycopg.Connection, actor: str, action: str, target_type: str, target_id: str, details: dict[str, Any]) -> None:
    conn.execute("INSERT INTO audit_log(actor, action, target_type, target_id, details) VALUES (%s,%s,%s,%s,%s)",
                 (actor, action, target_type, str(target_id), J(details)))


def transition_company(conn: psycopg.Connection, company_id: str, target: CompanyState, *, actor: str,
                       reason: CompanyReason | None = None, review_on: dt.date | None = None) -> None:
    row = conn.execute("SELECT state FROM engine_companies WHERE id=%s FOR UPDATE", (company_id,)).fetchone()
    if row is None:
        raise InvalidTransition(f"company {company_id} not found")
    current = CompanyState(row["state"])
    check_company(current, target, reason)
    conn.execute("UPDATE engine_companies SET state=%s, termination_reason=%s, review_on=%s, updated_at=now() WHERE id=%s",
                 (target.value, reason.value if reason else None, review_on if target == C.MONITOR else None, company_id))
    audit(conn, actor, "engine:company_state", "engine_company", company_id,
          {"from": current.value, "to": target.value, "reason": reason.value if reason else None})


def transition_opportunity(conn: psycopg.Connection, opportunity_id: str, target: OpportunityState, *, actor: str,
                           reason: OpportunityReason | None = None) -> None:
    row = conn.execute("SELECT state FROM engine_opportunities WHERE id=%s FOR UPDATE", (opportunity_id,)).fetchone()
    if row is None:
        raise InvalidTransition(f"opportunity {opportunity_id} not found")
    current = OpportunityState(row["state"])
    if target not in OPPORTUNITY_TRANSITIONS.get(current, frozenset()):
        raise InvalidTransition(f"opportunity {current} -> {target} is not allowed")
    if target in (O.REJECTED, O.MONITOR) and reason is None:
        raise InvalidTransition(f"opportunity -> {target} needs a reason")
    conn.execute("UPDATE engine_opportunities SET state=%s, termination_reason=%s, updated_at=now() WHERE id=%s",
                 (target.value, reason.value if reason else None, opportunity_id))
    audit(conn, actor, "engine:opportunity_state", "engine_opportunity", opportunity_id,
          {"from": current.value, "to": target.value, "reason": reason.value if reason else None})
