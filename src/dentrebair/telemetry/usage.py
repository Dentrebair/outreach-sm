"""Usage of every external service, attributed to campaign / company / email, with budget alerts.

One row per billable or rate-limited call (service_usage). Rows take campaign, prospect and message from the
tracing correlation context, so an email's cost is everything spent on its company plus its own send.

Budgets and alerts (config `monitoring`):
  * A service's "used" share is measured against its limit: Exa from the costs Exa reports per search (no balance
    endpoint is documented), OpenRouter and ReachHunt from their live balance endpoints.
  * Every time usage crosses another `alert_step_percent` (default 10 %), one alert is stored and shown on every UI
    page until acknowledged, and the worker prints it.
  * A service with `hard_stop: true` (Exa) refuses calls that would pass its limit; research stops cleanly with
    BUDGET_EXHAUSTED, as with any other budget.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any, Callable

from dentrebair.orchestrator.budget import BudgetExceeded
from dentrebair.telemetry.tracing import current_correlation

LIVE_CACHE_SECONDS = 300


class UsageRecorder:
    def __init__(self, db, policy, live_balances: dict[str, Callable[[], dict]] | None = None):
        self.db, self.policy = db, policy
        self.live_balances = live_balances or {}         # service -> fn returning {"used": x, "limit": y, "unit": "USD"}
        self._live_cache: dict[str, tuple[float, dict]] = {}

    # ------------------------------------------------------------------ recording
    def record(self, service: str, operation: str, *, cost_usd: float | None = None, credits: float | None = None, units: float = 1,
               ok: bool = True, contact_id: str | None = None, mailbox_id: str | None = None, detail: str | None = None) -> None:
        ctx = current_correlation()
        self.db.run(
            "INSERT INTO service_usage(service, operation, units, cost_usd, credits, ok, campaign_id, prospect_id, message_id, contact_id, "
            "mailbox_id, detail) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (service, operation, units, cost_usd, credits, ok, ctx.get("campaign_id"), ctx.get("prospect_id"), ctx.get("message_id"),
             contact_id, mailbox_id, (detail or "")[:300] or None))
        if cost_usd and self._limit(service) is not None and service not in self.live_balances:
            self.check_alerts(service)

    # ------------------------------------------------------------------ budgets
    def _cfg(self, service: str) -> dict:
        return (self.policy.get("monitoring.services") or {}).get(service) or {}

    def _limit(self, service: str) -> float | None:
        v = self._cfg(service).get("budget_usd")
        return float(v) if v not in (None, "", 0) else None

    def counted_since(self, service: str) -> datetime | None:
        row = self.db.one("SELECT value FROM system_controls WHERE key='usage_reset'")
        ts = ((row or {}).get("value") or {}).get(service)
        return datetime.fromisoformat(ts) if ts else None

    def spent(self, service: str) -> float:
        since = self.counted_since(service)
        row = self.db.one("SELECT COALESCE(SUM(cost_usd),0) AS s FROM service_usage WHERE service=%s AND ok AND (%s::timestamptz IS NULL OR at >= %s)",
                          (service, since, since))
        return float(row["s"])

    def status(self, service: str, live: bool = True) -> dict | None:
        """{used, limit, unit, percent, source} or None when the service has no limit to measure against."""
        if service in self.live_balances and live:
            try:
                st = self._live(service)
            except Exception as exc:                    # balance endpoint down: show it, alert nothing
                return {"used": None, "limit": None, "unit": "", "percent": None, "source": f"live balance unavailable: {exc}"[:200]}
            if st.get("limit"):
                return {**st, "percent": 100.0 * st["used"] / st["limit"], "source": "live balance"}
            return None
        limit = self._limit(service)
        if limit is None:
            return None
        used = self.spent(service)
        return {"used": used, "limit": limit, "unit": "USD", "percent": 100.0 * used / limit, "source": "costs reported per call"}

    def _live(self, service: str) -> dict:
        hit = self._live_cache.get(service)
        if hit and time.monotonic() - hit[0] < LIVE_CACHE_SECONDS:
            return hit[1]
        st = self.live_balances[service]()
        self._live_cache[service] = (time.monotonic(), st)
        return st

    def guard(self, service: str, next_cost: float) -> None:
        """Refuse a call that would take a hard-stop service past its limit."""
        if not self._cfg(service).get("hard_stop"):
            return
        limit = self._limit(service)
        if limit is None:
            return
        used = self.spent(service)
        if used + max(next_cost, 0.0) > limit:
            raise BudgetExceeded(f"{service}_budget_usd", limit, used, next_cost, "service")

    # ------------------------------------------------------------------ alerts
    def check_alerts(self, service: str, live: bool = True) -> list[dict]:
        st = self.status(service, live=live)
        if not st or st.get("percent") is None:
            return []
        step = float(self.policy.get("monitoring.alert_step_percent", 10))
        level = int(min(st["percent"], 100) // step * step)
        levels = ((self.db.one("SELECT value FROM system_controls WHERE key='usage_alert_levels'") or {}).get("value") or {})
        first_look = service not in levels
        last = int(levels.get(service, 0))
        new = []
        if level > last:
            # Every step crossed gets its alert; on the first look at a service only its current level does.
            steps = [level] if first_look else range(last + int(step), level + 1, int(step))
            for pct in steps:
                row = self.db.one("INSERT INTO usage_alerts(service, percent, used, budget, unit, source) VALUES (%s,%s,%s,%s,%s,%s) RETURNING *",
                                  (service, pct, st["used"], st["limit"], st["unit"], st["source"]))
                new.append(row)
        if level != last:                                # also lowers it after a top-up or reset, so alerts start again
            self.db.run("INSERT INTO system_controls(key, value, updated_by) VALUES ('usage_alert_levels', %s, 'usage') "
                        "ON CONFLICT (key) DO UPDATE SET value = system_controls.value || EXCLUDED.value, updated_at=now()",
                        (json.dumps({service: level}),))
        return new

    def check_all(self) -> list[dict]:
        services = set(self.live_balances) | {s for s in (self.policy.get("monitoring.services") or {}) if self._limit(s) is not None}
        out: list[dict] = []
        for s in sorted(services):
            out += self.check_alerts(s)
        return out

    def reset(self, service: str, actor: str) -> None:
        """Start counting a locally-tracked service from now (after topping up its credits)."""
        now = datetime.now(timezone.utc).isoformat()
        for key, val in (("usage_reset", {service: now}), ("usage_alert_levels", {service: 0})):
            self.db.run("INSERT INTO system_controls(key, value, updated_by) VALUES (%s, %s, %s) "
                        "ON CONFLICT (key) DO UPDATE SET value = system_controls.value || EXCLUDED.value, updated_by=EXCLUDED.updated_by, "
                        "updated_at=now()", (key, json.dumps(val), actor))
        self.db.run("INSERT INTO audit_log(actor, action, target_type, target_id, details) VALUES (%s,'usage:reset','service',%s,'{}')",
                    (actor, service))


def open_alerts(db) -> list[dict]:
    return db.all("SELECT * FROM usage_alerts WHERE acknowledged_at IS NULL ORDER BY at DESC")


def openrouter_balance(api_key: str) -> Callable[[], dict]:
    """GET /api/v1/credits -> {data: {total_credits, total_usage}} (real response checked 2026-12-07)."""
    import httpx

    def fetch() -> dict:
        r = httpx.get("https://openrouter.ai/api/v1/credits", headers={"Authorization": f"Bearer {api_key}"}, timeout=10)
        r.raise_for_status()
        d = r.json()["data"]
        return {"used": float(d["total_usage"]), "limit": float(d["total_credits"]), "unit": "USD"}
    return fetch


def reachhunt_balance(client) -> Callable[[], dict]:
    """GET /credits/info -> totalCredits, monthlyCreditsUsed, addOnCreditsUsed (real response checked 2026-12-07)."""
    def fetch() -> dict:
        d: dict[str, Any] = client._call("GET", "/credits/info")
        used = float(d.get("monthlyCreditsUsed") or 0) + float(d.get("addOnCreditsUsed") or 0)
        return {"used": used, "limit": float(d.get("totalCredits") or 0), "unit": "credits", "resets_at": d.get("resetsAt"),
                "email_find_credits": d.get("emailFindCredits")}
    return fetch
