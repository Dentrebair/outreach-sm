"""D-135: Send selected as a batch the worker finishes, with a progress ring on the list page.

The click (lists.py) approves what was on the operator's screen and records one item per company and channel. Then:

  LinkedIn  the connection request goes as before (D-133: one by one, 10 to 17 minutes apart); its state is read from
            engine_linkedin_outreach.
  Email     an email waiting for LinkedIn (the wait setting) is `queued` and goes when the wait ends, as before. Every
            other email is sent by `run` here, on each worker pass:
              - one without an address gets the review page's Find email (`find_now`: the published address and the
                common patterns, then ReachHunt, then FullEnrich); the lookup job moves it on. An address found is
                attached only when rated valid, on the company's domain and not suppressed (D-063's rule, because the
                operator approved the text before the address was known). When every search ended without one, the
                item is `no_address`. D-137: Send is the go-ahead for a search held for LinkedIn's turn, and a search
                still open LOOKUP_WAIT after Send (or after it started) is closed so the next one gets its turn.
              - D-137: each one with an address is sent at once through the normal sender (every send check runs
                again), without waiting for the rest of the batch.
A draft edited, regenerated or rejected after the click is not sent: its approval no longer matches.

`progress` gives the latest batch of a list for the ring: sent / total, and what the rest are waiting on.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any, Callable

from dentrebair.engine.email_lookup import ASKED, OPEN
from dentrebair.engine.plain_errors import plain
from dentrebair.persistence.db import Database

ACTOR = "engine:send_batch"
SENT_OUTCOMES = ("sent", "dry_run", "unconfirmed")
FAILED_OUTCOMES = ("refused", "no_address")
MAX_LOOKUPS = 2                 # Find email at most twice per item: ReachHunt (or the free checks), then FullEnrich
SHOW_FOR = dt.timedelta(days=3)
LOOKUP_WAIT = dt.timedelta(hours=1)     # D-137: the longest a batch waits on one address search before moving on


# ---------------------------------------------------------------- the click
def create(db: Database, campaign_id: str, channels: list[str], *, actor: str) -> str:
    return str(db.one("INSERT INTO engine_send_batches(campaign_id, channels, created_by) VALUES (%s,%s,%s) RETURNING id",
                      (campaign_id, sorted(channels), actor))["id"])


def add(db: Database, batch_id: str, *, opportunity_id: str, draft_id: str, company: str, channel: str,
        outcome: str | None = None, detail: str | None = None) -> None:
    db.run("INSERT INTO engine_send_batch_items(batch_id, opportunity_id, draft_id, company_name, channel, outcome, detail) "
           "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (batch_id, opportunity_id, channel) DO UPDATE SET outcome=EXCLUDED.outcome, "
           "detail=EXCLUDED.detail, updated_at=now()", (batch_id, opportunity_id, draft_id, company[:200], channel, outcome,
                                                        (detail or None) and detail[:500]))


def dismiss(db: Database, batch_id: str) -> None:
    db.run("UPDATE engine_send_batches SET dismissed_at=now() WHERE id=%s", (batch_id,))


# ---------------------------------------------------------------- the worker
def _set(db: Database, item_id: str, **cols: Any) -> None:
    sets = ", ".join(f"{k}=%s" for k in cols)
    db.run(f"UPDATE engine_send_batch_items SET {sets}, updated_at=now() WHERE id=%s", (*cols.values(), item_id))


def _lookups(db: Database, contact_id: str) -> dict[str, str]:
    return {r["provider"]: r["status"] for r in db.all("SELECT provider, status FROM engine_email_lookups WHERE contact_id=%s",
                                                       (contact_id,))}


def run(db: Database, send: Callable[[str], str], lookup: Callable[[str, str], dict], *, fullenrich_on: bool,
        actor: str = ACTOR, now: dt.datetime | None = None) -> dict[str, int]:
    """Move every open email item on (the worker runs this every pass). `send(draft_id)` sends one approved draft through
    the normal sender and returns sent / dry_run / unconfirmed, or raises with the refusal; `lookup(opportunity_id,
    contact_id)` is the review page's Find email for the buyer."""
    now = now or dt.datetime.now(dt.timezone.utc)
    stats = {"sent": 0, "refused": 0, "looking": 0, "no_address": 0, "waiting": 0}
    q = ("SELECT i.id, i.batch_id, i.opportunity_id, i.draft_id, i.lookups, b.created_at AS batch_at, d.status, d.recipient, "
         "d.contact_id FROM engine_send_batch_items i JOIN engine_send_batches b ON b.id = i.batch_id "
         "JOIN engine_drafts d ON d.id = i.draft_id "
         "WHERE i.channel='email' AND i.outcome IS NULL ORDER BY i.updated_at, i.id")
    # settle drafts that changed, and look up every missing address
    for r in db.all(q):
        iid = str(r["id"])
        if r["status"] == "sent":
            _set(db, iid, outcome="sent", detail=None)
            continue
        if r["status"] != "approved":
            _set(db, iid, outcome="refused", detail="the email was edited, regenerated or rejected after Send; open it and send it again")
            stats["refused"] += 1
            continue
        if not r["recipient"]:
            _enrich(db, r, lookup, fullenrich_on=fullenrich_on, stats=stats, now=now)
    # D-137: every email that has its address goes now, whatever the rest of the batch is doing
    for r in db.all(q):
        if not r["recipient"] or r["status"] != "approved":
            continue
        iid = str(r["id"])
        try:
            got = send(str(r["draft_id"]))
        except Exception as exc:                         # every refusal (send checks, limits, the mail service) is shown
            why = plain(str(exc)).removeprefix("not sent: ")
            if "limit" in why.lower():                   # today's limit: it goes on a later pass, still open
                _set(db, iid, detail=f"waiting: {why}")
                stats["waiting"] += 1
                break
            _set(db, iid, outcome="refused", detail=why)
            stats["refused"] += 1
            continue
        _set(db, iid, outcome=got if got in SENT_OUTCOMES else "unconfirmed", detail=None)
        stats["sent"] += 1
    return stats


def _enrich(db: Database, r: dict, lookup: Callable[[str, str], dict], *, fullenrich_on: bool, stats: dict,
            now: dt.datetime) -> None:
    """One email without an address: start or follow its Find email, or close it as no_address."""
    iid = str(r["id"])
    if r["contact_id"] is None:
        _set(db, iid, outcome="refused", detail="no buyer was identified for this company, so there is no one to look up")
        stats["refused"] += 1
        return
    if _still_searching(db, r, now):
        stats["looking"] += 1                        # the lookup job moves it on
        return
    found = _lookups(db, str(r["contact_id"]))
    tried_fe = "fullenrich" in found
    if r["lookups"] < MAX_LOOKUPS and (r["lookups"] == 0 or (fullenrich_on and not tried_fe)):
        try:
            out = lookup(str(r["opportunity_id"]), str(r["contact_id"]))
        except Exception as exc:                     # D-136: one company's error never stops the batch
            _set(db, iid, outcome="refused", lookups=r["lookups"] + 1,
                 detail=f"Find email failed ({plain(str(exc))[:160]}); open the company and try Find email again")
            stats["refused"] += 1
            return
        _set(db, iid, lookups=r["lookups"] + 1, detail="finding the email address")
        stats["looking"] += 1
        fe = out.get("fullenrich") or {}
        stopped = out.get("stopped") or fe.get("stopped")
        if stopped and not out.get("found") and not any(s in OPEN for s in _lookups(db, str(r["contact_id"])).values()):
            _set(db, iid, outcome="no_address", detail=plain(str(stopped)))
            stats["looking"] -= 1
            stats["no_address"] += 1
        return
    _set(db, iid, outcome="no_address", detail=_no_address_detail(db, str(r["contact_id"])))
    stats["no_address"] += 1


def _still_searching(db: Database, r: dict, now: dt.datetime) -> bool:
    """D-137: whether a search for the contact is open and still within its time. Send is the go-ahead for one held
    for LinkedIn's turn; one open longer than LOOKUP_WAIT since Send (or since it started) is closed as failed."""
    rows = db.all("SELECT id, status, reason, coalesce(started_at, created_at) AS since FROM engine_email_lookups "
                  "WHERE contact_id=%s AND status = ANY(%s)", (r["contact_id"], list(OPEN)))
    for lk in rows:
        if lk["status"] == "queued" and not (lk["reason"] or "").startswith(ASKED):
            db.run("UPDATE engine_email_lookups SET reason=%s, updated_at=now() WHERE id=%s",
                   (f"{ASKED}: Send selected; {lk['reason'] or ''}"[:500], lk["id"]))
    late = [lk for lk in rows if now - max(lk["since"], r["batch_at"]) > LOOKUP_WAIT]
    if len(late) < len(rows):
        return True
    for lk in late:
        db.run("UPDATE engine_email_lookups SET status='failed', detail=%s, finished_at=now(), updated_at=now() "
               "WHERE id=%s AND status = ANY(%s)", (f"no answer within {LOOKUP_WAIT.seconds // 60} minutes; moved on",
                                                   lk["id"], list(OPEN)))
    return False


def _no_address_detail(db: Database, contact_id: str) -> str:
    rows = db.all("SELECT provider, status, detail FROM engine_email_lookups WHERE contact_id=%s ORDER BY updated_at", (contact_id,))
    if not rows:
        return "no email address was found"
    names = {"reachhunt": "ReachHunt", "fullenrich": "FullEnrich", "reacher": "Reacher"}
    said = "; ".join(f"{names.get(r['provider'], r['provider'])}: {_short_reason(r['detail'] or r['status'])}" for r in rows)
    return f"no email address found; {said}"


def _short_reason(text: str) -> str:
    """D-146: one search's answer in a few plain words, for the progress list (the draft page has it in full)."""
    t = plain(str(text or "").strip())
    rated = re.search(r"EmailStatus\s*=\s*'?([A-Za-z_]+)", t)
    if rated:
        return f"the address it found was rated {rated.group(1).lower().replace('_', ' ')}"
    t = re.split(r"(?<=[a-z0-9)])\. ", t, maxsplit=1)[0].rstrip(". ")
    return t if len(t) <= 90 else t[:90].rsplit(" ", 1)[0] + "…"


# ---------------------------------------------------------------- the ring
def _li_state(db: Database, opportunity_id: str) -> tuple[str, str | None]:
    from dentrebair.engine.board import SENT_LI
    from dentrebair.engine.linkedin_send import QUEUED
    li = db.one("SELECT state, waiting_for FROM engine_linkedin_outreach WHERE opportunity_id=%s AND route='linkedin' "
                "ORDER BY updated_at DESC LIMIT 1", (opportunity_id,))
    if li is None:
        return "failed", "not on LinkedIn"
    if li["state"] in SENT_LI:
        return "sent", None
    if li["state"] != "planned":
        return "failed", (li["waiting_for"] or li["state"])
    w = li["waiting_for"] or ""
    return ("queued", w.removeprefix(QUEUED).strip(" :") or None) if w.startswith(QUEUED) else ("sending", w or None)


def item_state(db: Database, item: dict) -> tuple[str, str | None]:
    """sent, failed, finding (an email address), sending, queued (a LinkedIn request on its turn), waiting (an email
    waiting for LinkedIn, per the wait setting) or earlier (D-140: done before this Send, nothing redone); with a short
    detail."""
    o = item["outcome"]
    if o == "earlier":
        return "earlier", item["detail"]
    if item["channel"] == "email":
        if item["draft_status"] == "sent" or o in SENT_OUTCOMES:
            return "sent", ("recorded as a dry run (live sending is off)" if o == "dry_run" else
                            "being confirmed in the Sent folder" if o == "unconfirmed" else None)
        if o in FAILED_OUTCOMES:
            return "failed", item["detail"]
        if o == "queued":
            return "waiting", "goes after LinkedIn, as your wait setting says"
        if not item["recipient"]:
            d = item["detail"] or ""
            return "finding", None if d.startswith("finding") else (d or None)
        return "sending", item["detail"]
    if o == "refused":
        return "failed", item["detail"]
    return _li_state(db, str(item["opportunity_id"]))


def progress(db: Database, campaign_id: str, *, now: dt.datetime | None = None) -> dict[str, Any] | None:
    """The list's latest batch not dismissed, from the last three days: totals for the ring and one line per item."""
    now = now or dt.datetime.now(dt.timezone.utc)
    b = db.one("SELECT * FROM engine_send_batches WHERE campaign_id=%s AND dismissed_at IS NULL AND created_at > %s "
               "ORDER BY created_at DESC LIMIT 1", (campaign_id, now - SHOW_FOR))
    if b is None:
        return None
    items = db.all("SELECT i.*, d.status AS draft_status, d.recipient FROM engine_send_batch_items i "
                   "JOIN engine_drafts d ON d.id = i.draft_id WHERE i.batch_id=%s ORDER BY i.company_name, i.channel", (b["id"],))
    counts = {"sent": 0, "failed": 0, "finding": 0, "sending": 0, "queued": 0, "waiting": 0, "earlier": 0, "drafting": 0}
    lines = []
    for it in items:
        state, detail = item_state(db, it)
        counts[state] += 1
        lines.append({"company": it["company_name"], "channel": it["channel"], "state": state, "detail": detail})
    # D-143: companies started by this Send, one line per channel until their drafts are written (then they are items)
    drafting_companies = 0
    for w in db.all("SELECT * FROM engine_send_batch_waits WHERE batch_id=%s AND outcome IS DISTINCT FROM 'handed' "
                    "ORDER BY company_name", (b["id"],)):
        state = "drafting" if w["outcome"] is None else "failed"
        drafting_companies += state == "drafting"
        for channel in sorted(b["channels"]):
            counts[state] += 1
            lines.append({"company": w["company_name"], "channel": channel, "state": state,
                          "detail": ("writing drafts, then sent: " + w["detail"]) if state == "drafting" and w["detail"]
                          else "writing drafts, then sent" if state == "drafting" else w["detail"]})
    lines.sort(key=lambda x: (x["company"], x["channel"]))
    total = len(lines) - counts["earlier"]          # D-140: the ring counts what this Send started
    busy = counts["finding"] + counts["sending"] + counts["queued"] + counts["drafting"]
    phase = "sending" if busy else "done"           # D-137: one phase; each email goes as soon as it has its address
    done, of, failed = counts["sent"], total, counts["failed"]
    why = _why_not_sent([x["detail"] for x in lines if x["state"] == "failed"])
    # D-146: the ring fills with what went (green) and what will not go (red), so a finished batch is a full circle
    return {"id": str(b["id"]), "total": total, "sent": counts["sent"], "counts": counts, "items": lines,
            "phase": phase, "done": done, "of": of, "failed": failed,
            "percent": round(100 * done / of) if of else 0, "fail_percent": round(100 * failed / of) if of else 0,
            "finished": busy == 0, "created_at": b["created_at"],
            "headline": _headline(phase, done, of, counts["sent"], total, failed),
            "points": _points(counts, drafting_companies, why),
            # D-136: what the panel shows; the counts themselves are in the ring, so the title does not repeat them
            "title": ("Sending each email as its address is found" if counts["finding"] else
                      "Writing drafts, then sending" if counts["drafting"] else "Sending") if busy
            else _headline(phase, done, of, counts["sent"], total, failed), "step": None}


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _headline(phase: str, done: int, of: int, sent: int, total: int, failed: int = 0) -> str:
    if total == 0:
        return "Nothing new to send"
    if phase == "sending":
        return f"Sending: {sent} of {total} sent" + (f", {failed} not sent" if failed else "")
    return f"All {total} sent" if sent == total else f"Finished: {sent} sent, {failed} not sent"


def _why_not_sent(details: list[str | None]) -> str:
    """D-146: the reasons messages were not sent, counted, most common first ("15 not on LinkedIn, 9 no email")."""
    kinds: dict[str, int] = {}
    for d in details:
        t = (d or "").lower()
        kind = ("not on LinkedIn" if "not on linkedin" in t else
                "no email address found" if "no email address" in t or "no usable email" in t else
                "nobody to contact" if "nobody to contact" in t or "nobody suitable" in t else
                "rejected by you" if "rejected" in t else "other reasons")
        kinds[kind] = kinds.get(kind, 0) + 1
    return ", ".join(f"{n} {k}" for k, n in sorted(kinds.items(), key=lambda kv: (-kv[1], kv[0] == "other reasons")))


def _points(c: dict[str, int], drafting: int = 0, why: str = "") -> list[str]:
    """D-136: one short point per kind of item, shown as a list."""
    bits = []
    if drafting:
        bits.append(f"{_plural(drafting, 'company', 'companies')} being drafted first, each sent as soon as its drafts are written")
    if c["finding"]:
        bits.append(f"{c['finding']} still searching for an address (up to an hour each)")
    if c["sending"]:
        bits.append(f"{c['sending']} sending now")
    if c["sent"]:
        bits.append(f"{c['sent']} sent")
    if c["queued"]:
        bits.append(f"{_plural(c['queued'], 'LinkedIn request', 'LinkedIn requests')} queued, one every 10 to 17 minutes")
    if c["waiting"]:
        bits.append(f"{_plural(c['waiting'], 'email', 'emails')} waiting for LinkedIn")
    if c["failed"]:
        bits.append(f"{c['failed']} not sent" + (f": {why}" if why else ""))
    if c["earlier"]:
        bits.append(f"{c['earlier']} already done before this Send, nothing redone (see each company)")
    return bits or ["Every message went."]
