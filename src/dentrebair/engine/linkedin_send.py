"""D-063 (L3): LinkedIn first, then the email only when LinkedIn gets no answer.

For a buyer on the LinkedIn route (linkedin.py) whose note, first message and email the operator approved together
(linkedin_texts.py, drafts.approve), `run_outreach` moves the row on, one step per run:

  planned   -> LinkedIn texts approved (Send), live sending permitted, under the daily request limit, and a random
               min_gap..max_gap minutes (10 to 17) since the last request went (D-133: one by one, never a burst;
               until then it waits, queued):
               a one-person ReachHunt campaign is created with the approved note, set to send any day at any
               hour (D-084), read back (the note word for word,
               exactly one person), then started -> inviting. Anything ReachHunt did not keep: the campaign is deleted
               and the email path starts.
  inviting  -> ReachHunt reports the request sent (invitedAt) -> invited, due accept_wait_hours later.
               ReachHunt failed, or never sent it within invite_timeout_hours: the email path.
  invited   -> accepted at any time before the wait ends: the approved first message goes at once (any hour)
               -> messaged, due reply_wait_hours later. Not accepted by then: the email path.
  messaged  -> any message from them: replied (the conversation stays on LinkedIn; no email). None by then: the email
               path.
  emailing  -> a LinkedIn reply still cancels the email. Otherwise the address: the draft's own, or ReachHunt's email
               search (now released for this buyer, D-062's lookup), attached to the approved draft only when rated
               valid and on the company's domain. The approved email then goes through the normal sender (every send
               check runs again) -> emailed. No address found -> no_address.

Nothing goes to LinkedIn or the mailbox unless live sending is permitted (LIVE_SENDING_ENABLED, a live mailbox,
no emergency stop). Every send is bound to the operator's approval of the exact text. The LinkedIn DM
(note and first message) and the email are approved separately (operator, 2026-12-11): the request and the first
message need the LinkedIn approval, the email its own; each must still be active and match the stored text.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from dentrebair.engine import drafts as dr
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.enums import DraftStatus
from dentrebair.engine.plain_errors import plain
from dentrebair.engine.states import audit
from dentrebair.execution.suppression import is_suppressed
from dentrebair.integrations.reachhunt.client import ReachHuntError
from dentrebair.orchestrator.tools import RetryableToolError
from dentrebair.persistence.db import Database

ACTOR = "engine:linkedin_send"
ACTIVE = ("planned", "inviting", "invited", "accepted", "messaged", "emailing")
BEFORE_EMAIL = ("planned", "inviting", "invited", "accepted", "messaged")    # LinkedIn still has its turn; the email waits
ACCEPTED_STATES = ("accepted", "connected")       # ReachHunt's inviteState once the request is accepted


# ---------------------------------------------------------------- the run
def run_outreach(db: Database, cfg: EngineConfig, rh: Any, sender: Any, *, now: dt.datetime | None = None,
                 actor: str = ACTOR, opportunity_id: str | None = None) -> dict[str, Any]:
    """Move every active LinkedIn-route row on by one step. `rh` is ReachHuntEnrichment; `sender` the EngineSender.
    `opportunity_id`: only that prospect (the send button on the review page); every rule and check still applies."""
    now = now or dt.datetime.now(dt.timezone.utc)
    stats: dict[str, Any] = {"requests": 0, "invited": 0, "messaged": 0, "replied": 0, "emailing": 0, "emailed": 0,
                             "no_address": 0, "waiting": 0}
    if not (cfg.linkedin.enabled and cfg.linkedin.send.enabled):
        return {**stats, "skipped": "engine.linkedin.send.enabled is false"}
    live, why_not = live_permitted(sender)
    rows = db.all("SELECT l.*, ct.full_name, co.name AS company_name, co.country, co.canonical_domain, o.campaign_id "
                  "FROM engine_linkedin_outreach l JOIN engine_contacts ct ON ct.id=l.contact_id "
                  "JOIN engine_opportunities o ON o.id=l.opportunity_id JOIN engine_companies co ON co.id=o.company_id "
                  "WHERE l.route='linkedin' AND l.state = ANY(%s) AND (%s::uuid IS NULL OR l.opportunity_id=%s::uuid) "
                  "ORDER BY l.created_at", (list(ACTIVE), opportunity_id, opportunity_id))
    for w in db.all("SELECT id, rh_campaign_id FROM engine_linkedin_outreach WHERE state='withdrawn' "
                    "AND rh_campaign_id IS NOT NULL"):
        try:                       # the prospect was rejected or suppressed: stop the campaign so its first message never goes
            rh.client.delete_campaigns([w["rh_campaign_id"]])
            _set(db, str(w["id"]), rh_campaign_id=None)
        except Exception as exc:
            stats["error"] = f"deleting a withdrawn campaign: {str(exc)[:200]}"
    for row in rows:
        try:
            step = {"planned": _planned, "inviting": _inviting, "invited": _invited, "accepted": _accepted,
                    "messaged": _messaged, "emailing": _emailing}[row["state"]]
            if row["state"] == "planned":            # D-133: one request at a time, so two callers never send back to back
                with _one_request_at_a_time(db):
                    # D-144: read again under the lock: another caller (the Send button, Send selected, the worker's
                    # LinkedIn lane) may have sent this request since the list was read; never send it twice
                    fresh = db.one("SELECT state, rh_campaign_id, lead_id FROM engine_linkedin_outreach WHERE id=%s", (row["id"],))
                    if fresh is None or fresh["state"] != "planned":
                        continue
                    step(Ctx(db, cfg, rh, sender, now, stats, actor, live, why_not), {**row, **fresh})
            else:
                step(Ctx(db, cfg, rh, sender, now, stats, actor, live, why_not), row)
        except Exception as exc:                     # one prospect's failure never stops the others
            stats["error"] = f"{row['full_name']}: {str(exc)[:300]}"
            said = plain(str(exc)[:300])               # D-111: in plain words, not ReachHunt's HTTP reply
            _set(db, str(row["id"]), waiting_for=said if said != str(exc)[:300] else
                 f"something went wrong ({said[:160]}); tried again on the next run")
    return stats


class Ctx:
    def __init__(self, db, cfg, rh, sender, now, stats, actor, live, why_not):
        self.db, self.cfg, self.rh, self.sender, self.now, self.stats, self.actor = db, cfg, rh, sender, now, stats, actor
        self.live, self.why_not = live, why_not


EMAIL_WAIT_KEY = "email_after_linkedin"
EMAIL_WAIT_CHOICES = (0, 1, 4, 24)          # hours; 0: the email goes when you press Send (D-105)


def email_wait(db: Database, cfg: Any) -> float:
    """D-105: how long the email waits on LinkedIn, chosen on the controls page. 0 means no wait: Send sends the email
    at once while LinkedIn carries on. Not chosen yet: the configured wait."""
    row = db.one("SELECT value FROM system_controls WHERE key=%s", (EMAIL_WAIT_KEY,))
    hours = ((row or {}).get("value") or {}).get("hours")
    return float(hours) if hours in EMAIL_WAIT_CHOICES else float(cfg.linkedin.send.accept_wait_hours)


QUEUED = "Queued: "                          # D-133: the start of waiting_for while a request waits for its gap
_REQUEST_LOCK = threading.Lock()             # the worker and the web routes run in one process (Railway)


@contextmanager
def _one_request_at_a_time(db: Database) -> Iterator[None]:
    """D-144: the in-process lock, plus a database lock held for the step, so a second process (`dentrebair worker`)
    waits too."""
    with _REQUEST_LOCK, db.tx() as c:
        c.execute("SELECT pg_advisory_xact_lock(hashtext('engine-linkedin-request'))")
        yield


def request_gap(cfg: Any, row_id: str) -> dt.timedelta:
    """D-133: how long after the previous request this one may go: between min_gap and max_gap minutes, spread by
    the row's id, so it is fixed for the row (the same answer every run) but never the same beat twice."""
    lo, hi = cfg.linkedin.send.min_gap_minutes, cfg.linkedin.send.max_gap_minutes
    spread = int(hashlib.sha256(str(row_id).encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return dt.timedelta(minutes=lo + (hi - lo) * spread)


def next_request_at(db: Database, cfg: Any, row_id: str) -> dt.datetime | None:
    """D-133: the earliest time this row's request may go; None when no request has gone yet."""
    last = db.one("SELECT max(inviting_at) AS t FROM engine_linkedin_outreach")["t"]
    return (last + request_gap(cfg, row_id)).astimezone(dt.timezone.utc) if last else None


def _hours(x: "Ctx", kind: str) -> float:
    """The wait for acceptance ('accept') or for a reply ('reply'). With Send now the email does not wait, and LinkedIn
    is watched for the configured time, after which an email that was not sent yet goes the usual way."""
    chosen = email_wait(x.db, x.cfg)
    return chosen if chosen else float(getattr(x.cfg.linkedin.send, f"{kind}_wait_hours"))


def live_permitted(sender: Any) -> tuple[bool, str]:
    """The same gate as a live email: live sending on, controls attested, no emergency stop."""
    if sender.rt.repo.emergency_stopped():
        return False, "the emergency stop is on"
    if sender.is_dry_run():
        return False, "live sending is off (LIVE_SENDING_ENABLED), so nothing goes to LinkedIn or the mailbox"
    ok, why = sender.live_permitted()
    return ok, why or ""


# ---------------------------------------------------------------- helpers
def _set(db: Database, lid: str, **cols: Any) -> None:
    sets = ", ".join(f"{k}=%s" for k in cols)
    db.run(f"UPDATE engine_linkedin_outreach SET {sets}, updated_at=now() WHERE id=%s", (*cols.values(), lid))


def _move(x: Ctx, row: dict, state: str, reason: str, **cols: Any) -> None:
    _set(x.db, str(row["id"]), state=state, waiting_for=cols.pop("waiting_for", None), **cols)
    with x.db.tx() as c:
        audit(c, x.actor, f"engine:linkedin_{state}", "engine_opportunity", str(row["opportunity_id"]),
              {"contact_id": str(row["contact_id"]), "reason": reason, "campaign": row.get("rh_campaign_id")})
    row.update(state=state, **cols)


def _wait(x: Ctx, row: dict, why: str) -> None:
    if row.get("waiting_for") != why:
        _set(x.db, str(row["id"]), waiting_for=why)
    x.stats["waiting"] += 1


def latest_lookup(db, contact_id) -> dict | None:
    """The person's email lookup that matters: an open one (ReachHunt, or FullEnrich after it, D-120), else the latest."""
    return db.one("SELECT * FROM engine_email_lookups WHERE contact_id=%s ORDER BY status IN ('queued','adding','finding') DESC, "
                  "updated_at DESC LIMIT 1", (contact_id,))

def _draft(x: Ctx, row: dict) -> dict | None:
    return x.db.one("SELECT * FROM engine_drafts WHERE opportunity_id=%s AND contact_id=%s AND status <> 'rejected' "
                    "ORDER BY created_at DESC LIMIT 1", (row["opportunity_id"], row["contact_id"]))


def linkedin_approved_problem(db: Database, draft: dict | None) -> str | None:
    """Why the note or first message may not go now: their own approval must be active and match them exactly (the
    LinkedIn DM and the email are approved separately, operator 2026-12-11)."""
    if draft is None or draft["status"] == DraftStatus.REJECTED:
        return "no draft (the prospect was rejected)"
    if not (draft["linkedin_note"] and draft["linkedin_message"]):
        return "the LinkedIn note and first message to be written"
    if draft["linkedin_rejected_reason"]:
        return "new LinkedIn texts: you rejected these (regenerate or edit them, then approve)"
    ap = dr.active_approval(db, str(draft["id"]), "linkedin")
    if ap is None:
        return "your approval of the LinkedIn note and first message"
    if ap["content_hash"] != dr.linkedin_hash(draft) or dr.draft_hash(draft) != draft["content_hash"]:
        return "your approval again: the LinkedIn texts changed"
    return None


def email_approved_problem(db: Database, draft: dict | None) -> str | None:
    """Why the email may not go now: the email approval must be active and match it exactly."""
    if draft is None or draft["status"] == DraftStatus.REJECTED:
        return "no draft (the prospect was rejected)"
    if draft["email_rejected_reason"]:
        return "a new email: you rejected this one (regenerate or edit it, then approve)"
    ap = dr.active_approval(db, str(draft["id"]))
    if draft["status"] != DraftStatus.APPROVED or ap is None:
        return "your approval of the email"
    if ap["content_hash"] != dr.email_hash(draft) or dr.draft_hash(draft) != draft["content_hash"]:
        return "your approval again: the email changed"
    return None


def _suppressed(x: Ctx, row: dict, draft: dict | None) -> dict | None:
    """Their LinkedIn profile, their address, or the company's domain on the suppression list (suppressions.contact_id
    points at the legacy pipeline's contacts, so engine contacts are matched by profile, address and domain)."""
    return (is_suppressed(x.db, linkedin_url=row["profile_url"]) if row.get("profile_url") else None) or \
        (is_suppressed(x.db, email=draft["recipient"]) if draft and draft["recipient"] else None) or \
        (x.db.one("SELECT * FROM suppressions WHERE lower(domain)=%s LIMIT 1", (row["canonical_domain"].lower(),))
         if row.get("canonical_domain") else None)


def _target(x: Ctx, row: dict) -> dict | None:
    return next((t for t in x.rh.client.campaign_targets(row["rh_campaign_id"])
                 if str(t.get("prospectId")) == str(row["lead_id"])), None)


def _accepted_target(t: dict | None) -> bool:
    return bool(t) and str(t.get("inviteState") or "").lower() in ACCEPTED_STATES


def _when(value: Any) -> dt.datetime | None:
    if not value:
        return None
    return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _their_reply(x: Ctx, row: dict) -> dict | None:
    """A message from them in the conversation after our first message (or after acceptance)."""
    if not row.get("conversation_id"):
        return None
    since = row.get("messaged_at") or row.get("accepted_at") or row.get("invited_at")
    for m in x.rh.client.messages(row["conversation_id"], x.rh.account_id()):
        when = _when(m.get("createdAt"))
        if not m.get("fromMe") and (since is None or (when and when > since)):
            return m
    return None


def _already_invited(x: Ctx, row: dict) -> str | None:
    """The list that already sent this person a connection request, if another one did (D-111): the same company in
    two uploaded lists must not get two requests."""
    hit = x.db.one("SELECT k.name FROM engine_linkedin_outreach l JOIN engine_opportunities o ON o.id=l.opportunity_id "
                   "JOIN engine_research_campaigns k ON k.id=o.campaign_id WHERE l.id<>%s AND l.rh_campaign_id IS NOT NULL "
                   "AND l.state NOT IN ('planned','withdrawn') AND (l.contact_id=%s OR (%s::text IS NOT NULL AND l.lead_id::text=%s::text)) "
                   "ORDER BY l.inviting_at NULLS LAST LIMIT 1",
                   (row["id"], row["contact_id"], row.get("lead_id"), row.get("lead_id")))
    if not hit:
        return None
    from dentrebair.api.presentable import list_label
    return f"your list {list_label(hit['name'])}"


def _to_email(x: Ctx, row: dict, reason: str) -> None:
    _move(x, row, "emailing", reason, emailing_at=x.now, waiting_for="finding the address and sending the approved email")
    x.stats["emailing"] += 1
    _emailing(x, row)


# ---------------------------------------------------------------- the steps
def _planned(x: Ctx, row: dict) -> None:
    draft = _draft(x, row)
    why = linkedin_approved_problem(x.db, draft)
    if why:
        return _wait(x, row, why)
    if _suppressed(x, row, draft):
        return _move(x, row, "withdrawn", "the person or their domain is on the suppression list")
    if not x.live:
        return _wait(x, row, x.why_not)
    today = x.db.one("SELECT count(*) AS n FROM engine_linkedin_outreach WHERE inviting_at >= date_trunc('day', %s::timestamptz)",
                     (x.now,))["n"]
    if today >= x.cfg.linkedin.send.max_requests_per_day:
        return _wait(x, row, f"today's {x.cfg.linkedin.send.max_requests_per_day} connection requests are used; tomorrow")
    if not row["lead_id"]:
        return _to_email(x, row, "no ReachHunt lead to send the request to")
    client, account = x.rh.client, x.rh.account_id()
    if not account:
        return _wait(x, row, "no connected LinkedIn account in ReachHunt")
    other = _already_invited(x, row)
    if other:                                        # D-111: one request per person, whichever list got there first
        return _move(x, row, "withdrawn", f"already contacted on LinkedIn from {other}",
                     waiting_for=f"Already contacted on LinkedIn from {other}, so not sent again")
    if row.get("rh_campaign_id"):                    # created on an earlier run that stopped before it was confirmed
        earlier = client.campaign(row["rh_campaign_id"])
        if (earlier.get("status") or "draft") != "draft":       # it did start: keep it, never send a second request
            targets = client.campaign_targets(row["rh_campaign_id"])
            _move(x, row, "inviting", "campaign started on an earlier run", inviting_at=x.now,
                  waiting_for=_handing_over(next(iter(targets), None)))
            x.stats["requests"] += 1
            return
        client.delete_campaigns([row["rh_campaign_id"]])
    due = next_request_at(x.db, x.cfg, str(row["id"]))
    if due and x.now < due:
        s = x.cfg.linkedin.send
        return _wait(x, row, f"{QUEUED}LinkedIn requests go one by one, {s.min_gap_minutes:g} to {s.max_gap_minutes:g} "
                             f"minutes apart; this one goes at about {due:%H:%M} UTC")
    note, message = draft["linkedin_note"], draft["linkedin_message"]
    if "{" in message or "}" in message or "{" in note or "}" in note:
        return _wait(x, row, "the texts contain { or }, which ReachHunt reads as fill-in markers: edit them out first")
    name = f"Dentrebair {row['company_name']}"[:49] + f" {x.now:%Y-%m-%d}"
    camp = client.create_connect_campaign(name, account, x.rh.lists.get("enrich"), str(row["lead_id"]), note,
                                          x.cfg.linkedin.send.withdraw_after_days, message=message)
    cid = str(camp.get("id") or "")
    if not cid:
        return _to_email(x, row, "ReachHunt did not create the campaign")
    _set(x.db, str(row["id"]), rh_campaign_id=cid)
    row["rh_campaign_id"] = cid
    tz = x.sender.rt.settings.sending_timezone if hasattr(x.sender, "rt") else "UTC"
    client.send_any_time(cid, tz, x.now)            # D-084, D-109: every day, a 10-hour window from now
    list_id = x.rh.lists.get("enrich")
    problem = campaign_problem(client.campaign(cid), note, list_id, str(row["lead_id"]), message)
    if problem:
        client.delete_campaigns([cid])
        _set(x.db, str(row["id"]), rh_campaign_id=None)
        return _to_email(x, row, f"ReachHunt did not keep the request as approved ({problem}); the campaign was deleted")
    try:
        client.start_campaign(cid)
    except ReachHuntError as exc:
        if "filtered out" not in str(exc):
            raise
        client.delete_campaigns([cid])               # D-111: ReachHunt keeps a person in one active campaign only
        _set(x.db, str(row["id"]), rh_campaign_id=None)
        return _move(x, row, "withdrawn", "already in another ReachHunt campaign",
                     waiting_for="Already in another ReachHunt campaign, so not sent again")
    targets = client.campaign_targets(cid)
    problem = targets_problem(targets, str(row["lead_id"]))
    if problem:                                      # targets are worked out at start: anyone else, and it is deleted
        client.delete_campaigns([cid])
        return _to_email(x, row, f"the started campaign {problem}; it was deleted")
    _move(x, row, "inviting", "campaign started with the approved note and first message", inviting_at=x.now,
          waiting_for=_handing_over(next(iter(targets), None)))
    x.stats["requests"] += 1


def _message_text(step: dict) -> list:
    inner = step.get("step") if isinstance(step.get("step"), dict) else step
    return list(inner.get("variants") or [])


def campaign_problem(camp: dict, note: str, list_id: str, lead_id: str, message: str | None = None) -> str | None:
    """The draft campaign as read back: one connection request carrying the approved note word for word, then (with
    `message`) one condition that waits until the request is accepted and sends the approved first message word for
    word, and nothing else; an audience of exactly this one lead of this list. A draft's audience is not counted yet
    (ReachHunt reports 0 even for a whole list, seen 2026-12-11), so the selection itself is checked here and the
    people after the start."""
    steps = camp.get("workflow") or []
    connect = [s for s in steps if s.get("type") == "connect"]
    want = 1 if message is None else 2
    if len(steps) != want or len(connect) != 1 or steps[0].get("type") != "connect":
        return f"{len(steps)} steps instead of the connection request" + ("" if message is None else " and the first message")
    if connect[0].get("note") != note:
        return "the note is not the approved text"
    if message is not None:
        cond = steps[1]
        if (cond.get("type"), cond.get("condition"), cond.get("delayType")) != ("condition", "invite_accepted", "wait_until"):
            return "the first message is not held until the request is accepted"
        yes, no = cond.get("yes") or [], cond.get("no") or []
        if no or len(yes) != 1 or yes[0].get("type") != "message" or _message_text(yes[0]) != [message]:
            return "the first message is not the approved text"
    aud = camp.get("audience") or []
    if len(aud) != 1 or aud[0].get("mode", "include") != "include" or str(aud[0].get("leadListId")) != str(list_id):
        return "the audience is not the one lead list"
    sel = aud[0].get("selection") or {}
    if sel.get("mode") != "include" or [str(i) for i in sel.get("ids") or []] != [lead_id]:
        return "the audience is not this one person"
    return None


def targets_problem(targets: list[dict], lead_id: str) -> str | None:
    """Once started, the campaign may hold this one person and nobody else (none yet is fine: still being worked out)."""
    others = [t for t in targets if str(t.get("prospectId")) != lead_id]
    if others or len(targets) > 1:
        return f"targets {len(targets)} people, not only this one"
    return None


def _inviting(x: Ctx, row: dict) -> None:
    if _stopped_by_operator(x, row):
        return
    targets = x.rh.client.campaign_targets(row["rh_campaign_id"])
    problem = targets_problem(targets, str(row["lead_id"]))
    if problem:
        x.rh.client.delete_campaigns([row["rh_campaign_id"]])
        return _to_email(x, row, f"the campaign {problem}; it was deleted")
    t = next(iter(targets), None)
    if t and (t.get("error") or t.get("failedAt")):
        return _to_email(x, row, f"ReachHunt could not send the request: {t.get('error') or 'failed'}")
    invited = _when(t.get("invitedAt")) if t else None
    if invited:
        due = invited + dt.timedelta(hours=_hours(x, "accept"))
        _move(x, row, "invited", "ReachHunt sent the connection request", invited_at=invited, accept_due_at=due,
              invite_state=t.get("inviteState"), conversation_id=t.get("conversationId") or None,
              waiting_for=f"acceptance until {due:%Y-%m-%d %H:%M} UTC; then the email")
        x.stats["invited"] += 1
        return _invited(x, row, target=t)
    if x.now - row["inviting_at"] > dt.timedelta(hours=x.cfg.linkedin.send.invite_timeout_hours):
        x.rh.client.delete_campaigns([row["rh_campaign_id"]])
        return _to_email(x, row, f"ReachHunt did not send the request within {x.cfg.linkedin.send.invite_timeout_hours:g} hours")
    _wait(x, row, _handing_over(t))


def _handing_over(t: dict | None) -> str:
    """D-085: until ReachHunt reports the request sent, the page says so, with the time ReachHunt plans to send it."""
    planned = _when((t or {}).get("nextActionAt"))
    return "ReachHunt to send the connection request" + (f", planned for {planned:%d %b %H:%M} UTC" if planned else "")


def _stopped_by_operator(x: Ctx, row: dict) -> bool:
    """The LinkedIn DM was rejected (or its approval voided) after the campaign started: the campaign holds the old
    first message, so it is stopped before ReachHunt can send it, and the email path starts."""
    why = linkedin_approved_problem(x.db, _draft(x, row))
    if not why or not row.get("rh_campaign_id") or row.get("messaged_at"):
        return False
    x.rh.client.delete_campaigns([row["rh_campaign_id"]])
    _set(x.db, str(row["id"]), rh_campaign_id=None)
    row["rh_campaign_id"] = None
    _to_email(x, row, f"the LinkedIn DM is no longer approved ({why}); ReachHunt's campaign was stopped so its first "
                      "message does not go")
    return True


def _invited(x: Ctx, row: dict, *, target: dict | None = None) -> None:
    if _stopped_by_operator(x, row):
        return
    t = target if target is not None else _target(x, row)
    if t and t.get("inviteState") != row.get("invite_state"):
        _set(x.db, str(row["id"]), invite_state=t.get("inviteState"))
    if _accepted_target(t):
        _move(x, row, "accepted", "the connection request was accepted", accepted_at=x.now,
              conversation_id=t.get("conversationId") or row.get("conversation_id"),
              waiting_for="sending the approved first message")
        return _accepted(x, row)
    hours = _hours(x, "accept")                     # D-105: a changed choice applies to requests already sent
    due = row["invited_at"] + dt.timedelta(hours=hours) if row.get("invited_at") else row["accept_due_at"]
    if due != row["accept_due_at"]:
        _set(x.db, str(row["id"]), accept_due_at=due)
        row["accept_due_at"] = due
    if x.now >= row["accept_due_at"]:
        return _to_email(x, row, f"not accepted within {hours:g} hours")
    _wait(x, row, f"acceptance until {row['accept_due_at']:%Y-%m-%d %H:%M} UTC; then the email")


def _accepted(x: Ctx, row: dict) -> None:
    """The first message goes as soon as the request is accepted, at any hour (operator, 2026-12-11). The campaign
    carries it and ReachHunt sends it on acceptance; the app watches the conversation for it. Only for a campaign
    without the message (none since 2026-12-11) does the app send it itself."""
    if _stopped_by_operator(x, row):
        return
    draft = _draft(x, row)
    if row.get("rh_campaign_id"):
        client, account = x.rh.client, x.rh.account_id()
        conv = row.get("conversation_id") or str(client.conversation_for(str(row["lead_id"]), account).get("conversationId") or "")
        if conv:
            text = (draft or {}).get("linkedin_message") or ""
            mine = next((m for m in client.messages(conv, account)
                         if m.get("fromMe") and (m.get("text") or "").strip() == text.strip()), None)
            if mine:
                return _messaged_now(x, row, conv, str(mine.get("messageId") or ""), _when(mine.get("createdAt")) or x.now)
            _set(x.db, str(row["id"]), conversation_id=conv)
        return _wait(x, row, "ReachHunt to send the approved first message (it goes as soon as ReachHunt sees the acceptance)")
    why = linkedin_approved_problem(x.db, draft)
    if why:
        return _wait(x, row, why)
    if _suppressed(x, row, draft):
        return _move(x, row, "withdrawn", "the person or their domain is on the suppression list")
    if not x.live:
        return _wait(x, row, x.why_not)
    client, account = x.rh.client, x.rh.account_id()
    text = draft["linkedin_message"]
    conv = row.get("conversation_id") or str(client.conversation_for(str(row["lead_id"]), account).get("conversationId") or "")
    if not conv:
        return _wait(x, row, "ReachHunt has no conversation with the person yet")
    if row.get("message_attempt_at"):                # handed over before: never twice; look for it first
        mine = next((m for m in client.messages(conv, account) if m.get("fromMe") and (m.get("text") or "").strip() == text.strip()), None)
        if mine:
            return _messaged_now(x, row, conv, str(mine.get("messageId") or ""), _when(mine.get("createdAt")) or x.now)
    _set(x.db, str(row["id"]), conversation_id=conv, message_attempt_at=x.now)
    try:
        sent = client.send_message(conv, account, text)
    except RetryableToolError as exc:                # it may have gone: the next run looks for it before sending again
        return _wait(x, row, f"ReachHunt did not confirm the message ({str(exc)[:120]}); checked next run")
    except Exception:
        _set(x.db, str(row["id"]), message_attempt_at=None)       # refused: it did not go
        raise
    _messaged_now(x, row, conv, str(sent.get("messageId") or (sent.get("message") or {}).get("messageId") or ""), x.now)


def _messaged_now(x: Ctx, row: dict, conv: str, message_id: str, when: dt.datetime) -> None:
    due = when + dt.timedelta(hours=_hours(x, "reply"))
    _move(x, row, "messaged", "the approved first message was sent", conversation_id=conv, message_id=message_id or None,
          messaged_at=when, reply_due_at=due, waiting_for=f"a reply until {due:%Y-%m-%d %H:%M} UTC; then the email")
    x.stats["messaged"] += 1


def _messaged(x: Ctx, row: dict) -> None:
    reply = _their_reply(x, row)
    if reply:
        _move(x, row, "replied", "they replied on LinkedIn; the conversation continues there and no email goes",
              replied_at=_when(reply.get("createdAt")) or x.now)
        x.stats["replied"] += 1
        return
    hours = _hours(x, "reply")
    due = row["messaged_at"] + dt.timedelta(hours=hours) if row.get("messaged_at") else row["reply_due_at"]
    if due != row["reply_due_at"]:
        _set(x.db, str(row["id"]), reply_due_at=due)
        row["reply_due_at"] = due
    if x.now >= row["reply_due_at"]:
        return _to_email(x, row, f"no reply within {hours:g} hours of the first message")
    _wait(x, row, f"a reply until {row['reply_due_at']:%Y-%m-%d %H:%M} UTC; then the email")


def _emailing(x: Ctx, row: dict) -> None:
    from dentrebair.engine.email_lookup import queue as queue_lookup, retry_pending
    if row.get("conversation_id") and _their_reply(x, row):
        _move(x, row, "replied", "they replied on LinkedIn before the email went; no email", replied_at=x.now)
        x.stats["replied"] += 1
        return
    draft = _draft(x, row)
    if draft is None:
        return _wait(x, row, "no draft")
    if draft["status"] == DraftStatus.SENT:
        _move(x, row, "emailed", "the email was sent", emailed_at=draft.get("sent_at") or x.now)
        x.stats["emailed"] += 1
        return
    if not draft["recipient"]:
        lk = latest_lookup(x.db, row["contact_id"])
        if lk is None:
            # D-104: the address is looked for only now, after LinkedIn had its turn: Reacher first (free), then
            # ReachHunt (paid) only if Reacher has no confirmed address.
            found = retry_pending(x.db, x.cfg, getattr(x.sender, "verifier", None), reachhunt=True,
                                  contact_id=str(row["contact_id"]), actor=x.actor)
            if any(f["recipient_set"] for f in found):
                return _wait(x, row, "Reacher found the email address; the email goes next")
            if any(f["reachhunt_queued"] for f in found):
                x.db.run("UPDATE engine_email_lookups SET reason = 'LinkedIn got no answer in time; Reacher: ' || reason "
                         "WHERE contact_id=%s AND status='queued'", (row["contact_id"],))
                return _wait(x, row, "Reacher had no confirmed address; ReachHunt is looking for it")
            lk = latest_lookup(x.db, row["contact_id"])
        if lk is None:
            with x.db.tx() as c:
                queue_lookup(c, str(row["contact_id"]), str(row["opportunity_id"]),
                             "LinkedIn got no answer in time and Reacher had no confirmed address; ReachHunt's email search")
            return _wait(x, row, "ReachHunt is looking for the email address")
        if lk["status"] in ("not_found", "failed", "found"):      # found but not attached: not valid, off-domain or suppressed
            _move(x, row, "no_address", f"no usable email address: {lk['detail'] or lk['status']}")
            x.stats["no_address"] += 1
            return
        return _wait(x, row, ("FullEnrich" if lk["provider"] == "fullenrich" else "ReachHunt") + " is looking for the email address")
    why = email_approved_problem(x.db, draft)
    if why:
        return _wait(x, row, why)
    if not x.live:
        return _wait(x, row, x.why_not)
    s = x.sender
    p = s.preview(str(draft["id"]))
    rep = s.send(str(draft["id"]), mailbox_id=str(p.mailbox["id"]), send_hash=p.send_hash, actor=x.actor)
    if rep.status == "SENT":
        _move(x, row, "emailed", f"the approved email was sent to {draft['recipient']}", emailed_at=x.now)
        x.stats["emailed"] += 1
    elif rep.status == "UNCERTAIN":
        _wait(x, row, "the mail service did not confirm the email; the Sent-folder check decides")
    else:
        _wait(x, row, f"email not sent: {rep.detail or rep.status.lower()}"[:300])


# ---------------------------------------------------------------- for the email lookup and the page
def replied_on_linkedin(db: Database, contact_id: str) -> bool:
    """D-080: the email search starts at once for every contact; it stops only once they replied on LinkedIn."""
    return db.one("SELECT 1 AS x FROM engine_linkedin_outreach WHERE contact_id=%s AND route='linkedin' AND state='replied' LIMIT 1",
                  (contact_id,)) is not None


# ---------------------------------------------------------------- D-114: the operator's own LinkedIn message
class ByHandError(Exception):
    pass


def mark_sent_by_hand(db: Database, cfg: Any, opportunity_id: str, *, actor: str, now: dt.datetime | None = None) -> None:
    """The operator messaged this person on LinkedIn themself. The app sends nothing more on LinkedIn for them; the
    email follows the wait chosen on the controls page (as after the app's own first message), unless marked replied."""
    now = now or dt.datetime.now(dt.timezone.utc)
    row = db.one("SELECT * FROM engine_linkedin_outreach WHERE opportunity_id=%s AND route='linkedin' ORDER BY created_at DESC LIMIT 1",
                 (opportunity_id,))
    if row is None:
        raise ByHandError("this prospect is not on the LinkedIn route")
    if row["state"] != "planned":
        raise ByHandError("the app already started LinkedIn for this person")
    hours = email_wait(db, cfg) or float(cfg.linkedin.send.reply_wait_hours)
    due = now + dt.timedelta(hours=hours)
    _set(db, str(row["id"]), state="messaged", sent_by_hand=True, messaged_at=now, reply_due_at=due,
         waiting_for=f"you messaged them yourself; a reply until {due:%Y-%m-%d %H:%M} UTC; then the email")
    with db.tx() as c:
        audit(c, actor, "engine:linkedin_sent_by_hand", "engine_opportunity", opportunity_id,
              {"contact_id": str(row["contact_id"]), "campaign": row.get("rh_campaign_id")})


def mark_replied_by_hand(db: Database, opportunity_id: str, *, actor: str) -> None:
    """They answered on LinkedIn, where the app cannot see (the operator messaged them themself): no email goes."""
    row = db.one("SELECT * FROM engine_linkedin_outreach WHERE opportunity_id=%s AND route='linkedin' ORDER BY created_at DESC LIMIT 1",
                 (opportunity_id,))
    if row is None or row["state"] not in ("messaged", "emailing", "invited", "accepted"):
        raise ByHandError("nothing to mark: LinkedIn is not waiting for a reply")
    _set(db, str(row["id"]), state="replied", replied_at=dt.datetime.now(dt.timezone.utc), waiting_for=None)
    with db.tx() as c:
        audit(c, actor, "engine:linkedin_replied_by_hand", "engine_opportunity", opportunity_id, {"contact_id": str(row["contact_id"])})
