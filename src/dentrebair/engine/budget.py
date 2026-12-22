"""Budget reservations on the existing budget ledger (plan §7, D-025, D-040, D-042).

Before every paid call the estimated cost (and, for web searches, one search) is reserved inside a transaction that
holds a per-campaign lock, so two workers can never both spend the last cent. After the call the reservation is
reconciled: a `release` row cancels it and an `actual` row records what the provider charged. Failed attempts and
retries are charged too (D-025: retries count). SUM(amount) is always committed spend plus open reservations.

Pools and limits, checked in this order so the global limits win over stage ceilings:
  1. campaign research pool (`budget_usd`, every stage but sourcing) or sourcing pool (`sourcing_budget_usd`)
  2. company money (`company_budget_usd`, per company within the campaign)
  3. company searches (`company_search_limit`)
  4. the stage's search ceiling for that company
The optional playbook stage may not spend the company reserve (`company_reserve_usd`), which is kept for
verification and buyer discovery (AT-54, D-049). Screening and research are the required path and may use it.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

import psycopg

from dentrebair.engine.enums import BudgetLevel, CampaignStatus, Stage
from dentrebair.persistence.db import Database

ZERO = Decimal("0")
RESERVE_GUARDED = frozenset({Stage.PLAYBOOK})      # stages that cannot spend the verification and buyer reserve


class BudgetRefused(Exception):
    def __init__(self, level: BudgetLevel, limit: Decimal, used: Decimal, requested: Decimal):
        self.level, self.limit, self.used, self.requested = level, limit, used, requested
        super().__init__(f"{level.value} limit reached: used {used} + requested {requested} > limit {limit}")


class CampaignNotRunning(Exception):
    def __init__(self, campaign_id: str, status: str):
        self.campaign_id, self.status = campaign_id, status
        super().__init__(f"campaign {campaign_id} is {status}; no spending")


@dataclass(frozen=True)
class Spend:
    """Who a cost belongs to."""
    campaign_id: str
    stage: Stage
    company_id: str | None = None
    task_id: str | None = None
    after_send: bool = False        # D-127: work for an email already sent (follow-ups) goes on after the list stops

    def __post_init__(self) -> None:
        if self.stage != Stage.SOURCING and self.company_id is None:
            raise ValueError("only sourcing spends without a company")


@dataclass(frozen=True)
class Reservation:
    id: str
    spend: Spend
    usd: Decimal
    searches: int


def _d(v: float | Decimal | int) -> Decimal:
    return v if isinstance(v, Decimal) else Decimal(str(v))


class EngineBudget:
    def __init__(self, db: Database):
        self.db = db

    # ------------------------------------------------------------------ reading
    @staticmethod
    def _sum(conn: psycopg.Connection, where: str, params: tuple) -> Decimal:
        row = conn.execute(f"SELECT COALESCE(SUM(amount),0) AS s FROM budget_ledger WHERE scope='engine' AND {where}", params).fetchone()
        return _d(row["s"])

    def spent(self, campaign_id: str, *, company_id: str | None = None, stage: Stage | None = None,
              kind: str = "cost_usd") -> Decimal:
        """Committed spend plus open reservations."""
        where, params = "engine_campaign_id=%s AND kind=%s", [campaign_id, kind]
        if company_id:
            where += " AND engine_company_id=%s"
            params.append(company_id)
        if stage:
            where += " AND stage=%s"
            params.append(stage.value)
        with self.db.tx() as c:
            return self._sum(c, where, tuple(params))

    def search_allowance(self, campaign_id: str, company_id: str, stage: Stage) -> int:
        """Searches this company may still make in this stage: the stage ceiling and the company limit, whichever is lower."""
        camp = self.db.one("SELECT company_search_limit, stage_search_ceilings FROM engine_research_campaigns WHERE id=%s",
                           (campaign_id,))
        ceiling = int((camp["stage_search_ceilings"] or {}).get(stage.value, 0))
        in_stage = self.spent(campaign_id, company_id=company_id, stage=stage, kind="searches")
        overall = self.spent(campaign_id, company_id=company_id, kind="searches")
        return max(0, min(ceiling - int(in_stage), int(camp["company_search_limit"]) - int(overall)))

    def company_headroom(self, campaign_id: str, company_id: str, stage: Stage) -> Decimal:
        """Money this company may still spend in this stage (the reserve excluded where it is guarded)."""
        camp = self.db.one("SELECT budget_usd, company_budget_usd, company_reserve_usd FROM engine_research_campaigns WHERE id=%s",
                           (campaign_id,))
        limit = _d(camp["company_budget_usd"]) - (_d(camp["company_reserve_usd"]) if stage in RESERVE_GUARDED else ZERO)
        company = limit - self.spent(campaign_id, company_id=company_id)
        with self.db.tx() as c:
            pool = _d(camp["budget_usd"]) - self._sum(c, "engine_campaign_id=%s AND kind='cost_usd' AND stage<>'sourcing'",
                                                       (campaign_id,))
        return max(ZERO, min(company, pool))

    # ------------------------------------------------------------------ reserving
    def reserve(self, spend: Spend, usd: float | Decimal, searches: int = 0) -> Reservation:
        usd = _d(usd)
        if usd < 0 or searches < 0:
            raise ValueError("reservations are never negative")
        with self.db.tx() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtext('engine-budget:' || %s))", (spend.campaign_id,))
            camp = c.execute("SELECT status, budget_usd, sourcing_budget_usd, company_budget_usd, company_search_limit, "
                             "company_reserve_usd, stage_search_ceilings FROM engine_research_campaigns WHERE id=%s", (spend.campaign_id,)).fetchone()
            if camp is None:
                raise ValueError(f"campaign {spend.campaign_id} not found")
            if camp["status"] != CampaignStatus.RUNNING and not spend.after_send:
                raise CampaignNotRunning(spend.campaign_id, camp["status"])
            self._check_limits(c, camp, spend, usd, searches)
            rid = str(uuid.uuid4())
            self._insert(c, spend, "cost_usd", usd, "reserve", rid, None)
            if searches:
                self._insert(c, spend, "searches", Decimal(searches), "reserve", rid, None)
        return Reservation(rid, spend, usd, searches)

    def _check_limits(self, c: psycopg.Connection, camp: dict, spend: Spend, usd: Decimal, searches: int) -> None:
        cid = spend.campaign_id
        if spend.stage == Stage.SOURCING:
            level, limit = BudgetLevel.SOURCING, _d(camp["sourcing_budget_usd"])
            used = self._sum(c, "engine_campaign_id=%s AND kind='cost_usd' AND stage='sourcing'", (cid,))
        else:
            level, limit = BudgetLevel.CAMPAIGN, _d(camp["budget_usd"])
            used = self._sum(c, "engine_campaign_id=%s AND kind='cost_usd' AND stage<>'sourcing'", (cid,))
        if used + usd > limit:
            raise BudgetRefused(level, limit, used, usd)
        if spend.company_id is None:
            return
        co = (cid, spend.company_id)
        limit = _d(camp["company_budget_usd"])
        if spend.stage in RESERVE_GUARDED:
            limit -= _d(camp["company_reserve_usd"])
        used = self._sum(c, "engine_campaign_id=%s AND engine_company_id=%s AND kind='cost_usd'", co)
        if used + usd > limit:
            raise BudgetRefused(BudgetLevel.COMPANY, limit, used, usd)
        if not searches:
            return
        limit = Decimal(camp["company_search_limit"])
        used = self._sum(c, "engine_campaign_id=%s AND engine_company_id=%s AND kind='searches'", co)
        if used + searches > limit:
            raise BudgetRefused(BudgetLevel.COMPANY_SEARCHES, limit, used, Decimal(searches))
        limit = Decimal(int((camp["stage_search_ceilings"] or {}).get(spend.stage.value, 0)))
        used = self._sum(c, "engine_campaign_id=%s AND engine_company_id=%s AND kind='searches' AND stage=%s",
                         co + (spend.stage.value,))
        if used + searches > limit:
            raise BudgetRefused(BudgetLevel.STAGE_SEARCHES, limit, used, Decimal(searches))

    # ------------------------------------------------------------------ reconciling
    def settle(self, r: Reservation, actual_usd: float | Decimal, *, detail: str | None = None,
               conn: psycopg.Connection | None = None) -> bool:
        """Replace the reservation with the actual cost. Searches stay counted (an attempted search counts).
        Returns False if it was already settled. Pass `conn` to settle inside the caller's transaction."""
        if conn is not None:
            return self._settle(conn, r, _d(actual_usd), detail)
        with self.db.tx() as c:
            return self._settle(c, r, _d(actual_usd), detail)

    def _settle(self, c: psycopg.Connection, r: Reservation, actual: Decimal, detail: str | None) -> bool:
        c.execute("SELECT pg_advisory_xact_lock(hashtext('engine-budget:' || %s))", (r.spend.campaign_id,))
        if c.execute("SELECT 1 FROM budget_ledger WHERE reservation_id=%s AND entry='release'", (r.id,)).fetchone():
            return False
        self._insert(c, r.spend, "cost_usd", -r.usd, "release", r.id, detail)
        self._insert(c, r.spend, "cost_usd", actual, "actual", r.id, detail)
        if r.searches:
            self._insert(c, r.spend, "searches", Decimal(-r.searches), "release", r.id, detail)
            self._insert(c, r.spend, "searches", Decimal(r.searches), "actual", r.id, detail)
        if r.spend.task_id:
            c.execute("UPDATE engine_research_tasks SET cost_usd = cost_usd + %s, updated_at=now() WHERE id=%s",
                      (actual, r.spend.task_id))
        return True

    def settle_orphans(self, task_id: str) -> int:
        """After a crash: a reservation never reconciled may have been billed, so it is charged at its estimate."""
        with self.db.tx() as c:
            rows = c.execute(
                "SELECT r.reservation_id, r.engine_campaign_id, r.engine_company_id, r.stage, "
                "SUM(r.amount) FILTER (WHERE r.kind='cost_usd') AS usd, COALESCE(SUM(r.amount) FILTER (WHERE r.kind='searches'),0) AS searches "
                "FROM budget_ledger r WHERE r.engine_task_id=%s AND r.entry='reserve' AND NOT EXISTS "
                "(SELECT 1 FROM budget_ledger x WHERE x.reservation_id=r.reservation_id AND x.entry='release') "
                "GROUP BY 1,2,3,4", (task_id,)).fetchall()
            for row in rows:
                spend = Spend(str(row["engine_campaign_id"]), Stage(row["stage"]),
                              str(row["engine_company_id"]) if row["engine_company_id"] else None, task_id)
                r = Reservation(str(row["reservation_id"]), spend, _d(row["usd"]), int(row["searches"]))
                self._settle(c, r, r.usd, "unreconciled after restart: charged at estimate")
        return len(rows)

    @staticmethod
    def _insert(c: psycopg.Connection, s: Spend, kind: str, amount: Decimal, entry: str, rid: str, detail: str | None) -> None:
        c.execute("INSERT INTO budget_ledger(scope, kind, amount, detail, engine_campaign_id, engine_company_id, engine_task_id, "
                  "stage, entry, reservation_id) VALUES ('engine',%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                  (kind, amount, (detail or "")[:300] or None, s.campaign_id, s.company_id, s.task_id, s.stage.value, entry, rid))
