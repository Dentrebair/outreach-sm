"""D-112: email follow-ups, up to four, written by the AI from the operator's prompts and sent on the operator's Send.

Settings (Mailboxes & controls): each follow-up has a day (2 to 7 days after the previous email, or Off) and its own
prompt; one shared "rules for every follow-up" prompt can be added to any of them. Conditions are written in the prompts
themselves: the AI is given the facts they can refer to (follow-up number, LinkedIn status, the first email, the sheet's
pain points, industry, country, earlier follow-ups).

Five minutes before a follow-up is due, a `followup_text` task writes it (the model tier is the outreach drafts' one). It
waits on the Follow-ups page; the operator's Send (or Send all) approves the text on screen and sends it as a reply in
the first email's thread, from the same mailbox. Emails sent before the sequence was turned on get follow-up 1 at once.
D-124: Send now (one person) or Send all now asks the AI to write the next follow-up at once instead of on its day; the
operator's click approves it, and the worker sends it as soon as it is written (`send_flagged`), with the same checks.

Nothing more goes to a person who replied (by email or on LinkedIn), bounced, opted out or is suppressed, or whose
opportunity is closed. The daily limits, the emergency stop and live sending apply as to any email."""
from __future__ import annotations

import calendar as month_grid
import datetime as dt
import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from pydantic import Field

from dentrebair.agents.llm import LLMGateway
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.engine import llm as engine_llm
from dentrebair.engine.base import StrictModel
from dentrebair.engine.budget import EngineBudget
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.enums import Stage, TaskStatus, TerminationReason
from dentrebair.engine.states import audit
from dentrebair.engine.tasks import Handler, StopTask, TaskContext, TaskSpec, enqueue, repeat_key
from dentrebair.execution.mailboxes import sending_day
from dentrebair.execution.suppression import is_suppressed
from dentrebair.orchestrator.tools import ToolTimeout
from dentrebair.persistence.db import Database, J

KEY = "email_followups"
KIND = "followup_text"
WORKER = "engine_followup"
STEPS = 4
DAY_CHOICES = (2, 3, 4, 5, 6, 7)
DEFAULT_DAYS = (3, 4, 5, 7)
MAX_WORDS = 90
MAX_PROMPT = 2000
WRITE_AHEAD = timedelta(minutes=5)      # written just before it's due, so it uses the latest facts
DEFAULT_SHARED = ("Reply in the same thread, as a short plain-text note. Greet them by first name. Do not repeat the "
                  "first email: add one new, useful point. No pressure, no invented numbers. End with one easy question.")
DEFAULT_PROMPTS = (
    "A gentle nudge. Recall the one idea from the first email in a single sentence and ask whether it is worth a short "
    "look. If they accepted the LinkedIn request, say you are connected there too.",
    "Offer something useful: a short example of how the automation would work in their business, built on the pain "
    "points from the sheet. Ask whether you should send it.",
    "Ask whether someone else at the company is better placed to look at this, and who.",
    "Close the loop politely: say you will not follow up again and that they can reply any time.",
)
DONE = ("ACCEPTED", "DRY_RUN_RECORDED")
OPEN = ("RESERVED", "SENDING", "UNCERTAIN")
STOP_EVENTS = ("REPLY", "OPT_OUT", "BOUNCE")
LINKEDIN_SAID = {"planned": "not sent yet", "inviting": "request being sent", "invited": "request sent, not accepted yet",
                 "accepted": "request accepted", "messaged": "accepted; first LinkedIn message sent, no reply",
                 "replied": "replied on LinkedIn", "emailing": "no answer on LinkedIn", "emailed": "no answer on LinkedIn",
                 "no_address": "no answer on LinkedIn", "withdrawn": "LinkedIn stopped"}


class FollowupError(Exception):
    pass


@dataclass
class Step:
    days: int | None          # None: off (and every later step is off too)
    prompt: str
    shared: bool = True       # add the rules for every follow-up


# ---------------------------------------------------------------- settings
def settings(db: Database) -> dict:
    row = db.one("SELECT value FROM system_controls WHERE key=%s", (KEY,))
    v = (row["value"] if row else None) or {}
    saved = bool(v.get("saved_at"))
    raw = v.get("steps") or []
    steps = []
    for i in range(STEPS):
        r = raw[i] if i < len(raw) else {}
        steps.append(Step(r.get("days"), r.get("prompt") or "", r.get("shared", True)) if saved else Step(DEFAULT_DAYS[i], DEFAULT_PROMPTS[i]))
    for i in range(1, STEPS):                       # a gap ends the sequence
        if steps[i - 1].days is None:
            steps[i].days = None
    saved_at = datetime.fromisoformat(v["saved_at"]) if saved else None
    started_at = datetime.fromisoformat(v["started_at"]) if v.get("started_at") else saved_at
    return {"steps": steps, "shared": v.get("shared") if saved else DEFAULT_SHARED, "saved_at": saved_at,
            "saved_by": v.get("saved_by"), "started_at": started_at, "active": saved and steps[0].days is not None}


def save(db: Database, days: list[int | None], prompts: list[str], shared_on: list[bool], shared: str, *, actor: str) -> dict:
    """The days and prompts. A step after an Off step is off."""
    steps, off = [], False
    for i in range(STEPS):
        d = None if off else days[i]
        if d is not None and d not in DAY_CHOICES:
            raise FollowupError(f"follow-up {i + 1}: pick a day from 2 to 7, or Off")
        p = (prompts[i] or "").strip()
        if d is not None and not p and not (shared_on[i] and shared.strip()):
            raise FollowupError(f"follow-up {i + 1}: write its prompt")
        if len(p) > MAX_PROMPT:
            raise FollowupError(f"follow-up {i + 1}: keep the prompt under {MAX_PROMPT} characters")
        off = off or d is None
        steps.append({"days": d, "prompt": p, "shared": bool(shared_on[i])})
    if len(shared) > MAX_PROMPT:
        raise FollowupError(f"keep the rules for every follow-up under {MAX_PROMPT} characters")
    now, before = datetime.now(timezone.utc), settings(db)
    started = before["started_at"] if before["active"] and steps[0]["days"] is not None else now    # re-saving keeps the start
    value = {"steps": steps, "shared": shared.strip(), "saved_at": now.isoformat(), "saved_by": actor,
             "started_at": started.isoformat()}
    with db.tx() as c:
        c.execute("INSERT INTO system_controls(key, value, updated_by) VALUES (%s,%s,%s) ON CONFLICT (key) DO UPDATE "
                  "SET value=EXCLUDED.value, updated_by=EXCLUDED.updated_by, updated_at=now()", (KEY, J(value), actor))
        audit(c, actor, "engine:followups_saved", "system_control", KEY, {"days": [s["days"] for s in steps]})
    return value


def instructions(conf: dict, step: int) -> str:
    st = conf["steps"][step - 1]
    parts = ([f"Rules for every follow-up: {conf['shared']}"] if st.shared and conf["shared"] else []) + \
            ([f"This follow-up: {st.prompt}"] if st.prompt else [])
    return "\n".join(parts)


def first_name(full_name: str | None) -> str:
    parts = (full_name or "").replace(",", " ").split()
    return parts[0] if parts else "there"


# ---------------------------------------------------------------- where each sent email stands
def _sends(db: Database, draft_id: str, dry: bool) -> list[dict]:
    return db.all("SELECT id, status, engine_followup_step AS step, mailbox_id, provider_sent_uid, manual, created_at, accepted_at "
                  "FROM outbox WHERE engine_draft_id=%s AND dry_run=%s ORDER BY created_at", (draft_id, dry))


def stop_reason(db: Database, draft: dict) -> str | None:
    """Why no more follow-ups go to this person, or None."""
    ev = db.one("SELECT e.kind FROM mailbox_events e JOIN outbox o ON o.id=e.outbox_id WHERE o.engine_draft_id=%s "
                "AND e.kind = ANY(%s) ORDER BY e.created_at LIMIT 1", (draft["id"], list(STOP_EVENTS)))
    if ev:
        return {"REPLY": "they replied", "OPT_OUT": "they opted out", "BOUNCE": "the email bounced"}[ev["kind"]]
    if db.one("SELECT 1 AS x FROM outbox WHERE engine_draft_id=%s AND status='BOUNCED'", (draft["id"],)):
        return "the email bounced"
    if draft.get("recipient") and is_suppressed(db, email=draft["recipient"]):
        return "the address is on the suppression list"
    if db.one("SELECT 1 AS x FROM engine_linkedin_outreach WHERE opportunity_id=%s AND state='replied'", (draft["opportunity_id"],)):
        return "they replied on LinkedIn"
    opp = db.one("SELECT state FROM engine_opportunities WHERE id=%s", (draft["opportunity_id"],))
    if opp and opp["state"] != "sent":
        return f"the opportunity is {opp['state']}"
    return None


def plan(db: Database, draft: dict, conf: dict, dry: bool, *, manual: bool = False) -> dict:
    """{'first', 'sent': [(step, at)], 'next', 'due', 'scheduled', 'stopped', 'waiting'}. `manual` (D-130, the operator's
    Send now): the next follow-up is offered whether or not automatic follow-ups are on and whatever its day; `scheduled`
    says whether the automatic sequence would send it by itself."""
    sends = _sends(db, str(draft["id"]), dry)
    first = next((s for s in sends if s["step"] is None and s["status"] in DONE), None)
    out: dict[str, Any] = {"first": first, "sent": [], "next": None, "due": None, "scheduled": False, "stopped": None,
                           "waiting": None}
    if first is None:
        return out
    done = [s for s in sends if s["step"] is not None and s["status"] in DONE]
    out["sent"] = [(s["step"], s["accepted_at"] or s["created_at"]) for s in done]
    if any(s["status"] in OPEN for s in sends):
        out["waiting"] = "an earlier send is not confirmed yet"
    out["stopped"] = stop_reason(db, draft)
    if out["stopped"] or not (conf["active"] or manual):
        return out
    k = max((s["step"] for s in done), default=0) + 1
    if k > STEPS:
        return out
    days = conf["steps"][k - 1].days
    if not conf["active"] or days is None:          # only the operator's Send now sends it
        if manual:
            out.update(next=k, due=datetime.now(timezone.utc))
        return out
    last = max([first["accepted_at"] or first["created_at"]] + [at for _, at in out["sent"]])
    due = last + timedelta(days=days)
    if k == 1 and conf["started_at"] and last < conf["started_at"]:   # sent before the sequence was on: due now
        due = min(due, conf["started_at"])
    out.update(next=k, due=due, scheduled=True)
    return out


def _sent_drafts(db: Database, dry: bool) -> list[dict]:
    return db.all("SELECT d.*, ct.full_name, ct.role FROM engine_drafts d LEFT JOIN engine_contacts ct ON ct.id=d.contact_id "
                  "WHERE d.status='sent' AND d.recipient IS NOT NULL AND EXISTS (SELECT 1 FROM outbox o WHERE "
                  "o.engine_draft_id=d.id AND o.dry_run=%s AND o.engine_followup_step IS NULL AND o.status = ANY(%s)) "
                  "ORDER BY d.sent_at", (dry, list(DONE)))


# ---------------------------------------------------------------- writing (a day ahead)
def queue_due(db: Database, sender, now: datetime | None = None) -> dict:
    """Queue the writing of every follow-up due within five minutes; mark written ones of stopped people as skipped."""
    now = now or datetime.now(timezone.utc)
    conf = settings(db)
    stats = {"queued": 0, "skipped": 0}
    if not conf["active"]:
        return {**stats, "off": True}
    dry = sender.is_dry_run()
    for d in _sent_drafts(db, dry):
        p = plan(db, d, conf, dry)
        if p["stopped"]:
            stats["skipped"] += db.run("UPDATE engine_followups SET status='skipped', error=%s, updated_at=now() WHERE draft_id=%s "
                                       "AND status IN ('writing','ready','failed')", (p["stopped"], d["id"])) or 0
            continue
        if p["next"] is None or p["due"] - WRITE_AHEAD > now:
            continue
        if db.one("SELECT 1 AS x FROM engine_followups WHERE draft_id=%s AND step=%s", (d["id"], p["next"])):
            continue
        queue_text(db, d, p["next"], p["due"])
        stats["queued"] += 1
    return stats


def queue_text(db: Database, draft: dict, step: int, due: datetime, *, again: bool = False, actor: str = "engine:followups") -> str:
    with db.tx() as c:
        c.execute("INSERT INTO engine_followups(draft_id, step, due_at, status) VALUES (%s,%s,%s,'writing') "
                  "ON CONFLICT (draft_id, step) DO UPDATE SET status='writing', error=NULL, updated_at=now()",
                  (draft["id"], step, due))
    key = f"{KIND}:{draft['id']}:{step}"
    if again:
        key = repeat_key(db, key)
    tid, _ = enqueue(db, TaskSpec(campaign_id=str(draft["campaign_id"]), company_id=str(draft["company_id"]), stage=Stage.BUYER,
                                  kind=KIND, objective=f"Write email follow-up {step} for human review", idempotency_key=key,
                                  scope={"draft_id": str(draft["id"]), "step": step}))
    with db.tx() as c:
        audit(c, actor, "engine:followup_requested", "engine_draft", str(draft["id"]), {"step": step, "again": again})
    return tid


class FollowupText(StrictModel):
    draft_id: str = Field(max_length=64)
    body: str = Field(min_length=10, max_length=1500)
    subject: str | None = Field(default=None, max_length=120)     # only when it goes as a new email (no thread)


def threaded(first: dict | None, dry: bool) -> bool:
    """A follow-up goes inside the first email's thread only when the app knows where that email sits in Sent."""
    return bool(first and first.get("provider_sent_uid")) and not dry


def subject_problems(subject: str) -> list[str]:
    s = (subject or "").strip()
    if not s:
        return ["the subject is empty"]
    found = []
    if len(s) > 100:
        found.append("keep the subject under 100 characters")
    if "{" in s or "}" in s or re.search(r"https?://|www\.", s, re.I):
        found.append("no links or fill-ins in the subject")
    return found


def text_problems(body: str, facts: str) -> list[str]:
    """What blocks a follow-up text, the AI's or the operator's edit."""
    found, b = [], (body or "").strip()
    if not b:
        return ["the text is empty"]
    if len(b.split()) > MAX_WORDS:
        found.append(f"{len(b.split())} words; keep it to {MAX_WORDS}")
    if "{" in b or "}" in b:
        found.append("it contains { or }: a fill-in was left in")
    if re.search(r"https?://|www\.", b, re.I):
        found.append("no links in a follow-up")
    for n in set(re.findall(r"\d[\d,.%]*", b)):
        if n.rstrip(".,") not in facts:
            found.append(f"the number {n.rstrip('.,')} is not in the first email or the sheet")
    return found


def facts_for(db: Database, draft: dict, step: int, conf: dict) -> str:
    co = db.one("SELECT name, country, industry FROM engine_companies WHERE id=%s", (draft["company_id"],)) or {}
    li = db.one("SELECT state FROM engine_linkedin_outreach WHERE opportunity_id=%s", (draft["opportunity_id"],))
    notes = db.all("SELECT kind, text, quote FROM engine_pain_points WHERE campaign_id=%s AND company_id=%s ORDER BY seq LIMIT 8",
                   (draft["campaign_id"], draft["company_id"]))
    earlier = db.all("SELECT step, body FROM engine_followups WHERE draft_id=%s AND step < %s AND status='sent' ORDER BY step",
                     (draft["id"], step))
    total = sum(1 for s in conf["steps"] if s.days is not None)
    lines = [f"draft_id: {draft['id']}", f"Follow-up number: {step} of {total}",
             f"Person: {draft.get('full_name') or 'unknown'} ({draft.get('role') or 'role unknown'}); first name: {first_name(draft.get('full_name'))}",
             f"Company: {(co.get('name') or '').split('|')[0].strip()}; industry: {co.get('industry') or 'unknown'}; country: {co.get('country') or 'unknown'}",
             f"LinkedIn: {LINKEDIN_SAID.get(li['state'], li['state']) if li else 'not contacted on LinkedIn'}",
             f"First email, subject: {draft['subject']}", f"First email, body: {draft['body']}"]
    lines += [f"From the sheet ({n['kind'].replace('_', ' ')}): {n['text']}" + (f" | quote: {n['quote']}" if n.get("quote") else "")
              for n in notes]
    lines += [f"Follow-up {e['step']} already sent: {e['body']}" for e in earlier]
    return "\n".join(lines)


@dataclass
class FollowupDeps:
    llm: LLMGateway | None
    budget: EngineBudget
    cfg: EngineConfig
    today: Callable[[], dt.date] = dt.date.today


def make_handlers(deps: FollowupDeps) -> dict[str, Handler]:
    def write(ctx: TaskContext) -> dict[str, Any]:
        did, step = ctx.task["scope"]["draft_id"], int(ctx.task["scope"]["step"])
        draft = ctx.db.one("SELECT d.*, ct.full_name, ct.role FROM engine_drafts d LEFT JOIN engine_contacts ct ON ct.id=d.contact_id "
                           "WHERE d.id=%s", (did,))
        row = ctx.db.one("SELECT * FROM engine_followups WHERE draft_id=%s AND step=%s", (did, step))
        if draft is None or row is None or row["status"] in ("sent", "skipped"):
            raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, "the follow-up is no longer needed")
        why = stop_reason(ctx.db, draft)
        if why:
            ctx.db.run("UPDATE engine_followups SET status='skipped', error=%s, updated_at=now() WHERE id=%s", (why, row["id"]))
            raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, why)
        if deps.llm is None:
            ctx.db.run("UPDATE engine_followups SET status='failed', error=%s, updated_at=now() WHERE id=%s",
                       ("no OpenRouter key is set (OPENROUTER_API_KEY)", row["id"]))
            raise StopTask(TaskStatus.FAILED, TerminationReason.PROVIDER_UNAVAILABLE, "no model gateway configured")
        conf = settings(ctx.db)
        facts = facts_for(ctx.db, draft, step, conf)
        first = next((s for s in _sends(ctx.db, did, False) if s["step"] is None and s["status"] in DONE), None)
        in_thread = threaded(first, False)
        how = ("Thread: it goes inside the first email's thread. Leave subject empty." if in_thread else
               "Thread: none. It goes as a new email, so also write a short subject (no 'Re:', no link).")
        payload = "\n".join([f"Operator's instructions:\n{instructions(conf, step)}", f"Word limit: {MAX_WORDS}", how, "Facts:", facts])

        def semantic(out: FollowupText) -> list[str]:
            found = ([] if out.draft_id == did else [f"draft_id must be {did}"]) + text_problems(out.body, payload)
            if not in_thread and out.subject:
                found += subject_problems(out.subject)
            return found

        prompt = load_file_prompt(WORKER)
        try:
            res = engine_llm.structured(deps.llm, deps.budget, ctx.spend, worker=WORKER, instructions=prompt.text, sources=[],
                                        payload=payload, output_model=FollowupText, tier=deps.cfg.outreach.model_tier,
                                        max_tokens=deps.cfg.outreach.max_tokens, prompt_version=prompt.version, semantic=semantic)
        except Exception as exc:
            ctx.db.run("UPDATE engine_followups SET status='failed', error=%s, updated_at=now() WHERE id=%s", (str(exc)[:500], row["id"]))
            raise
        body = res.output.body.strip()
        re_subject = draft["subject"] if draft["subject"].lower().startswith("re:") else f"Re: {draft['subject']}"
        subject, ai_subject = (None, None) if in_thread else (re_subject, (res.output.subject or "").strip() or None)
        with ctx.db.tx() as c:
            c.execute("UPDATE engine_followups SET body=%s, subject=%s, ai_subject=%s, status='ready', model=%s, facts=%s, error=NULL, "
                      "updated_at=now() WHERE id=%s AND status='writing'", (body, subject, ai_subject, res.model, payload, row["id"]))
            audit(c, "engine:followups", "engine:followup_written", "engine_draft", did,
                  {"step": step, "words": len(body.split()), "model": res.model, "prompt_version": res.prompt_version})
        return {"draft_id": did, "step": step, "words": len(body.split())}

    return {KIND: write}


# ---------------------------------------------------------------- sending (the operator's Send)
def body_hash(body: str) -> str:
    return hashlib.sha256((body or "").strip().encode()).hexdigest()[:16]


def ready(db: Database) -> list[dict]:
    """Follow-ups for the Follow-ups page: written, being written or failed, oldest due first."""
    return db.all("SELECT f.*, f.subject AS own_subject, d.subject AS draft_subject, d.recipient, d.opportunity_id, co.name AS company, "
                  "ct.full_name, ct.role "
                  "FROM engine_followups f JOIN engine_drafts d ON d.id=f.draft_id JOIN engine_companies co ON co.id=d.company_id "
                  "LEFT JOIN engine_contacts ct ON ct.id=d.contact_id WHERE f.status IN ('writing','ready','failed') "
                  "ORDER BY f.due_at, co.name")


def send(db: Database, sender, followup_id: str, *, body: str, seen: str, actor: str, subject: str | None = None) -> str:
    """Send one follow-up: `body` is the text on the operator's screen (their edit, if any); `seen` the hash of the
    stored text when the page was opened, so a text rewritten meanwhile is never sent unseen. Returns a message."""
    row = db.one("SELECT * FROM engine_followups WHERE id=%s", (followup_id,))
    if row is None:
        raise FollowupError("that follow-up no longer exists")
    if row["status"] == "sent":
        raise FollowupError("already sent")
    if row["status"] != "ready":
        raise FollowupError("it is not written yet")
    if seen != body_hash(row["body"]):
        raise FollowupError("the text changed since you opened the page; reload")
    draft = db.one("SELECT d.*, ct.full_name FROM engine_drafts d LEFT JOIN engine_contacts ct ON ct.id=d.contact_id WHERE d.id=%s",
                   (row["draft_id"],))
    why = stop_reason(db, draft)
    if why:
        db.run("UPDATE engine_followups SET status='skipped', error=%s, updated_at=now() WHERE id=%s", (why, followup_id))
        raise FollowupError(f"not sent: {why}")
    body = (body or "").strip()
    subject = (subject if subject is not None else row.get("subject") or "").strip() or None
    found = text_problems(body, (row.get("facts") or "") + "\n" + (row["body"] or "")) + (subject_problems(subject) if subject else [])
    if found:
        raise FollowupError("; ".join(found))
    dry = sender.is_dry_run()
    p = plan(db, draft, settings(db), dry)
    if p["first"] is None:
        raise FollowupError("the first email has no confirmed send")
    if p["waiting"]:
        raise FollowupError(p["waiting"])
    done = {s for s, _ in p["sent"]}
    if row["step"] in done:
        raise FollowupError("already sent")
    if row["step"] - 1 not in done | {0}:
        raise FollowupError(f"follow-up {row['step'] - 1} has not gone yet")
    if sender.rt.repo.emergency_stopped():
        raise FollowupError("the emergency stop is on")
    if body != (row["body"] or "").strip() or subject != row.get("subject"):
        db.run("UPDATE engine_followups SET body=%s, subject=COALESCE(%s, subject), edited=true, updated_at=now() WHERE id=%s",
               (body, subject, followup_id))
    result = _dispatch(db, sender, draft, row["step"], body, p["first"], dry, actor, subject)
    if result in ("ACCEPTED", "DRY_RUN_RECORDED", "UNCERTAIN"):
        db.run("UPDATE engine_followups SET status='sent', approved_by=%s, approved_at=now(), updated_at=now() WHERE id=%s",
               (actor, followup_id))
    return {"ACCEPTED": "sent", "DRY_RUN_RECORDED": "recorded as a dry run (live sending is off)",
            "UNCERTAIN": "handed over; checking the Sent folder", "LIMIT": "not sent: today's email limit is reached",
            "FAILED": "not sent: the mail server refused it"}.get(result, result.lower())


def _dispatch(db: Database, sender, draft: dict, step: int, text: str, first: dict, dry: bool, actor: str,
              own_subject: str | None = None) -> str:
    mailbox = db.one("SELECT * FROM mailboxes WHERE id=%s", (first["mailbox_id"],))
    if mailbox is None or mailbox["status"] != "ACTIVE" or not mailbox["authorised"]:
        raise FollowupError("the mailbox the first email went from is not active")
    if not dry:
        ok, why = sender.live_permitted()
        if not ok:
            raise FollowupError(why)
    subject = draft["subject"] if draft["subject"].lower().startswith("re:") else f"Re: {draft['subject']}"
    if own_subject and not threaded(first, dry):              # D-114: a new email, not a reply in the thread
        subject = own_subject
    payload, h = sender.compose({**draft, "body": text, "subject": subject, "include_image": False, "image_sha256": None}, mailbox)
    if threaded(first, dry):
        payload["in_reply_to"] = {"uid": int(first["provider_sent_uid"]), "folder": "INBOX.Sent"}
    key = hashlib.sha256(f"{'dry' if dry else 'live'}:engine-followup:{draft['id']}:{step}".encode()).hexdigest()
    day = sending_day(sender.rt.settings.sending_timezone)
    mb_lim, gl_lim, cp_lim = sender.limits(mailbox)
    with db.tx() as c:
        c.execute("SELECT pg_advisory_xact_lock(hashtext('send-counters'))")
        c.execute("SELECT id FROM mailboxes WHERE id=%s FOR UPDATE", (mailbox["id"],))
        mb_used, gl_used, cp_used = sender._usage(c, mailbox["id"], draft["campaign_id"], day, dry)
        if not (mb_used < mb_lim and gl_used < gl_lim and cp_used < cp_lim):
            return "LIMIT"
        prior = c.execute("SELECT id, status FROM outbox WHERE idempotency_key=%s FOR UPDATE", (key,)).fetchone()
        if prior and prior["status"] != "FAILED":
            raise FollowupError(f"already {prior['status'].lower().replace('_', ' ')}")
        if prior:
            c.execute("DELETE FROM outbox WHERE id=%s", (prior["id"],))
        outbox_id = str(c.execute(
            "INSERT INTO outbox(engine_draft_id, engine_followup_step, idempotency_key, content_hash, mailbox_id, recipient, dry_run, "
            "counter_day, status, attempts, last_attempt_at, payload) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'SENDING',1,now(),%s) RETURNING id",
            (draft["id"], step, key, h, mailbox["id"], draft["recipient"], dry, day, J(payload))).fetchone()["id"])
        c.execute("INSERT INTO mailbox_daily_counters(mailbox_id, day, dry_run, sent_count) VALUES (%s,%s,%s,1) "
                  "ON CONFLICT (mailbox_id, day, dry_run) DO UPDATE SET sent_count=mailbox_daily_counters.sent_count+1",
                  (mailbox["id"], day, dry))
    if dry:
        status, detail = "DRY_RUN_RECORDED", "dry run: recorded, not sent"
    else:
        try:
            res = sender.tools.invoke("mail.send", {"mailbox_ref": mailbox["provider_ref"],
                                                    "payload": sender._with_logo(payload, str(draft["id"]))})
            status = {"ACCEPTED": "ACCEPTED", "FAILED": "FAILED"}.get(str(res.status), "UNCERTAIN")
            detail = (("retryable: " if res.retryable else "permanent: ") if status == "FAILED" else "") + (res.detail or "")
        except ToolTimeout as exc:
            status, detail = "UNCERTAIN", f"timeout: {exc}"
        except Exception as exc:                       # failure after dispatch began: it may have gone out
            status, detail = "UNCERTAIN", f"error during send: {exc}"
    from dentrebair.engine.sending import release
    with db.tx() as c:
        if status == "ACCEPTED":
            c.execute("UPDATE outbox SET status='ACCEPTED', accepted_at=now(), last_error=NULL, updated_at=now() WHERE id=%s", (outbox_id,))
        elif status == "DRY_RUN_RECORDED":
            c.execute("UPDATE outbox SET status='DRY_RUN_RECORDED', updated_at=now() WHERE id=%s", (outbox_id,))
        else:
            c.execute("UPDATE outbox SET status=%s, last_error=%s, updated_at=now() WHERE id=%s", (status, detail[:900], outbox_id))
            if status == "FAILED":
                release(c, {"mailbox_id": mailbox["id"], "counter_day": day, "dry_run": dry})
        audit(c, actor, f"engine:followup_{status.lower()}", "engine_draft", str(draft["id"]),
              {"step": step, "outbox_id": outbox_id, "detail": (detail or "")[:300]})
    return status


# ---------------------------------------------------------------- Send now (D-124)
def overview(db: Database, sender, *, manual: bool = True) -> tuple[list[dict], list[dict]]:
    """(upcoming, held). Upcoming: the next follow-up of everyone it would go to, not written yet (whom, which one, when
    due). Held (D-126): everyone emailed who gets no follow-up from here, with the reason, so the page never goes quiet
    without saying why. People with a follow-up being written, written or failed are on the page already. `manual`
    (D-130): what Send now can send, whether or not automatic follow-ups are on."""
    conf = settings(db)
    if not (conf["active"] or manual):
        return [], []
    dry = sender.is_dry_run()
    up, held = [], []
    for d in _sent_drafts(db, dry):
        p = plan(db, d, conf, dry, manual=manual)
        who = {"draft_id": str(d["id"]), "opportunity_id": str(d["opportunity_id"]), "full_name": d["full_name"],
               "role": d["role"], "recipient": d["recipient"], "company_id": d["company_id"]}
        if p["stopped"] or p["waiting"]:
            held.append({**who, "reason": p["stopped"] or p["waiting"]})
            continue
        if p["next"] is None:
            k = len(p["sent"])
            held.append({**who, "reason": "all 4 follow-ups sent" if k >= STEPS else
                         ("no follow-up is set" if k == 0 else f"the sequence ends after follow-up {k}")})
            continue
        row = db.one("SELECT status FROM engine_followups WHERE draft_id=%s AND step=%s", (d["id"], p["next"]))
        if row is None:
            up.append({**who, "step": p["next"], "due_at": p["due"], "scheduled": p["scheduled"]})
        elif row["status"] not in ("writing", "ready", "failed"):
            held.append({**who, "reason": f"follow-up {p['next']} was {row['status'].replace('_', ' ')}"})
    names = {str(r["id"]): r["name"] for r in db.all("SELECT id, name FROM engine_companies WHERE id = ANY(%s::uuid[])",
                                                      (list({str(u["company_id"]) for u in up + held}),))} if up or held else {}
    for u in up + held:
        u["company"] = names.get(str(u["company_id"]), "")
    up.sort(key=lambda u: (u["due_at"], u["company"]))
    held.sort(key=lambda u: (u["reason"], u["company"]))
    return up, held


def upcoming(db: Database, sender, now: datetime | None = None) -> list[dict]:
    """The next follow-up of everyone Send now can send it to, not written yet: whom, which one, when it is due."""
    return overview(db, sender)[0]


def history(db: Database, dry: bool, limit: int = 200) -> list[dict]:
    """D-140: the follow-ups that went, newest first: whom, which number, when (its accepted time, else when queued)."""
    return db.all("SELECT o.engine_draft_id AS draft_id, o.engine_followup_step AS step, o.status, o.recipient, "
                  "COALESCE(o.accepted_at, o.created_at) AS sent_at, d.opportunity_id, co.name AS company, ct.full_name, ct.role "
                  "FROM outbox o JOIN engine_drafts d ON d.id=o.engine_draft_id JOIN engine_companies co ON co.id=d.company_id "
                  "LEFT JOIN engine_contacts ct ON ct.id=d.contact_id WHERE o.engine_followup_step IS NOT NULL AND o.dry_run=%s "
                  "AND o.status = ANY(%s) ORDER BY 5 DESC LIMIT %s", (dry, list(DONE) + ["BOUNCED"], limit))


def last_sent(db: Database, dry: bool) -> dict[str, dict]:
    """D-140: per draft, the latest email that went (step None = the first email) and when."""
    return {str(r["draft_id"]): r for r in db.all(
        "SELECT DISTINCT ON (o.engine_draft_id) o.engine_draft_id AS draft_id, o.engine_followup_step AS step, "
        "COALESCE(o.accepted_at, o.created_at) AS sent_at FROM outbox o WHERE o.engine_draft_id IS NOT NULL "
        "AND o.dry_run=%s AND o.status = ANY(%s) ORDER BY o.engine_draft_id, COALESCE(o.accepted_at, o.created_at) DESC",
        (dry, list(DONE) + ["BOUNCED"]))}


def sends_by_draft(db: Database, dry: bool) -> dict[str, list[dict]]:
    """D-141: per draft, every email that went, oldest first: step None for the first email, else the follow-up number,
    with when it went."""
    out: dict[str, list[dict]] = {}
    for r in db.all("SELECT o.engine_draft_id AS draft_id, o.engine_followup_step AS step, o.status, "
                    "COALESCE(o.accepted_at, o.created_at) AS sent_at FROM outbox o WHERE o.engine_draft_id IS NOT NULL "
                    "AND o.dry_run=%s AND o.status = ANY(%s) ORDER BY 4", (dry, list(DONE) + ["BOUNCED"])):
        out.setdefault(str(r["draft_id"]), []).append(r)
    return out


def sent_counts(db: Database, dry: bool) -> dict:
    """D-142: how many emails went: key None for first emails (engine drafts only), else per follow-up number."""
    out: dict = {None: 0, **{k: 0 for k in range(1, STEPS + 1)}}
    for r in db.all("SELECT engine_followup_step AS step, count(*) AS n FROM outbox WHERE engine_draft_id IS NOT NULL "
                    "AND dry_run=%s AND status = ANY(%s) GROUP BY 1", (dry, list(DONE) + ["BOUNCED"])):
        out[r["step"]] = int(r["n"])
    return out


def by_step(db: Database, sender, rows: list[dict] | None = None) -> dict[int, list[dict]]:
    """D-141: per follow-up number, everyone it is next for: not written yet (from the plan) or being written, written
    or failed (from `rows`, the page's follow-ups), each with what was sent to them and when."""
    dry = sender.is_dry_run()
    sends = sends_by_draft(db, dry)
    out: dict[int, list[dict]] = {k: [] for k in range(1, STEPS + 1)}
    for u in upcoming(db, sender):
        out[u["step"]].append({**u, "state": "not written", "sent": sends.get(u["draft_id"], [])})
    for r in rows if rows is not None else ready(db):
        did = str(r["draft_id"])
        state = {"writing": "sending once written" if r["send_now"] else "being written",
                 "ready": "written, waiting for you", "failed": "not written, the AI failed"}.get(r["status"], r["status"])
        out[int(r["step"])].append({"draft_id": did, "opportunity_id": str(r["opportunity_id"]), "company": r["company"],
                                    "full_name": r["full_name"], "role": r["role"], "recipient": r["recipient"],
                                    "step": int(r["step"]), "due_at": r["due_at"], "scheduled": True, "state": state,
                                    "going": bool(r["send_now"]), "sent": sends.get(did, [])})
    for people in out.values():
        people.sort(key=lambda u: ((u["company"] or "").lower(), u["full_name"] or ""))
    return out


def on_calendar(people: list[dict], tz: str) -> list[dict]:
    """D-148: the days the email each person's next follow-up answers went (their latest send, in the sending time zone),
    as month grids Monday to Sunday with how many people each day has. Sets `last_day` (ISO date, or "") on each person.
    A day is a dict (date, day, label, count); a day outside the month is None."""
    zone, per = ZoneInfo(tz), {}
    for u in people:
        last = max((x["sent_at"] for x in u.get("sent") or [] if x.get("sent_at")), default=None)
        u["last_day"] = last.astimezone(zone).date().isoformat() if last else ""
        if u["last_day"]:
            per[u["last_day"]] = per.get(u["last_day"], 0) + 1
    if not per:
        return []
    first, last_d = dt.date.fromisoformat(min(per)), dt.date.fromisoformat(max(per))
    months, y, m = [], first.year, first.month
    while (y, m) <= (last_d.year, last_d.month):
        weeks = month_grid.Calendar(firstweekday=0).monthdatescalendar(y, m)
        months.append({"label": dt.date(y, m, 1).strftime("%B %Y"), "weeks": [
            [{"date": d.isoformat(), "day": d.day, "label": d.strftime("%a %d %b"), "count": per.get(d.isoformat(), 0)}
             if d.month == m else None for d in week] for week in weeks]})
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return months


def send_now(db: Database, sender, *, actor: str, draft_id: str | None = None, step: int | None = None,
             touched: list[tuple[str, int]] | None = None) -> dict:
    """The operator's Send now: for one person (`draft_id`), for one follow-up number (`step`, D-128: follow-up N to
    everyone it is next for) or for everyone (Send all now). Every next follow-up not written yet is written at once from
    the prompts and goes as soon as it is written; written ones waiting for Send go too; ones the AI failed to write, or
    whose writing task ended without a text, are written again and go when written (D-126, D-127). Returns counts;
    D-150: each (draft, step) it set going is added to `touched`, for the progress bar."""
    stats = {"writing": 0, "sending": 0}
    who = "(%s::uuid IS NULL OR f.draft_id=%s::uuid) AND (%s::int IS NULL OR f.step=%s::int)"
    args = (draft_id, draft_id, step, step)
    for u in upcoming(db, sender):
        if (draft_id and u["draft_id"] != draft_id) or (step and u["step"] != step):
            continue
        draft = db.one("SELECT * FROM engine_drafts WHERE id=%s", (u["draft_id"],))
        queue_text(db, draft, u["step"], datetime.now(timezone.utc), actor=actor)
        db.run("UPDATE engine_followups SET send_now=true, requested_by=%s WHERE draft_id=%s AND step=%s",
               (actor, u["draft_id"], u["step"]))
        stats["writing"] += 1
        if touched is not None:
            touched.append((u["draft_id"], u["step"]))
    redo = db.all("SELECT f.draft_id, f.step, f.due_at, f.status, d.campaign_id, d.company_id FROM engine_followups f "
                  "JOIN engine_drafts d ON d.id=f.draft_id WHERE " + who + " AND (f.status='failed' OR (f.status='writing' "
                  "AND NOT EXISTS (SELECT 1 FROM engine_research_tasks t WHERE t.kind=%s AND t.status IN ('queued','running') "
                  "AND t.scope->>'draft_id'=f.draft_id::text AND (t.scope->>'step')::int=f.step)))", args + (KIND,))
    for f in redo:
        queue_text(db, {"id": f["draft_id"], "campaign_id": f["campaign_id"], "company_id": f["company_id"]}, f["step"],
                   f["due_at"], again=True, actor=actor)
        if f["status"] == "failed":
            db.run("UPDATE engine_followups SET send_now=true, requested_by=%s WHERE draft_id=%s AND step=%s",
                   (actor, f["draft_id"], f["step"]))
            stats["writing"] += 1
            if touched is not None:
                touched.append((str(f["draft_id"]), f["step"]))
    flagged = db.all("UPDATE engine_followups f SET send_now=true, requested_by=%s, error=NULL, updated_at=now() "
                     "WHERE f.status IN ('ready','writing') AND NOT f.send_now AND " + who + " RETURNING f.draft_id, f.step",
                     (actor,) + args)
    stats["sending"] = len(flagged)
    if touched is not None:
        touched.extend((str(r["draft_id"]), r["step"]) for r in flagged)
    with db.tx() as c:
        audit(c, actor, "engine:followup_send_now", "engine_draft", draft_id or (f"step {step}" if step else "all"), stats)
    return stats


# ---------------------------------------------------------------- D-150: the progress bar of a Send
SHOW_BATCH_FOR = timedelta(days=3)


def start_batch(db: Database, items: list[tuple[str, int]], *, actor: str) -> str | None:
    """Remember what one Send set going, so the page can show how much of it went. None when it set nothing going."""
    items = list(dict.fromkeys((str(d), int(k)) for d, k in items))
    if not items:
        return None
    with db.tx() as c:
        bid = str(c.execute("INSERT INTO engine_followup_batches(created_by) VALUES (%s) RETURNING id", (actor,)).fetchone()["id"])
        for d, k in items:
            c.execute("INSERT INTO engine_followup_batch_items(batch_id, draft_id, step) VALUES (%s,%s,%s) "
                      "ON CONFLICT DO NOTHING", (bid, d, k))
    return bid


def dismiss_batch(db: Database, batch_id: str) -> None:
    db.run("UPDATE engine_followup_batches SET dismissed_at=now() WHERE id=%s", (batch_id,))


def _item_state(row: dict) -> tuple[str, str | None]:
    """sent, failed, writing (the AI is writing it) or sending (written, goes on the worker's next pass)."""
    st = row["status"]
    if st == "sent":
        return "sent", None
    if st is None:
        return "failed", "it was not started"
    if st in ("failed", "skipped"):
        return "failed", row["error"] or ("skipped" if st == "skipped" else "the AI could not write it")
    if st == "writing":
        return "writing", None
    if not row["send_now"]:
        return "failed", row["error"] or "it waits for your Send"
    return "sending", row["error"] if row["error"] and "limit" in row["error"] else None


def batch_progress(db: Database, *, now: datetime | None = None) -> dict[str, Any] | None:
    """The latest follow-up Send not closed, from the last three days: sent and failed of the total, for the bar."""
    now = now or datetime.now(timezone.utc)
    b = db.one("SELECT * FROM engine_followup_batches WHERE dismissed_at IS NULL AND created_at > %s ORDER BY created_at DESC "
               "LIMIT 1", (now - SHOW_BATCH_FOR,))
    if b is None:
        return None
    rows = db.all("SELECT i.step, f.status, f.error, f.send_now, co.name AS company, ct.full_name, d.recipient "
                  "FROM engine_followup_batch_items i JOIN engine_drafts d ON d.id=i.draft_id "
                  "JOIN engine_companies co ON co.id=d.company_id LEFT JOIN engine_contacts ct ON ct.id=d.contact_id "
                  "LEFT JOIN engine_followups f ON f.draft_id=i.draft_id AND f.step=i.step WHERE i.batch_id=%s "
                  "ORDER BY co.name, i.step", (b["id"],))
    counts = {"sent": 0, "failed": 0, "writing": 0, "sending": 0}
    failed, held = [], 0
    for r in rows:
        state, detail = _item_state(r)
        counts[state] += 1
        held += state == "sending" and bool(detail)
        if state == "failed":
            failed.append({"company": (r["company"] or "").split("|")[0].strip(), "person": r["full_name"] or r["recipient"],
                           "step": r["step"], "reason": detail})
    total, busy = len(rows), counts["writing"] + counts["sending"]
    sent, nfail = counts["sent"], counts["failed"]
    if busy:
        headline = f"Sending follow-ups: {sent} of {total} sent" + (f", {nfail} failed" if nfail else "")
    else:
        headline = (("Follow-up sent" if total == 1 else f"All {total} follow-ups sent") if sent == total
                    else f"Finished: {sent} sent, {nfail} failed")
    points = [p for p in (
        f"{counts['writing']} being written by the AI" if counts["writing"] else "",
        f"{counts['sending'] - held} sending now" if counts["sending"] - held else "",
        f"{held} wait for tomorrow: today's email limit is reached" if held else "") if p]
    return {"id": str(b["id"]), "total": total, "sent": sent, "failed": nfail, "counts": counts, "finished": busy == 0,
            "headline": headline, "points": points, "failed_items": failed, "created_at": b["created_at"]}


def send_flagged(db: Database, sender) -> dict:
    """Send every follow-up the operator asked to go now, once it is written (the worker runs this every pass). One that
    fails a check, or is refused, stays on the page with the reason and waits for the operator's Send."""
    stats = {"sent": 0, "held": 0}
    for row in db.all("SELECT * FROM engine_followups WHERE send_now AND status='ready' ORDER BY due_at, created_at"):
        try:
            said = send(db, sender, str(row["id"]), body=row["body"] or "", seen=body_hash(row["body"] or ""),
                        actor=row["requested_by"] or "operator")
        except FollowupError as exc:
            said = f"not sent: {exc}"
        if said.startswith("not sent"):
            stats["held"] += 1
            if "limit" in said:              # today's limit: it goes on a later run, still flagged
                db.run("UPDATE engine_followups SET error=%s, updated_at=now() WHERE id=%s", (said, row["id"]))
                break
            db.run("UPDATE engine_followups SET send_now=false, error=%s, updated_at=now() WHERE id=%s AND status='ready'",
                   (said, row["id"]))
        else:
            stats["sent"] += 1
    return stats


def skip(db: Database, followup_id: str, *, actor: str) -> None:
    row = db.one("SELECT draft_id, step, status FROM engine_followups WHERE id=%s", (followup_id,))
    if row is None or row["status"] == "sent":
        raise FollowupError("that follow-up was already sent or no longer exists")
    with db.tx() as c:
        c.execute("UPDATE engine_followups SET status='skipped', error='skipped by you', updated_at=now() WHERE id=%s", (followup_id,))
        audit(c, actor, "engine:followup_skipped", "engine_draft", str(row["draft_id"]), {"step": row["step"]})
