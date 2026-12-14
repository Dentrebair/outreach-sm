"""D-063 (L1): LinkedIn first for buyers who are active there; email only when LinkedIn gets no answer.

This module decides the route for each chosen buyer. Sending on LinkedIn (L3) and replies (L4) come later; until then
the route is recorded and shown, and the email path runs as before.

A check is a row (`engine_linkedin_outreach`) moved on by `run_checks`:
  queued -> free people search (D-062's matching): exactly one LinkedIn member whose company website is the
            company's domain and whose first name matches. None or several: email route.
            Then the same search with ReachHunt's "posted on LinkedIn recently" filter: the member missing from it
            means not active: email route (no lead is added, so no credits).
            Active: the member is added to the enrichment lead list (1,000 credits for a new lead) -> adding
  adding -> the lead appears with its full name. Every word of the buyer's name in it: LinkedIn route ('planned');
            otherwise, or never added within the wait, email route.
Never a guess: one route-deciding fact missing means email, which is what happens today.

D-068: a buyer whose LinkedIn profile you uploaded skips the search. The profile is added to the lead list by its
username (queued -> adding); once the lead appears, the "posted recently" search says whether they are active, and the
route is LinkedIn either way (you chose the person), with `recent_activity` false shown as "not active on LinkedIn".
"""
from __future__ import annotations

import datetime as dt
from typing import Any

from dentrebair.engine.config import EngineConfig
from dentrebair.engine.email_lookup import find_added_lead, full_name_matches, match_member, name_parts, no_single_match
from dentrebair.engine.identity import search_name
from dentrebair.engine.states import audit
from dentrebair.integrations.reachhunt.client import linkedin_handle
from dentrebair.persistence.db import Database

ACTOR = "engine:linkedin"
OPEN = ("queued", "adding")
CLOSED_OPPORTUNITY = ("rejected", "closed", "sent")


def queue(c, opportunity_id: str, contact_id: str) -> bool:
    """Queue the check for a chosen buyer (inside the caller's transaction). A buyer already checked is not again."""
    row = c.execute("INSERT INTO engine_linkedin_outreach(opportunity_id, contact_id) VALUES (%s,%s) "
                    "ON CONFLICT (opportunity_id, contact_id) DO NOTHING RETURNING id", (opportunity_id, contact_id)).fetchone()
    return row is not None


def queue_existing(db: Database, *, campaign_id: str | None = None) -> int:
    """Queue the check for buyers chosen before D-063, on opportunities still open and not yet sent."""
    rows = db.all(
        "SELECT oc.opportunity_id, oc.contact_id FROM engine_opportunity_contacts oc "
        "JOIN engine_opportunities o ON o.id=oc.opportunity_id WHERE oc.is_buyer AND NOT (o.state = ANY(%s)) "
        "AND (%s::uuid IS NULL OR o.campaign_id=%s::uuid) "
        "AND NOT EXISTS (SELECT 1 FROM engine_drafts d WHERE d.opportunity_id=o.id AND d.status='sent') "
        "AND NOT EXISTS (SELECT 1 FROM engine_linkedin_outreach l WHERE l.opportunity_id=o.id AND l.contact_id=oc.contact_id)",
        (list(CLOSED_OPPORTUNITY), campaign_id, campaign_id))
    n = 0
    with db.tx() as c:
        for r in rows:
            n += queue(c, str(r["opportunity_id"]), str(r["contact_id"]))
    return n


def run_checks(db: Database, cfg: EngineConfig, rh: Any, *, now: dt.datetime | None = None,
               actor: str = ACTOR, contact_id: str | None = None, verifier: Any = None) -> dict[str, Any]:
    """Move every open check on by one step. `rh` is ReachHuntEnrichment (client, lists, account_id). `contact_id`
    (D-078, Check now on the drafts page): that person's check only. D-104: a buyer sent to the email route gets their
    address looked for then: Reacher first (`verifier`), ReachHunt only if Reacher has no confirmed address."""
    from dentrebair.engine.email_lookup import retry_pending
    now = now or dt.datetime.now(dt.timezone.utc)
    stats: dict[str, Any] = {"searched": 0, "added": 0, "linkedin": 0, "email": 0, "failed": 0, "waiting": 0, "credits": 0}
    if not cfg.linkedin.enabled:
        return {**stats, "skipped": "engine.linkedin.enabled is false"}
    rows = db.all("SELECT l.*, ct.full_name, co.name AS company_name, co.canonical_domain, co.country, "
                  "CASE WHEN EXISTS (SELECT 1 FROM engine_upload_contacts uc WHERE uc.contact_id=l.contact_id) "
                  "THEN ct.profile_url END AS uploaded_profile "
                  "FROM engine_linkedin_outreach l JOIN engine_contacts ct ON ct.id=l.contact_id "
                  "JOIN engine_opportunities o ON o.id=l.opportunity_id JOIN engine_companies co ON co.id=o.company_id "
                  "WHERE l.state = ANY(%s) AND (%s::uuid IS NULL OR l.contact_id=%s::uuid) ORDER BY l.created_at",
                  (list(OPEN), contact_id, contact_id))
    started_today = int(db.one("SELECT count(*) AS n FROM engine_linkedin_outreach WHERE started_at >= date_trunc('day', %s::timestamptz)",
                               (now,))["n"])
    for row in rows:
        try:
            if row["state"] == "queued":
                if started_today >= cfg.linkedin.max_checks_per_day:
                    stats["waiting"] += 1
                    stats["deferred"] = "daily LinkedIn check limit reached; continues tomorrow"
                    continue
                started_today += 1
                _search(db, cfg, rh, row, now, stats, actor)
            else:
                _adding(db, cfg, rh, row, now, stats, actor)
        except Exception as exc:                     # one buyer's failure never stops the others
            if "credit" in str(exc).lower():
                stats["stopped"] = f"ReachHunt refused for lack of credits: {str(exc)[:200]}"
                break
            stats["error"] = str(exc)[:300]
    for cid in stats.pop("_email_route", []):
        try:
            retry_pending(db, cfg, verifier, reachhunt=cfg.buyers.reachhunt.enabled, contact_id=cid, actor=actor)
        except Exception as exc:
            stats["error"] = f"email lookup: {str(exc)[:280]}"
    return stats


def _set(db: Database, lid: str, **cols: Any) -> None:
    sets = ", ".join(f"{k}=%s" for k in cols)
    db.run(f"UPDATE engine_linkedin_outreach SET {sets}, updated_at=now() WHERE id=%s", (*cols.values(), lid))


def _decide(db: Database, row: dict, state: str, route: str, reason: str, stats: dict, actor: str, **cols: Any) -> None:
    _set(db, str(row["id"]), state=state, route=route, reason=reason, decided_at=dt.datetime.now(dt.timezone.utc), **cols)
    with db.tx() as c:
        audit(c, actor, f"engine:linkedin_{state}", "engine_opportunity", str(row["opportunity_id"]),
              {"contact_id": str(row["contact_id"]), "route": route, "reason": reason,
               "credits": cols.get("credits", row["credits"])})
    stats["failed" if state == "failed" else route] += 1
    if route == "email":
        stats.setdefault("_email_route", []).append(str(row["contact_id"]))


def _search(db: Database, cfg: EngineConfig, rh: Any, row: dict, now: dt.datetime, stats: dict, actor: str) -> None:
    lid = str(row["id"])
    _set(db, lid, started_at=now)
    if row.get("uploaded_profile"):
        handle = linkedin_handle(row["uploaded_profile"])
        rh.client.import_usernames(rh.lists.get("enrich"), [handle], rh.account_id())
        credits = cfg.buyers.reachhunt.credits_per_lead
        _set(db, lid, state="adding", profile_url=row["uploaded_profile"], credits=row["credits"] + credits,
             reason=f"your uploaded profile ({handle}); being added on ReachHunt")
        stats["added"] += 1
        stats["credits"] += credits
        return
    stats["searched"] += 1
    domain = row["canonical_domain"]
    matches, words = match_member(rh.client, row["full_name"], row["company_name"], domain, row.get("country"))
    if len(matches) != 1:
        _decide(db, row, "email_only", "email", no_single_match(matches, domain, row["company_name"], row.get("country")),
                stats, actor)
        return
    m = matches[0]
    active = rh.client.search_people(row["full_name"], words, limit=10, recent_activity=True)
    if not any(p.get("id") == m["id"] for p in active):
        _decide(db, row, "email_only", "email", "on LinkedIn but has not posted recently", stats, actor,
                member_id=m["id"], recent_activity=False)
        return
    rh.client.import_people([m["id"]], rh.lists.get("enrich"), rh.account_id())
    credits = 0 if m.get("alreadyExists") else cfg.buyers.reachhunt.credits_per_lead
    _set(db, lid, state="adding", member_id=m["id"], recent_activity=True, credits=row["credits"] + credits,
         reason=f"active on LinkedIn: {m.get('firstName')} ({m.get('jobTitle') or 'no title'}) at {domain or m.get('company')}; being added")
    stats["added"] += 1
    stats["credits"] += credits


def _uploaded_lead(rh: Any, row: dict) -> dict | None:
    """The lead ReachHunt made from your uploaded profile, matched by its LinkedIn username."""
    handle = linkedin_handle(row["uploaded_profile"])
    _, last = name_parts(row["full_name"])
    return next((ld for ld in rh.client.leads(rh.lists.get("enrich"), search=last or row["full_name"])
                 if linkedin_handle(ld.get("profileUrl")) == handle), None)


def _active(rh: Any, row: dict, member_id: str) -> bool:
    """Passed ReachHunt's free "posted on LinkedIn recently" search: by name and company, then by name alone."""
    for words in ([search_name(row["company_name"])], []):
        if any(p.get("id") == member_id for p in rh.client.search_people(row["full_name"], words, limit=10, recent_activity=True)):
            return True
    return False


def _adding_uploaded(db: Database, cfg: EngineConfig, rh: Any, row: dict, now: dt.datetime, stats: dict, actor: str) -> None:
    lead = _uploaded_lead(rh, row)
    if lead is None:
        if row["started_at"] and now - row["started_at"] > dt.timedelta(hours=cfg.buyers.reachhunt.import_wait_hours):
            _decide(db, row, "failed", "email", "ReachHunt never added your uploaded profile to the lead list", stats, actor)
        else:
            stats["waiting"] += 1
        return
    active = _active(rh, row, lead.get("platformId"))
    named = "" if full_name_matches(lead.get("name"), row["full_name"]) else f"; the profile's name is {lead.get('name')!r}"
    _decide(db, row, "planned", "linkedin",
            ("your uploaded profile; active on LinkedIn" if active else
             "your uploaded profile; has not posted on LinkedIn recently, messaged anyway as you chose") + named,
            stats, actor, lead_id=str(lead["id"]), member_id=lead.get("platformId"), recent_activity=active)
    from dentrebair.engine.linkedin_texts import queue_if_planned
    if (queue_if_planned(db, str(row["opportunity_id"])) or {}).get("queued"):
        stats["texts_queued"] = stats.get("texts_queued", 0) + 1


def _adding(db: Database, cfg: EngineConfig, rh: Any, row: dict, now: dt.datetime, stats: dict, actor: str) -> None:
    if row.get("uploaded_profile") and not row["member_id"]:
        return _adding_uploaded(db, cfg, rh, row, now, stats, actor)
    lead = find_added_lead(rh.client, rh.lists.get("enrich"), row["member_id"], row["full_name"])
    if lead is None:
        if row["started_at"] and now - row["started_at"] > dt.timedelta(hours=cfg.buyers.reachhunt.import_wait_hours):
            _decide(db, row, "failed", "email", "ReachHunt never added the person to the lead list", stats, actor)
        else:
            stats["waiting"] += 1
        return
    profile = lead.get("profileUrl") if linkedin_handle(lead.get("profileUrl")) else None
    if not full_name_matches(lead.get("name"), row["full_name"]):
        _decide(db, row, "email_only", "email", f"the LinkedIn profile is {lead.get('name')!r}, not {row['full_name']}",
                stats, actor, lead_id=str(lead["id"]), profile_url=profile)
        return
    db.run("UPDATE engine_contacts SET profile_url=COALESCE(profile_url, %s), updated_at=now() WHERE id=%s",
           (profile, row["contact_id"]))
    _decide(db, row, "planned", "linkedin", "active on LinkedIn and confirmed by full name", stats, actor,
            lead_id=str(lead["id"]), profile_url=profile)
    from dentrebair.engine.linkedin_texts import queue_if_planned      # L2: the note and first message, when a draft exists
    if (queue_if_planned(db, str(row["opportunity_id"])) or {}).get("queued"):
        stats["texts_queued"] = stats.get("texts_queued", 0) + 1


def check_for(db: Database, opportunity_id: str) -> dict | None:
    """The buyer's LinkedIn check for an opportunity page (the latest one)."""
    return db.one("SELECT l.*, ct.full_name FROM engine_linkedin_outreach l JOIN engine_contacts ct ON ct.id=l.contact_id "
                  "WHERE l.opportunity_id=%s ORDER BY l.created_at DESC LIMIT 1", (opportunity_id,))


def misses(db: Database, contact_ids: list[Any]) -> dict[str, str]:
    """D-095: contacts the LinkedIn check or the email lookup could not find on LinkedIn, with the reason, so the pages
    warn about them (a crossed-out LinkedIn icon and the reason) instead of leaving it to No contact found. A contact
    with a profile link is never a miss."""
    from dentrebair.engine.email_lookup import NOT_ON_LINKEDIN
    ids = [str(c) for c in contact_ids if c]
    if not ids:
        return {}
    rows = db.all("SELECT x.contact_id, x.reason FROM ("
                  " SELECT contact_id, reason, updated_at FROM engine_linkedin_outreach WHERE route='email'"
                  " UNION ALL SELECT contact_id, detail, updated_at FROM engine_email_lookups WHERE status='not_found') x "
                  "JOIN engine_contacts ct ON ct.id=x.contact_id "
                  "WHERE x.contact_id = ANY(%s::uuid[]) AND ct.profile_url IS NULL AND x.reason LIKE %s "
                  "ORDER BY x.updated_at", (ids, NOT_ON_LINKEDIN + "%"))
    return {str(r["contact_id"]): r["reason"][len(NOT_ON_LINKEDIN):] for r in rows}
