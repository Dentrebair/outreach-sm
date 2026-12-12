"""D-068: where each company of a campaign stands, step by step, for the company board and the company page.

Read-only: every step is worked out from the tasks, rows and ledger the pipeline already writes. A step is `done`,
`working` (queued or running), `stopped` (with the reason), `waiting` (on you) or `todo` (not reached).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from dentrebair.persistence.db import Database

STOPPED = {"stopped_budget": "the company's budget ran out", "stopped_no_progress": "nothing more to do",
           "needs_private_info": "needs information only the company has", "failed": "failed", "dead_letter": "failed repeatedly",
           "cancelled": "cancelled"}
LINKEDIN_SENT = {"inviting": "connection request being sent", "invited": "connection request sent", "accepted": "connection accepted", "messaged": "first message sent",
                 "replied": "replied on LinkedIn", "emailing": "no answer on LinkedIn; the email is next",
                 "emailed": "no answer on LinkedIn; email sent", "no_address": "no answer on LinkedIn and no email address found",
                 "withdrawn": "request withdrawn"}
DRAFT_ORDER = {"sent": 0, "approved": 1, "ready": 2, "blocked": 3, "rejected": 4}
VERDICT_ORDER = {"supported": 0, "validation_first": 1, "insufficient_evidence": 2, "contradicted": 3}


@dataclass
class Step:
    name: str
    status: str = "todo"
    detail: str = ""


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

    @property
    def current(self) -> Step:
        """The first step not done, or the last one."""
        return next((s for s in self.steps if s.status != "done"), self.steps[-1])

    @property
    def at_budget(self) -> bool:
        return self.cost_usd >= self.budget_usd > 0


def _task_step(step: Step, task: dict | None, done_detail: str = "") -> bool:
    """Fill a step from its task. True when the task completed."""
    if task is None:
        return False
    if task["status"] in ("queued", "running"):
        step.status, step.detail = "working", "queued" if task["status"] == "queued" else "running now"
        return False
    if task["status"] == "completed":
        step.status, step.detail = "done", done_detail
        return True
    step.status = "stopped"
    step.detail = STOPPED.get(task["status"], task["status"]) + (f": {task['last_error'][:160]}" if task["last_error"] else "")
    return False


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


def statuses(db: Database, campaign_id: str, company_id: str | None = None) -> list[CompanyStatus]:
    """Every company of the campaign (or one), in the order they were added."""
    camp = db.one("SELECT company_budget_usd FROM engine_research_campaigns WHERE id=%s", (campaign_id,))
    if camp is None:
        return []
    companies = db.all("SELECT co.* FROM engine_campaign_companies cc "
                       "JOIN engine_companies co ON co.id=cc.company_id WHERE cc.campaign_id=%s "
                       "AND (%s::uuid IS NULL OR co.id=%s::uuid) ORDER BY co.created_at, co.name",
                       (campaign_id, company_id, company_id))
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
    out = []
    for co in companies:
        cid = str(co["id"])
        t = {}
        for task in tasks.get(cid, []):
            t.setdefault(task["kind"], task)                               # newest task of each kind
        opp = _pick_opportunity(opps.get(cid, []), drafts)
        out.append(_status(db, co, notes.get(cid), t, opps.get(cid, []), opp, drafts.get(str(opp["id"])) if opp else None,
                           assess.get(cid), costs.get(cid, Decimal("0")), Decimal(camp["company_budget_usd"]), campaign_id))
    return out


def _group(rows: list[dict], key: str) -> dict[str, list[dict]]:
    g: dict[str, list[dict]] = {}
    for r in rows:
        g.setdefault(str(r[key]), []).append(r)
    return g


def _status(db: Database, co: dict, note: dict | None, t: dict[str, dict], opps: list[dict], opp: dict | None,
            draft: dict | None, assessment: dict | None, cost: Decimal, budget: Decimal, campaign_id: str) -> CompanyStatus:
    from dentrebair.engine.uploads import uploaded_contacts
    contacts = uploaded_contacts(db, campaign_id, str(co["id"])) if note else []
    added = Step("Added", "done", "from your upload" if note else "found by a Maps search or import")
    screened, researched, verified = Step("Screened"), Step("Researched"), Step("Opportunity verified")
    contact, channel, drafted, sent = Step("Contact chosen"), Step("Channel decided"), Step("Drafts written"), Step("Sent")
    steps = [added, screened, researched, verified, contact, channel, drafted, sent]
    buyer = linkedin = None
    flags: list[str] = []

    if co["identity_status"] != "confirmed":
        screened.status, screened.detail = "waiting", "may be the same business as another company; needs your review"
    elif _task_step(screened, t.get("screen"),
                    f"score {assessment['score']}" if assessment and assessment["score"] is not None else "screened"):
        if co["state"] in ("rejected", "monitor") and not t.get("research"):
            screened.status = "stopped"
            screened.detail = f"{co['state']}: {(co['termination_reason'] or (assessment or {}).get('route') or '').replace('_', ' ')}"
    elif t.get("screen") is None and co["state"] != "new":
        screened.status, screened.detail = "done", f"already {co['state']} in an earlier campaign"

    if _task_step(researched, t.get("research"), f"{len(opps)} opportunit{'y' if len(opps) == 1 else 'ies'} found"):
        if not opps:
            researched.status, researched.detail = "stopped", "research found no opportunity worth pursuing"

    if opp is not None and _task_step(verified, t.get("verify"), opp["title"]):
        verified.detail = f"{opp['title']}: {(opp['verdict'] or 'no verdict').replace('_', ' ')}"
        if opp["verdict"] in ("insufficient_evidence", "contradicted") and not t.get("solution"):
            verified.status = "stopped"
    elif opp is not None and verified.status == "todo" and opp["verdict"]:
        verified.status, verified.detail = "done", f"{opp['title']}: {opp['verdict'].replace('_', ' ')}"

    if opp is not None:
        buyer = db.one("SELECT ct.*, oc.selection_reason, oc.fit FROM engine_opportunity_contacts oc "
                       "JOIN engine_contacts ct ON ct.id=oc.contact_id WHERE oc.opportunity_id=%s AND oc.is_buyer", (opp["id"],))
        if _task_step(contact, t.get("buyer")):
            if buyer:
                origin = "from your upload" if buyer["anchor"] == "operator_upload" else "found on the web"
                contact.detail = f"{buyer['full_name']}, {buyer['role']} ({origin})"
            else:
                contact.status, contact.detail = "stopped", "nobody suitable found at the company"

    if buyer is not None:
        linkedin = db.one("SELECT * FROM engine_linkedin_outreach WHERE opportunity_id=%s ORDER BY created_at DESC LIMIT 1",
                          (opp["id"],))
        label = channel_label(linkedin, buyer)
        if label == "Checking LinkedIn":
            channel.status, channel.detail = "working", linkedin["reason"] or "checking whether they are on LinkedIn"
        else:
            channel.status = "done"
            channel.detail = label + (f": {linkedin['reason']}" if linkedin and linkedin["reason"] else "")
        if label == "LinkedIn DM, not active":
            flags.append("Not active on LinkedIn")

    if draft is not None:
        drafted.status = "done" if draft["status"] != "rejected" else "stopped"
        drafted.detail = ("you rejected this prospect" if draft["status"] == "rejected" else
                          ("LinkedIn note, first message and email" if draft["linkedin_note"] else "email") + " written"
                          + ("; the email fails a check" if draft["status"] == "blocked" else ""))
    elif buyer is not None:
        _task_step(drafted, t.get("draft"), "")

    li_sent = LINKEDIN_SENT.get(linkedin["state"]) if linkedin else None
    if draft is not None and (draft["status"] == "sent" or li_sent):
        email_sent = draft["status"] == "sent" and not (linkedin and linkedin["state"] == "emailed")
        sent.status, sent.detail = "done", "; ".join(x for x in (li_sent, "email sent" if email_sent else None) if x)
    elif draft is not None and draft["status"] in ("ready", "approved", "blocked"):
        sent.status, sent.detail = "waiting", "your review: open the drafts and press Send"

    if cost >= budget > 0:
        flags.append(f"Budget reached (${cost:.2f} of ${budget:.2f})")
    return CompanyStatus(co, note, contacts, steps, opp, buyer, linkedin, draft, cost, budget,
                         channel_label(linkedin, buyer), flags)
