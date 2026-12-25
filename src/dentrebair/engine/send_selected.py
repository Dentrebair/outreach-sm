"""Send selected on Ranked opportunities, one company at a time (D-131, D-135, D-140, D-143).

The list page's click and the worker share `send_company`: it approves the drafts and starts each ticked channel the
normal way (the LinkedIn request goes through linkedin_send, paced one by one; each email becomes a batch item that
send_batches.run sends once it has an address). A part already done or already on its way is listed, never redone.

D-143 (operator, 2026-12-25): a ticked company with no drafts yet is started at once (as Run selected does) and
remembered in engine_send_batch_waits. Each worker pass, `advance_waits` hands every company whose drafts are now
written to `send_company`: the click is the approval of the drafts as first written. An edit or regenerate after that
still stops the email (send_batches.run refuses a draft that is no longer approved).
"""
from __future__ import annotations

import datetime as dt
from typing import Any, Callable

from dentrebair.engine import board
from dentrebair.engine import drafts as dr
from dentrebair.engine import send_batches as sb
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.plain_errors import plain
from dentrebair.persistence.db import Database

WAIT_FOR = dt.timedelta(hours=24)       # D-143: a company not drafted within a day is listed as not sent
Outreach = Callable[[], tuple[Any, Any]]  # (ReachHunt, EngineSender), built on first use


def _when(t) -> str:
    from dentrebair.api.presentable import when
    return when(t) if t else "earlier"


def linkedin_done(li: dict | None) -> str | None:
    """D-140: what already happened to this LinkedIn request, or None if it has not gone and is not on its way."""
    from dentrebair.engine.board import SENT_LI
    from dentrebair.engine.linkedin_send import QUEUED
    if li is None or li.get("route") != "linkedin":
        return None
    st = li["state"]
    if st in SENT_LI:
        went = f"request sent {_when(li.get('invited_at') or li.get('inviting_at'))}"
        after = {"accepted": f", accepted {_when(li.get('accepted_at'))}", "messaged": f", first message sent {_when(li.get('messaged_at'))}",
                 "replied": f", they replied {_when(li.get('replied_at'))}", "emailing": ", no answer, so the email is next",
                 "emailed": ", no answer, the email went", "no_address": ", no answer and no email address"}.get(st, "")
        return went + after
    if st == "planned" and (li.get("waiting_for") or "").startswith(QUEUED):
        return "already queued from an earlier Send: " + li["waiting_for"].removeprefix(QUEUED).strip()
    return None


def email_done(db: Database, d: dict, batch: str) -> str | None:
    """D-140: what already happened to this email, or None if it has not gone and is not on its way."""
    sent = db.one("SELECT recipient, COALESCE(accepted_at, created_at) AS at FROM outbox WHERE engine_draft_id=%s "
                  "AND engine_followup_step IS NULL AND status IN ('ACCEPTED','SENT','DRY_RUN_RECORDED','BOUNCED','UNCERTAIN','SENDING') "
                  "ORDER BY created_at LIMIT 1", (d["id"],))
    if sent or d["status"] == "sent":
        return f"email sent {_when(sent and sent['at'])}" + (f" to {sent['recipient']}" if sent and sent["recipient"] else "")
    open_ = db.one("SELECT i.outcome, b.created_at FROM engine_send_batch_items i JOIN engine_send_batches b ON b.id=i.batch_id "
                   "WHERE i.draft_id=%s AND i.channel='email' AND i.batch_id<>%s AND (i.outcome IS NULL OR i.outcome='queued') "
                   "ORDER BY b.created_at DESC LIMIT 1", (d["id"], batch))
    if open_:
        doing = "waiting for LinkedIn, as your wait setting says" if open_["outcome"] == "queued" else "finding the address or sending"
        return f"already on its way from your Send {_when(open_['created_at'])}: {doing}"
    return None


def email_waits_for_linkedin(db: Database, cfg: EngineConfig, opportunity_id: str) -> bool:
    """D-063: on the LinkedIn route the email goes only once LinkedIn got no answer in time. D-105: unless the
    controls page says Send now."""
    from dentrebair.engine.linkedin_send import BEFORE_EMAIL, email_wait
    if email_wait(db, cfg) == 0:
        return False
    li = db.one("SELECT route, state FROM engine_linkedin_outreach WHERE opportunity_id=%s", (opportunity_id,))
    return li is not None and li["route"] == "linkedin" and li["state"] in BEFORE_EMAIL


def send_company(db: Database, cfg: EngineConfig, batch: str, s: board.CompanyStatus, channels: set[str], *, seen: str,
                 ack: bool, actor: str, outreach: Outreach) -> dict[str, int]:
    """Send one company's ticked channels from its drafts (`seen`: the content hash approved). Returns how many parts
    started (added), were already done (earlier) or were refused, each recorded as a batch item with its reason."""
    from dentrebair.api import presentable
    from dentrebair.engine.linkedin_send import QUEUED, run_outreach
    from dentrebair.engine.sending import SendError
    n = {"added": 0, "earlier": 0, "refused": 0}
    d, name, oid = s.draft, s.company["name"].split("|")[0].strip(), str(s.opportunity["id"])
    did = str(d["id"])

    def item(channel: str, outcome: str | None = None, detail: str | None = None) -> None:
        sb.add(db, batch, opportunity_id=oid, draft_id=did, company=name, channel=channel, outcome=outcome, detail=detail)

    if d["status"] == "rejected":
        item("email", "refused", "you rejected this draft")
        n["refused"] += 1
        return n
    if "linkedin" in channels:
        li = s.linkedin
        before = linkedin_done(li)
        if li is None or li["route"] != "linkedin":
            item("linkedin", "refused", "not on LinkedIn")
            n["refused"] += 1
        elif before:
            item("linkedin", "earlier", before)          # D-140: already processed: say what happened, redo nothing
            n["earlier"] += 1
        else:
            try:
                dr.approve_seen(db, cfg, did, part="linkedin", seen=seen, actor=actor)
                rh, sender = outreach()
                stats = run_outreach(db, cfg, rh, sender, actor=actor, opportunity_id=oid)
                after = db.one("SELECT state, waiting_for FROM engine_linkedin_outreach WHERE id=%s", (li["id"],))
                if stats.get("skipped") or (after["state"] == "planned" and not (after["waiting_for"] or "").startswith(QUEUED)):
                    item("linkedin", "refused", presentable.prose(stats.get("skipped") or after["waiting_for"] or "not sent"))
                    n["refused"] += 1
                else:
                    item("linkedin")
                    n["added"] += 1
            except (dr.DraftError, SendError) as exc:
                item("linkedin", "refused", plain(str(exc)).removeprefix("not sent: "))
                n["refused"] += 1
    if "email" in channels:
        before = email_done(db, d, batch)
        if before:
            item("email", "earlier", before)
            n["earlier"] += 1
            return n
        try:
            if email_waits_for_linkedin(db, cfg, d["opportunity_id"]):
                dr.approve_seen(db, cfg, did, part="email", seen=seen, actor=actor, jurisdiction_ack=ack)
                item("email", "queued")                  # approved now; it goes after LinkedIn's turn
            else:
                dr.approve_seen(db, cfg, did, part="email", seen=seen, actor=actor, find_later=True, jurisdiction_ack=ack)
                item("email", None, None if d.get("recipient") else "finding the email address")
            n["added"] += 1
        except (dr.DraftError, SendError) as exc:
            item("email", "refused", plain(str(exc)).removeprefix("not sent: "))
            n["refused"] += 1
    return n


# ---------------------------------------------------------------- companies with no drafts yet (D-143)
def can_draft(s: board.CompanyStatus) -> bool:
    """No drafts yet, but the pipeline can still write them: queued, running, or a failed step to try again."""
    return s.draft is None and not s.no_contact and (bool(s.runnable) or not s.finished)


def start(db: Database, campaign_id: str, statuses: list[board.CompanyStatus], actor: str) -> None:
    """What Run selected does (D-078/D-081): a failed step is tried again, a company waiting for its batch starts."""
    from dentrebair.engine.tasks import retry
    from dentrebair.engine.uploads import release_companies
    begin = []
    for s in statuses:
        if s.runnable == "retry":
            for st in s.steps:
                if st.retry_task:
                    retry(db, st.retry_task, actor)
        elif s.runnable == "start":
            begin.append(str(s.company["id"]))
    release_companies(db, campaign_id, begin, actor)


def wait_for_drafts(db: Database, batch: str, s: board.CompanyStatus, *, ack: bool) -> None:
    db.run("INSERT INTO engine_send_batch_waits(batch_id, company_id, company_name, jurisdiction_ack) VALUES (%s,%s,%s,%s) "
           "ON CONFLICT (batch_id, company_id) DO NOTHING",
           (batch, s.company["id"], s.company["name"].split("|")[0].strip()[:200], ack))


def not_ready(s: board.CompanyStatus) -> str:
    """D-140: why a company has nothing to send yet."""
    if s.no_contact:
        return "nobody to contact"
    if s.queued_no:
        return f"queued, no. {s.queued_no}"
    return f"{s.current.name.lower()}: {s.current.status}"


def _close(db: Database, wait_id: str, outcome: str, detail: str | None) -> None:
    db.run("UPDATE engine_send_batch_waits SET outcome=%s, detail=%s, updated_at=now() WHERE id=%s",
           (outcome, (detail or None) and detail[:500], wait_id))


def advance_waits(db: Database, cfg: EngineConfig, outreach: Outreach, *, now: dt.datetime | None = None) -> dict | None:
    """Each worker pass: send every waiting company whose drafts are written; close the ones that can no longer get
    drafts, with the reason. None when nothing waits."""
    rows = db.all("SELECT w.*, b.campaign_id, b.channels, b.created_by FROM engine_send_batch_waits w "
                  "JOIN engine_send_batches b ON b.id = w.batch_id WHERE w.outcome IS NULL ORDER BY w.created_at, w.id")
    if not rows:
        return None
    now = now or dt.datetime.now(dt.timezone.utc)
    stats = {"handed": 0, "refused": 0, "drafting": 0}
    by_campaign: dict[str, list[dict]] = {}
    for r in rows:
        by_campaign.setdefault(str(r["campaign_id"]), []).append(r)
    for cid, waits in by_campaign.items():
        found = {str(s.company["id"]): s for s in board.statuses(db, cid, company_ids=[str(w["company_id"]) for w in waits])}
        for w in waits:
            wid, s = str(w["id"]), found.get(str(w["company_id"]))
            if s is None:
                _close(db, wid, "refused", "it left this list")
            elif s.draft is not None and s.finished and not s.running:
                send_company(db, cfg, str(w["batch_id"]), s, set(w["channels"]), seen=s.draft["content_hash"],
                             ack=w["jurisdiction_ack"], actor=w["created_by"], outreach=outreach)
                _close(db, wid, "handed", None)
                stats["handed"] += 1
                continue
            elif s.no_contact:
                _close(db, wid, "refused", f"nobody to contact: {s.no_contact}")
            elif s.finished and not s.running:
                step = s.current
                again = " Press Run selected to try again" if any(st.retry_task for st in s.steps) else ""
                _close(db, wid, "refused", f"{step.name}: {step.detail or step.status}.{again}".strip())
            elif now - w["created_at"] > WAIT_FOR:
                _close(db, wid, "refused", "its drafts were not written within a day")
            else:
                db.run("UPDATE engine_send_batch_waits SET detail=%s, updated_at=now() WHERE id=%s",
                       (not_ready(s)[:500], wid))
                stats["drafting"] += 1
                continue
            stats["refused"] += 1
    return stats

