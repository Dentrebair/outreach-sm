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
