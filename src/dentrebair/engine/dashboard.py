"""D-113: the outreach dashboard. Counts of emails, follow-ups, LinkedIn requests and replies, and every contacted
person ranked by how their reply reads, using the label the reply classifier already gives (no new score, no open
tracking). Live sends only, or dry runs only while live sending is off."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from dentrebair.persistence.db import Database

DONE = ("ACCEPTED", "DRY_RUN_RECORDED")
SENT = DONE + ("BOUNCED",)          # a bounced email was still sent (D-123: it used to drop out of every count)
PERIODS = {"7": 7, "30": 30, "all": None}
LI_CONTACTED = ("invited", "accepted", "messaged", "replied", "emailing", "emailed", "no_address")
# Best first. A meeting asked for outranks every label; no answer ranks last.
RANK = {"MEETING": 0, "POSITIVE": 1, "QUESTION": 2, "LINKEDIN": 3, "NEUTRAL": 4, "OUT_OF_OFFICE": 5, "UNCLASSIFIED": 6,
        "NEGATIVE": 7, "OPT_OUT": 8, "BOUNCE": 9, None: 10}
LABEL = {"MEETING": "Meeting asked", "POSITIVE": "Interested", "QUESTION": "Question", "LINKEDIN": "Replied on LinkedIn",
         "NEUTRAL": "Neutral", "OUT_OF_OFFICE": "Out of office", "UNCLASSIFIED": "Replied", "NEGATIVE": "Not interested",
         "OPT_OUT": "Opted out", "BOUNCE": "Bounced", None: "No reply"}
TONE = {"MEETING": "done", "POSITIVE": "done", "QUESTION": "working", "LINKEDIN": "working", "NEUTRAL": "waiting",
        "OUT_OF_OFFICE": "waiting", "UNCLASSIFIED": "waiting", "NEGATIVE": "stopped", "OPT_OUT": "stopped", "BOUNCE": "stopped",
        None: "todo"}


VIEWS = {"day": "By day", "week": "By week", "month": "By month", "mailbox": "By mailbox"}     # D-145


def _date(text: str) -> date | None:
    try:
        return date.fromisoformat((text or "").strip()[:10])
    except ValueError:
        return None


def window(*, start: str, end: str, period: str, tz: str, today: date | None = None) -> dict:
    """D-145: the dates the Dashboard shows, in the sending time zone. Dates picked (From, To, both inclusive; one
    alone is open on the other side) win over a period button (7 or 30 days, ending today; All: no limit). `since` and
    `until` are the instants the queries use (`until` exclusive)."""
    zone = ZoneInfo(tz)
    today = today or datetime.now(zone).date()
    a, b = _date(start), _date(end)
    if a and b and a > b:
        a, b = b, a
    if a or b:
        period = "custom"
    elif PERIODS.get(period):
        a, b = today - timedelta(days=PERIODS[period] - 1), today
    else:
        period = "all"
    at = lambda d: datetime.combine(d, time.min, zone)            # noqa: E731
    return {"start": a, "end": b, "period": period, "since": at(a) if a else None,
            "until": at(b + timedelta(days=1)) if b else None}


def _in(first: datetime | None, since: datetime | None, until: datetime | None) -> bool:
    if not since and not until:
        return True
    return first is not None and (not since or first >= since) and (not until or first < until)


def _between(column: str, since: datetime | None, until: datetime | None) -> str:
    """SQL for `column` inside the window, with named parameters %(since)s and %(until)s."""
    return (f" AND {column} >= %(since)s" if since else "") + (f" AND {column} < %(until)s" if until else "")


def grouped(days: list[dict], by: str) -> list[dict]:
    """D-145: per_day's rows added up by week (Monday first) or month, newest first, each with its label."""
    if by not in ("week", "month"):
        return [{**d, "label": d["day"].strftime("%a %d %b %Y")} for d in days]
    out: dict = {}
    for d in days:
        key = d["day"] - timedelta(days=d["day"].weekday()) if by == "week" else d["day"].replace(day=1)
        g = out.setdefault(key, {"day": key, "emails": 0, "followups": 0, "linkedin": 0, "replies": 0, "bounced": 0,
                                 "label": f"Week of {key.strftime('%a %d %b %Y')}" if by == "week" else key.strftime("%B %Y")})
        for k in ("emails", "followups", "linkedin", "replies", "bounced"):
            g[k] += d[k]
    return sorted(out.values(), key=lambda g: g["day"], reverse=True)


def _best(events: list[dict], bounced: bool, li_state: str | None = None, li_replied_at: datetime | None = None):
    """The reply that ranks best among a person's events: (key, summary, when)."""
    key, summary, at = None, None, None
    for e in events:
        k = ("MEETING" if (e["details"] or {}).get("meeting_requested") else (e["classification"] or "UNCLASSIFIED")) \
            if e["kind"] == "REPLY" else e["kind"]
        if RANK.get(k, 6) <= RANK.get(key, 10):
            key, summary, at = k, (e["details"] or {}).get("summary"), e["at"]
    if key is None and bounced:
        key = "BOUNCE"
    if li_state == "replied" and RANK["LINKEDIN"] < RANK.get(key, 10):
        key, at = "LINKEDIN", li_replied_at
    return key, summary, at


def earlier(db: Database, *, dry: bool, known: set[str]) -> list[dict]:
    """D-139: emails in the outbox tied to no draft of this app: the earlier pipeline's (its tables were kept, D-118)
    and those of lists erased before D-138 (D-090 detached them). One row per address not already among `known`
    (lower-cased recipients of this app's drafts), named from the earlier pipeline's records where it has them."""
    rows = db.all(
        "SELECT lower(o.recipient) AS rcpt, o.recipient, o.status, o.message_id, COALESCE(o.accepted_at, o.created_at) AS at, "
        "  (o.engine_followup_step IS NOT NULL OR COALESCE(m.sequence_step, 0) > 0) AS followup, "
        "  co.name AS company, ct.full_name, ct.role "
        "FROM outbox o LEFT JOIN messages m ON m.id=o.message_id LEFT JOIN contacts ct ON ct.id=m.contact_id "
        "LEFT JOIN companies co ON co.id=ct.company_id "
        "WHERE o.engine_draft_id IS NULL AND o.dry_run=%s AND o.status = ANY(%s) AND o.recipient IS NOT NULL ORDER BY at",
        (dry, list(SENT)))
    events: dict[str, list[dict]] = {}
    for e in db.all("SELECT lower(o.recipient) AS rcpt, e.kind, e.classification, e.details, COALESCE(e.received_at, e.created_at) AS at "
                    "FROM mailbox_events e JOIN outbox o ON o.id=e.outbox_id WHERE o.engine_draft_id IS NULL AND o.dry_run=%s "
                    "AND e.kind IN ('REPLY','OPT_OUT','BOUNCE') ORDER BY at", (dry,)):
        events.setdefault(e["rcpt"], []).append(e)
    by: dict[str, dict] = {}
    for r in rows:
        if r["rcpt"] in known:
            continue
        p = by.setdefault(r["rcpt"], {"key": "r:" + r["rcpt"], "draft_id": None, "opportunity_id": None, "recipient": r["recipient"],
                                      "company": None, "full_name": None, "role": None, "emailed_at": None, "followups": 0,
                                      "last_email_at": None, "li_state": None, "invited_at": None, "li_accepted_at": None,
                                      "li_replied_at": None, "bounced": False, "source": "From a deleted list"})
        if r["message_id"] is not None:
            p["source"] = "Earlier app"
        for f in ("company", "full_name", "role"):
            p[f] = p[f] or r[f]
        if r["followup"]:
            p["followups"] += 1
        elif p["emailed_at"] is None:
            p["emailed_at"] = r["at"]
        p["last_email_at"] = r["at"]
        p["bounced"] = p["bounced"] or r["status"] == "BOUNCED"
    out = []
    for rcpt, p in by.items():
        p["emailed_at"] = p["emailed_at"] or p["last_email_at"]          # only follow-ups recorded: count from the first
        p["company"] = p["company"] or rcpt.rsplit("@", 1)[-1]
        key, summary, at = _best(events.get(rcpt, []), p.pop("bounced"))
        out.append({**p, "reply": key, "reply_label": LABEL.get(key, "Replied"), "tone": TONE.get(key, "waiting"),
                    "summary": summary, "replied_at": at, "first_at": p["emailed_at"]})
    return out


def people(db: Database, *, dry: bool, since: datetime | None = None, li_states: tuple = LI_CONTACTED,
           include_earlier: bool = False, until: datetime | None = None) -> list[dict]:
    """Everyone contacted by email or LinkedIn, with what they got and how they answered, best reply first. D-139:
    `include_earlier` adds the emails tied to no draft of this app (`earlier`), for the Dashboard."""
    rows = db.all(
        "SELECT d.id AS draft_id, d.opportunity_id, d.recipient, co.name AS company, ct.full_name, ct.role, "
        "  (SELECT min(COALESCE(o.accepted_at, o.created_at)) FROM outbox o WHERE o.engine_draft_id=d.id AND o.engine_followup_step IS NULL "
        "     AND o.dry_run=%(dry)s AND o.status = ANY(%(done)s)) AS emailed_at, "
        "  (SELECT count(*) FROM outbox o WHERE o.engine_draft_id=d.id AND o.engine_followup_step IS NOT NULL "
        "     AND o.dry_run=%(dry)s AND o.status = ANY(%(done)s)) AS followups, "
        "  (SELECT max(COALESCE(o.accepted_at, o.created_at)) FROM outbox o WHERE o.engine_draft_id=d.id "
        "     AND o.dry_run=%(dry)s AND o.status = ANY(%(done)s)) AS last_email_at, "
        "  l.state AS li_state, l.invited_at, l.accepted_at AS li_accepted_at, l.replied_at AS li_replied_at "
        "FROM engine_drafts d JOIN engine_companies co ON co.id=d.company_id LEFT JOIN engine_contacts ct ON ct.id=d.contact_id "
        "LEFT JOIN engine_linkedin_outreach l ON l.opportunity_id=d.opportunity_id AND l.contact_id=d.contact_id "
        "WHERE EXISTS (SELECT 1 FROM outbox o WHERE o.engine_draft_id=d.id AND o.dry_run=%(dry)s AND o.status = ANY(%(done)s)) "
        "   OR (NOT %(dry)s AND l.state = ANY(%(li)s))",
        {"dry": dry, "done": list(SENT), "li": list(li_states)})
    events = db.all(
        "SELECT o.engine_draft_id AS draft_id, e.kind, e.classification, e.details, COALESCE(e.received_at, e.created_at) AS at "
        "FROM mailbox_events e JOIN outbox o ON o.id=e.outbox_id WHERE o.engine_draft_id IS NOT NULL AND o.dry_run=%s "
        "AND e.kind IN ('REPLY','OPT_OUT','BOUNCE') ORDER BY at", (dry,))
    bounced = {str(r["engine_draft_id"]) for r in db.all(
        "SELECT DISTINCT engine_draft_id FROM outbox WHERE engine_draft_id IS NOT NULL AND status='BOUNCED' AND dry_run=%s", (dry,))}
    by_draft: dict[str, list[dict]] = {}
    for e in events:
        by_draft.setdefault(str(e["draft_id"]), []).append(e)
    out = []
    for r in rows:
        first = r["emailed_at"] or r["invited_at"]
        if not _in(first, since, until):
            continue
        did = str(r["draft_id"])
        key, summary, at = _best(by_draft.get(did, []), did in bounced, r["li_state"], r["li_replied_at"])
        out.append({**r, "key": did, "source": None, "reply": key, "reply_label": LABEL.get(key, "Replied"), "tone": TONE.get(key, "waiting"),
                    "summary": summary, "replied_at": at, "first_at": first})
    if include_earlier:
        known = {(r["recipient"] or "").lower() for r in rows if r["recipient"]}
        out += [p for p in earlier(db, dry=dry, known=known) if _in(p["first_at"], since, until)]
    out.sort(key=lambda p: (RANK.get(p["reply"], 6), -(p["replied_at"] or p["first_at"] or datetime.min.replace(tzinfo=timezone.utc)).timestamp()))
    return out


def totals(db: Database, ppl: list[dict], *, dry: bool, since: datetime | None = None, until: datetime | None = None) -> dict:
    sent = db.one("SELECT count(*) FILTER (WHERE engine_followup_step IS NULL) AS emails, "
                  "count(*) FILTER (WHERE engine_followup_step IS NOT NULL) AS followups FROM outbox "
                  "WHERE dry_run=%(dry)s AND status = ANY(%(sent)s)" + _between("COALESCE(accepted_at, created_at)", since, until),
                  {"dry": dry, "sent": list(SENT), "since": since, "until": until})   # D-139: whichever app sent it
    emailed = [p for p in ppl if p["emailed_at"]]
    replied = [p for p in ppl if p["reply"] not in (None, "BOUNCE", "OPT_OUT")]
    return {"emails": sent["emails"], "followups": sent["followups"], "people": len(ppl),
            "li_requests": sum(1 for p in ppl if p["invited_at"]), "li_accepted": sum(1 for p in ppl if p["li_accepted_at"]),
            "replies": len(replied), "reply_rate": round(100 * len(replied) / len(ppl)) if ppl else 0,
            "interested": sum(1 for p in ppl if p["reply"] in ("MEETING", "POSITIVE")),
            "meetings": sum(1 for p in ppl if p["reply"] == "MEETING"),
            "bounces": sum(1 for p in emailed if p["reply"] == "BOUNCE"), "opt_outs": sum(1 for p in ppl if p["reply"] == "OPT_OUT")}


def per_day(db: Database, *, dry: bool, tz: str, since: datetime | None = None, until: datetime | None = None) -> list[dict]:
    """D-140: what went out each day (in the sending time zone), newest first: first emails, follow-ups, LinkedIn
    requests, replies and bounces. Only days with something in them. D-145: `until` (exclusive) ends the window."""
    cond = _between("COALESCE(o.accepted_at, o.created_at)", since, until)
    p = {"tz": tz, "dry": dry, "sent": list(SENT), "since": since, "until": until}
    days: dict = {}

    def row(day):
        return days.setdefault(day, {"day": day, "emails": 0, "followups": 0, "linkedin": 0, "replies": 0, "bounced": 0})
    for r in db.all("SELECT (COALESCE(o.accepted_at, o.created_at) AT TIME ZONE %(tz)s)::date AS day, "
                    "count(*) FILTER (WHERE o.engine_followup_step IS NULL) AS emails, "
                    "count(*) FILTER (WHERE o.engine_followup_step IS NOT NULL) AS followups, "
                    "count(*) FILTER (WHERE o.status='BOUNCED') AS bounced "
                    f"FROM outbox o WHERE o.dry_run=%(dry)s AND o.status = ANY(%(sent)s) {cond} GROUP BY 1", p):
        row(r["day"]).update(emails=r["emails"], followups=r["followups"], bounced=r["bounced"])
    for r in db.all("SELECT (COALESCE(e.received_at, e.created_at) AT TIME ZONE %(tz)s)::date AS day, count(*) AS n "
                    "FROM mailbox_events e JOIN outbox o ON o.id=e.outbox_id WHERE e.kind='REPLY' AND o.dry_run=%(dry)s "
                    + _between("COALESCE(e.received_at, e.created_at)", since, until) + " GROUP BY 1", p):
        row(r["day"])["replies"] = r["n"]
    if not dry:
        for r in db.all("SELECT (COALESCE(invited_at, inviting_at) AT TIME ZONE %(tz)s)::date AS day, count(*) AS n "
                        "FROM engine_linkedin_outreach WHERE COALESCE(invited_at, inviting_at) IS NOT NULL "
                        + _between("COALESCE(invited_at, inviting_at)", since, until) + " GROUP BY 1", p):
            row(r["day"])["linkedin"] = r["n"]
    return sorted(days.values(), key=lambda d: d["day"], reverse=True)


def per_mailbox(db: Database, ppl: list[dict], *, dry: bool, since: datetime | None = None,
                until: datetime | None = None) -> list[dict]:
    """D-123: for each mailbox sent from, in the period: first emails, follow-ups, people who replied by email,
    bounces and opt-outs. Replies, bounces and opt-outs count people (each once), against the mailbox the email or
    follow-up they answered went from; people are those the dashboard lists for the period."""
    sent = {str(r["mailbox_id"]): r for r in db.all(
        "SELECT o.mailbox_id, count(*) FILTER (WHERE o.engine_followup_step IS NULL) AS emails, "
        "count(*) FILTER (WHERE o.engine_followup_step IS NOT NULL) AS followups, "
        "count(*) FILTER (WHERE o.manual) AS by_hand FROM outbox o "
        "WHERE o.dry_run=%(dry)s AND o.status = ANY(%(sent)s)" + _between("COALESCE(o.accepted_at, o.created_at)", since, until)
        + " GROUP BY o.mailbox_id", {"dry": dry, "sent": list(SENT), "since": since, "until": until})}   # D-139: whichever app sent it
    keys = [p.get("key") or str(p["draft_id"]) for p in ppl if p.get("emailed_at")]
    who = "COALESCE(o.engine_draft_id::text, 'r:' || lower(o.recipient))"      # a person, as `people` keys them
    answered: dict[str, dict[str, set]] = {}
    for r in db.all(f"SELECT o.mailbox_id, {who} AS k, e.kind FROM mailbox_events e JOIN outbox o ON o.id=e.outbox_id "
                    f"WHERE o.dry_run=%s AND e.kind IN ('REPLY','OPT_OUT','BOUNCE') AND {who} = ANY(%s)", (dry, keys)) + db.all(
                    f"SELECT o.mailbox_id, {who} AS k, 'BOUNCE' AS kind FROM outbox o WHERE o.status='BOUNCED' "
                    f"AND o.dry_run=%s AND {who} = ANY(%s)", (dry, keys)):
        answered.setdefault(str(r["mailbox_id"]), {}).setdefault(r["kind"], set()).add(r["k"])
    out = []
    for m in db.all("SELECT id, address, display_name, status FROM mailboxes ORDER BY address"):
        mid = str(m["id"])
        s, a = sent.get(mid) or {}, answered.get(mid, {})
        emails = int(s.get("emails") or 0)
        if not emails and not s.get("followups") and m["status"] != "ACTIVE":
            continue                      # a mailbox not in use and never sent from in the period
        replies = len(a.get("REPLY", set()))
        out.append({"address": m["address"], "name": m["display_name"], "status": m["status"], "emails": emails,
                    "followups": int(s.get("followups") or 0), "by_hand": int(s.get("by_hand") or 0), "replies": replies,
                    "reply_rate": round(100 * replies / emails) if emails else 0,
                    "bounces": len(a.get("BOUNCE", set())), "opt_outs": len(a.get("OPT_OUT", set()))})
    out.sort(key=lambda r: (-r["emails"], r["address"]))
    return out


def unsent(db: Database) -> list[dict]:
    """D-117: every draft whose email has not gone, whatever LinkedIn did: newest list first, then the list's order.
    `sendable` when it has an address and passes its checks; otherwise `why` says what is missing."""
    rows = db.all(
        "SELECT d.id AS draft_id, d.opportunity_id, d.recipient, d.subject, d.status, d.problems, d.content_hash, "
        "  co.name AS company, ct.full_name, ct.role, l.state AS li_state, cc.moved_at, k.name AS list_name "
        "FROM engine_drafts d JOIN engine_companies co ON co.id=d.company_id "
        "JOIN engine_research_campaigns k ON k.id=d.campaign_id "
        "LEFT JOIN engine_campaign_companies cc ON cc.campaign_id=d.campaign_id AND cc.company_id=d.company_id "
        "LEFT JOIN engine_contacts ct ON ct.id=d.contact_id "
        "LEFT JOIN engine_linkedin_outreach l ON l.opportunity_id=d.opportunity_id AND l.contact_id=d.contact_id "
        "LEFT JOIN engine_company_notes n ON n.campaign_id=d.campaign_id AND n.company_id=d.company_id "
        "WHERE d.status IN ('ready','approved','blocked') AND d.email_rejected_reason IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.engine_draft_id=d.id AND o.engine_followup_step IS NULL "
        "  AND NOT o.dry_run AND o.status IN ('RESERVED','SENDING','ACCEPTED','UNCERTAIN','SENT')) "
        "ORDER BY k.created_at DESC, n.position NULLS LAST, co.name")
    out = []
    for r in rows:
        why = None
        if not r["recipient"]:
            why = "No address yet"
        elif r["status"] == "blocked":
            why = "Fails a check: " + "; ".join(r["problems"] or [])[:120]
        out.append({**r, "sendable": why is None, "why": why})
    return out


DASH_LI = {"queued": "Checking", "adding": "Checking", "failed": "Check failed", "email_only": "Not active", "planned": "Not sent",
           "inviting": "Request going", "invited": "Request sent", "accepted": "Accepted", "messaged": "Messaged",
           "replied": "Replied", "emailing": "No answer", "emailed": "No answer", "no_address": "No answer", "withdrawn": "Stopped"}
LI_LABEL = {"inviting": "Request going", "invited": "Request sent", "accepted": "Accepted", "messaged": "Messaged", "replied": "Replied",
            "emailing": "No answer", "emailed": "No answer", "no_address": "No answer", "withdrawn": "Stopped"}


def sent_lists(db: Database, *, dry: bool) -> dict[str, list[dict]]:
    """D-132: the Sent page. `linkedin`: everyone sent a LinkedIn request, with where their email stands; one whose email
    has not gone and can go is `sendable` (its content hash is what the page's Send approves). `email`: everyone emailed.
    Newest first."""
    from dentrebair.engine.board import SENT_LI as li_sent     # D-133: one test of "sent", shared with Ranked opportunities
    ppl = people(db, dry=dry, li_states=li_sent)
    waiting = {str(u["draft_id"]): u for u in unsent(db)}
    old = datetime.min.replace(tzinfo=timezone.utc)
    linkedin = []
    for p in ppl:
        if p["li_state"] not in li_sent:
            continue
        u = waiting.get(str(p["draft_id"]))
        email_why = None if p["emailed_at"] else (u["why"] if u else "No email to send (rejected or not drafted)")
        linkedin.append({**p, "li_label": LI_LABEL.get(p["li_state"], ""), "sendable": bool(u and u["sendable"]) and not p["emailed_at"],
                         "content_hash": u["content_hash"] if u else None, "email_why": email_why})
    linkedin.sort(key=lambda p: p["invited_at"] or old, reverse=True)
    email = sorted((p for p in ppl if p["emailed_at"]), key=lambda p: p["emailed_at"], reverse=True)
    return {"linkedin": linkedin, "email": email}

