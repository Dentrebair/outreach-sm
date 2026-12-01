"""Prospect workflow state machine.

Only the orchestrator (and operator actions routed through it) calls `transition`. Workers
return artifacts; they never change state. Transitions are validated against the table below
and applied with optimistic locking, and every change is written to workflow_events.
"""
from __future__ import annotations

from enum import StrEnum

from dentrebair.persistence.db import Database


class S(StrEnum):
    NEW = "NEW"
    VERIFIED = "VERIFIED"
    REJECTED_DISCOVERY = "REJECTED_DISCOVERY"
    DUPLICATE = "DUPLICATE"
    INVESTIGATING = "INVESTIGATING"
    INVESTIGATED = "INVESTIGATED"
    QUALIFYING = "QUALIFYING"
    QUALIFIED = "QUALIFIED"
    ALGORITHM_ONLY = "ALGORITHM_ONLY"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    REJECTED = "REJECTED"
    CONTACT_RESEARCH = "CONTACT_RESEARCH"
    AWAITING_ENRICHMENT = "AWAITING_ENRICHMENT"   # profiles queued in ReachHunt; operator runs "Enrich email"
    CONTACTS_READY = "CONTACTS_READY"
    NO_ELIGIBLE_CONTACT = "NO_ELIGIBLE_CONTACT"
    DRAFTING = "DRAFTING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    DRAFT_NEEDS_OPERATOR = "DRAFT_NEEDS_OPERATOR"
    CONTACTED = "CONTACTED"
    REPLIED = "REPLIED"
    CLOSED = "CLOSED"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    FAILED = "FAILED"


INTERRUPTIBLE = {S.BUDGET_EXHAUSTED, S.FAILED}

TRANSITIONS: dict[S, set[S]] = {
    S.NEW: {S.VERIFIED, S.REJECTED_DISCOVERY, S.DUPLICATE},
    S.VERIFIED: {S.INVESTIGATING, S.DUPLICATE},
    S.INVESTIGATING: {S.INVESTIGATED, S.REJECTED, S.VERIFIED},
    S.INVESTIGATED: {S.QUALIFYING},
    S.QUALIFYING: {S.QUALIFIED, S.ALGORITHM_ONLY, S.REVIEW_REQUIRED, S.REJECTED, S.INVESTIGATED},
    S.QUALIFIED: {S.CONTACT_RESEARCH, S.VERIFIED},
    S.CONTACT_RESEARCH: {S.CONTACTS_READY, S.NO_ELIGIBLE_CONTACT, S.AWAITING_ENRICHMENT, S.QUALIFIED},
    S.AWAITING_ENRICHMENT: {S.CONTACTS_READY, S.NO_ELIGIBLE_CONTACT, S.QUALIFIED},
    S.CONTACTS_READY: {S.DRAFTING},
    S.DRAFTING: {S.AWAITING_APPROVAL, S.DRAFT_NEEDS_OPERATOR, S.CONTACTS_READY, S.NO_ELIGIBLE_CONTACT},
    S.AWAITING_APPROVAL: {S.CONTACTED, S.CONTACTS_READY, S.VERIFIED, S.REJECTED},
    S.DRAFT_NEEDS_OPERATOR: {S.AWAITING_APPROVAL, S.CONTACTS_READY, S.VERIFIED, S.REJECTED},
    S.CONTACTED: {S.REPLIED},
    S.REPLIED: set(),
    S.REVIEW_REQUIRED: {S.VERIFIED, S.REJECTED},
    S.ALGORITHM_ONLY: {S.VERIFIED, S.REJECTED},
    S.REJECTED: {S.VERIFIED},
    S.REJECTED_DISCOVERY: {S.NEW},
    S.NO_ELIGIBLE_CONTACT: {S.QUALIFIED},
    S.DUPLICATE: set(),
    S.CLOSED: set(),
    S.BUDGET_EXHAUSTED: set(),   # resume handled by RESUME_TO
    S.FAILED: set(),
}
# Any state can be interrupted by budget exhaustion or failure, and an operator can close.
for _s in list(TRANSITIONS):
    if _s not in (S.CLOSED,):
        TRANSITIONS[_s] |= {S.BUDGET_EXHAUSTED, S.FAILED, S.CLOSED}

# In-progress states and the checkpoint they resume from.
IN_PROGRESS_ENTRY: dict[S, S] = {
    S.INVESTIGATING: S.VERIFIED,
    S.QUALIFYING: S.INVESTIGATED,
    S.CONTACT_RESEARCH: S.QUALIFIED,
    S.DRAFTING: S.CONTACTS_READY,
}


def resume_target(previous: S) -> S:
    """Where a FAILED/BUDGET_EXHAUSTED prospect resumes, given the state it was interrupted in."""
    return IN_PROGRESS_ENTRY.get(previous, previous)


class InvalidTransition(Exception):
    pass


class ConcurrentTransition(Exception):
    pass


def allowed(src: S, dst: S) -> bool:
    return dst in TRANSITIONS.get(src, set())


def transition(db: Database, prospect_id: str, dst: S, *, reason: str, actor: str, expect: S | set[S] | None = None) -> S:
    with db.tx() as c:
        row = c.execute("SELECT state FROM prospects WHERE id=%s FOR UPDATE", (prospect_id,)).fetchone()
        if row is None:
            raise InvalidTransition(f"prospect {prospect_id} not found")
        src = S(row["state"])
        if expect is not None:
            exp = {expect} if isinstance(expect, S) else set(expect)
            if src not in exp:
                raise ConcurrentTransition(f"prospect {prospect_id} is {src}, expected {sorted(exp)}")
        if not allowed(src, dst):
            raise InvalidTransition(f"{src} -> {dst} is not allowed")
        c.execute(
            "UPDATE prospects SET state=%s, previous_state=%s, status_reason=%s, updated_at=now(), "
            "lease_owner=CASE WHEN %s THEN lease_owner ELSE NULL END, "
            "lease_expires_at=CASE WHEN %s THEN lease_expires_at ELSE NULL END WHERE id=%s",
            (dst.value, src.value, reason[:2000], dst in IN_PROGRESS_ENTRY, dst in IN_PROGRESS_ENTRY, prospect_id),
        )
        c.execute("INSERT INTO workflow_events(prospect_id, from_state, to_state, reason, actor) VALUES (%s,%s,%s,%s,%s)",
                  (prospect_id, src.value, dst.value, reason[:2000], actor))
    return src


def resume(db: Database, prospect_id: str, actor: str) -> S:
    """Return an interrupted prospect to its last checkpoint."""
    with db.tx() as c:
        row = c.execute("SELECT state, previous_state FROM prospects WHERE id=%s FOR UPDATE", (prospect_id,)).fetchone()
        state = S(row["state"])
        if state not in INTERRUPTIBLE:
            raise InvalidTransition(f"prospect is {state}; only FAILED/BUDGET_EXHAUSTED can be resumed")
        target = resume_target(S(row["previous_state"])) if row["previous_state"] else S.NEW
        c.execute("UPDATE prospects SET state=%s, previous_state=%s, status_reason=%s, lease_owner=NULL, "
                  "lease_expires_at=NULL, updated_at=now() WHERE id=%s", (target.value, state.value, "resumed", prospect_id))
        c.execute("INSERT INTO workflow_events(prospect_id, from_state, to_state, reason, actor) VALUES (%s,%s,%s,%s,%s)",
                  (prospect_id, state.value, target.value, "resumed from checkpoint", actor))
    return target


def recover_stale_leases(db: Database) -> int:
    """Crash recovery: in-progress prospects whose lease expired go back to their checkpoint."""
    n = 0
    for in_prog, entry in IN_PROGRESS_ENTRY.items():
        with db.tx() as c:
            rows = c.execute("SELECT id FROM prospects WHERE state=%s AND (lease_expires_at IS NULL OR lease_expires_at < now()) "
                             "FOR UPDATE SKIP LOCKED", (in_prog.value,)).fetchall()
            for r in rows:
                c.execute("UPDATE prospects SET state=%s, previous_state=%s, lease_owner=NULL, lease_expires_at=NULL, "
                          "status_reason='lease expired; resumed from checkpoint', updated_at=now() WHERE id=%s",
                          (entry.value, in_prog.value, r["id"]))
                c.execute("INSERT INTO workflow_events(prospect_id, from_state, to_state, reason, actor) VALUES (%s,%s,%s,%s,'system')",
                          (r["id"], in_prog.value, entry.value, "lease expired"))
                n += 1
    return n
