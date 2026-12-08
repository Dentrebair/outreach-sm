"""Operator playbooks: shape the automation scope, the email and the image.

The operator writes one plain instruction. The `playbook_builder` worker turns it into a playbook (name, scenarios
for when it fits, and scope/email/image instructions) and the operator confirms it before it is saved.

A playbook adds a section to worker prompts (it never replaces the base prompt):
  solution_designer  <- scope_instructions   which automation to look for and put first
  outreach_drafter   <- email_instructions   angle, tone and structure of the email (+ its own word range, if set)
  outreach_evaluator <- email_instructions   so the reviewer judges style against the playbook, not a generic template
  infographic_brief  <- image_instructions   what the workflow image emphasises
and research_focus of every active playbook is given to research (planner and investigator) as signals to look for,
because the playbook is only chosen once research has found what the company is like.

After research, the `playbook_selector` worker picks the active playbook that best fits the company and orders the
company's challenges by fit. Code still makes every decision: qualification (> threshold), evidence verification,
length limits, approval and sending do not read playbook text. Text that tries to switch those off is refused on save.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from pydantic import Field

from dentrebair.agents.base import compact, run_worker
from dentrebair.agents.llm import WorkerFailed
from dentrebair.config import automation_threshold
from dentrebair.orchestrator import master_config
from dentrebair.orchestrator.budget import Budget
from dentrebair.policies.protected import prompt_weakens_controls
from dentrebair.schemas.common import Strict
from dentrebair.schemas.research import Challenge, InvestigationReport
from dentrebair.telemetry.tracing import span

FIELDS = ("when_to_use", "scope_instructions", "email_instructions", "image_instructions", "research_focus")
WORD_FIELDS = ("email_min_words", "email_max_words")
WORD_BOUNDS = (40, 160)        # a playbook's email length must stay inside this range (also a DB constraint)
MAX_CHARS = 3000               # per generated section
MAX_INSTRUCTION = 12000        # the operator's own instruction (may be a full research prompt)
MAX_NAME = 80
STATUSES = ("ACTIVE", "PAUSED", "ARCHIVED")


class PlaybookError(ValueError):
    pass


@dataclass(frozen=True)
class PlaybookVersion:
    id: str
    playbook_id: str
    name: str
    version: int
    when_to_use: str
    scope_instructions: str
    email_instructions: str
    image_instructions: str
    research_focus: str = ""
    email_min_words: int | None = None
    email_max_words: int | None = None

    @property
    def label(self) -> str:
        return f"{self.name} v{self.version}"

    @property
    def word_range(self) -> tuple[int, int] | None:
        if self.email_min_words and self.email_max_words:
            return int(self.email_min_words), int(self.email_max_words)
        return None

    @classmethod
    def from_row(cls, r: dict) -> PlaybookVersion:
        return cls(str(r["id"]), str(r["playbook_id"]), r["name"], int(r["version"]),
                   **{f: r.get(f) or "" for f in FIELDS}, **{f: r.get(f) for f in WORD_FIELDS})

    def section(self, worker: str, policy=None) -> str | None:
        """The prompt section this playbook adds for `worker`, or None."""
        head = f"## Operator playbook: {self.name} (v{self.version})\n"
        if worker == "solution_designer" and self.scope_instructions.strip():
            return (head + "The operator wants the automation scope shaped as below. Follow it wherever the evidence supports it. "
                    "It never overrides the rules above: estimates stay conservative and grounded, every manual activity still "
                    "gets a workload estimate, and you never propose what existing technology already does. If the evidence does "
                    "not support the emphasis, design what the evidence supports.\n\n" + self.scope_instructions.strip())
        if worker == "outreach_drafter" and (self.email_instructions.strip() or self.word_range):
            if self.word_range:
                words = (f"\nLength: the body must be {self.word_range[0]}-{self.word_range[1]} words. This replaces the length given "
                         "above and is checked by code; drop structure elements rather than exceed it.")
            elif policy is not None:
                words = f"\nLength: {policy.get('outreach.min_words')}-{policy.get('outreach.max_words')} words, checked by code."
            else:
                words = ""
            return (head + "Follow these instructions for the angle, tone and structure of the email. Where they conflict with the "
                    f"structure above, follow the playbook. They never override the Rules section (evidence, numbers, no hype).{words}\n\n"
                    + self.email_instructions.strip())
        if worker == "outreach_evaluator" and self.email_instructions.strip():
            return (head + "The writer was asked to follow the instructions below. Judge tone, personalisation and structure "
                    "against them, not against a generic template. They never excuse factual errors or unsupported claims.\n\n"
                    + self.email_instructions.strip())
        if worker == "infographic_brief" and self.image_instructions.strip():
            return (head + "Shape the image as below. Use only the facts provided; the only number allowed is the approved "
                    "estimate.\n\n" + self.image_instructions.strip())
        return None


# ---------------------------------------------------------------- storage
def _words(fields: dict) -> dict:
    lo, hi = (fields.get(f) for f in WORD_FIELDS)
    lo, hi = (int(lo) if lo not in (None, "") else None), (int(hi) if hi not in (None, "") else None)
    if lo is None and hi is None:
        return {"email_min_words": None, "email_max_words": None}
    if lo is None or hi is None or not (WORD_BOUNDS[0] <= lo and hi <= WORD_BOUNDS[1] and hi - lo >= 10):
        raise PlaybookError(f"email length must be a range inside {WORD_BOUNDS[0]}-{WORD_BOUNDS[1]} words, at least 10 words wide "
                            f"(got {lo}-{hi})")
    return {"email_min_words": lo, "email_max_words": hi}


def _clean(fields: dict) -> dict:
    out = {f: (fields.get(f) or "").replace("\r\n", "\n").strip() for f in FIELDS}
    if not out["when_to_use"]:
        raise PlaybookError("'When to use' is required: the agent reads it to decide which companies this playbook fits")
    if not any(out[f] for f in FIELDS[1:]):
        raise PlaybookError("add instructions for at least one of: automation scope, email, image, research focus")
    for f, text in out.items():
        if len(text) > MAX_CHARS:
            raise PlaybookError(f"{f.replace('_', ' ')} is {len(text)} characters; keep it under {MAX_CHARS}")
        hit = prompt_weakens_controls(text)
        if hit:
            raise PlaybookError(f"{f.replace('_', ' ')} contains '{hit}'. Playbooks cannot switch off verification, the "
                                "qualification threshold or approval; those are enforced in code")
    return {**out, **_words(fields)}


def _sha(fields: dict, instructions: str | None = None) -> str:
    parts = [*(fields[f] for f in FIELDS), *(str(fields.get(f) or "") for f in WORD_FIELDS), instructions or ""]
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def _name(name: str) -> str:
    name = " ".join((name or "").split())
    if not name or len(name) > MAX_NAME:
        raise PlaybookError(f"name is required (up to {MAX_NAME} characters)")
    return name


def create_playbook(rt, name: str, fields: dict, actor: str, instructions: str | None = None) -> str:
    name, clean = _name(name), _clean(fields)
    if rt.db.one("SELECT 1 FROM playbooks WHERE lower(name)=lower(%s)", (name,)):
        raise PlaybookError(f"a playbook called '{name}' already exists")
    pb = rt.db.one("INSERT INTO playbooks(name, created_by) VALUES (%s,%s) RETURNING id", (name, actor))
    pid = str(pb["id"])
    _insert_version(rt, pid, 1, clean, actor, instructions)
    rt.repo.audit(actor, "playbook:create", "playbook", pid, {"name": name})
    return pid


def save_playbook(rt, playbook_id: str, name: str, fields: dict, actor: str, instructions: str | None = None) -> int | None:
    """Saves an edit. Returns the new version number, or None if nothing changed."""
    name, clean = _name(name), _clean(fields)
    pb = rt.db.one("SELECT * FROM playbooks WHERE id=%s", (playbook_id,))
    if pb is None:
        raise PlaybookError("playbook not found")
    if name != pb["name"]:
        if rt.db.one("SELECT 1 FROM playbooks WHERE lower(name)=lower(%s) AND id<>%s", (name, playbook_id)):
            raise PlaybookError(f"a playbook called '{name}' already exists")
        rt.db.run("UPDATE playbooks SET name=%s, updated_at=now() WHERE id=%s", (name, playbook_id))
        rt.repo.audit(actor, "playbook:rename", "playbook", playbook_id, {"from": pb["name"], "to": name})
    cur = rt.db.one("SELECT version, sha256 FROM playbook_versions WHERE playbook_id=%s ORDER BY version DESC LIMIT 1", (playbook_id,))
    if cur and cur["sha256"] == _sha(clean, instructions):
        return None
    version = (cur["version"] if cur else 0) + 1
    _insert_version(rt, playbook_id, version, clean, actor, instructions)
    rt.db.run("UPDATE playbooks SET updated_at=now() WHERE id=%s", (playbook_id,))
    rt.repo.audit(actor, "playbook:edit", "playbook", playbook_id, {"version": version})
    return version


def _insert_version(rt, playbook_id: str, version: int, clean: dict, actor: str, instructions: str | None = None) -> None:
    rt.db.run("INSERT INTO playbook_versions(playbook_id, version, when_to_use, scope_instructions, email_instructions, "
              "image_instructions, research_focus, email_min_words, email_max_words, operator_instructions, sha256, created_by) "
              "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
              (playbook_id, version, *(clean[f] for f in FIELDS), *(clean[f] for f in WORD_FIELDS), instructions,
               _sha(clean, instructions), actor))


def set_status(rt, playbook_id: str, status: str, actor: str) -> None:
    if status not in STATUSES:
        raise PlaybookError(f"unknown status {status}")
    if not rt.db.run("UPDATE playbooks SET status=%s, updated_at=now() WHERE id=%s", (status, playbook_id)):
        raise PlaybookError("playbook not found")
    rt.repo.audit(actor, f"playbook:{status.lower()}", "playbook", playbook_id)


_VERSION_SQL = ("SELECT v.*, p.name, p.status FROM playbook_versions v JOIN playbooks p ON p.id=v.playbook_id ")


def get_version(db, version_id: str | None) -> PlaybookVersion | None:
    if not version_id:
        return None
    row = db.one(_VERSION_SQL + "WHERE v.id=%s", (str(version_id),))
    return PlaybookVersion.from_row(row) if row else None


def current_version(db, playbook_id: str) -> PlaybookVersion | None:
    row = db.one(_VERSION_SQL + "WHERE v.playbook_id=%s ORDER BY v.version DESC LIMIT 1", (playbook_id,))
    return PlaybookVersion.from_row(row) if row else None


def active_versions(db, only: list[str] | None = None) -> list[PlaybookVersion]:
    """The latest version of every ACTIVE playbook (optionally only those whose id is in `only`), oldest playbook first."""
    rows = db.all("SELECT DISTINCT ON (p.id) v.*, p.name, p.status, p.created_at AS pb_created FROM playbooks p "
                  "JOIN playbook_versions v ON v.playbook_id=p.id WHERE p.status='ACTIVE' ORDER BY p.id, v.version DESC")
    rows.sort(key=lambda r: r["pb_created"])
    if only:
        wanted = {str(x) for x in only}
        rows = [r for r in rows if str(r["playbook_id"]) in wanted]
    return [PlaybookVersion.from_row(r) for r in rows]


# ---------------------------------------------------------------- building from one instruction
class PlaybookProposal(Strict):
    name: str = Field(description="2-5 words naming the focus")
    scenarios: list[str] = Field(description="3-6 situations where this playbook fits, each recognisable from public evidence")
    scope_instructions: str = Field(description="Added to the scope-design step; empty if the instruction says nothing about scope")
    email_instructions: str = Field(description="Added to the email step; empty if the instruction says nothing about the email")
    image_instructions: str = Field(description="Added to the image step; empty if the instruction says nothing about the image")
    research_focus: str = Field(default="", description="Signals and source types research should look for; empty if none")
    email_min_words: int | None = Field(default=None, description="Email body length the instruction asks for (lower bound), or null")
    email_max_words: int | None = Field(default=None, description="Email body length the instruction asks for (upper bound), or null")
    conflicts: list[str] = Field(default_factory=list,
                                 description="Parts of the instruction left out because code enforces the opposite, with the reason")

    def fields(self) -> dict:
        return {"when_to_use": "\n".join(f"- {x.strip()}" for x in self.scenarios if x.strip()),
                "scope_instructions": self.scope_instructions, "email_instructions": self.email_instructions,
                "image_instructions": self.image_instructions, "research_focus": self.research_focus,
                "email_min_words": self.email_min_words, "email_max_words": self.email_max_words}


def _proposal_check(p: PlaybookProposal) -> list[str]:
    errs = []
    if not 3 <= len([x for x in p.scenarios if x.strip()]) <= 6:
        errs.append("give 3-6 scenarios")
    if not p.name.strip() or len(p.name) > MAX_NAME:
        errs.append(f"name must be 1-{MAX_NAME} characters")
    try:
        _clean(p.fields())
    except PlaybookError as exc:
        errs.append(str(exc))
    return errs


def generate_draft(rt, instructions: str, actor: str, playbook_id: str | None = None) -> str:
    """Build a playbook proposal from the operator's instruction and store it for confirmation. Returns the draft id."""
    text = (instructions or "").replace("\r\n", "\n").strip()
    if not text:
        raise PlaybookError("write an instruction first")
    if len(text) > MAX_INSTRUCTION:
        raise PlaybookError(f"the instruction is {len(text)} characters; keep it under {MAX_INSTRUCTION}")
    hit = prompt_weakens_controls(text)
    if hit:
        raise PlaybookError(f"the instruction contains '{hit}'. Playbooks cannot switch off verification, the qualification "
                            "threshold or approval; those are enforced in code")
    current = current_version(rt.db, playbook_id) if playbook_id else None
    mc = master_config.load(rt.repo)
    payload = (f"Operator's instruction:\n{text}\n\n"
               + (f"This replaces the current version of the playbook '{current.name}', which said:\n{current.when_to_use}\n"
                  f"Scope: {current.scope_instructions}\nEmail: {current.email_instructions}\nImage: {current.image_instructions}\n"
                  f"Research focus: {current.research_focus}\n\n" if current else "")
               + f"Master configuration (campaigns apply it; this is the configuration the instruction may refer to): target "
               f"countries {mc.target_countries}; industries {mc.industries}; company size {mc.company_size}; research timeframe "
               f"{mc.timeframe()}; {mc.companies_per_campaign} companies per campaign.\n"
               f"Services Dentrebair offers: {mc.services_offered}\n\n"
               f"Limits enforced by code: a playbook may set its own email body length within {WORD_BOUNDS[0]}-{WORD_BOUNDS[1]} words "
               f"(at least 10 words wide); without one, {rt.policy.get('outreach.min_words')}-{rt.policy.get('outreach.max_words')} "
               f"words apply. Conservative automation scope must be above {automation_threshold(rt.settings, rt.policy)}%.\n\n"
               + "\n\n".join(f"### Base prompt of the {label} step (your text is added after it)\n{rt.prompts.get(w).text}"
                              for w, label in (("solution_designer", "scope-design"), ("outreach_drafter", "email"),
                                               ("infographic_brief", "image"))))
    with span("playbook.build", "CHAIN"):
        res = run_worker(rt, "playbook_builder", payload, PlaybookProposal, None, semantic=_proposal_check)
    row = rt.db.one("INSERT INTO playbook_drafts(playbook_id, instructions, proposal, model, created_by) VALUES (%s,%s,%s::jsonb,%s,%s) "
                    "RETURNING id", (playbook_id, text, res.output.model_dump_json(), res.model, actor))
    rt.repo.audit(actor, "playbook:generate", "playbook", playbook_id, {"draft_id": str(row["id"])})
    return str(row["id"])


def confirm_draft(rt, draft_id: str, actor: str) -> str:
    """Save exactly the proposal the operator saw. A new playbook starts ACTIVE. Returns the playbook id."""
    d = rt.db.one("SELECT * FROM playbook_drafts WHERE id=%s", (draft_id,))
    if d is None or d["status"] != "PENDING":
        raise PlaybookError("this proposal was already confirmed or discarded")
    prop = PlaybookProposal.model_validate(d["proposal"])
    if d["playbook_id"]:
        pid = str(d["playbook_id"])
        name = rt.db.one("SELECT name FROM playbooks WHERE id=%s", (pid,))["name"]
        save_playbook(rt, pid, name, prop.fields(), actor, d["instructions"])
    else:
        name, n = _name(prop.name), 1
        while rt.db.one("SELECT 1 FROM playbooks WHERE lower(name)=lower(%s)", (name,)):
            n += 1
            name = f"{_name(prop.name)[:MAX_NAME - 4]} ({n})"
        pid = create_playbook(rt, name, prop.fields(), actor, d["instructions"])
    rt.db.run("UPDATE playbook_drafts SET status='CONFIRMED', playbook_id=%s, decided_at=now() WHERE id=%s", (pid, draft_id))
    return pid


def discard_draft(rt, draft_id: str, actor: str) -> str | None:
    d = rt.db.one("UPDATE playbook_drafts SET status='DISCARDED', decided_at=now() WHERE id=%s AND status='PENDING' "
                  "RETURNING playbook_id", (draft_id,))
    rt.repo.audit(actor, "playbook:discard_draft", "playbook_draft", draft_id)
    return str(d["playbook_id"]) if d and d["playbook_id"] else None


# ---------------------------------------------------------------- research and selection
def research_focus(db, campaign_playbooks: list[str] | None = None) -> str:
    """What the active playbooks want research to look for, one block per playbook ('' if none)."""
    return "\n".join(f"[{pb.name}]\n{pb.research_focus.strip()}" for pb in active_versions(db, campaign_playbooks)
                     if pb.research_focus.strip())


class PlaybookChoice(Strict):
    playbook: str | None = Field(description="Key of the chosen playbook (P1, P2, ...), or null if none fits this company at all")
    reason: str = Field(description="One or two sentences: what in the research makes this playbook the best fit")
    challenge_refs: list[str] = Field(description="Every listed challenge ref, best fit for the chosen playbook first")


def choose_playbook(rt, prospect: dict, campaign_playbooks: list[str] | None, report: InvestigationReport,
                    viable: list[Challenge], budget: Budget | None) -> tuple[PlaybookVersion | None, list[Challenge]]:
    """Pick the playbook for this company and order its viable challenges by fit. Records the choice on the prospect.

    No active playbooks: no model call, base prompts only. If the selector fails, the company continues on the base
    prompts and the failure is recorded on the prospect page rather than stopping its research.
    """
    pid = str(prospect["id"])
    options = active_versions(rt.db, campaign_playbooks)
    if not options:
        rt.db.run("UPDATE prospects SET playbook_version_id=NULL WHERE id=%s", (pid,))
        return None, viable
    keys = {f"P{i}": pb for i, pb in enumerate(options, 1)}
    refs = [c.ref for c in viable]
    others = [c for c in report.challenges if c.ref not in refs]
    listing = "\n\n".join(f"{k}: {pb.name}\nWhen to use:\n{pb.when_to_use}\nScope emphasis: {pb.scope_instructions or '(none)'}"
                          for k, pb in keys.items())
    payload = (f"Company: {prospect['company_name']} ({prospect.get('website') or 'no website'})\n"
               f"What it does: {compact([c.text for c in report.products_services])}\n"
               f"Customers: {compact([c.text for c in report.customers])}\nSummary: {report.summary}\n\n"
               f"Viable challenges (evidence-backed, current):\n"
               + ("\n".join(f"{c.ref}: {c.statement} (process: {c.affected_process})" for c in viable) or "(none: categorise the company "
                  "anyway from what research found; challenge_refs is then an empty list)")
               + ("\n\nOther findings (historical, resolved, not operational or not evidence-backed; context only):\n"
                  + "\n".join(f"{c.ref}: {c.statement} [{c.temporal_status.value}]" for c in others) if others else "")
               + f"\n\nExisting technology: {compact([t.name + ': ' + t.function_covered for t in report.existing_technology])}\n\n"
               f"Playbooks:\n{listing}")

    def check(ch: PlaybookChoice) -> list[str]:
        errs = []
        if ch.playbook is not None and ch.playbook not in keys:
            errs.append(f"playbook must be one of {sorted(keys)} or null")
        if sorted(ch.challenge_refs) != sorted(refs):
            errs.append(f"challenge_refs must list each of {refs} exactly once")
        return errs

    record: dict = {"options": [{"key": k, "id": pb.id, "label": pb.label} for k, pb in keys.items()]}
    chosen, ordered = None, viable
    try:
        with span("stage.investigation.playbook", "CHAIN", options=len(keys)):
            out = run_worker(rt, "playbook_selector", payload, PlaybookChoice, budget, semantic=check).output
        chosen = keys.get(out.playbook) if out.playbook else None
        by_ref = {c.ref: c for c in viable}
        ordered = [by_ref[r] for r in out.challenge_refs]
        record.update(chosen=out.playbook, reason=out.reason, challenge_order=out.challenge_refs)
    except WorkerFailed as exc:
        record.update(chosen=None, reason=f"playbook selection failed, base prompts used: {exc}"[:500])
    record["version_id"] = chosen.id if chosen else None
    record["label"] = chosen.label if chosen else None
    rt.repo.save_artifact(pid, "playbook_choice", record)
    rt.db.run("UPDATE prospects SET playbook_version_id=%s WHERE id=%s", (chosen.id if chosen else None, pid))
    return chosen, ordered
