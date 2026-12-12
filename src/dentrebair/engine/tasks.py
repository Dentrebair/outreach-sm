"""Durable research tasks on PostgreSQL (plan §4, D-044: the existing lease-based job handling, now for tasks).

* `enqueue` is idempotent on `idempotency_key`: the same task is never created twice.
* `claim` leases one queued task of a running campaign with FOR UPDATE SKIP LOCKED, so workers never share a task.
* `run_one` runs it and records how it ended. Partial results the handler saved are kept on every stop.
* `recover_stale` returns tasks whose worker died (lease expired) to the queue, after charging any reservation the
  dead worker left open; the rerun replays stored provider responses instead of paying again.
Every terminal status carries a termination reason (CR-001 §16).
"""
from __future__ import annotations

import os
import socket
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable

from dentrebair.agents.llm import WorkerFailed
from dentrebair.engine.base import StrictModel
from dentrebair.engine.budget import BudgetRefused, CampaignNotRunning, EngineBudget, Spend
from dentrebair.engine.enums import BUDGET_TERMINATION, BudgetLevel, CampaignStatus, Stage, TaskStatus, TerminationReason
from dentrebair.engine.gateway import CallResult, ProviderGateway, V
from dentrebair.engine.providers.base import Provider
from dentrebair.engine.states import audit, check_task
from dentrebair.persistence.db import Database, J


class TaskSpec(StrictModel):
    campaign_id: str
    company_id: str | None
    stage: Stage
    kind: str
    objective: str
    idempotency_key: str
    scope: dict[str, Any] = {}
    limits: dict[str, Any] = {}
    max_attempts: int = 3


class StopTask(Exception):
    """Raised by a handler to end its task early with a recorded reason (no progress, private information needed)."""

    def __init__(self, status: TaskStatus, reason: TerminationReason, note: str = ""):
        self.status, self.reason = status, reason
        super().__init__(note or reason.value)


@dataclass
class TaskContext:
    task: dict
    gateway: ProviderGateway
    db: Database
    partial: dict[str, Any] = field(default_factory=dict)
    lease_seconds: int = 600

    @property
    def spend(self) -> Spend:
        t = self.task
        return Spend(str(t["campaign_id"]), Stage(t["stage"]), str(t["company_id"]) if t["company_id"] else None, str(t["id"]))

    def call(self, module: str, operation: str, request: StrictModel, response_model: type[V],
             providers: list[Provider]) -> CallResult[V]:
        return self.gateway.call(self.spend, module, operation, request, response_model, providers)

    def save_partial(self, **values: Any) -> None:
        """Checkpoint: kept if the task later stops on a budget or fails."""
        self.partial.update(values)
        self.db.run("UPDATE engine_research_tasks SET result=%s, lease_expires_at=now() + make_interval(secs => %s), updated_at=now() "
                    "WHERE id=%s AND lease_owner=%s", (J(self.partial), self.lease_seconds, self.task["id"], self.task["lease_owner"]))


Handler = Callable[[TaskContext], dict[str, Any]]


def default_owner() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def enqueue(db: Database, spec: TaskSpec) -> tuple[str, bool]:
    """Returns (task id, created). An existing key returns the existing task unchanged."""
    row = db.one("INSERT INTO engine_research_tasks(campaign_id, company_id, stage, kind, objective, scope, limits, idempotency_key, "
                 "max_attempts) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (idempotency_key) DO NOTHING RETURNING id",
                 (spec.campaign_id, spec.company_id, spec.stage.value, spec.kind, spec.objective, J(spec.scope), J(spec.limits),
                  spec.idempotency_key, spec.max_attempts))
    if row:
        return str(row["id"]), True
    existing = db.one("SELECT id FROM engine_research_tasks WHERE idempotency_key=%s", (spec.idempotency_key,))
    return str(existing["id"]), False


def repeat_key(db: Database, base: str) -> str:
    """An idempotency key for an operator's repeated request: the waiting task's key while one is queued or running
    (a double click runs nothing twice), a new key once the earlier ones have finished (each click asks again)."""
    rows = db.all("SELECT idempotency_key, status FROM engine_research_tasks WHERE idempotency_key = %s "
                  "OR idempotency_key LIKE %s", (base, base.replace("%", r"\%").replace("_", r"\_") + ":r%"))
    waiting = [r["idempotency_key"] for r in rows if r["status"] in ("queued", "running")]
    if waiting:
        return waiting[0]
    return base if not rows else f"{base}:r{len(rows)}"


def claim(db: Database, owner: str, lease_seconds: int, kinds: list[str], campaign_id: str | None = None,
          task_id: str | None = None) -> dict | None:
    """Only kinds this worker has handlers for; tasks of other kinds stay queued for a worker that knows them.
    `task_id`: claim only that task (the review page runs the operator's regenerate at once)."""
    with db.tx() as c:
        row = c.execute(
            "SELECT t.* FROM engine_research_tasks t JOIN engine_research_campaigns k ON k.id=t.campaign_id "
            "WHERE t.status='queued' AND k.status='running' AND t.kind = ANY(%s) AND (%s::uuid IS NULL OR t.campaign_id=%s::uuid) "
            "AND (%s::uuid IS NULL OR t.id=%s::uuid) "
            "ORDER BY t.created_at, t.id FOR UPDATE OF t SKIP LOCKED LIMIT 1",
            (kinds, campaign_id, campaign_id, task_id, task_id)).fetchone()
        if row is None:
            return None
        check_task(TaskStatus.QUEUED, TaskStatus.RUNNING, None)
        return c.execute(
            "UPDATE engine_research_tasks SET status='running', attempts=attempts+1, lease_owner=%s, "
            "lease_expires_at=now() + make_interval(secs => %s), started_at=COALESCE(started_at, now()), updated_at=now() "
            "WHERE id=%s RETURNING *", (owner, lease_seconds, row["id"])).fetchone()


def _finish(db: Database, task: dict, status: TaskStatus, reason: TerminationReason | None, *, result: dict | None,
            error: str | None, actor: str) -> None:
    with db.tx() as c:
        cur = c.execute("SELECT status, lease_owner FROM engine_research_tasks WHERE id=%s FOR UPDATE", (task["id"],)).fetchone()
        if cur["status"] != TaskStatus.RUNNING or cur["lease_owner"] != task["lease_owner"]:
            return                     # the lease was taken over (recovered); the new owner records the outcome
        check_task(TaskStatus.RUNNING, status, reason)
        terminal = status != TaskStatus.QUEUED
        c.execute("UPDATE engine_research_tasks SET status=%s, termination_reason=%s, result=COALESCE(%s, result), last_error=%s, "
                  "lease_owner=NULL, lease_expires_at=NULL, finished_at=CASE WHEN %s THEN now() ELSE NULL END, updated_at=now() "
                  "WHERE id=%s", (status.value, reason.value if reason else None, J(result) if result is not None else None,
                                  (error or "")[:2000] or None, terminal, task["id"]))
        audit(c, actor, "engine:task_end" if terminal else "engine:task_retry", "engine_task", str(task["id"]),
              {"status": status.value, "reason": reason.value if reason else None, "attempt": task["attempts"],
               "error": (error or "")[:300] or None})


def pause_campaign(db: Database, campaign_id: str, reason: str, actor: str) -> bool:
    with db.tx() as c:
        row = c.execute("UPDATE engine_research_campaigns SET status='paused', pause_reason=%s, updated_at=now() "
                        "WHERE id=%s AND status='running' RETURNING id", (reason, campaign_id)).fetchone()
        if row:
            audit(c, actor, "engine:campaign_paused", "engine_campaign", campaign_id, {"reason": reason})
        return row is not None


def _retry_or_dead(db: Database, task: dict, error: str, actor: str) -> TaskStatus:
    if task["attempts"] < task["max_attempts"]:
        _finish(db, task, TaskStatus.QUEUED, None, result=None, error=error, actor=actor)
        return TaskStatus.QUEUED
    _finish(db, task, TaskStatus.DEAD_LETTER, TerminationReason.MAX_ATTEMPTS_EXCEEDED, result=None, error=error, actor=actor)
    return TaskStatus.DEAD_LETTER


def run_one(db: Database, gateway: ProviderGateway, handlers: dict[str, Handler], *, owner: str | None = None,
            lease_seconds: int = 600, campaign_id: str | None = None, task_id: str | None = None) -> tuple[str, TaskStatus] | None:
    """Claim and run one task. Returns (task id, status it ended in), or None when nothing is queued."""
    owner = owner or default_owner()
    task = claim(db, owner, lease_seconds, sorted(handlers), campaign_id, task_id)
    if task is None:
        return None
    actor = f"engine:{owner}"
    ctx = TaskContext(task=task, gateway=gateway, db=db, partial=dict(task["result"] or {}), lease_seconds=lease_seconds)
    tid = str(task["id"])
    handler = handlers[task["kind"]]
    try:
        result = handler(ctx)
    except BudgetRefused as exc:
        reason = BUDGET_TERMINATION[exc.level]
        _finish(db, task, TaskStatus.STOPPED_BUDGET, reason, result=ctx.partial, error=str(exc), actor=actor)
        if exc.level == BudgetLevel.CAMPAIGN:
            pause_campaign(db, str(task["campaign_id"]), reason.value, actor)
        return tid, TaskStatus.STOPPED_BUDGET
    except CampaignNotRunning as exc:
        _finish(db, task, TaskStatus.CANCELLED, TerminationReason.CAMPAIGN_NOT_RUNNING, result=ctx.partial, error=str(exc), actor=actor)
        return tid, TaskStatus.CANCELLED
    except StopTask as exc:
        _finish(db, task, exc.status, exc.reason, result=ctx.partial, error=str(exc), actor=actor)
        return tid, exc.status
    except WorkerFailed as exc:          # the model gateway already made its bounded retries
        _finish(db, task, TaskStatus.FAILED, TerminationReason.INVALID_MODEL_OUTPUT, result=ctx.partial, error=str(exc), actor=actor)
        return tid, TaskStatus.FAILED
    except Exception as exc:             # anything else: bounded task retry, then dead letter
        detail = f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}"
        return tid, _retry_or_dead(db, task, detail, actor)
    _finish(db, task, TaskStatus.COMPLETED, TerminationReason.COMPLETED, result={**ctx.partial, **(result or {})}, error=None,
            actor=actor)
    return tid, TaskStatus.COMPLETED


def recover_stale(db: Database, budget: EngineBudget, actor: str = "engine:recovery") -> list[str]:
    """Tasks whose lease expired (the worker died) go back to the queue, or to dead letter when out of attempts."""
    rows = db.all("SELECT * FROM engine_research_tasks WHERE status='running' AND lease_expires_at < now()")
    recovered = []
    for task in rows:
        budget.settle_orphans(str(task["id"]))
        _retry_or_dead(db, task, "worker stopped before finishing (lease expired)", actor)
        recovered.append(str(task["id"]))
    return recovered


def retry(db: Database, task_id: str, actor: str) -> str | None:
    """A new task doing what a failed one did, for the operator's Try again; None unless it failed or dead-lettered.
    A double click finds the waiting copy (`repeat_key`)."""
    import re
    t = db.one("SELECT * FROM engine_research_tasks WHERE id=%s", (task_id,))
    if t is None or t["status"] not in ("failed", "dead_letter"):
        return None
    spec = TaskSpec(campaign_id=str(t["campaign_id"]), company_id=str(t["company_id"]) if t["company_id"] else None,
                    stage=Stage(t["stage"]), kind=t["kind"], objective=t["objective"], scope=t["scope"] or {},
                    limits=t["limits"] or {}, max_attempts=t["max_attempts"],
                    idempotency_key=repeat_key(db, re.sub(r":r\d+$", "", t["idempotency_key"])))
    new_id, created = enqueue(db, spec)
    if created:
        with db.tx() as c:
            audit(c, actor, "engine:task_retried", "engine_task", task_id, {"new_task": new_id})
    return new_id


def cancel(db: Database, task_id: str, actor: str) -> bool:
    with db.tx() as c:
        row = c.execute("UPDATE engine_research_tasks SET status='cancelled', termination_reason='cancelled_by_operator', "
                        "lease_owner=NULL, lease_expires_at=NULL, finished_at=now(), updated_at=now() "
                        "WHERE id=%s AND status IN ('queued','running') RETURNING id", (task_id,)).fetchone()
        if row:
            audit(c, actor, "engine:task_end", "engine_task", task_id, {"status": "cancelled", "reason": "cancelled_by_operator"})
        return row is not None


def start_campaign(db: Database, campaign_id: str, actor: str) -> None:
    with db.tx() as c:
        c.execute("UPDATE engine_research_campaigns SET status=%s, pause_reason=NULL, updated_at=now() WHERE id=%s",
                  (CampaignStatus.RUNNING.value, campaign_id))
        audit(c, actor, "engine:campaign_started", "engine_campaign", campaign_id, {})
