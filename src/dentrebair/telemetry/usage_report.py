"""Data for the usage dashboard (/usage): per service, per email, per mailbox, recent alerts."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

SERVICES = [  # (key, label, what a unit is)
    ("exa", "Exa search", "searches"),
    ("brave", "Brave search", "searches"),
    ("openrouter", "OpenRouter AI (drafting, research, review)", "tokens"),
    ("openrouter_image", "OpenRouter images (infographics)", "images"),
    ("reacher", "Reacher email checks", "addresses checked"),
    ("reachhunt", "ReachHunt (email find, lists)", "leads"),
    ("hostinger", "Hostinger Mail (sending)", "emails"),
]


def service_summary(rt) -> list[dict]:
    tz = ZoneInfo(rt.settings.sending_timezone)
    today = datetime.now(tz).date()
    rows = {r["service"]: r for r in rt.db.all(
        "SELECT service, COUNT(*) AS calls, COALESCE(SUM(units),0) AS units, COALESCE(SUM(cost_usd),0) AS cost, "
        "COALESCE(SUM(credits),0) AS credits, COUNT(*) FILTER (WHERE (at AT TIME ZONE %s)::date = %s) AS calls_today, "
        "COALESCE(SUM(cost_usd) FILTER (WHERE (at AT TIME ZONE %s)::date = %s),0) AS cost_today, "
        "COALESCE(SUM(cost_usd) FILTER (WHERE at > now() - interval '7 days'),0) AS cost_7d, "
        "COUNT(*) FILTER (WHERE NOT ok) AS not_ok, MAX(at) AS last_at FROM service_usage GROUP BY service",
        (rt.settings.sending_timezone, today, rt.settings.sending_timezone, today))}
    out = []
    for key, label, unit in SERVICES:
        r = rows.get(key) or {}
        if not r and key not in configured_services(rt):
            continue
        status = rt.usage.status(key) if rt.usage is not None else None
        out.append({"key": key, "label": label, "unit": unit, "calls": int(r.get("calls") or 0), "units": float(r.get("units") or 0),
                    "cost": float(r.get("cost") or 0), "credits": float(r.get("credits") or 0), "calls_today": int(r.get("calls_today") or 0),
                    "cost_today": float(r.get("cost_today") or 0), "cost_7d": float(r.get("cost_7d") or 0), "not_ok": int(r.get("not_ok") or 0),
                    "last_at": r.get("last_at"), "budget": status,
                    "counted_since": rt.usage.counted_since(key) if rt.usage is not None else None,
                    "resettable": key not in (rt.usage.live_balances if rt.usage is not None else {}) and bool(status)})
    return out


def configured_services(rt) -> set[str]:
    s = {"openrouter", "openrouter_image", "hostinger"}
    if rt.search.is_live:
        s.add(rt.search.name)
    if rt.email_finder is not None:
        s.add("reacher")
    if rt.enrichment.name == "reachhunt":
        s.add("reachhunt")
    return s


def per_email(rt, limit: int = 200) -> list[dict]:
    """Every drafted email with what was spent on its company (the engine's budget ledger: contacts, LinkedIn check,
    drafting, image) and whether it went (the outbox: accepted live, or recorded as a dry run)."""
    return rt.db.all(
        "WITH spend AS (SELECT engine_company_id AS company_id, "
        "  COALESCE(SUM(amount) FILTER (WHERE kind='cost_usd'),0) AS total_usd, "
        "  COALESCE(SUM(amount) FILTER (WHERE kind='searches'),0) AS searches "
        "  FROM budget_ledger WHERE scope='engine' AND entry='actual' AND engine_company_id IS NOT NULL GROUP BY 1), "
        "snd AS (SELECT engine_draft_id, COUNT(*) FILTER (WHERE status IN ('ACCEPTED','DRY_RUN_RECORDED')) AS sends, "
        "  MAX(COALESCE(accepted_at, updated_at)) AS last_send, bool_and(dry_run) AS dry, MAX(mailbox_id::text) AS mailbox_id "
        "  FROM outbox WHERE engine_draft_id IS NOT NULL GROUP BY 1) "
        "SELECT d.id, d.opportunity_id, d.created_at, d.status, d.recipient, d.subject, co.name AS company, "
        "  mb.address AS mailbox, COALESCE(sp.searches,0) AS searches, COALESCE(sp.total_usd,0) AS total_usd, "
        "  COALESCE(snd.sends,0) AS sends, snd.last_send, COALESCE(snd.dry,false) AS dry "
        "FROM engine_drafts d JOIN engine_companies co ON co.id=d.company_id "
        "LEFT JOIN spend sp ON sp.company_id=d.company_id LEFT JOIN snd ON snd.engine_draft_id=d.id "
        "LEFT JOIN mailboxes mb ON mb.id::text=snd.mailbox_id "
        "ORDER BY d.created_at DESC LIMIT %s", (limit,))


def per_company_without_email(rt, limit: int = 100) -> list[dict]:
    """Spend on companies that produced no draft (no contact, stopped, budget used up): the cost of the misses."""
    return rt.db.all(
        "SELECT co.id, co.name AS company, MAX(b.engine_campaign_id::text) AS campaign_id, "
        "  COALESCE(SUM(b.amount),0) AS cost, COUNT(*) AS calls "
        "FROM budget_ledger b JOIN engine_companies co ON co.id=b.engine_company_id "
        "WHERE b.scope='engine' AND b.entry='actual' AND b.kind='cost_usd' "
        "  AND NOT EXISTS (SELECT 1 FROM engine_drafts d WHERE d.company_id=co.id) "
        "GROUP BY co.id, co.name ORDER BY cost DESC LIMIT %s", (limit,))


def per_mailbox(rt) -> list[dict]:
    tz = ZoneInfo(rt.settings.sending_timezone)
    today = datetime.now(tz).date()
    return rt.db.all(
        "SELECT mb.id, mb.address, mb.daily_limit, mb.status, "
        "  COALESCE((SELECT sent_count FROM mailbox_daily_counters c WHERE c.mailbox_id=mb.id AND c.day=%s AND NOT c.dry_run),0) AS live_today, "
        "  COALESCE((SELECT sent_count FROM mailbox_daily_counters c WHERE c.mailbox_id=mb.id AND c.day=%s AND c.dry_run),0) AS dry_today, "
        "  COUNT(s.id) FILTER (WHERE s.ok) AS accepted_total, COUNT(s.id) FILTER (WHERE s.ok AND s.at > now() - interval '7 days') AS accepted_7d, "
        "  COUNT(s.id) FILTER (WHERE s.detail IN ('FAILED','UNCERTAIN')) AS problems, MAX(s.at) FILTER (WHERE s.ok) AS last_sent "
        "FROM mailboxes mb LEFT JOIN service_usage s ON s.mailbox_id=mb.id AND s.service='hostinger' "
        "GROUP BY mb.id ORDER BY mb.address", (today, today))


def daily_spend(rt, days: int = 14) -> list[dict]:
    return rt.db.all(
        "SELECT (at AT TIME ZONE %s)::date AS day, service, COALESCE(SUM(cost_usd),0) AS cost, COUNT(*) AS calls FROM service_usage "
        "WHERE at > now() - make_interval(days => %s) GROUP BY 1, 2 ORDER BY 1 DESC, 2", (rt.settings.sending_timezone, days))


def recent_alerts(rt, limit: int = 50) -> list[dict]:
    return rt.db.all("SELECT * FROM usage_alerts ORDER BY at DESC LIMIT %s", (limit,))
