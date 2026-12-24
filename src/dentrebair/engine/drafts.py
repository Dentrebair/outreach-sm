"""Outreach drafts, human review and export (Phase 5: FR-07, FR-11, CR-001 §10 and §13, D-002, D-027, D-052).

The draft task (after buyer discovery) sets Desire, Urgency, Trust and readiness by code (engine.sales), then one
model call writes one proposition matched to the readiness level. Code checks every version of the text, the model's
and the operator's alike (AT-43):
  * at most `max_words` words in the body (default 80);
  * it cites at least one approved claim, and only approved claims (confirmed, outreach-eligible, company-specific);
  * every number in subject and body appears in a cited claim or in the cited proof's verbatim figures;
  * links only to the cited proof; no urgency language unless urgency is evidenced; no ROI or guarantee language
    unless economics were computed; an L1 draft asks a question (a hypothesis, not a claimed problem).
A draft that fails is blocked: it can be edited, never approved.

Review (web page or functions below): an edit makes a new version and voids the approval (AT-44). Approval binds the
SHA-256 of recipient, subject and body, and needs a recipient (a verified address, or one the operator entered
themself, shown as operator-supplied and never as verified: AT-41). Suppression and claim validity are rechecked at
approval and at export. Nothing here sends; sending is engine.sending (Phase 5b, D-053).
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import re
from dataclasses import dataclass, field, replace as with_changes
from typing import Any, Callable

from pydantic import Field

from dentrebair.engine.sheet import asks, draft_for, fill, placeholders
from dentrebair.agents.llm import LLMGateway
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.engine import llm as engine_llm
from dentrebair.engine import sales
from dentrebair.engine.base import StrictModel
from dentrebair.engine.budget import EngineBudget
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.text import numbers_in
from dentrebair.engine.enums import DraftStatus, OpportunityReason, OpportunityState, Readiness, Stage, TaskStatus, TerminationReason
from dentrebair.engine.context import company_lines, retry_note
from dentrebair.engine.states import audit, transition_opportunity
from dentrebair.engine.tasks import Handler, StopTask, TaskContext, TaskSpec, enqueue, repeat_key
from dentrebair.execution.suppression import is_suppressed
from dentrebair.persistence.db import Database, J

WORKER = "engine_draft"
URL_RE = re.compile(r"https?://[^\s)>\]]+")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


class DraftError(Exception):
    pass


# ---------------------------------------------------------------- model-facing schema
class Arguments(StrictModel):
    desire: str = Field(max_length=300)          # the outcome, in the company's terms
    urgency: str = Field(max_length=300)         # the evidenced timing, or "none evidenced"
    trust: str = Field(max_length=300)           # the proof or proposed artifact offered


class DraftOutput(StrictModel):
    opportunity_id: str = Field(max_length=64)
    subject: str = Field(min_length=3, max_length=120)
    body: str = Field(min_length=20, max_length=1500)
    claims: list[str] = Field(max_length=4)       # K labels of the approved claims used; none for an automation offer (D-088)
    proof: bool                                                 # whether the body cites the trust item offered
    arguments: Arguments


# ---------------------------------------------------------------- checks (AT-43)
@dataclass
class CheckContext:
    readiness: Readiness
    claims: dict[str, str]                       # approved K label -> text plus its quotes
    proof_text: str = ""                         # cited proof: title and verbatim stats
    proof_urls: set[str] = field(default_factory=set)
    urgency_evidenced: bool = False
    economics_computed: bool = False
    max_words: int = 80
    urgency_terms: list[str] = field(default_factory=list)
    roi_terms: list[str] = field(default_factory=list)
    source_terms: list[str] = field(default_factory=list)
    company_name: str = ""
    max_paragraph_words: int = 200
    offer: bool = False                          # D-088: an automation offer from the sheet, which cites no claim


def paragraphs(body: str) -> list[str]:
    return [b.strip() for b in re.split(r"\n\s*\n", (body or "").strip()) if b.strip()]


def words(text: str) -> int:
    return len(re.findall(r"\S+", text or ""))


def _has_term(text: str, term: str) -> bool:
    return re.search(rf"(?<![a-z]){re.escape(term.lower())}(?![a-z])", text.lower()) is not None


def check_text(subject: str, body: str, cited: list[str], ctx: CheckContext) -> list[str]:
    problems = []
    n = words(body)
    if n > ctx.max_words:
        problems.append(f"body has {n} words; the limit is {ctx.max_words}")
    problems += content_problems(f"{subject} {body}", cited, ctx, allowed_urls=ctx.proof_urls)
    long = [words(p) for p in paragraphs(body) if words(p) > ctx.max_paragraph_words]
    if long:
        problems.append(f"a paragraph has {max(long)} words; write short paragraphs of at most {ctx.max_paragraph_words} "
                        "words separated by blank lines")
    if ctx.readiness == Readiness.L1 and "?" not in body:
        problems.append("an L1 (validation-first) draft must put the opportunity as a question")
    return problems


def content_problems(text: str, cited: list[str], ctx: CheckContext, *, allowed_urls: set[str],
                     links_allowed: bool = True) -> list[str]:
    """The rules on what a text may say, shared by the email and the LinkedIn texts (D-063): approved claims only,
    numbers from them, links only to `allowed_urls`, no unevidenced urgency or return, no review sources."""
    problems = []
    unknown = [k for k in cited if k not in ctx.claims]
    if unknown:
        problems.append(f"cites {', '.join(unknown)}, which {'is' if len(unknown) == 1 else 'are'} not approved claims")
    if not ctx.offer and not [k for k in cited if k in ctx.claims]:
        problems.append("cites no approved company-specific claim")
    allowed = numbers_in(" ".join([ctx.claims[k] for k in cited if k in ctx.claims] + [ctx.proof_text]))
    stray = sorted({format(x, "f") for x in numbers_in(text) - allowed}, key=float)
    if stray:
        problems.append(f"numbers not found in the cited claims or proof: {', '.join(stray)}")
    links = [u.rstrip(".,;:!?\"'") for u in URL_RE.findall(text)]
    bad = [u for u in links if u not in allowed_urls]
    if bad:
        problems.append(f"links to {', '.join(bad)}, which is not the cited proof" if links_allowed else
                        f"links to {', '.join(bad)}; no links are allowed here")
    if not ctx.urgency_evidenced:
        hits = [t for t in ctx.urgency_terms if _has_term(text, t)]
        if hits:
            problems.append(f"urgency language ({', '.join(hits)}) without evidenced urgency")
    if not ctx.economics_computed:
        hits = [t for t in ctx.roi_terms if _has_term(text, t)]
        if hits:
            problems.append(f"return or guarantee language ({', '.join(hits)}) without computed economics")
    own = (ctx.company_name or "").lower()
    hits = [t for t in ctx.source_terms if _has_term(text, t) and not _has_term(own, t)]
    if hits:
        problems.append(f"names a review source, rating or review count ({', '.join(hits)}); say what customers mention instead")
    return problems


def content_hash(recipient: str | None, subject: str, body: str, image_sha256: str | None = None,
                 image_link: str | None = None, linkedin: tuple[str | None, str | None] | None = None) -> str:
    """What an approval binds. Without an image the hash is the one drafts had before images existed (D-058); without a
    link, the one images had before links (D-060); without LinkedIn texts, the one drafts had before them (D-063)."""
    parts = [(recipient or "").lower(), subject, body] + ([image_sha256] if image_sha256 else []) + \
        ([image_link] if image_sha256 and image_link else [])
    if linkedin and any(linkedin):
        parts += ["linkedin", linkedin[0] or "", linkedin[1] or ""]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def linkedin_texts(row: dict) -> tuple[str | None, str | None] | None:
    note, message = row.get("linkedin_note"), row.get("linkedin_message")
    return (note, message) if note or message else None


def draft_hash(row: dict) -> str:
    """The whole version (email and LinkedIn texts): the draft's stored `content_hash`, checked for integrity. A
    LinkedIn-route draft approved before its address was known binds no recipient (D-063, `recipient_bound`)."""
    inc = bool(row.get("include_image"))
    recipient = row["recipient"] if row.get("recipient_bound", True) else None
    return content_hash(recipient, row["subject"], row["body"], row.get("image_sha256") if inc else None,
                        row.get("image_link") if inc else None, linkedin_texts(row))


def email_hash(row: dict) -> str:
    """What an email approval binds (D-063, operator 2026-12-11: the email and the LinkedIn DM are approved separately):
    the recipient when bound, subject, body, and the image and its link when ticked. For a draft without LinkedIn texts
    it equals `draft_hash`, so approvals made before the split stay valid."""
    inc = bool(row.get("include_image"))
    recipient = row["recipient"] if row.get("recipient_bound", True) else None
    return content_hash(recipient, row["subject"], row["body"], row.get("image_sha256") if inc else None,
                        row.get("image_link") if inc else None)


def linkedin_hash(row: dict) -> str | None:
    """What a LinkedIn approval binds: the connection note and the first message."""
    texts = linkedin_texts(row)
    if texts is None:
        return None
    return hashlib.sha256(json.dumps(["linkedin", texts[0] or "", texts[1] or ""], ensure_ascii=False).encode()).hexdigest()


# ---------------------------------------------------------------- context shared by the task and review
@dataclass
class DraftInputs:
    opp: dict
    company: dict
    verification: dict
    solution: dict
    usable: dict[str, sales.UsableClaim]
    assessment: dict[str, dict]
    readiness: sales.ReadinessResult
    buyer: dict | None                          # contact row with fit and best email
    proof: dict | None                          # registry entry of the trust item, when it exists
    context: dict = field(default_factory=dict)  # D-088: the sheet's other columns for this company (the operator's notes)


def gather(db: Database, cfg: EngineConfig, opportunity_id: str) -> DraftInputs:
    opp = db.one("SELECT * FROM engine_opportunities WHERE id=%s", (opportunity_id,))
    co = db.one("SELECT * FROM engine_companies WHERE id=%s", (opp["company_id"],))
    ver = db.one("SELECT * FROM engine_verifications WHERE opportunity_id=%s ORDER BY created_at DESC LIMIT 1", (opportunity_id,))
    sol = db.one("SELECT * FROM engine_solutions WHERE opportunity_id=%s ORDER BY created_at DESC LIMIT 1", (opportunity_id,))
    if ver is None or sol is None:
        raise DraftError("the opportunity has no verification or solution yet")
    usable = sales.usable_claims(db, opportunity_id)
    assessment = sales.assess(opp, ver, sol, usable)
    buyer = db.one("SELECT ct.*, oc.fit, oc.relevance, em.id AS email_id, em.email, em.status AS email_status, em.source AS email_source "
                   "FROM engine_opportunity_contacts oc JOIN engine_contacts ct ON ct.id=oc.contact_id "
                   "LEFT JOIN LATERAL (SELECT * FROM engine_contact_emails e WHERE e.contact_id=ct.id "
                   "ORDER BY (e.status='VALID') DESC, (e.source='operator') DESC, e.created_at DESC LIMIT 1) em ON true "
                   "WHERE oc.opportunity_id=%s AND oc.is_buyer", (opportunity_id,))
    ready = sales.readiness(company=co, opp=opp, verification=ver, solution=sol, usable=usable, sales=assessment, buyer=buyer, cfg=cfg)
    item = assessment["trust"]["item"]
    proof = item["registry"] if item and item.get("status") == "exists" else None
    note = db.one("SELECT extra FROM engine_company_notes WHERE campaign_id=%s AND company_id=%s", (opp["campaign_id"], co["id"]))
    return DraftInputs(opp, co, ver, sol, usable, assessment, ready, buyer, proof, (note or {}).get("extra") or {})


def deliverable(buyer: dict | None) -> bool:
    """A recipient that may be approved: verified by the mail server, or entered by the operator themself."""
    return bool(buyer and buyer.get("email") and (buyer["email_status"] == "VALID" or buyer["email_source"] == "operator"))


def check_context(d: DraftInputs, cfg: EngineConfig, readiness: Readiness, cited_proof: bool) -> CheckContext:
    proof_text, urls = "", set()
    if cited_proof and d.proof:
        proof_text = " ".join([d.proof.get("title") or ""] + [f"{s['value']} {s['label']}" for s in d.proof.get("stats", [])])
        urls = {d.proof["url"]}
    return CheckContext(readiness=readiness,
                        claims={k: " ".join([c.text] + [s["quote"] for s in c.sources]) for k, c in d.usable.items()},
                        proof_text=proof_text, proof_urls=urls,
                        urgency_evidenced=d.assessment["urgency"]["status"] == "evidenced",
                        economics_computed=d.solution["economics"]["roi"] == "computed", max_words=cfg.outreach.max_words,
                        urgency_terms=cfg.outreach.urgency_terms, roi_terms=cfg.outreach.roi_terms,
                        source_terms=cfg.outreach.source_terms, company_name=d.company.get("name") or "",
                        max_paragraph_words=cfg.outreach.max_paragraph_words, offer=asks(d.opp))


# ---------------------------------------------------------------- the task
def draft_task(campaign_id: str, company_id: str, opportunity_id: str) -> TaskSpec:
    return TaskSpec(campaign_id=campaign_id, company_id=company_id, stage=Stage.BUYER, kind="draft",
                    objective="Assess readiness and draft one outreach proposition for human review",
                    idempotency_key=f"draft:{campaign_id}:{opportunity_id}", scope={"opportunity_id": opportunity_id})


def queue_draft(db: Database, campaign_id: str, company_id: str, opportunity_id: str) -> dict[str, Any]:
    tid, created = enqueue(db, draft_task(campaign_id, company_id, opportunity_id))
    return {"queued": created, "task_id": tid}


@dataclass
class DraftDeps:
    llm: LLMGateway | None
    budget: EngineBudget
    cfg: EngineConfig
    today: Callable[[], dt.date] = dt.date.today
    on_drafted: Callable[[str], Any] | None = None     # D-058: queue the workflow image for a draft that has none


FRAMING = {
    Readiness.L1: "L1 validation-first: present the opportunity as a hypothesis or a question. Never say the company has "
                  "the problem; say what was observed and ask whether it matches their experience.",
    Readiness.L2: "L2 evidence-supported: a personalised value proposition grounded in the cited observations. Keep "
                  "observations and hypotheses clearly apart.",
    Readiness.L3: "L3 high conviction: a direct commercial proposal, still citing only the evidence given.",
}


def brief_lines(d: DraftInputs, today: dt.date, level: Readiness, *, head: list[str], limits: list[str]) -> list[str]:
    """What the model is told about the company, the opportunity and the approved claims; shared by the email and the
    LinkedIn texts (D-063). `head` comes first after the company lines (the id to echo); `limits` before the claims."""
    item = d.assessment["trust"]["item"]
    trust_line = ("none" if item is None else
                  f"real proof: {d.proof['title'] or d.proof['key']} ({d.proof['url']}); figures, verbatim only: "
                  + "; ".join(f"{s['value']} {s['label']}" for s in d.proof.get("stats", [])) if d.proof else
                  f"proposed, does not exist yet (offer it, never say it exists): {item.get('description') or item['kind']}")
    b = d.buyer
    rule = ("There are no approved claims: return claims as an empty list, state nothing about the company as fact, "
            "name the automation as something common for businesses like theirs and ask whether it applies.")
    if d.opp.get("sheet_offer") == "general":
        offer = ["Offer mode (D-089): the operator's sheet names no specific automation for this company. Choose one "
                 "high-leverage automation that is common for a business of the kind the operator's notes describe "
                 "(industry, business model); if the notes say nothing about the business, choose one that fits most "
                 "small companies, such as answering repeated customer questions. " + rule]
    elif asks(d.opp):
        offer = [f"Offer mode (D-088): {d.opp['title']} comes from the operator's sheet, not a fact about the company. "
                 f"Why it fits businesses like theirs (a hint, not a fact): {d.opp['value_hypothesis']}. " + rule]
    else:
        offer = []
    context = ([("Operator's notes from the sheet (context for the angle and tone; never state them as facts, and "
                 "use no number from them): " + "; ".join(f"{k}: {v}" for k, v in d.context.items()))[:1500]]
               if d.context else [])
    return company_lines(d.company, today) + head + offer + context + [
        f"Readiness: {FRAMING[level]}",
        f"Recipient: {b['full_name'] + ', ' + b['role'] if b else 'no named person yet: greet the team neutrally'}",
        f"Opportunity: {d.opp['title']} | current state: {d.opp['current_state']} | desired state: {d.opp['desired_state']}",
        f"Proposed change: {d.solution['proposed_process']} | outcome: {d.solution['outcome']}",
        f"Urgency: {d.assessment['urgency']['status']} ({d.assessment['urgency']['note'][:200]})",
        f"Economics: {d.solution['economics']['roi']}",
        # D-056: the qualitative (E1) value only; scenario figures (E2) are operator-only and never reach a draft
        f"Value in plain terms (no figures): {_value_line(d.solution['economics'])}",
        f"Trust item: {trust_line}",
        *limits,
        "Approved claims (cite by K label; nothing else may be stated as fact):",
        *[f"{k} {c.text} | quotes: " + "; ".join(f"\"{s['quote']}\"" for s in c.sources) for k, c in d.usable.items()]]


def new_angle_brief(db: Database, draft_id: str, row: dict) -> str:
    """D-099 (operator: "i want a fresh new perspective another angle of automation business rather than proposing same
    automation in different words"): Regenerate offers a different automation. The model is told what every earlier
    version offered and the sheet's other items for this company, and asks about the new one rather than stating it."""
    seen = db.all("SELECT subject, body FROM engine_draft_versions WHERE draft_id=%s ORDER BY version", (draft_id,))
    earlier = {(v["subject"], v["body"]) for v in seen} | {(row["subject"], row["body"])}
    listed = " || ".join(f"subject: {s} | body: {b[:400]}" for s, b in sorted(earlier))
    items = db.all("SELECT text, angle FROM engine_pain_points WHERE company_id=%s AND campaign_id=%s ORDER BY seq",
                   (row["company_id"], row["campaign_id"]))
    sheet = "; ".join(i["text"] + (f" (how it could help: {i['angle']})" if i["angle"] else "") for i in items)
    return ("NEW ANGLE (D-099): the operator pressed Regenerate because they want a different automation, not the same one "
            "reworded. Earlier versions offered the automations in these emails; do not offer the same automation, process "
            f"or outcome again: {listed[:3000]}. Choose a different automation for this business. First choice: an item "
            "from the operator's sheet that no earlier version used"
            + (f" ({sheet[:1500]})" if sheet else " (the sheet has none)")
            + ". Otherwise a different high-leverage automation that is common for businesses like theirs, for example "
            "answering repeated customer questions, chasing documents or approvals, putting scattered know-how in one "
            "searchable place, or preparing routine reports. The Opportunity and Proposed change lines below describe the "
            "earlier angle: do not reuse them. The new automation has no cited evidence: return claims as an empty list, "
            "state nothing about the company as fact, name the automation as something common for businesses like theirs "
            "and ask whether it applies. Use a new subject and opening too.")


def make_handlers(deps: DraftDeps) -> dict[str, Handler]:
    def draft(ctx: TaskContext) -> dict[str, Any]:
        oid = ctx.task["scope"]["opportunity_id"]
        redraft_of = ctx.task["scope"].get("redraft_of")       # D-057: a new version of an existing draft, not a new draft
        feedback: list[str] = []
        if redraft_of:
            row = ctx.db.one("SELECT status, subject, body, email_rejected_reason, company_id, campaign_id FROM engine_drafts "
                             "WHERE id=%s AND opportunity_id=%s", (redraft_of, oid))
            if row is None or row["status"] in (DraftStatus.REJECTED, DraftStatus.SENT):
                raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS,
                               "the draft to redraft is gone, rejected or sent")
            if row["email_rejected_reason"]:          # the operator rejected the last version: their reason guides this one
                feedback = [f"The operator rejected the previous version for this reason: {row['email_rejected_reason']}. "
                            f"Write a different version that addresses it."]
            feedback.append(new_angle_brief(ctx.db, redraft_of, row))
        else:
            if ctx.db.one("SELECT 1 AS x FROM engine_drafts WHERE opportunity_id=%s", (oid,)):
                return {"skipped": "the opportunity already has a draft"}
            opp = ctx.db.one("SELECT state FROM engine_opportunities WHERE id=%s", (oid,))
            if opp is None or opp["state"] != OpportunityState.CANDIDATE:
                raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, "the opportunity is not an open candidate")
        try:
            d = gather(ctx.db, deps.cfg, oid)
        except DraftError as exc:
            raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, str(exc))
        with ctx.db.tx() as c:
            c.execute("UPDATE engine_opportunities SET desire=%s, urgency=%s, trust=%s, readiness=%s, readiness_notes=%s, "
                      "updated_at=now() WHERE id=%s",
                      (J(d.assessment["desire"]), J(d.assessment["urgency"]), J(d.assessment["trust"]),
                       d.readiness.level.value if d.readiness.level else None, J(d.readiness.missing), oid))
        sheet = None if redraft_of else draft_for(ctx.db, str(d.opp["campaign_id"]), str(d.company["id"]),
                                                  d.buyer["full_name"] if d.buyer else None)
        mine = bool(sheet and sheet["subject"] and sheet["body"])     # D-102: the sheet's email, word for word
        if d.readiness.level is None and not mine:
            note = "not ready for outreach; " + ("the draft is unchanged" if redraft_of else "no draft written")
            return {"readiness": None, "missing": d.readiness.missing, "note": note}
        level = d.readiness.level or Readiness.L1
        if mine:
            out, model, version, notes = sheet_output(d, sheet), None, None, ["the email is the one in your sheet (D-102)"]
        else:
            if deps.llm is None:
                raise StopTask(TaskStatus.FAILED, TerminationReason.PROVIDER_UNAVAILABLE, "no model gateway configured")
            payload = "\n".join(brief_lines(d, deps.today(), level, head=[f"opportunity_id: {oid}", *feedback], limits=[
                f"Word limit for the body: {deps.cfg.outreach.max_words}; for each paragraph: "
                f"{deps.cfg.outreach.max_paragraph_words}"]))

            def semantic(out: DraftOutput) -> list[str]:
                errs = [] if out.opportunity_id == oid else [f"opportunity_id must be {oid}"]
                if out.proof and d.proof is None:
                    errs.append("proof is true but the trust item is not existing proof")
                checks = check_context(d, deps.cfg, level, out.proof)
                if redraft_of:                      # D-099: a new automation has no evidence, so it is asked, not stated
                    checks = with_changes(checks, offer=True)
                return errs + check_text(out.subject, out.body, out.claims, checks)

            prompt = load_file_prompt(WORKER)
            res = engine_llm.structured(deps.llm, deps.budget, ctx.spend, worker=WORKER, instructions=prompt.text, sources=[],
                                        payload=payload, output_model=DraftOutput, tier=deps.cfg.outreach.model_tier,
                                        max_tokens=deps.cfg.outreach.max_tokens, prompt_version=prompt.version, semantic=semantic)
            out, model, version, notes = res.output, res.model, res.prompt_version, retry_note(WORKER, res)
        if redraft_of:
            result = replace(ctx, deps.cfg, d, out, level, model, version, notes, redraft_of)
        else:
            result = store(ctx, d, out, level, model, version, notes,
                           include_image=deps.cfg.outreach.images.default_included, sheet=sheet, sheet_email=mine)
        if deps.on_drafted is not None:
            result["image"] = deps.on_drafted(result["draft_id"])
        if not redraft_of:                  # D-063: a buyer already on the LinkedIn route gets the note and first message
            from dentrebair.engine.linkedin_texts import queue_if_planned
            result["linkedin_texts"] = queue_if_planned(ctx.db, oid)
        return result

    return {"draft": draft}


def _names(d: DraftInputs) -> tuple[str | None, str]:
    """The contact's name and the company's, for the placeholders in the sheet's texts."""
    return d.buyer["full_name"] if d.buyer else None, d.company["name"].split("|")[0].strip()


def sheet_output(d: DraftInputs, sheet: dict) -> DraftOutput:
    """D-102: the sheet's email as the draft, with [First name] and [Company] filled in. Not a model's output, so not
    validated as one: its checks are shown as warnings (`warnings`)."""
    return DraftOutput.model_construct(
        opportunity_id=str(d.opp["id"]), subject=fill(sheet["subject"], *_names(d)), body=fill(sheet["body"], *_names(d)),
        claims=[], proof=False, arguments=Arguments.model_construct(desire="from your sheet", urgency="from your sheet",
                                                                    trust="from your sheet"))


def store(ctx: TaskContext, d: DraftInputs, out: DraftOutput, level: Readiness, model: str | None, version: str | None,
          notes: list[str], include_image: bool = False, sheet: dict | None = None, sheet_email: bool = False) -> dict[str, Any]:
    """The first version. `sheet`: the sheet's texts for this contact (D-102); its LinkedIn note and first message, when
    given, are stored with the email, and `sheet_email` marks the email as the sheet's own."""
    oid = str(d.opp["id"])
    recipient = d.buyer["email"] if deliverable(d.buyer) else None
    cited = _cited(d, out)
    note = fill(sheet["linkedin_note"], *_names(d)) if sheet else None
    message = fill(sheet["linkedin_message"], *_names(d)) if sheet else None
    h = draft_hash({"recipient": recipient, "subject": out.subject, "body": out.body, "linkedin_note": note,
                    "linkedin_message": message})
    with ctx.db.tx() as c:
        did = str(c.execute(
            "INSERT INTO engine_drafts(opportunity_id, company_id, campaign_id, task_id, contact_id, contact_email_id, recipient, "
            "readiness, subject, body, claims, proof, arguments, content_hash, status, model, prompt_version, include_image, "
            "linkedin_note, linkedin_message, sheet_email, sheet_linkedin) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (oid, d.company["id"], ctx.task["campaign_id"], ctx.task["id"], d.buyer["id"] if d.buyer else None,
             d.buyer["email_id"] if recipient else None, recipient, level.value, out.subject, out.body, J(cited),
             J([d.proof] if out.proof and d.proof else []), J(out.arguments.to_json()), h, DraftStatus.READY.value, model,
             version, include_image, note, message, sheet_email, bool(note or message))).fetchone()["id"])
        c.execute("INSERT INTO engine_draft_versions(draft_id, version, subject, body, recipient, content_hash, edited_by, "
                  "linkedin_note, linkedin_message) VALUES (%s,1,%s,%s,%s,%s,%s,%s,%s)",
                  (did, out.subject, out.body, recipient, h, "engine:sheet" if sheet_email else "engine:draft", note, message))
        c.execute("UPDATE engine_opportunities SET contact_pending=%s WHERE id=%s", (recipient is None, oid))
        transition_opportunity(c, oid, OpportunityState.READY_FOR_REVIEW, actor="engine:draft")
        audit(c, "engine:draft", "engine:drafted", "engine_draft", did, {"readiness": level.value, "claims": [x["label"] for x in cited],
                                                                       "contact_pending": recipient is None, "notes": notes})
    return {"draft_id": did, "readiness": level.value, "words": words(out.body), "contact_pending": recipient is None,
            "claims": [x["label"] for x in cited], "missing_for_next_level": d.readiness.missing}


def _cited(d: DraftInputs, out: DraftOutput) -> list[dict]:
    return [{"claim_id": d.usable[k].id, "label": k, "text": d.usable[k].text, "sources": d.usable[k].sources}
            for k in dict.fromkeys(out.claims) if k in d.usable]


def replace(ctx: TaskContext, cfg: EngineConfig, d: DraftInputs, out: DraftOutput, level: Readiness, model: str | None,
            version: str | None, notes: list[str], draft_id: str) -> dict[str, Any]:
    """A redraft (D-057): the model's text becomes the next version of the same draft. The recipient the operator set is
    kept, any approval is void (as for an edit) and every check runs again."""
    cited = _cited(d, out)
    with ctx.db.tx() as c:
        row = _draft(c, draft_id)
        if row["status"] in (DraftStatus.REJECTED, DraftStatus.SENT):
            raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, "the draft was rejected or sent meanwhile")
        try:
            _frozen(c, row)
        except DraftError as exc:
            raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, str(exc))
        v = _new_version(c, row, subject=out.subject, body=out.body, recipient=row["recipient"], email_id=row["contact_email_id"],
                         actor="engine:redraft", why="redrafted")
        c.execute("UPDATE engine_drafts SET readiness=%s, claims=%s, proof=%s, arguments=%s, model=%s, prompt_version=%s, "
                  "task_id=%s, sheet_email=false, updated_at=now() WHERE id=%s",
                  (level.value, J(cited), J([d.proof] if out.proof and d.proof else []), J(out.arguments.to_json()), model, version,
                   ctx.task["id"], draft_id))
        audit(c, "engine:redraft", "engine:redrafted", "engine_draft", draft_id,
              {"version": v, "readiness": level.value, "claims": [x["label"] for x in cited], "notes": notes})
    with ctx.db.tx() as c:
        status, found = _recheck(c, ctx.db, cfg, draft_id)
    return {"draft_id": draft_id, "version": v, "status": status, "problems": found, "readiness": level.value,
            "words": words(out.body)}


def queue_redraft(db: Database, draft_id: str, *, actor: str) -> dict[str, Any]:
    """Queue a fresh model draft as the next version of this draft (D-057). A second click while it is queued
    or running returns the same task; once it has finished, each click asks again."""
    with db.tx() as c:
        row = _draft(c, draft_id)
        if row["status"] == DraftStatus.REJECTED:
            raise DraftError("a rejected draft cannot be redrafted")
        _frozen(c, row)
        audit(c, actor, "engine:redraft_requested", "engine_draft", draft_id, {"version": row["version"]})
    spec = TaskSpec(campaign_id=str(row["campaign_id"]), company_id=str(row["company_id"]), stage=Stage.BUYER, kind="draft",
                    objective="Redraft the outreach email as a new version for human review",
                    idempotency_key=repeat_key(db, f"redraft:{draft_id}:v{row['version']}"),
                    scope={"opportunity_id": str(row["opportunity_id"]), "redraft_of": draft_id})
    tid, created = enqueue(db, spec)
    return {"queued": created, "task_id": tid}


# ---------------------------------------------------------------- review actions (web page)
def _draft(c, draft_id: str) -> dict:
    row = c.execute("SELECT * FROM engine_drafts WHERE id=%s FOR UPDATE", (draft_id,)).fetchone()
    if row is None:
        raise DraftError("draft not found")
    return row


def _frozen(c, row: dict) -> None:
    """A sent draft never changes (D-053), nor one whose live send is still being confirmed against the Sent folder."""
    if row["status"] == DraftStatus.SENT:
        raise DraftError("this email was sent; it can no longer be changed")
    if c.execute("SELECT 1 AS x FROM outbox WHERE engine_draft_id=%s AND NOT dry_run AND status IN ('SENDING','UNCERTAIN')",
                 (row["id"],)).fetchone():
        raise DraftError("a send of this draft is still being confirmed; wait for the Sent-folder check")


def problems(db: Database, cfg: EngineConfig, draft: dict, part: str | None = None) -> list[str]:
    """Every check on the draft as it stands now: the text, its claims (still approved?), the opportunity, the recipient.
    `part`: 'email' or 'linkedin' for one part's checks only (they are approved separately); None for both."""
    d = gather(db, cfg, str(draft["opportunity_id"]))
    from dentrebair.engine.linkedin_texts import problems as linkedin_problems     # D-063: the note and first message
    if part == "linkedin":
        return linkedin_problems(db, cfg, draft, d)
    out = [] if draft.get("sheet_email") else _email_checks(d, cfg, draft)           # D-102: the sheet's email only warns
    if d.opp["verdict"] not in sales.VERIFIED:
        out.append(f"the opportunity's verdict is now {d.opp['verdict']}")
    return out if part == "email" else out + linkedin_problems(db, cfg, draft, d)


def _email_checks(d: DraftInputs, cfg: EngineConfig, draft: dict) -> list[str]:
    labels = [c["label"] for c in draft["claims"]]
    out = check_text(draft["subject"], draft["body"], labels,
                     check_context(d, cfg, Readiness(draft["readiness"]), bool(draft["proof"])))
    gone = [c["label"] for c in draft["claims"] if c["label"] not in d.usable or d.usable[c["label"]].id != c["claim_id"]]
    if gone:
        out.append(f"claims no longer approved: {', '.join(gone)}")
    return out


def warnings(db: Database, cfg: EngineConfig, draft: dict) -> dict[str, list[str]]:
    """D-102: what the checks say about the sheet's own texts, shown beside them but never blocking Send (operator,
    2026-12-14). A placeholder still in the text is named so it is filled before sending."""
    if not (draft.get("sheet_email") or draft.get("sheet_linkedin")):
        return {"email": [], "linkedin": []}
    d = gather(db, cfg, str(draft["opportunity_id"]))
    from dentrebair.engine.linkedin_texts import soft_problems

    def left(*texts: str | None) -> list[str]:
        return [f"still a placeholder: {p}; edit it before sending" for p in placeholders(*texts)]
    return {"email": left(draft["subject"], draft["body"]) + _email_checks(d, cfg, draft) if draft.get("sheet_email") else [],
            "linkedin": left(draft.get("linkedin_note"), draft.get("linkedin_message")) + soft_problems(db, cfg, draft, d)
            if draft.get("sheet_linkedin") else []}


def _recheck(c, db: Database, cfg: EngineConfig, did: str) -> tuple[str, list[str]]:
    """The draft's status is the email's (the LinkedIn texts have their own approval and checks): blocked by a failing
    check, approved while its email approval still matches, otherwise ready."""
    row = _draft(c, did)
    found = problems(db, cfg, row, part="email")
    if row["status"] in (DraftStatus.REJECTED, DraftStatus.SENT):      # final: the checks are reported, the status kept
        return row["status"], found
    ap = c.execute("SELECT content_hash FROM engine_draft_approvals WHERE draft_id=%s AND part='email' AND status='active'",
                   (did,)).fetchone()
    still = row["status"] == DraftStatus.APPROVED and ap is not None and ap["content_hash"] == email_hash(row)
    status = DraftStatus.BLOCKED if found else DraftStatus.APPROVED if still else DraftStatus.READY
    c.execute("UPDATE engine_drafts SET status=%s, problems=%s, updated_at=now() WHERE id=%s", (status.value, J(found), did))
    return status.value, found


def linkedin_locked(c, row: dict) -> bool:
    """Once the connection request's campaign has started, ReachHunt holds the note and first message as approved."""
    r = c.execute("SELECT inviting_at FROM engine_linkedin_outreach WHERE opportunity_id=%s", (row["opportunity_id"],)).fetchone()
    return bool(r and r["inviting_at"])


def _new_version(c, row: dict, *, subject: str, body: str, recipient: str | None, email_id: str | None, actor: str, why: str,
                 image: tuple[str, str, str | None] | None = None,
                 linkedin: tuple[str | None, str | None] | None = None, include_image: bool | None = None) -> int:
    """`image`: (image id, sha256, link) to attach; by default the draft keeps its current image and link. The image and
    its link are part of the email (and the hash) only while the image box is ticked (`include_image`, by default the
    draft's own). `linkedin`: (note, first message) to set (D-063); by default the draft keeps its own.
    Only the part that changed loses its approval: a new email voids the email approval, new LinkedIn texts the
    LinkedIn one (operator, 2026-12-11), and a part's rejection is cleared by a new version of that part."""
    image_id, image_sha, link = image if image else (row.get("image_id"), row.get("image_sha256"), row.get("image_link"))
    note, message = linkedin if linkedin is not None else (row.get("linkedin_note"), row.get("linkedin_message"))
    inc = bool(row.get("include_image")) if include_image is None else include_image
    new = {**row, "subject": subject, "body": body, "recipient": recipient, "image_sha256": image_sha, "image_link": link,
           "include_image": inc, "linkedin_note": note, "linkedin_message": message}
    email_changed = email_hash(new) != email_hash(row)
    li_changed = (note, message) != (row.get("linkedin_note"), row.get("linkedin_message"))
    if li_changed and linkedin_locked(c, row):
        raise DraftError("the connection request has gone and ReachHunt's campaign holds this note and first message, "
                         "so they cannot change now; reject the LinkedIn DM to stop the campaign")
    if not email_changed and not li_changed:
        if image and (str(image_id), image_sha, link) != (str(row.get("image_id")), row.get("image_sha256"), row.get("image_link")):
            c.execute("UPDATE engine_drafts SET image_id=%s, image_sha256=%s, image_link=%s, updated_at=now() WHERE id=%s",
                      (image_id, image_sha, link, row["id"]))      # not in the email while unticked: no new version
        return row["version"]
    bound = True if email_changed else row.get("recipient_bound", True)
    new["recipient_bound"] = bound
    h = draft_hash(new)
    v = row["version"] + 1
    parts = (["email"] if email_changed else []) + (["linkedin"] if li_changed else [])
    c.execute("UPDATE engine_draft_approvals SET status='invalidated', invalidated_reason=%s WHERE draft_id=%s "
              "AND status='active' AND part = ANY(%s)", (f"{why}: version {v} by {actor}", row["id"], parts))
    c.execute("UPDATE engine_drafts SET subject=%s, body=%s, recipient=%s, contact_email_id=%s, content_hash=%s, version=%s, "
              "image_id=%s, image_sha256=%s, image_link=%s, include_image=%s, linkedin_note=%s, linkedin_message=%s, "
              "recipient_bound=%s, email_rejected_reason=CASE WHEN %s THEN NULL ELSE email_rejected_reason END, "
              "linkedin_rejected_reason=CASE WHEN %s THEN NULL ELSE linkedin_rejected_reason END, updated_at=now() WHERE id=%s",
              (subject, body, recipient, email_id, h, v, image_id, image_sha, link, inc, note, message, bound,
               email_changed, li_changed, row["id"]))
    c.execute("INSERT INTO engine_draft_versions(draft_id, version, subject, body, recipient, content_hash, edited_by, "
              "image_sha256, image_link, include_image, linkedin_note, linkedin_message) "
              "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
              (row["id"], v, subject, body, recipient, h, actor, image_sha, link, inc, note, message))
    if email_changed:
        opp = c.execute("SELECT state FROM engine_opportunities WHERE id=%s", (row["opportunity_id"],)).fetchone()
        if opp["state"] == OpportunityState.APPROVED:
            transition_opportunity(c, str(row["opportunity_id"]), OpportunityState.READY_FOR_REVIEW, actor=actor)
    audit(c, actor, f"engine:draft_{why}", "engine_draft", str(row["id"]), {"version": v, "hash": h, "parts": parts})
    return v


def edit(db: Database, cfg: EngineConfig, draft_id: str, *, subject: str, body: str, actor: str,
         linkedin_note: str | None = None, linkedin_message: str | None = None) -> dict:
    """AT-44: a new version; any approval is void; the checks run again on the new text. The LinkedIn note and first
    message (D-063) are edited with the email when given; None keeps them as they are."""
    subject, body = subject.strip(), body.strip()
    if not subject or not body:
        raise DraftError("subject and body are required")
    with db.tx() as c:
        row = _draft(c, draft_id)
        if row["status"] == DraftStatus.REJECTED:
            raise DraftError("a rejected draft cannot be edited")
        _frozen(c, row)
        linkedin = None
        if linkedin_note is not None or linkedin_message is not None:
            note = (linkedin_note if linkedin_note is not None else row["linkedin_note"] or "").strip() or None
            message = (linkedin_message if linkedin_message is not None else row["linkedin_message"] or "").strip() or None
            linkedin = (note, message)
        v = _new_version(c, row, subject=subject, body=body, recipient=row["recipient"], email_id=row["contact_email_id"],
                         actor=actor, why="edited", linkedin=linkedin)
    with db.tx() as c:
        status, found = _recheck(c, db, cfg, draft_id)
    return {"version": v, "status": status, "problems": found}


def apply_sheet(db: Database, cfg: EngineConfig, draft_id: str, *, actor: str) -> list[str]:
    """D-116: the sheet was uploaded again with new texts: they replace the draft's, as a new version, for each part
    that has not gone yet. The email changes unless it was sent (or a send is being confirmed); the note and first
    message unless LinkedIn was started. A part whose text changed loses its approval. Returns the parts changed."""
    from dentrebair.engine.sheet import draft_for, fill
    with db.tx() as c:
        row = _draft(c, draft_id)
        if row["status"] in (DraftStatus.REJECTED, DraftStatus.SENT):
            return []
        try:
            _frozen(c, row)
        except DraftError:
            return []
        who = c.execute("SELECT full_name FROM engine_contacts WHERE id=%s", (row["contact_id"],)).fetchone() \
            if row["contact_id"] else None
        co = c.execute("SELECT name FROM engine_companies WHERE id=%s", (row["company_id"],)).fetchone()
        names = (who["full_name"] if who else None, co["name"].split("|")[0].strip())
        sheet = draft_for(db, str(row["campaign_id"]), str(row["company_id"]), names[0])
        if sheet is None:
            return []
        subject, body = row["subject"], row["body"]
        if sheet["subject"] and sheet["body"]:
            subject, body = fill(sheet["subject"], *names), fill(sheet["body"], *names)
        linkedin = None
        li = c.execute("SELECT state, inviting_at FROM engine_linkedin_outreach WHERE opportunity_id=%s",
                       (row["opportunity_id"],)).fetchone()
        started = bool(li and (li["inviting_at"] or li["state"] not in ("planned",)))
        if (sheet["linkedin_note"] or sheet["linkedin_message"]) and not started:
            linkedin = (fill(sheet["linkedin_note"], *names) or row["linkedin_note"],
                        fill(sheet["linkedin_message"], *names) or row["linkedin_message"])
        before = (row["subject"], row["body"], row["linkedin_note"], row["linkedin_message"])
        _new_version(c, row, subject=subject, body=body, recipient=row["recipient"], email_id=row["contact_email_id"],
                     actor=actor, why="sheet_updated", linkedin=linkedin)
        after = _draft(c, draft_id)
        changed = (["email"] if before[:2] != (after["subject"], after["body"]) else []) + \
            (["linkedin"] if before[2:] != (after["linkedin_note"], after["linkedin_message"]) else [])
        if changed:
            c.execute("UPDATE engine_drafts SET sheet_email = sheet_email OR %s, sheet_linkedin = sheet_linkedin OR %s "
                      "WHERE id=%s", ("email" in changed, "linkedin" in changed, draft_id))
    with db.tx() as c:
        _recheck(c, db, cfg, draft_id)
    return changed


def set_recipient(db: Database, cfg: EngineConfig, draft_id: str, *, email: str, actor: str) -> dict:
    """The operator supplies an address they know for the buyer. It is stored as operator-supplied, never as
    verified (AT-41); the recipient is part of the approved hash, so any approval is void."""
    email = email.strip().lower()
    if not EMAIL_RE.match(email):
        raise DraftError("that is not an email address")
    if is_suppressed(db, email=email):
        raise DraftError("that address or its domain is on the suppression list")
    with db.tx() as c:
        row = _draft(c, draft_id)
        if row["status"] == DraftStatus.REJECTED:
            raise DraftError("a rejected draft cannot be changed")
        _frozen(c, row)
        if row["contact_id"] is None:
            raise DraftError("no buyer was identified for this draft; there is no contact to attach the address to")
        em = c.execute("INSERT INTO engine_contact_emails(contact_id, email, status, source, note) VALUES (%s,%s,'NOT_VERIFIED','operator',%s) "
                       "ON CONFLICT (contact_id, email) DO UPDATE SET source='operator' RETURNING id",
                       (row["contact_id"], email, f"entered by {actor}")).fetchone()
        if not row["recipient_bound"]:       # D-063: a typed address is always approved again
            c.execute("UPDATE engine_drafts SET recipient_bound=true WHERE id=%s", (draft_id,))
            row = {**row, "recipient_bound": True}
        v = _new_version(c, row, subject=row["subject"], body=row["body"], recipient=email, email_id=str(em["id"]), actor=actor,
                         why="recipient")
        c.execute("UPDATE engine_opportunities SET contact_pending=false WHERE id=%s", (row["opportunity_id"],))
    with db.tx() as c:
        status, found = _recheck(c, db, cfg, draft_id)
    return {"version": v, "status": status, "problems": found}


def use_found_email(db: Database, cfg: EngineConfig, opportunity_id: str, contact_id: str, email_id: str, email: str, *,
                    actor: str) -> bool:
    """D-062: an address found later (ReachHunt) and rated valid becomes the draft's recipient as a new version. Nothing
    changes when the draft was sent or rejected, is for another person, or already has a recipient (the operator's
    choice stays). Without a draft yet, the draft task picks the address up itself.
    D-063: a LinkedIn-route draft approved without an address keeps its approval: the address is attached to the
    approved version, and only when it is rated valid, on the company's domain and not suppressed."""
    with db.tx() as c:
        c.execute("UPDATE engine_opportunities SET contact_pending=false, updated_at=now() WHERE id=%s AND EXISTS ("
                  "SELECT 1 FROM engine_opportunity_contacts WHERE opportunity_id=%s AND contact_id=%s AND is_buyer)",
                  (opportunity_id, opportunity_id, contact_id))      # D-080: another contact's address leaves it as it was
        row = c.execute("SELECT * FROM engine_drafts WHERE opportunity_id=%s FOR UPDATE", (opportunity_id,)).fetchone()
        if row is None or row["recipient"] or str(row["contact_id"]) != contact_id or \
                row["status"] in (DraftStatus.REJECTED, DraftStatus.SENT):
            return False
        if row["status"] == DraftStatus.APPROVED and not row["recipient_bound"]:
            return _attach_after_approval(c, db, row, email_id, email, actor=actor)
        _new_version(c, row, subject=row["subject"], body=row["body"], recipient=email, email_id=email_id, actor=actor,
                     why="recipient_found")
    with db.tx() as c:
        _recheck(c, db, cfg, str(row["id"]))
    return True


def _attach_after_approval(c, db: Database, row: dict, email_id: str, email: str, *, actor: str) -> bool:
    """D-063 step 6: the address joins the approved version without a new one. The approval bound the texts, not the
    recipient, so only an address that is rated valid, on the company's own domain and not suppressed is used."""
    em = c.execute("SELECT * FROM engine_contact_emails WHERE id=%s", (email_id,)).fetchone()
    co = c.execute("SELECT canonical_domain FROM engine_companies WHERE id=%s", (row["company_id"],)).fetchone()
    domain = (co or {}).get("canonical_domain")
    if em is None or em["email"] != email or em["status"] != "VALID" or not domain or email.split("@")[-1] != domain \
            or is_suppressed(db, email=email):
        audit(c, actor, "engine:recipient_not_attached", "engine_draft", str(row["id"]),
              {"email": email, "reason": "not rated valid, not on the company's domain, or suppressed"})
        return False
    c.execute("UPDATE engine_drafts SET recipient=%s, contact_email_id=%s, updated_at=now() WHERE id=%s",
              (email, email_id, row["id"]))
    audit(c, actor, "engine:recipient_attached_after_approval", "engine_draft", str(row["id"]),
          {"email": email, "version": row["version"], "hash": row["content_hash"]})
    return True


def image_problem(cfg: EngineConfig, draft: dict) -> str | None:
    """An email goes with its image only when the operator ticked the box (2026-12-10); a ticked box needs a reviewed image."""
    if draft.get("include_image") and not draft.get("image_sha256"):
        return "the image box is ticked but no reviewed image is ready: wait for it, regenerate it, or untick the box"
    return None


def set_include_image(db: Database, cfg: EngineConfig, draft_id: str, include: bool, *, actor: str) -> dict:
    """The operator's tick box: send the workflow image with this email or not. It changes the email, so it is a new
    version and voids an approval, like an edit (when an image is attached)."""
    with db.tx() as c:
        row = _draft(c, draft_id)
        if row["status"] == DraftStatus.REJECTED:
            raise DraftError("the draft was rejected")
        _frozen(c, row)
        if bool(row["include_image"]) == include:
            return {"version": row["version"], "changed": False, "needs_image": include and not row["image_sha256"]}
        c.execute("UPDATE engine_drafts SET include_image=%s WHERE id=%s", (include, draft_id))
        v = _new_version(c, row, subject=row["subject"], body=row["body"], recipient=row["recipient"],
                         email_id=row["contact_email_id"], actor=actor, why="image_ticked" if include else "image_unticked",
                         include_image=include)
        audit(c, actor, "engine:image_included" if include else "engine:image_excluded", "engine_draft", draft_id, {"version": v})
    with db.tx() as c:
        status, found = _recheck(c, db, cfg, draft_id)
    return {"version": v, "changed": True, "status": status, "needs_image": include and not row["image_sha256"]}


def recipient_problem(db: Database, draft: dict) -> str | None:
    if not draft["recipient"]:
        return "no recipient: the buyer has no verified address (contact-pending); enter one you know, or wait"
    em = db.one("SELECT * FROM engine_contact_emails WHERE id=%s", (draft["contact_email_id"],))
    if em is None or em["email"] != draft["recipient"] or not (em["status"] == "VALID" or em["source"] == "operator"):
        return "the recipient's address is not verified or operator-supplied"
    if is_suppressed(db, email=draft["recipient"]):
        return "the recipient or their domain is on the suppression list"
    return None


def approve(db: Database, cfg: EngineConfig, draft_id: str, *, actor: str, part: str = "email", find_later: bool = False,
            jurisdiction_ack: bool = False) -> str:
    """Binds this exact version of one part. `email` (the default): recipient, subject, body, and the image when ticked;
    everything is rechecked first. D-063: a draft whose buyer is on the LinkedIn route may be approved before an
    address is known; the approval then binds the email text, and an address found later is attached under
    `_attach_after_approval`'s rule. `linkedin`: the connection note and first message (`approve_linkedin`).
    D-135: `find_later` (Send selected on the list page) lets any draft without an address be approved the same way:
    the text is bound, the worker looks the address up, and only an address attached under that same rule is sent to."""
    if part == "linkedin":
        return approve_linkedin(db, cfg, draft_id, actor=actor)
    if part != "email":
        raise DraftError("unknown part to approve")
    with db.tx() as c:
        status, found = _recheck(c, db, cfg, draft_id)
    with db.tx() as c:
        row = _draft(c, draft_id)
        if row["status"] == DraftStatus.REJECTED:
            raise DraftError("the draft was rejected")
        _frozen(c, row)
        if row["email_rejected_reason"]:
            raise DraftError(f"you rejected this email ({row['email_rejected_reason']}); edit or regenerate it first")
        if found:
            raise DraftError("blocked: " + "; ".join(found))
        from dentrebair.engine.linkedin_texts import route
        unbound = not row["recipient"] and (find_later or route(db, row) is not None)
        why = None if unbound else recipient_problem(db, row)
        if why:
            raise DraftError(why)
        if draft_hash(row) != row["content_hash"]:
            raise DraftError("stored content does not match its hash; reload and review again")
        why = image_problem(cfg, row)
        if why:
            raise DraftError(why)
        opp = c.execute("SELECT state FROM engine_opportunities WHERE id=%s", (row["opportunity_id"],)).fetchone()
        if opp["state"] != OpportunityState.READY_FOR_REVIEW:
            raise DraftError(f"the opportunity is {opp['state']}, not ready for review")
        h = email_hash({**row, "recipient_bound": not unbound})
        c.execute("UPDATE engine_draft_approvals SET status='invalidated', invalidated_reason='superseded' WHERE draft_id=%s "
                  "AND part='email' AND status='active'", (draft_id,))
        aid = str(c.execute("INSERT INTO engine_draft_approvals(draft_id, part, content_hash, approved_by, jurisdiction_ack) "
                            "VALUES (%s,'email',%s,%s,%s) RETURNING id", (draft_id, h, actor, jurisdiction_ack)).fetchone()["id"])
        c.execute("UPDATE engine_drafts SET status='approved', recipient_bound=%s, updated_at=now() WHERE id=%s",
                  (not unbound, draft_id))
        transition_opportunity(c, str(row["opportunity_id"]), OpportunityState.APPROVED, actor=actor)
        audit(c, actor, "engine:draft_approved", "engine_draft", draft_id, {"hash": h, "version": row["version"],
                                                                           "recipient": row["recipient"],
                                                                           "recipient_found_later": unbound})
    return aid


def approve_linkedin(db: Database, cfg: EngineConfig, draft_id: str, *, actor: str) -> str:
    """D-063 (operator, 2026-12-11): the connection note and first message, approved on their own. The connection
    request and the first message need this approval; the email needs its own."""
    from dentrebair.engine.linkedin_texts import problems as linkedin_problems, route
    with db.tx() as c:
        row = _draft(c, draft_id)
        if row["status"] == DraftStatus.REJECTED:
            raise DraftError("the draft was rejected")
        if route(db, row) is None:
            raise DraftError("the buyer is not on the LinkedIn route")
        if not (row["linkedin_note"] and row["linkedin_message"]):
            raise DraftError("the connection note and first message are not written yet")
        if row["linkedin_rejected_reason"]:
            raise DraftError(f"you rejected these LinkedIn texts ({row['linkedin_rejected_reason']}); edit or regenerate them first")
        if draft_hash(row) != row["content_hash"]:
            raise DraftError("stored content does not match its hash; reload and review again")
        found = linkedin_problems(db, cfg, row, gather(db, cfg, str(row["opportunity_id"])))
        if found:
            raise DraftError("blocked: " + "; ".join(found))
        h = linkedin_hash(row)
        c.execute("UPDATE engine_draft_approvals SET status='invalidated', invalidated_reason='superseded' WHERE draft_id=%s "
                  "AND part='linkedin' AND status='active'", (draft_id,))
        aid = str(c.execute("INSERT INTO engine_draft_approvals(draft_id, part, content_hash, approved_by) "
                            "VALUES (%s,'linkedin',%s,%s) RETURNING id", (draft_id, h, actor)).fetchone()["id"])
        audit(c, actor, "engine:linkedin_approved", "engine_draft", draft_id, {"hash": h, "version": row["version"]})
    return aid


def reject_part(db: Database, cfg: EngineConfig, draft_id: str, part: str, *, actor: str, reason: str) -> None:
    """Reject one part's text with a reason (operator, 2026-12-11): its approval is void, nothing goes on that channel,
    and it cannot be approved again until a new version of it (edited, or regenerated with the reason given to the
    model). The prospect and the other part stay as they are."""
    if part not in ("email", "linkedin"):
        raise DraftError("unknown part to reject")
    reason = (reason or "").strip()[:500] or "rejected by the operator"
    with db.tx() as c:
        row = _draft(c, draft_id)
        if row["status"] == DraftStatus.REJECTED:
            raise DraftError("the draft was rejected")
        if part == "email":
            _frozen(c, row)
        c.execute("UPDATE engine_draft_approvals SET status='invalidated', invalidated_reason=%s WHERE draft_id=%s AND part=%s "
                  "AND status='active'", (f"{part} rejected by {actor}", draft_id, part))
        c.execute(f"UPDATE engine_drafts SET {part}_rejected_reason=%s, updated_at=now() WHERE id=%s", (reason, draft_id))
        if part == "email":
            c.execute("UPDATE engine_drafts SET status='ready' WHERE id=%s AND status='approved'", (draft_id,))
            opp = c.execute("SELECT state FROM engine_opportunities WHERE id=%s", (row["opportunity_id"],)).fetchone()
            if opp["state"] == OpportunityState.APPROVED:
                transition_opportunity(c, str(row["opportunity_id"]), OpportunityState.READY_FOR_REVIEW, actor=actor)
        audit(c, actor, f"engine:{part}_rejected", "engine_draft", draft_id, {"reason": reason, "version": row["version"]})
    with db.tx() as c:
        _recheck(c, db, cfg, draft_id)


def reject(db: Database, draft_id: str, *, actor: str, reason: str) -> None:
    with db.tx() as c:
        row = _draft(c, draft_id)
        _frozen(c, row)
        c.execute("UPDATE engine_draft_approvals SET status='invalidated', invalidated_reason=%s WHERE draft_id=%s AND status='active'",
                  (f"rejected by {actor}", draft_id))
        c.execute("UPDATE engine_drafts SET status='rejected', updated_at=now() WHERE id=%s", (draft_id,))
        opp = c.execute("SELECT state FROM engine_opportunities WHERE id=%s", (row["opportunity_id"],)).fetchone()
        if opp["state"] in (OpportunityState.READY_FOR_REVIEW, OpportunityState.APPROVED):
            transition_opportunity(c, str(row["opportunity_id"]), OpportunityState.REJECTED, actor=actor,
                                   reason=OpportunityReason.OPERATOR_REJECTED)
        c.execute("UPDATE engine_linkedin_outreach SET state='withdrawn', waiting_for=NULL, updated_at=now() "
                  "WHERE opportunity_id=%s AND state IN ('queued','adding','planned','inviting','invited','accepted','messaged','emailing')",
                  (row["opportunity_id"],))     # D-063: nothing more on LinkedIn either; the contact stays on record
        audit(c, actor, "engine:draft_rejected", "engine_draft", draft_id, {"reason": reason[:500]})


def approve_seen(db: Database, cfg: EngineConfig, draft_id: str, *, part: str, seen: str, actor: str,
                 find_later: bool = False, jurisdiction_ack: bool = False) -> None:
    """D-066 (operator, 2026-12-12): the review page has no Approve button; Send is the approval of the version on the
    operator's screen. `seen` is that version's content hash: a draft that changed since the page was opened (a
    regenerate finished, an edit in another tab) is refused, never approved unseen. An approval that still matches the
    part's content is kept. D-140: `jurisdiction_ack` (the operator's tick for a "review" country) is kept with the
    email's approval, so a send made later by the worker is checked against it."""
    row = db.one("SELECT * FROM engine_drafts WHERE id=%s", (draft_id,))
    if row is None:
        raise DraftError("draft not found")
    if not seen or seen != row["content_hash"]:
        raise DraftError("this draft changed since you opened it; reload the page and read it again")
    ap = active_approval(db, draft_id, part)
    current = email_hash(row) if part == "email" else linkedin_hash(row)
    if ap and ap["content_hash"] == current and (part != "email" or row["status"] == DraftStatus.APPROVED):
        if part == "email" and jurisdiction_ack and not ap["jurisdiction_ack"]:
            db.run("UPDATE engine_draft_approvals SET jurisdiction_ack=true WHERE id=%s", (ap["id"],))
        return
    approve(db, cfg, draft_id, actor=actor, part=part, find_later=find_later,
            jurisdiction_ack=jurisdiction_ack and part == "email")


def active_approval(db: Database, draft_id: str, part: str = "email") -> dict | None:
    return db.one("SELECT * FROM engine_draft_approvals WHERE draft_id=%s AND part=%s AND status='active'", (draft_id, part))


def cell(value: Any) -> str:
    """Spreadsheet formula injection: a cell starting with = + - @ (or a control character) is executed by Excel and
    Sheets. Drafts carry model and web text, so such cells are prefixed with an apostrophe."""
    s = "" if value is None else str(value)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


EXPORT_FIELDS = ["company", "recipient", "recipient_status", "contact", "role", "readiness", "subject", "body", "claims", "proof",
                 "approved_by", "approved_at", "content_hash"]


def export(db: Database, cfg: EngineConfig, campaign_id: str, *, actor: str) -> tuple[str, list[dict]]:
    """CSV of approved drafts whose approval matches their current content, after rechecking suppression and claims.
    Returns (csv text, excluded drafts with the reason). Exporting does not send and does not change any state."""
    rows, excluded = [], []
    for dr in db.all("SELECT d.*, co.name AS company, ct.full_name, ct.role, em.status AS email_status, em.source AS email_source "
                     "FROM engine_drafts d JOIN engine_companies co ON co.id=d.company_id LEFT JOIN engine_contacts ct ON ct.id=d.contact_id "
                     "LEFT JOIN engine_contact_emails em ON em.id=d.contact_email_id "
                     "WHERE d.campaign_id=%s AND d.status='approved' ORDER BY co.name", (campaign_id,)):
        ap = active_approval(db, str(dr["id"]))
        why = None
        if ap is None or ap["content_hash"] != email_hash(dr) or \
                draft_hash(dr) != dr["content_hash"]:
            why = "no approval for the current content"
        else:
            why = recipient_problem(db, dr) or ("; ".join(problems(db, cfg, dr, part="email")) or None)
        if why:
            excluded.append({"company": dr["company"], "draft_id": str(dr["id"]), "reason": why})
            continue
        rows.append({"company": dr["company"], "recipient": dr["recipient"],
                     "recipient_status": "verified" if dr["email_status"] == "VALID" else "operator-supplied (not verified)",
                     "contact": dr["full_name"], "role": dr["role"], "readiness": dr["readiness"], "subject": dr["subject"],
                     "body": dr["body"],
                     "claims": " | ".join(f"{c['text']} ({', '.join(s['url'] for s in c['sources'])})" for c in dr["claims"]),
                     "proof": " | ".join(p["url"] for p in dr["proof"]), "approved_by": ap["approved_by"],
                     "approved_at": ap["created_at"].isoformat(), "content_hash": dr["content_hash"]})
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=EXPORT_FIELDS)
    w.writeheader()
    w.writerows([{k: cell(v) for k, v in r.items()} for r in rows])
    with db.tx() as c:
        audit(c, actor, "engine:export", "engine_campaign", campaign_id, {"rows": len(rows), "excluded": excluded})
    return buf.getvalue(), excluded


def _value_line(economics: dict) -> str:
    q = economics.get("qualitative") or {}
    if not (q.get("supported") and q.get("statement")):
        return "not stated"
    # The solution's K labels are numbered differently from the draft's, so they are removed here
    return re.sub(r"\s*\(?\bK\d+\b(?:\s*,\s*K\d+\b)*\)?", "", q["statement"]).strip()[:400]
