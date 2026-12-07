"""Keeps ReachHunt and the agent consistent. Run by `dentrebair worker` every cycle and by `dentrebair reachhunt sync`.

1. Emails: once a queued person appears in the enrichment list, start ReachHunt's email find for them through the
   API (capped per day; it costs credits), then store what it found on the matching contact (matched by LinkedIn
   handle) and move AWAITING_ENRICHMENT prospects on.
2. Suppression: remove opted-out / bounced / operator-suppressed people from both ReachHunt lists.
3. DM audience: add people to the "approved for DM" list only after the operator approved their outreach,
   while live sending is enabled, the campaign is running and no emergency stop is active. The operator's
   own ReachHunt campaign messages that list; the agent never sends DMs itself.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from dentrebair.agents.contacts.stage import best_contact
from dentrebair.execution.suppression import is_suppressed
from dentrebair.orchestrator.state import S, transition


def _store(rt, contact: dict, r) -> None:
    rt.repo.add_contact_email(contact_id=str(contact["id"]), email=r.email, status=r.status.value, verified_at=r.checked_at,
                              provider=r.provider, provider_ref=r.provider_ref, contact_source="reachhunt:find_email",
                              confidence=None, failure_reason=r.failure_reason, is_mock=False)
    rt.db.run("UPDATE contacts SET enrichment_status='FOUND' WHERE id=%s", (contact["id"],))
    if rt.usage is not None and contact["enrichment_status"] != "FOUND":
        credits = float(rt.policy.get("monitoring.reachhunt_credits_per_email_found", 20000)) if r.found_by == "finder" else 0.0
        rt.usage.record("reachhunt", "email_found", credits=credits, contact_id=str(contact["id"]), detail=f"{r.found_by}: {r.status.value}")


def sync_enrichment(rt, actor: str = "reachhunt_sync") -> dict:
    if not rt.enrichment.asynchronous:
        return {"skipped": f"enrichment provider '{rt.enrichment.name}' is not asynchronous"}
    tools = rt.tools.for_principal("contacts")
    leads = tools.invoke("contacts.collect_enrichment", {}).leads
    by_handle = {ld.handle: ld for ld in leads if ld.handle}
    stats = {"leads": len(leads), "found": 0, "not_found": 0, "pending": 0, "find_started": 0, "advanced": 0, "no_contact": 0}
    auto_find = bool(rt.policy.get("contacts.reachhunt_auto_find", True))
    settle = timedelta(minutes=int(rt.policy.get("contacts.reachhunt_find_settle_minutes", 3)))
    to_start: list[tuple[str, str]] = []       # (contact id, lead id)
    rows = rt.db.all("SELECT * FROM contacts WHERE linkedin_handle IS NOT NULL AND enrichment_status IN ('REQUESTED','FOUND','NOT_FOUND')")
    for c in rows:
        ld = by_handle.get(c["linkedin_handle"].lower())
        if ld is None:
            if c["enrichment_status"] == "REQUESTED":
                stats["pending"] += 1          # import still running in ReachHunt
            continue
        rt.db.run("UPDATE contacts SET reachhunt_lead_id=%s, linkedin_platform_id=COALESCE(%s, linkedin_platform_id), updated_at=now() "
                  "WHERE id=%s", (ld.lead_id, ld.platform_id, c["id"]))
        r = ld.result
        if r is not None and r.email:
            _store(rt, c, r)
            stats["found"] += 1
        elif ld.checked:
            rt.db.run("UPDATE contacts SET enrichment_status='NOT_FOUND' WHERE id=%s", (c["id"],))
            stats["not_found"] += 1
        elif c["enrichment_status"] != "REQUESTED":
            continue
        elif c["reachhunt_find_requested_at"] is None:
            if auto_find:
                to_start.append((str(c["id"]), ld.lead_id))
            else:
                stats["pending"] += 1          # waiting for the operator to click "Enrich email" in ReachHunt
        elif c["reachhunt_find_requested_at"] < datetime.now(timezone.utc) - settle:
            # A search that finds nothing may leave no trace on the list: read the lead itself.
            one = tools.invoke("contacts.lead_status", {"lead_ids": [ld.lead_id]}).leads[0]
            if one.result is not None and one.result.email:
                _store(rt, c, one.result)
                stats["found"] += 1
            elif not one.enriching:
                rt.db.run("UPDATE contacts SET enrichment_status='NOT_FOUND' WHERE id=%s", (c["id"],))
                stats["not_found"] += 1
            else:
                stats["pending"] += 1
        else:
            stats["pending"] += 1

    if to_start:
        cap = int(rt.policy.get("contacts.reachhunt_max_finds_per_day", 25))
        used = int(rt.db.one("SELECT COUNT(*) AS n FROM contacts WHERE reachhunt_find_requested_at >= date_trunc('day', now())")["n"])
        batch = to_start[: max(0, cap - used)]
        stats["pending"] += len(to_start)
        for cid, lead_id in batch:
            # Mark first: a crash after ReachHunt accepted must not start (and pay for) the same find twice.
            rt.db.run("UPDATE contacts SET reachhunt_find_requested_at=now() WHERE id=%s", (cid,))
            try:
                stats["find_started"] += tools.invoke("contacts.start_email_find", {"lead_ids": [lead_id]}).count
            except Exception as exc:
                rt.db.run("UPDATE contacts SET reachhunt_find_requested_at=NULL WHERE id=%s", (cid,))   # retried next cycle
                stats["find_error"] = str(exc)[:300]
                break
        if stats["find_started"]:
            rt.repo.audit(actor, "reachhunt:start_email_find", "contacts", None, {"count": stats["find_started"]})
        if len(batch) < len(to_start):
            stats["find_deferred"] = len(to_start) - len(batch)    # daily cap reached; continues tomorrow

    for p in rt.db.all("SELECT id, company_id FROM prospects WHERE state=%s", (S.AWAITING_ENRICHMENT.value,)):
        if best_contact(rt, str(p["company_id"])):
            transition(rt.db, str(p["id"]), S.CONTACTS_READY, reason="verified email found by ReachHunt", actor=actor)
            stats["advanced"] += 1
        elif not rt.db.one("SELECT 1 FROM contacts WHERE company_id=%s AND enrichment_status='REQUESTED'", (p["company_id"],)):
            transition(rt.db, str(p["id"]), S.NO_ELIGIBLE_CONTACT, reason="ReachHunt found no eligible email", actor=actor)
            stats["no_contact"] += 1
    return stats


def propagate_suppressions(rt, actor: str = "reachhunt_sync") -> dict:
    """Suppression wins over every channel: remove suppressed people from both ReachHunt lists."""
    if not rt.enrichment.asynchronous:
        return {"removed": 0}
    rows = rt.db.all("SELECT c.id, c.reachhunt_lead_id, c.linkedin_url, (SELECT array_agg(email) FROM contact_emails e WHERE e.contact_id=c.id) "
                     "AS emails FROM contacts c WHERE c.reachhunt_lead_id IS NOT NULL AND c.reachhunt_removed_at IS NULL")
    targets = [r for r in rows if is_suppressed(rt.db, contact_id=str(r["id"]), linkedin_url=r["linkedin_url"])
               or any(is_suppressed(rt.db, email=e) for e in (r["emails"] or []))]
    if not targets:
        return {"removed": 0}
    rt.tools.for_principal("execution").invoke("dm_audience.remove", {"lead_ids": [r["reachhunt_lead_id"] for r in targets]})
    rt.db.run("UPDATE contacts SET reachhunt_removed_at=now() WHERE id = ANY(%s)", ([r["id"] for r in targets],))
    rt.repo.audit(actor, "reachhunt:remove_suppressed", "contacts", None, {"count": len(targets)})
    return {"removed": len(targets)}


def dm_candidates(rt) -> list[dict]:
    """Contacts whose outreach the operator approved, on a running campaign, not suppressed, not yet in the DM list."""
    rows = rt.db.all(
        "SELECT DISTINCT c.id, c.linkedin_platform_id, c.linkedin_url FROM contacts c "
        "JOIN messages m ON m.contact_id=c.id JOIN message_approvals a ON a.message_id=m.id AND a.content_hash=m.content_hash "
        "JOIN opportunities o ON o.id=m.opportunity_id JOIN prospects p ON p.id=o.prospect_id JOIN campaigns cp ON cp.id=p.campaign_id "
        "WHERE a.status IN ('ACTIVE','CONSUMED') AND m.status IN ('APPROVED','QUEUED','SENT') AND o.decision='QUALIFIED' AND NOT o.invalidated "
        "AND cp.status='RUNNING' AND c.linkedin_platform_id IS NOT NULL AND c.dm_list_added_at IS NULL AND c.reachhunt_removed_at IS NULL")
    return [r for r in rows if not is_suppressed(rt.db, contact_id=str(r["id"]), linkedin_url=r["linkedin_url"])]


def sync_dm_audience(rt, actor: str = "reachhunt_sync") -> dict:
    if not rt.enrichment.asynchronous:
        return {"added": 0, "skipped": "no ReachHunt provider"}
    candidates = dm_candidates(rt)
    if not candidates:
        return {"added": 0}
    if rt.repo.emergency_stopped():
        return {"added": 0, "would_add": len(candidates), "skipped": "emergency stop active"}
    if not rt.settings.live_sending_enabled:
        return {"added": 0, "would_add": len(candidates), "skipped": "LIVE_SENDING_ENABLED=false (dry run)"}
    rt.tools.for_principal("execution").invoke("dm_audience.add", {"platform_ids": [r["linkedin_platform_id"] for r in candidates]})
    rt.db.run("UPDATE contacts SET dm_list_added_at=now() WHERE id = ANY(%s)", ([r["id"] for r in candidates],))
    rt.repo.audit(actor, "reachhunt:add_dm_audience", "contacts", None, {"count": len(candidates)})
    return {"added": len(candidates)}


def sync_all(rt, actor: str = "reachhunt_sync") -> dict:
    # Suppression first, so a person who opted out is never added to the DM list in the same cycle.
    return {"suppression": propagate_suppressions(rt, actor), "enrichment": sync_enrichment(rt, actor),
            "dm_audience": sync_dm_audience(rt, actor)}
