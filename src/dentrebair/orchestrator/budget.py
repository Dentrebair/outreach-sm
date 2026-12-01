"""Persistent budget enforcement. Every paid or bounded action reserves before it runs."""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from dentrebair.persistence.db import Database


class BudgetExceeded(Exception):
    def __init__(self, kind: str, limit: float, used: float, requested: float, scope: str):
        self.kind, self.limit, self.used, self.requested, self.scope = kind, limit, used, requested, scope
        super().__init__(f"{scope} budget exhausted for {kind}: used {used:.4f} + {requested:.4f} > limit {limit:.4f}")


@dataclass
class Budget:
    db: Database
    campaign_id: str | None
    prospect_id: str | None
    scope: str                                   # "prospect" | "discovery" | "system"
    limits: dict[str, float] = field(default_factory=dict)
    campaign_cost_limit: float | None = None
    duration_limit_s: float | None = None
    started: float = field(default_factory=time.monotonic)

    def _used(self, kind: str) -> float:
        if self.scope == "prospect" and self.prospect_id:
            # Per-prospect limits apply to the current research round (an operator can grant a new round).
            row = self.db.one(
                "SELECT COALESCE(SUM(amount),0) AS s FROM budget_ledger WHERE prospect_id=%s AND kind=%s AND at > COALESCE("
                "(SELECT MAX(at) FROM budget_ledger WHERE prospect_id=%s AND kind='round_start'), '-infinity')",
                (self.prospect_id, kind, self.prospect_id))
        elif self.campaign_id:
            row = self.db.one("SELECT COALESCE(SUM(amount),0) AS s FROM budget_ledger WHERE campaign_id=%s AND scope=%s AND kind=%s",
                              (self.campaign_id, self.scope, kind))
        else:
            return 0.0
        return float(row["s"])

    def used(self, kind: str) -> float:
        return self._used(kind)

    def campaign_cost(self) -> float:
        if not self.campaign_id:
            return 0.0
        row = self.db.one("SELECT COALESCE(SUM(amount),0) AS s FROM budget_ledger WHERE campaign_id=%s AND kind='cost_usd'",
                          (self.campaign_id,))
        return float(row["s"])

    def ensure(self, kind: str, amount: float = 1.0) -> None:
        self.check_time()
        limit = self.limits.get(kind)
        if limit is not None:
            used = self._used(kind)
            if used + amount > limit + 1e-9:
                raise BudgetExceeded(kind, limit, used, amount, self.scope)
        if kind == "cost_usd" and self.campaign_cost_limit is not None:
            used = self.campaign_cost()
            if used + amount > self.campaign_cost_limit + 1e-9:
                raise BudgetExceeded("cost_usd", self.campaign_cost_limit, used, amount, "campaign")

    def charge(self, kind: str, amount: float, detail: str | None = None) -> None:
        self.db.run(
            "INSERT INTO budget_ledger(campaign_id, prospect_id, scope, kind, amount, detail) VALUES (%s,%s,%s,%s,%s,%s)",
            (self.campaign_id, self.prospect_id, self.scope, kind, amount, detail),
        )

    def check_time(self) -> None:
        if self.duration_limit_s is not None:
            elapsed = time.monotonic() - self.started
            if elapsed > self.duration_limit_s:
                raise BudgetExceeded("duration_seconds", self.duration_limit_s, elapsed, 0, self.scope)


def start_new_round(db: Database, campaign_id: str, prospect_id: str, actor: str, reason: str) -> None:
    """Operator grants a fresh per-prospect allowance. Campaign-wide USD spend still counts everything."""
    db.run("INSERT INTO budget_ledger(campaign_id, prospect_id, scope, kind, amount, detail) VALUES (%s,%s,'prospect','round_start',0,%s)",
           (campaign_id, prospect_id, f"{actor}: {reason}"[:300]))


def unlimited(db: Database) -> Budget:
    return Budget(db=db, campaign_id=None, prospect_id=None, scope="system")
