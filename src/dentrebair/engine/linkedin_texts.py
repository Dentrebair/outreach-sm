"""D-063 (L2): the LinkedIn connection note and first message, written for buyers on the LinkedIn route.

The email draft is written as soon as the buyer is chosen; the LinkedIn check (linkedin.py) decides later. So the two
LinkedIn texts are their own task (`linkedin_texts`), queued when both exist: a draft for the opportunity and a buyer
on the LinkedIn route ('planned'). One model call writes both from the same brief and approved claims as the email.

Code checks every version, the model's and the operator's alike, with the email's content rules (approved claims only,
numbers from them, no unevidenced urgency or return, no review sources) and these of its own:
  * the note: at most `engine.linkedin.note_max_chars` characters (300 with Premium);
  * the message: at most `engine.linkedin.message_max_words` words, short paragraphs, a question at L1;
  * no link in either, and no image (operator, 2026-12-10).
The texts are part of the draft (one version history), but approved and rejected on their own (operator, 2026-12-11):
`drafts.approve_linkedin`, `drafts.reject_part`; the request and first message need that approval, the email its own.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any, Callable

from pydantic import Field

from dentrebair.agents.llm import LLMGateway
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.engine import llm as engine_llm
from dentrebair.engine.base import StrictModel
from dentrebair.engine.budget import EngineBudget
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.drafts import (CheckContext, DraftError, _draft, _frozen, _new_version, _recheck, brief_lines, check_context, linkedin_locked,
                                      content_problems, gather, paragraphs, words)
from dentrebair.engine.enums import DraftStatus, Readiness, Stage, TaskStatus, TerminationReason
from dentrebair.engine.research import retry_note
from dentrebair.engine.states import audit
from dentrebair.engine.tasks import Handler, StopTask, TaskContext, TaskSpec, enqueue, repeat_key
from dentrebair.persistence.db import Database, J

WORKER = "engine_linkedin"
KIND = "linkedin_texts"


class LinkedInTexts(StrictModel):
    draft_id: str = Field(max_length=64)
    note: str = Field(min_length=20, max_length=600)            # the limit is checked by code, with a readable message
    message: str = Field(min_length=20, max_length=1500)
    claims: list[str] = Field(max_length=4)       # K labels of the approved claims used; none for an automation offer (D-088)


# ---------------------------------------------------------------- checks
def hard_problems(note: str | None, message: str | None, cfg: EngineConfig) -> list[str]:
    """What blocks even the operator's own texts (D-102): both are needed, and LinkedIn refuses a longer note."""
    note, message = (note or "").strip(), (message or "").strip()
    if not note or not message:
        return ["the LinkedIn note and first message are both needed"]
    if len(note) > cfg.linkedin.note_max_chars:
        return [f"LinkedIn note: {len(note)} characters; the limit is {cfg.linkedin.note_max_chars}"]
    return []


def check_linkedin(note: str | None, message: str | None, cited: list[str], ctx: CheckContext, cfg: EngineConfig) -> list[str]:
    """Problems with the two texts, each prefixed with the text it is about."""
    lc, out = cfg.linkedin, hard_problems(note, message, cfg)
    note, message = (note or "").strip(), (message or "").strip()
    if not note or not message:
        return out
    out += [f"LinkedIn note: {p}" for p in content_problems(note, cited, ctx, allowed_urls=set(), links_allowed=False)]
    n = words(message)
    if n > lc.message_max_words:
        out.append(f"LinkedIn message: {n} words; the limit is {lc.message_max_words}")
    out += [f"LinkedIn message: {p}" for p in content_problems(message, cited, ctx, allowed_urls=set(), links_allowed=False)]
    long = [words(p) for p in paragraphs(message) if words(p) > ctx.max_paragraph_words]
    if long:
        out.append(f"LinkedIn message: a paragraph has {max(long)} words; at most {ctx.max_paragraph_words}, separated by blank lines")
    if ctx.readiness == Readiness.L1 and "?" not in message:
        out.append("LinkedIn message: an L1 (validation-first) message must put the opportunity as a question")
    return list(dict.fromkeys(out))          # a claim problem shows once, not once per text


def problems(db: Database, cfg: EngineConfig, draft: dict, d: Any = None) -> list[str]:
    """Checks on the draft's LinkedIn texts as they stand now (none when it has none). For the sheet's own texts
    (D-102) only the hard ones; the rest are `soft_problems`, shown as warnings."""
    if draft.get("sheet_linkedin"):
        has = draft.get("linkedin_note") or draft.get("linkedin_message")
        return hard_problems(draft.get("linkedin_note"), draft.get("linkedin_message"), cfg) if has else []
    return _all_problems(db, cfg, draft, d)


def soft_problems(db: Database, cfg: EngineConfig, draft: dict, d: Any = None) -> list[str]:
    hard = hard_problems(draft.get("linkedin_note"), draft.get("linkedin_message"), cfg)
    return [p for p in _all_problems(db, cfg, draft, d) if p not in hard]


def _all_problems(db: Database, cfg: EngineConfig, draft: dict, d: Any = None) -> list[str]:
    if not (draft.get("linkedin_note") or draft.get("linkedin_message")):
        return []
    d = d or gather(db, cfg, str(draft["opportunity_id"]))
    labels = [c["label"] for c in draft.get("linkedin_claims") or []]
    out = check_linkedin(draft.get("linkedin_note"), draft.get("linkedin_message"), labels,
                         check_context(d, cfg, Readiness(draft["readiness"]), False), cfg)
    gone = [c["label"] for c in draft.get("linkedin_claims") or []
            if c["label"] not in d.usable or d.usable[c["label"]].id != c["claim_id"]]
    if gone:
        out.append(f"LinkedIn texts: claims no longer approved: {', '.join(gone)}")
    return out


def route(db: Database, draft: dict) -> dict | None:
    """The LinkedIn check for the draft's buyer, when it chose the LinkedIn route."""
    if draft.get("contact_id") is None:
        return None
    return db.one("SELECT * FROM engine_linkedin_outreach WHERE opportunity_id=%s AND contact_id=%s AND route='linkedin'",
                  (draft["opportunity_id"], draft["contact_id"]))


def missing_problem(db: Database, draft: dict) -> str | None:
    """A LinkedIn-route draft without its note and first message yet (they are approved on their own)."""
    if route(db, draft) and not (draft.get("linkedin_note") and draft.get("linkedin_message")):
        return "the connection note and first message are not written yet: wait for the worker, or regenerate them"
    return None


# ---------------------------------------------------------------- the task
def queue_texts(db: Database, draft_id: str, *, actor: str = "engine:linkedin", again: bool = False,
                only: str | None = None) -> dict[str, Any]:
    """Queue the LinkedIn texts for a draft whose buyer is on the LinkedIn route. Once per draft, unless `again` (the
    operator asks for fresh texts; each finished request may be asked again). `only`: "note" or "message" rewrites that
    text and keeps the other exactly."""
    if only not in (None, "note", "message"):
        raise DraftError("only the note or the message can be regenerated on its own")
    with db.tx() as c:
        row = _draft(c, draft_id)
        if row["status"] == DraftStatus.REJECTED:
            raise DraftError("a rejected draft gets no LinkedIn texts")
        _frozen(c, row)
    if route(db, row) is None:
        return {"queued": False, "reason": "the buyer is not on the LinkedIn route"}
    with db.tx() as c:
        if linkedin_locked(c, row):
            raise DraftError("the connection request has gone and ReachHunt's campaign holds the note and first message, "
                             "so they cannot be regenerated now")
    note, message = row.get("linkedin_note"), row.get("linkedin_message")
    if note and message and not again:
        return {"queued": False, "reason": "the draft already has its LinkedIn texts"}
    if not again and not only and (note or message):
        only = "message" if note else "note"         # D-102: the sheet gave one of the two; the model writes the other
    if only and not (message if only == "note" else note):
        only = None                                  # nothing to keep: write both
    key = f"{KIND}:{draft_id}" + (f":v{row['version']}" if again else "") + (f":{only}" if only else "")
    if again:
        key = repeat_key(db, key)
    spec = TaskSpec(campaign_id=str(row["campaign_id"]), company_id=str(row["company_id"]), stage=Stage.BUYER, kind=KIND,
                    objective="Write the LinkedIn connection note and first message for human review",
                    idempotency_key=key, scope={"opportunity_id": str(row["opportunity_id"]), "draft_id": draft_id,
                                                "again": again, "only": only})
    tid, created = enqueue(db, spec)
    if created:
        with db.tx() as c:
            audit(c, actor, "engine:linkedin_texts_requested", "engine_draft", draft_id, {"again": again, "version": row["version"]})
    return {"queued": created, "task_id": tid}


def queue_if_planned(db: Database, opportunity_id: str) -> dict[str, Any] | None:
    """After a draft is written or a buyer's route is decided: queue the texts when both are in place."""
    row = db.one("SELECT id FROM engine_drafts WHERE opportunity_id=%s AND status NOT IN ('rejected','sent')", (opportunity_id,))
    return queue_texts(db, str(row["id"])) if row else None


@dataclass
class LinkedInTextDeps:
    llm: LLMGateway | None
    budget: EngineBudget
    cfg: EngineConfig
    today: Callable[[], dt.date] = dt.date.today


def make_handlers(deps: LinkedInTextDeps) -> dict[str, Handler]:
    def write(ctx: TaskContext) -> dict[str, Any]:
        did = ctx.task["scope"]["draft_id"]
        row = ctx.db.one("SELECT * FROM engine_drafts WHERE id=%s", (did,))
        if row is None or row["status"] in (DraftStatus.REJECTED, DraftStatus.SENT):
            raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, "the draft is gone, rejected or sent")
        if route(ctx.db, row) is None:
            raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, "the buyer is not on the LinkedIn route")
        if deps.llm is None:
            raise StopTask(TaskStatus.FAILED, TerminationReason.PROVIDER_UNAVAILABLE, "no model gateway configured")
        try:
            d = gather(ctx.db, deps.cfg, str(row["opportunity_id"]))
        except DraftError as exc:
            raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, str(exc))
        level, lc = Readiness(row["readiness"]), deps.cfg.linkedin
        only, again = ctx.task["scope"].get("only"), ctx.task["scope"].get("again")
        if only and not row["linkedin_message" if only == "note" else "linkedin_note"]:
            only = None
        feedback = ([f"The operator rejected the previous LinkedIn texts for this reason: {row['linkedin_rejected_reason']}. "
                     f"Write different ones that address it."] if row["linkedin_rejected_reason"] else [])
        if again and row["linkedin_note"]:
            feedback.append(f"The operator asked for a new version: write clearly different wording (another opening, "
                            f"another angle), not a light rewording. Previous note: {row['linkedin_note']} | previous "
                            f"message: {row['linkedin_message']}")
        if only == "note":
            feedback.append(f"Write a new connection note only. The first message stays; return it unchanged: {row['linkedin_message']}")
        elif only == "message":
            feedback.append(f"Write a new first message only. The connection note stays; return it unchanged: {row['linkedin_note']}")
        payload = "\n".join(brief_lines(d, deps.today(), level, head=[f"draft_id: {did}", *feedback], limits=[
            f"Note limit: {lc.note_max_chars} characters. First-message limit: {lc.message_max_words} words; for each "
            f"paragraph: {deps.cfg.outreach.max_paragraph_words}",
            f"The email they get if LinkedIn gets no answer (say the same in fewer words; do not copy it): "
            f"subject: {row['subject']} | body: {row['body']}"]))

        kept_claims = [c["label"] for c in (row.get("linkedin_claims") or []) if isinstance(c, dict)] if only else []

        def final(out: LinkedInTexts) -> tuple[str, str, list[str]]:
            """The texts as stored: with `only`, the kept text is the previous one, whatever the model returned."""
            note = row["linkedin_note"] if only == "message" else out.note
            message = row["linkedin_message"] if only == "note" else out.message
            return note, message, list(dict.fromkeys([*out.claims, *kept_claims]))

        def semantic(out: LinkedInTexts) -> list[str]:
            errs = [] if out.draft_id == did else [f"draft_id must be {did}"]
            found = check_linkedin(*final(out), check_context(d, deps.cfg, level, False), deps.cfg)
            if only and row["sheet_linkedin"]:          # D-102: the kept text is the sheet's; only the new one must pass
                found = [p for p in found if p.startswith(f"LinkedIn {only}") or p in hard_problems(*final(out), deps.cfg)]
            return errs + found

        prompt = load_file_prompt(WORKER)
        res = engine_llm.structured(deps.llm, deps.budget, ctx.spend, worker=WORKER, instructions=prompt.text, sources=[],
                                    payload=payload, output_model=LinkedInTexts, tier=deps.cfg.outreach.model_tier,
                                    max_tokens=deps.cfg.outreach.max_tokens, prompt_version=prompt.version, semantic=semantic)
        note, message, claims = final(res.output)    # with `only`, the operator's kept text is never changed here
        out = res.output.model_copy(update={"note": note, "message": message, "claims": claims})
        cited = [{"claim_id": d.usable[k].id, "label": k, "text": d.usable[k].text, "sources": d.usable[k].sources}
                 for k in dict.fromkeys(out.claims) if k in d.usable]
        with ctx.db.tx() as c:
            cur = _draft(c, did)
            if cur["status"] in (DraftStatus.REJECTED, DraftStatus.SENT):
                raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, "the draft was rejected or sent meanwhile")
            try:
                _frozen(c, cur)
            except DraftError as exc:
                raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, str(exc))
            c.execute("UPDATE engine_drafts SET linkedin_claims=%s, sheet_linkedin = sheet_linkedin AND %s WHERE id=%s",
                      (J(cited), bool(only), did))        # D-102: both rewritten by the model: no longer the sheet's
            v = _new_version(c, {**cur, "linkedin_claims": cited}, subject=cur["subject"], body=cur["body"],
                             recipient=cur["recipient"], email_id=cur["contact_email_id"], actor="engine:linkedin",
                             why="linkedin_texts", linkedin=(out.note.strip(), out.message.strip()))
            audit(c, "engine:linkedin", "engine:linkedin_texts_written", "engine_draft", did,
                  {"version": v, "claims": [x["label"] for x in cited], "note_chars": len(out.note.strip()),
                   "message_words": words(out.message), "model": res.model, "prompt_version": res.prompt_version,
                   "notes": retry_note(WORKER, res)})
        with ctx.db.tx() as c:
            status, found = _recheck(c, ctx.db, deps.cfg, did)
        return {"draft_id": did, "version": v, "status": status, "problems": found,
                "note_chars": len(out.note.strip()), "message_words": words(out.message)}

    return {KIND: write}
