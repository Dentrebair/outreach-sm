"""D-068: where each company of a campaign stands, step by step, for the company board and the company page.

Read-only: every step is worked out from the tasks, rows and ledger the pipeline already writes. A step is `done`,
`working` (queued or running), `stopped` (with the reason), `waiting` (on you) or `todo` (not reached). D-070: a step
also says where its task is in the queue, how long that kind of task usually takes, and what, if anything, the operator
has to do; `worker_status` says when the worker last took work.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from dentrebair.persistence.db import Database

STOPPED = {"stopped_budget": "the company's budget ran out", "stopped_no_progress": "nothing more to do",
           "needs_private_info": "needs information only the company has", "failed": "failed", "dead_letter": "failed repeatedly",
           "cancelled": "cancelled"}
LINKEDIN_SENT = {"inviting": "waiting for ReachHunt to send the connection request", "invited": "connection request sent", "accepted": "connection accepted", "messaged": "first message sent",
                 "replied": "replied on LinkedIn", "emailing": "no answer on LinkedIn; the email is next",
                 "emailed": "no answer on LinkedIn; email sent", "no_address": "no answer on LinkedIn and no email address found",
                 "withdrawn": "request withdrawn"}
DRAFT_ORDER = {"sent": 0, "approved": 1, "ready": 2, "blocked": 3, "rejected": 4}
VERDICT_ORDER = {"supported": 0, "validation_first": 1, "insufficient_evidence": 2, "contradicted": 3}


NOTHING = "Nothing: it moves on by itself."
ACTIONS = {"stopped_budget": "Nothing more runs for this company. To go on, add it again in a new list with a larger budget "
                             "per company.",
           "failed": "Fix the cause shown if there is one (a missing key, say), then press Try again.",
           "dead_letter": "Fix the cause shown if there is one (a missing key, say), then press Try again.",
           "needs_private_info": "Nothing: the public web does not show enough about this company.",
           "stopped_no_progress": "Nothing: there was nothing more to do.", "cancelled": "Nothing: it was cancelled."}
RETRYABLE = ("failed", "dead_letter")
ALIVE_MINUTES = 10                     # a heartbeat older than this, with nothing running, means no worker


@dataclass
class Step:
    name: str
    status: str = "todo"
    detail: str = ""
    action: str = ""                   # what the operator has to do; empty when nothing
    retry_task: str = ""               # a failed task the operator can run again (Try again)
    verify_anyway: str = ""            # D-075: a below-threshold opportunity the operator can send to verification
    why: str = ""                      # D-078: the longer reason, shown folded under the short detail


@dataclass
class Queue:
    """Where queued tasks stand: tasks ahead of each (only running campaigns' tasks are taken), how long each kind of
    task usually runs, and whether a worker is taking work."""
    ahead: dict[str, int]
    typical: dict[str, float]          # kind -> median seconds of recent completed tasks
    worker: dict

    def wait_minutes(self, ahead: int) -> int | None:
        if not self.typical:
            return None
        per = sorted(self.typical.values())[len(self.typical) // 2]
        return max(1, math.ceil(ahead * per / 60))


def worker_status(db: Database, now: dt.datetime | None = None) -> dict:
    """When the worker last finished a pass, and whether one is alive (a recent pass, or a task running on a lease)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    row = db.one("SELECT value, updated_at FROM system_controls WHERE key='worker_heartbeat'")
    running = db.one("SELECT count(*) AS n FROM engine_research_tasks WHERE status='running' AND lease_expires_at > now()")["n"]
    stop = db.one("SELECT value FROM system_controls WHERE key='emergency_stop'")
    last = row["updated_at"] if row else None
    minutes = int((now - last).total_seconds() // 60) if last else None
    return {"last": last, "minutes": minutes, "running": running, "error": (row["value"] or {}).get("error") if row else None,
            "alive": running > 0 or (minutes is not None and minutes <= ALIVE_MINUTES),
            "stopped": bool(stop and (stop["value"] or {}).get("active"))}


def queue_info(db: Database) -> Queue:
    rows = db.all("SELECT t.id FROM engine_research_tasks t JOIN engine_research_campaigns k ON k.id=t.campaign_id "
                  "WHERE t.status='queued' AND k.status='running' ORDER BY t.created_at, t.id")
    typical = {r["kind"]: float(r["secs"]) for r in db.all(
        "SELECT kind, percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM finished_at - started_at)) AS secs "
        "FROM engine_research_tasks WHERE status='completed' AND finished_at > now() - interval '14 days' "
        "AND started_at IS NOT NULL GROUP BY kind")}
    return Queue({str(r["id"]): n for n, r in enumerate(rows)}, typical, worker_status(db))


# D-101, D-103: where a company stands, for its badge and the list's filters: (key, label, stage tone), in filter order.
GROUPS = (("ready", "Drafts ready", "waiting"), ("attention", "Needs you", "stopped"), ("working", "In progress", "working"),
          ("queued", "Queued", "queued"), ("sent", "Sent", "done"), ("no_contact", "No contact found", "todo"))


@dataclass
class CompanyStatus:
    company: dict
    note: dict | None
    contacts: list[dict]
    steps: list[Step]
    opportunity: dict | None
    buyer: dict | None
    linkedin: dict | None
    draft: dict | None
    cost_usd: Decimal
    budget_usd: Decimal
    channel: str
    flags: list[str] = field(default_factory=list)
    pain_points: list[dict] = field(default_factory=list)       # D-074: from the sheet, with what the check found
    no_contact: str | None = None                               # D-092: why nobody can be reached, once that is settled

    @property
    def current(self) -> Step:
        """The first step not done, or the last one."""
        return next((s for s in self.steps if s.status != "done"), self.steps[-1])

    @property
    def at_budget(self) -> bool:
        return self.cost_usd >= self.budget_usd > 0

    @property
    def finished(self) -> bool:
        """Nothing more will happen without the operator: every step done, or one stopped or waiting for them."""
        return self.current.status in ("waiting", "stopped") or all(s.status == "done" for s in self.steps)

    @property
    def runnable(self) -> str:
        """D-078: what Run does for this company: 'retry' a failed step, 'start' it ahead of its batch, or '' (nothing)."""
        if any(s.retry_task for s in self.steps):
            return "retry"
        if self.note is not None and self.note.get("released_at") is None and self.company["identity_status"] == "confirmed":
            return "start"
        return ""

    @property
    def running(self) -> bool:
        return any(s.status == "working" and s.detail.startswith("running") for s in self.steps)

    @property
    def queued_no(self) -> int | None:
        """D-096: its place in the list while it waits for its batch."""
        waiting = self.note is not None and self.note.get("released_at") is None and self.company["identity_status"] == "confirmed"
        return self.note.get("position") if waiting else None

    @property
    def active(self) -> bool:
        """D-096: work is queued or running for it now, so the list shows a progress ring instead of Run."""
        return not self.queued_no and self.current.status == "working"

    @property
    def percent(self) -> int:
        return round(100 * self.done_steps / len(self.steps)) if self.steps else 0

    @property
    def done_steps(self) -> int:
        return sum(1 for s in self.steps if s.status == "done")

    @property
    def group(self) -> str:
        """D-101: where it stands (see GROUPS)."""
        st = self.current
        if self.no_contact:
            return "no_contact"
        if self.queued_no:
            return "queued"
        if all(s.status == "done" for s in self.steps):
            return "sent"
        if st.status == "waiting" and self.draft is not None and self.draft["status"] != "rejected":
            return "ready"
        if st.status in ("waiting", "stopped"):
            return "attention"
        return "working" if st.status == "working" else "queued"

    @property
    def next_for_you(self) -> str:
        st = self.current
        if st.status in ("waiting", "stopped"):
            return st.action or NOTHING
        return "Nothing. Every step is done." if st.status == "done" else NOTHING


PAIN_FAILED = {"not_found": "quote not on its page", "unreadable": "page could not be opened",
               "no_quote": "no quote the app could use", "unchecked": "no link"}


def pain_summary(pains: list[dict]) -> str:
    """D-086: what the checks found, e.g. '2 quote not on its page; 1 page could not be opened'."""
    counts: dict[str, int] = {}
    for p in pains:
        label = PAIN_FAILED.get(p["status"])
        if label:
            counts[label] = counts.get(label, 0) + 1
    return "; ".join(f"{n} {label}" for label, n in counts.items()) or "no pain points in your sheet for this company"


def _sheet_step(screened: Step, co: dict, opp: dict | None, pains: list[dict]) -> Step:
    """D-088: checking the sheet's pain points and choosing the offer, shown in place of screening and research."""
    from dentrebair.engine.uploads import EVIDENCED
    step = Step("Evidence checked", screened.status, screened.detail, screened.action, retry_task=screened.retry_task)
    if screened.detail.startswith("running now"):
        step.detail = "checking your pain points' links and quotes, " + screened.detail
    if screened.status != "done" and co["state"] == "new":
        return step
    if opp is not None:
        n = sum(1 for p in pains if p["kind"] == "pain_point" and p["status"] in EVIDENCED)
        step.status, step.action = "done", ""
        step.detail = ("nothing specific in your sheet; the drafts offer an automation that fits their kind of business"
                       if opp.get("sheet_offer") == "general" else
                       f"no pain point has evidence; offering from your sheet: {opp['title']}"
                       if opp.get("sheet_offer") == "automation" else
                       f"{n} pain point{'s' if n != 1 else ''} with evidence; offering: {opp['title']}")
    elif co["state"] == "rejected":
        step.status, step.detail = "stopped", "nothing to offer"
        step.why = "Your pain points: " + pain_summary(pains) + "; and the sheet suggests no automation for this company"
        step.action = ("Open the company to see each pain point's check. Fix the quotes (copied word for word from the page) "
                       "or links, or add an Automation row, then upload the list again.")
    return step


def _task_step(step: Step, task: dict | None, done_detail: str = "", q: Queue | None = None) -> bool:
    """Fill a step from its task. True when the task completed."""
    if task is None:
        return False
    if task["status"] in ("queued", "running"):
        step.status, step.detail = "working", _working(task, q)
        return False
    if task["status"] == "completed":
        step.status, step.detail = "done", done_detail
        return True
    step.status = "stopped"
    step.detail = STOPPED.get(task["status"], task["status"]) + (f": {task['last_error'][:160]}" if task["last_error"] else "")
    step.action = ACTIONS.get(task["status"], NOTHING)
    if task["status"] in RETRYABLE:
        step.retry_task = str(task["id"])
    return False


def _not_verified(step: Step, playbook: dict | None, opps: list[dict], threshold: int, q: Queue | None) -> None:
    """D-075: why verification has not started. Only an enriched, enrichment-eligible or operator-exception opportunity
    is verified (D-031), so a lower-scoring one waits for the operator instead of 'starting by itself'."""
    if playbook is not None and playbook["status"] != "completed":
        _task_step(step, playbook, "", q)
        step.detail = "first testing a gap in the evidence (playbook): " + step.detail
        return
    candidates = [o for o in opps if o["state"] == "candidate"]
    if not candidates or any(o["enrichment_eligible"] or o["exception_by"] == "operator" for o in candidates):
        return
    top = max(candidates, key=lambda o: (o["score"] is not None, o["score"] or 0))
    step.status = "waiting"
    step.detail = (f"its best opportunity, {top['title']}, scored {top['score']:.0f}, below the {threshold} that goes on by itself"
                   if top["score"] is not None else
                   f"its best opportunity, {top['title']}, could not be scored: evidence quality and commercial value both "
                   "need a score")
    step.action = ("Read the opportunity. If it is worth writing about, give a reason and press Verify it anyway; "
                   "verification still checks the evidence.")
    step.verify_anyway = str(top["id"])


def _working(task: dict, q: Queue | None, now: dt.datetime | None = None) -> str:
    if q is None:
        return "in line" if task["status"] == "queued" else "running now"
    typical = q.typical.get(task["kind"])
    usual = f"; this usually takes about {max(1, round(typical / 60))} min" if typical else ""
    if task["status"] == "running":
        now = now or dt.datetime.now(dt.timezone.utc)
        mins = int((now - (task["started_at"] or now)).total_seconds() // 60)
        return f"running now, for {mins} min{usual}" if mins else f"running now, just started{usual}"
    ahead = q.ahead.get(str(task["id"]))
    if ahead is None:
        return "in line, but this list is paused, so it will not start"
    if not q.worker["alive"]:
        return f"in line ({ahead} ahead), but no worker is running, so it will not start"
    wait = q.wait_minutes(ahead)
    return ("next in line" if ahead == 0 else f"in line, {ahead} task{'' if ahead == 1 else 's'} ahead") + \
        (f"; starts in about {wait} min" if wait and ahead else "")


def _pick_opportunity(opps: list[dict], drafts: dict[str, dict]) -> dict | None:
    """The opportunity the page follows: the one with a draft, else the best verdict, else the newest."""
    if not opps:
        return None
    with_draft = sorted((o for o in opps if str(o["id"]) in drafts), key=lambda o: DRAFT_ORDER.get(drafts[str(o["id"])]["status"], 9))
    if with_draft:
        return with_draft[0]
    return sorted(opps, key=lambda o: (VERDICT_ORDER.get(o["verdict"] or "", 9), -o["created_at"].timestamp()))[0]


def channel_label(linkedin: dict | None, buyer: dict | None) -> str:
    if buyer is None:
        return "Not decided"
    if linkedin is None:
        return "Email"
    if linkedin["state"] in ("queued", "adding"):
        return "Checking LinkedIn"
    if linkedin["route"] == "linkedin":
        return "LinkedIn DM" if linkedin["recent_activity"] is not False else "LinkedIn DM, not active"
    return "Email"


def statuses(db: Database, campaign_id: str, company_id: str | None = None,
             company_ids: list[str] | None = None) -> list[CompanyStatus]:
    """Every company of the campaign (or one, or some), in the list's order (D-071), else the order they were added."""
    camp = db.one("SELECT company_budget_usd FROM engine_research_campaigns WHERE id=%s", (campaign_id,))
    if camp is None:
        return []
    ids = company_ids if company_ids is not None else ([company_id] if company_id else None)
    companies = db.all("SELECT co.* FROM engine_campaign_companies cc JOIN engine_companies co ON co.id=cc.company_id "
                       "LEFT JOIN engine_company_notes n ON n.campaign_id=cc.campaign_id AND n.company_id=co.id "
                       "WHERE cc.campaign_id=%s AND (%s::uuid[] IS NULL OR co.id = ANY(%s::uuid[])) "
                       "ORDER BY n.position NULLS LAST, co.created_at, co.name", (campaign_id, ids, ids))
    if not companies:
        return []
    ids = [str(c["id"]) for c in companies]
    by = lambda rows, key="company_id": _group(rows, key)                     # noqa: E731
    tasks = by(db.all("SELECT * FROM engine_research_tasks WHERE campaign_id=%s AND company_id = ANY(%s::uuid[]) "
                      "ORDER BY created_at DESC", (campaign_id, ids)))
    opps = by(db.all("SELECT * FROM engine_opportunities WHERE campaign_id=%s AND company_id = ANY(%s::uuid[])", (campaign_id, ids)))
    drafts = {str(d["opportunity_id"]): d for d in db.all("SELECT * FROM engine_drafts WHERE campaign_id=%s", (campaign_id,))}
    notes = {str(n["company_id"]): n for n in db.all("SELECT * FROM engine_company_notes WHERE campaign_id=%s", (campaign_id,))}
    assess = {str(a["company_id"]): a for a in db.all(
        "SELECT DISTINCT ON (company_id) * FROM engine_company_assessments WHERE campaign_id=%s ORDER BY company_id, version DESC",
        (campaign_id,))}
    costs = {str(r["engine_company_id"]): Decimal(r["usd"]) for r in db.all(
        "SELECT engine_company_id, COALESCE(sum(amount),0) AS usd FROM budget_ledger WHERE engine_campaign_id=%s "
        "AND kind='cost_usd' AND entry='actual' AND engine_company_id IS NOT NULL GROUP BY 1", (campaign_id,))}
    from dentrebair.engine.config import EngineConfig
    threshold = EngineConfig.load().research.enrichment_threshold
    q, out = queue_info(db), []
    for co in companies:
        cid = str(co["id"])
        t = {}
        for task in tasks.get(cid, []):
            t.setdefault(task["kind"], task)                               # newest task of each kind
        opp = _pick_opportunity(opps.get(cid, []), drafts)
        out.append(_status(db, co, notes.get(cid), t, opps.get(cid, []), opp, drafts.get(str(opp["id"])) if opp else None,
                           assess.get(cid), costs.get(cid, Decimal("0")), Decimal(camp["company_budget_usd"]), campaign_id, q,
                           threshold))
    return out


def _group(rows: list[dict], key: str) -> dict[str, list[dict]]:
    g: dict[str, list[dict]] = {}
    for r in rows:
        g.setdefault(str(r[key]), []).append(r)
    return g


def _status(db: Database, co: dict, note: dict | None, t: dict[str, dict], opps: list[dict], opp: dict | None,
            draft: dict | None, assessment: dict | None, cost: Decimal, budget: Decimal, campaign_id: str,
            q: Queue | None = None, threshold: int = 70) -> CompanyStatus:
    from dentrebair.engine.uploads import pain_points, uploaded_contacts
    contacts = uploaded_contacts(db, campaign_id, str(co["id"])) if note else []
    pains = pain_points(db, campaign_id, str(co["id"])) if note else []
    added = Step("Added", "done", "from your upload" if note else "found by a Maps search or import")
    screened, researched, verified = Step("Screened"), Step("Researched"), Step("Opportunity verified")
    contact, channel, drafted, sent = Step("Contact chosen"), Step("Channel decided"), Step("Drafts written"), Step("Sent")
    steps = [added, screened, researched, verified, contact, channel, drafted, sent]
    buyer = linkedin = None
    flags: list[str] = []

    if note is not None and note.get("released_at") is None and co["identity_status"] == "confirmed":
        screened.detail = f"queued, no. {note['position']}"           # D-096: short; the batch note explains the rule
    elif co["identity_status"] != "confirmed":
        screened.status = "waiting"
        screened.detail = co["identity_note"] or "may be the same business as another company"
        screened.action = "Say whether it is the same business as the one named: use the buttons on this company's page."
    elif co["state"] == "rejected" and co["termination_reason"] == "duplicate":
        screened.status, screened.detail, screened.action = "stopped", "you marked it as the same business as another", NOTHING
    elif _task_step(screened, t.get("screen"),
                    f"score {assessment['score']}" if assessment and assessment["score"] is not None else "screened", q):
        if co["state"] in ("rejected", "monitor") and not t.get("research"):
            screened.status = "stopped"
            screened.detail = f"{co['state']}: {(co['termination_reason'] or (assessment or {}).get('route') or '').replace('_', ' ')}"
            screened.action = "Nothing: screening found it is not worth researching now."
    elif t.get("screen") is None and co["state"] != "new":
        screened.status, screened.detail = "done", f"already {co['state']} in an earlier campaign"

    if _task_step(researched, t.get("research"), f"{len(opps)} opportunit{'y' if len(opps) == 1 else 'ies'} found", q):
        if not opps:
            researched.status, researched.detail = "stopped", "no opportunity worth pursuing"
            researched.action = "Nothing: there is no opportunity to write to them about."
            why = db.one("SELECT nothing_solid FROM engine_company_research WHERE company_id=%s AND campaign_id=%s "
                         "ORDER BY version DESC LIMIT 1", (str(co["id"]), campaign_id))
            if why and why["nothing_solid"] and why["nothing_solid"].get("reason"):
                researched.why = why["nothing_solid"]["reason"]

    if opp is not None and _task_step(verified, t.get("verify"), opp["title"], q):
        verified.detail = f"{opp['title']}: {(opp['verdict'] or 'no verdict').replace('_', ' ')}"
        if opp["verdict"] in ("insufficient_evidence", "contradicted") and not t.get("solution"):
            verified.status = "stopped"
            verified.action = "Nothing: the evidence was not strong enough to write to them about it."
    elif opp is not None and verified.status == "todo" and opp["verdict"]:
        verified.status, verified.detail = "done", f"{opp['title']}: {opp['verdict'].replace('_', ' ')}"
    if verified.status == "todo" and researched.status == "done" and t.get("verify") is None:
        _not_verified(verified, t.get("playbook"), opps, threshold, q)

    if opp is not None:
        buyer = db.one("SELECT ct.*, oc.selection_reason, oc.fit FROM engine_opportunity_contacts oc "
                       "JOIN engine_contacts ct ON ct.id=oc.contact_id WHERE oc.opportunity_id=%s AND oc.is_buyer", (opp["id"],))
        if _task_step(contact, t.get("buyer"), "", q):
            if buyer:
                origin = "from your upload" if buyer["anchor"] == "operator_upload" else "found on the web"
                contact.detail = f"{buyer['full_name']}, {buyer['role']} ({origin})"
            else:
                contact.status, contact.detail = "stopped", "nobody suitable found at the company"
                contact.action = "Add the company again in a new list with a contact's name and title."

    if buyer is not None:
        linkedin = db.one("SELECT * FROM engine_linkedin_outreach WHERE opportunity_id=%s ORDER BY created_at DESC LIMIT 1",
                          (opp["id"],))
        label = channel_label(linkedin, buyer)
        if label == "Checking LinkedIn":
            channel.status = "working"
            channel.detail = (linkedin["reason"] or "checking whether they are on LinkedIn") + "; the LinkedIn step runs every 2 minutes"
        else:
            channel.status = "done"
            channel.detail = label + (f": {linkedin['reason']}" if linkedin and linkedin["reason"] else "")
        if label == "LinkedIn DM, not active":
            flags.append("Not active on LinkedIn")

    if draft is not None:
        drafted.status = "done" if draft["status"] != "rejected" else "stopped"
        drafted.action = NOTHING if draft["status"] == "rejected" else ""
        drafted.detail = ("you rejected this prospect" if draft["status"] == "rejected" else
                          ("LinkedIn note, first message and email" if draft["linkedin_note"] else "email") + " written"
                          + ("; the email fails a check" if draft["status"] == "blocked" else ""))
    elif buyer is not None:
        _task_step(drafted, t.get("draft"), "", q)

    li_sent = LINKEDIN_SENT.get(linkedin["state"]) if linkedin else None
    if draft is not None and (draft["status"] == "sent" or li_sent):
        email_sent = draft["status"] == "sent" and not (linkedin and linkedin["state"] == "emailed")
        sent.status, sent.detail = "done", "; ".join(x for x in (li_sent, "email sent" if email_sent else None) if x)
    elif draft is not None and draft["status"] in ("ready", "approved", "blocked"):
        sent.status, sent.detail = "waiting", "your review"
        sent.action = ("Open the drafts: the email fails a check, so edit it, then press Send." if draft["status"] == "blocked"
                       else "Open the drafts, read them and press Send.")
    if note is not None:                          # D-088: your sheet is the research: no research or verification step
        steps = [added, _sheet_step(screened, co, opp, pains), contact, channel, drafted, sent]
    for before, step in zip(steps, steps[1:]):
        if step.status == "todo" and before.status in ("todo", "working"):
            step.detail = f"starts by itself after {before.name.lower()}"

    if cost >= budget > 0:
        flags.append(f"Budget reached (${cost:.2f} of ${budget:.2f})")
    return CompanyStatus(co, note, contacts, steps, opp, buyer, linkedin, draft, cost, budget,
                         channel_label(linkedin, buyer), flags, pains, _no_contact(db, opp, buyer, linkedin, contact))


def _no_contact(db: Database, opp: dict | None, buyer: dict | None, linkedin: dict | None, contact: Step) -> str | None:
    """D-092: nobody at the company can be reached, and nothing still looking: no buyer was found, or the buyer has
    no LinkedIn route and no usable email, with no LinkedIn check or email lookup still running."""
    if opp is None:
        return None
    if buyer is None:
        return "nobody suitable found at the company" if contact.status == "stopped" else None
    if linkedin is not None and (linkedin["route"] == "linkedin" or linkedin["state"] in ("queued", "adding")):
        return None
    if not opp.get("contact_pending"):
        return None
    lookup = db.one("SELECT status FROM engine_email_lookups WHERE contact_id=%s AND opportunity_id=%s",
                    (buyer["id"], opp["id"]))
    if lookup is not None and lookup["status"] in ("queued", "adding", "finding"):
        return None
    return f"no LinkedIn profile or email address found for {buyer['full_name']}"
