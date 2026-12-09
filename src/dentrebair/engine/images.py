"""Workflow images for engine drafts (D-058; D-016 stage 1).

One `image` task per request (after a draft is written, or when the operator asks to regenerate):
  1. A brief that tells a Before -> Turn -> After story in pictures (operator, 2026-12-09): a heading of at most four
     words, a "before" scene tied to an approved claim, three icon steps, an "after" scene and two or three benefit
     tiles. Code checks every rendered string: few words; a number from an approved claim only on the before scene (today's
     state), a number in a benefit tile only if the proposed process states it (no invented outcome figures, D-056); no
     review sources or ratings (D-057); a human step; the automated style only where the solution involves software.
  2. The engine's image template (prompts/engine_image.md, derived from the operator's infographic template) is filled
     from the brief and the image model draws it; code adds the Dentrebair logo strip and compresses it for email.
  3. A vision model of another family transcribes and checks it (typos, leaked instructions, figures, logos,
     automated human work, readability, match with the solution). At most `max_attempts` generations, each fed the
     previous review's notes.
  4. Every attempt is stored. A passed image becomes the draft's next version: its hash enters the approved content,
     so a new image voids an approval like an edit does. None passed: the draft keeps what it had and the page offers
     regenerate or send without an image.
Generation is reserved at `cost_estimate_usd` and settled at the provider's reported cost; OpenRouter bills image
generation only on success, so a failed generation settles at zero.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable

from pydantic import Field

from dentrebair.agents.llm import LLMGateway
from dentrebair.agents.outreach.infographic import compress
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.engine import llm as engine_llm
from dentrebair.engine.base import StrictModel
from dentrebair.engine.budget import BudgetRefused, EngineBudget
from dentrebair.engine.capabilities import CapabilityRegistry, load_capabilities
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.drafts import DraftError, _draft, _frozen, _new_version, _recheck, _value_line, gather
from dentrebair.engine.economics import numbers_in
from dentrebair.engine.enums import BudgetLevel, DraftStatus, SolutionOption, Stage, TaskStatus, TerminationReason
from dentrebair.engine.states import audit
from dentrebair.engine.tasks import Handler, StopTask, TaskContext, TaskSpec, enqueue
from dentrebair.persistence.db import Database, J
from dentrebair.schemas.outreach import StepKind

BRIEF_WORKER = "engine_image_brief"
TEMPLATE = "engine_image"
REVIEW_WORKER = "engine_image_review"
DIGIT = re.compile(r"\d")
BRAND_NOTE = ("Our own brand mark: the 'dentrebair' wordmark in the plain strip along the bottom edge was added by us. It is "
              "approved; do not report it as a logo, a brand or unapproved text. Report any other logo or brand.")


# ---------------------------------------------------------------- model-facing schemas
class Scene(StrictModel):
    label: str = Field(max_length=30)              # at most 3 words, rendered verbatim
    visual: str = Field(max_length=300)            # what to draw; never rendered


class BeforeScene(Scene):
    source: str = Field(max_length=8)              # the K label of the approved claim this friction comes from
    figure: str = Field(max_length=12)             # "" or a number that claim states, shown large as today's state


class TurnStep(StrictModel):
    label: str = Field(max_length=30)              # at most 3 words, rendered verbatim
    kind: StepKind                                 # shown by icon and colour, never as a word
    icon: str = Field(max_length=200)              # the icon or small picture; never rendered


class Benefit(StrictModel):
    figure: str = Field(max_length=12)             # a number or short figure shown large ("1", "same day"), or ""
    label: str = Field(max_length=40)              # at most 4 words, rendered verbatim
    icon: str = Field(max_length=200)              # never rendered
    source: str = Field(max_length=8)              # "design" (a number the proposed process states) or "none"


class ImageBrief(StrictModel):
    heading: str = Field(max_length=32)
    before: BeforeScene
    turn: list[TurnStep] = Field(min_length=3, max_length=3)
    after: Scene
    benefits: list[Benefit] = Field(min_length=2, max_length=3)
    alt_text: str = Field(max_length=200)
    industry_visuals: str = Field(max_length=200)
    page: str = Field(max_length=80)               # key of the matching dentrebair.com page (D-060), or "none"


class ImageReview(StrictModel):
    rendered_text: str = Field(max_length=2000)
    text_errors: list[str] = Field(max_length=12)
    leaked_instructions: list[str] = Field(max_length=12)
    unsupported_figures: list[str] = Field(max_length=12)
    logos_or_brands: list[str] = Field(max_length=12)
    automates_human_work: bool
    readability: int = Field(ge=1, le=5)
    matches_solution: int = Field(ge=1, le=5)
    revision_notes: list[str] = Field(max_length=8)


def benefit_text(b: Benefit) -> str:
    return f"{b.figure} {b.label}".strip()


def before_text(b: ImageBrief) -> str:
    return f"{b.before.figure} {b.before.label}".strip()


def rendered(b: ImageBrief) -> list[str]:
    """Every string the image may show."""
    return [b.heading, before_text(b), *[t.label for t in b.turn], b.after.label, *[benefit_text(x) for x in b.benefits]]


def figures(b: ImageBrief) -> list[str]:
    return [f for f in [b.before.figure, *[x.figure for x in b.benefits]] if f]


def approved(b: ImageBrief) -> list[str]:
    """For the review: the rendered strings, plus figure and label apart (they are often set on separate lines)."""
    return rendered(b) + figures(b) + [b.before.label] + [x.label for x in b.benefits]


# ---------------------------------------------------------------- code checks
WORD_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
                "single": 1, "once": 1, "twice": 2, "daily": 1, "weekly": 1}


def design_numbers(text: str) -> set[Decimal]:
    """Numbers the proposed process states itself: digits, and number words ("one named owner" -> 1)."""
    words = {Decimal(v) for w, v in WORD_NUMBERS.items() if re.search(rf"(?<![a-z]){w}(?![a-z])", (text or "").lower())}
    return numbers_in(text) | words


def _has_term(text: str, term: str) -> bool:
    return re.search(rf"(?<![a-z]){re.escape(term.lower())}(?![a-z])", text.lower()) is not None


def _words(text: str) -> int:
    return len(text.split())


def brief_problems(b: ImageBrief, *, automation_allowed: bool, source_terms: list[str], company_name: str,
                   claim_numbers: dict[str, set[Decimal]] | None = None, design: set[Decimal] | None = None,
                   max_words: int = 28, pages: set[str] | None = None) -> list[str]:
    """`claim_numbers`: approved claim K label -> numbers it states. `design`: numbers the proposed process states.

    A claim's number describes today, so it may appear only on the before scene; benefit tiles show only numbers the
    proposed process states. A pain figure in the benefit row would read as a result (operator, 2026-12-09)."""
    claim_numbers, design = claim_numbers or {}, design or set()
    errs = []
    strings = rendered(b)
    if _words(b.heading) > 4:
        errs.append("heading too long (at most 4 words)")
    for label in [b.before.label, *[t.label for t in b.turn], b.after.label]:
        if _words(label) > 3:
            errs.append(f"'{label}' is too long (scene and step labels at most 3 words)")
    total = sum(_words(t) for t in strings)
    if total > max_words:
        errs.append(f"{total} words in the image; at most {max_words}: let pictures and icons carry the story")
    if b.before.source not in claim_numbers:
        errs.append(f"before.source must be the K label of an approved claim ({', '.join(sorted(claim_numbers)) or 'none'})")
    elif numbers_in(b.before.figure) and not numbers_in(b.before.figure) <= claim_numbers[b.before.source]:
        errs.append(f"before figure '{b.before.figure}' is not stated by {b.before.source}; use only numbers it states")
    for t in [b.heading, b.before.label, *[s.label for s in b.turn], b.after.label]:
        if DIGIT.search(t):
            errs.append(f"'{t}': put figures only in a `figure` field")
    for x in b.benefits:
        if _words(x.label) > 4 or DIGIT.search(x.label):
            errs.append(f"benefit label '{x.label}': at most 4 words, figure in `figure`")
        if x.source in claim_numbers:
            errs.append(f"benefit '{benefit_text(x)}': a claim describes today; put its number on the before scene, "
                        "never in a benefit tile")
            continue
        nums = numbers_in(x.figure)
        if not nums:
            continue
        if x.source != "design":
            errs.append(f"benefit figure '{x.figure}' needs a source: 'design', a number the proposed process states")
        elif not nums <= design:
            errs.append(f"benefit figure '{x.figure}' is not stated by the proposed process; use only numbers it states")
    own = company_name.lower()
    named = sorted({t for s_ in strings for t in source_terms if _has_term(s_, t) and not _has_term(own, t)})
    if named:
        errs.append(f"never name a review source, rating or review count: {', '.join(named)}")
    if pages is not None and b.page != "none" and b.page not in pages:
        errs.append(f"page '{b.page}' is not one of the listed pages; use a key from the list, or 'none' if none matches")
    kinds = {t.kind for t in b.turn}
    if StepKind.HUMAN not in kinds:
        errs.append("include a HUMAN step: people still decide exceptions, commitments and handovers")
    if StepKind.AUTOMATED in kinds and not automation_allowed:
        errs.append("the recommended change is a process redesign, not software: use no AUTOMATED step")
    return errs


# AI is shown only where the recommended change is AI (operator, 2026-12-09): a subtle touch, never a robot or the word.
AI_TOUCH = ("soft green tile; the system does this step with AI, shown subtly: a small spark mark on the screen and a "
            "suggestion or summary appearing on its own (no robot, no brain, no chip, no 'AI' text)")
NO_AI = ("Show no AI anywhere: no sparkles, robots, brains, chips or glowing effects. The change is made by people and "
         "the tools named, not by AI.")
KIND_STYLE = {StepKind.AUTOMATED: "soft green tile with a small gear icon (the software does it)",
              StepKind.HUMAN: "tile with an orange accent and a person icon (a person decides or acts)",
              StepKind.DASHBOARD: "tile showing a simple screen of icons and bars, no words (the owner sees the state)"}


def image_prompt(b: ImageBrief, company: str, industry: str, feedback: list[str] | None = None, *, ai: bool = False) -> str:
    """`ai`: the recommended change is AI, so automated steps carry a subtle AI touch; otherwise the image shows none."""
    template = load_file_prompt(TEMPLATE).text
    style = lambda k: AI_TOUCH if ai and k == StepKind.AUTOMATED else KIND_STYLE[k]   # noqa: E731
    turn = "\n".join(f'  {i}. Label: "{t.label}" | Style: {style(t.kind)} | Icon: {t.icon}' for i, t in enumerate(b.turn, 1))
    tiles = "\n".join(f'  - Figure: "{x.figure}" | Label: "{x.label}" | Icon: {x.icon}' if x.figure else
                      f'  - Label: "{x.label}" | Icon (shown large, in place of a figure): {x.icon}' for x in b.benefits)
    spec = (f"\n\n## Filled input for this image\nCompany (do not draw a logo or write the company name): {company}\n"
            f"Industry: {industry}\nIndustry visuals: {b.industry_visuals}\n\n"
            "## Exact text\nRender ONLY the quoted strings below, spelled exactly as given, large. Text after 'Style:', "
            "'Icon:' and 'Draw:' describes the design and must never appear in the image, nor do the part names below "
            "(left scene, middle steps, right scene, tiles): the image has no section titles. Every other surface (screens, "
            "documents, signs, vehicles, boxes) shows icons, lines and colour blocks, never words or numbers.\n"
            f'Heading: "{b.heading}"\n'
            + (f'Left scene (today): "{b.before.label}" | Figure, large in a muted tile on the scene: '
               f'"{b.before.figure}" | Draw: {b.before.visual}\n' if b.before.figure else
               f'Left scene (today): "{b.before.label}" | Draw: {b.before.visual}\n') +
            f"Middle, three steps joined by arrows:\n{turn}\n"
            f'Right scene (with the change): "{b.after.label}" | Draw: {b.after.visual}\n'
            f"Tiles under the right scene:\n{tiles}"
            + ("" if ai else f"\n\n{NO_AI}"))
    if feedback:
        spec += "\n\n## Corrections from the review of the previous attempt\n" + "\n".join(f"- {f}" for f in feedback)
    return template + spec


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", text.lower()).split())


def unapproved_lines(rendered_text: str, approved: list[str], allowed_extra: tuple[str, ...] = ("dentrebair",)) -> list[str]:
    """Free code check on the reviewer's transcription (D-016 stage 2 style): every line of text in the image must be
    part of an approved string. A line is accepted if it is contained in one (labels are often split across lines)."""
    pool = [_norm(a) for a in approved] + [_norm(a) for a in allowed_extra]
    out = []
    for line in rendered_text.splitlines():
        n = _norm(line)
        if n and not any(n in a for a in pool):
            out.append(line.strip())
    return out


def review_problems(r: ImageReview, cfg: EngineConfig, approved: list[str] | None = None) -> list[str]:
    im = cfg.outreach.images
    out = [f"{name}: {'; '.join(getattr(r, name))[:300]}"
           for name in ("text_errors", "leaked_instructions", "unsupported_figures", "logos_or_brands") if getattr(r, name)]
    extra = unapproved_lines(r.rendered_text, approved) if approved is not None else []
    if extra:
        out.append("text that is not in the approved strings (draw signs and screens without words): " + "; ".join(extra[:6])[:300])
    if r.automates_human_work:
        out.append("implies approvals, negotiation or physical work are automated")
    if r.readability < im.min_readability:
        out.append(f"readability {r.readability}/5 (needs {im.min_readability})")
    if r.matches_solution < im.min_match:
        out.append(f"matches the solution {r.matches_solution}/5 (needs {im.min_match})")
    return out


def cid_for(sha256: str) -> str:
    return f"workflow-{sha256[:16]}@dentrebair"


# ---------------------------------------------------------------- queueing (after drafting; regenerate)
def image_task(draft: dict, finished_tasks: int) -> TaskSpec:
    """Keyed by how many image tasks for this draft have ended: asking twice while one waits queues one task, and a
    task that stopped (budget, provider) does not block a later request."""
    return TaskSpec(campaign_id=str(draft["campaign_id"]), company_id=str(draft["company_id"]), stage=Stage.BUYER, kind="image",
                    objective="Generate and review the workflow image for the outreach email",
                    idempotency_key=f"image:{draft['id']}:t{finished_tasks}", scope={"draft_id": str(draft["id"])})


def queue_image(db: Database, cfg: EngineConfig, draft_id: str, *, actor: str = "engine:draft",
                only_missing: bool = False) -> dict[str, Any]:
    """`only_missing`: after a (re)draft, queue only when the draft has no image yet (a redraft keeps its image)."""
    im = cfg.outreach.images
    if not im.enabled:
        return {"queued": False, "reason": "images are off (outreach.images.enabled)"}
    with db.tx() as c:
        row = _draft(c, draft_id)
        if only_missing and row["image_sha256"]:
            return {"queued": False, "reason": "the draft already has an image"}
        if row["status"] == DraftStatus.REJECTED:
            raise DraftError("a rejected draft gets no image")
        _frozen(c, row)
        n = c.execute("SELECT count(*) AS n FROM engine_draft_images WHERE draft_id=%s", (draft_id,)).fetchone()["n"]
        if n + 1 > im.max_per_draft:
            raise DraftError(f"this draft already has {n} images (limit {im.max_per_draft})")
        finished = c.execute("SELECT count(*) AS n FROM engine_research_tasks WHERE kind='image' AND scope->>'draft_id'=%s "
                             "AND status NOT IN ('queued','running')", (draft_id,)).fetchone()["n"]
        audit(c, actor, "engine:image_requested", "engine_draft", draft_id, {"images_so_far": n})
    tid, created = enqueue(db, image_task(row, finished))
    return {"queued": created, "task_id": tid}


def waive_image(db: Database, draft_id: str, *, actor: str) -> None:
    """The operator chooses to send this email without an image (recorded). A later image still attaches if requested."""
    with db.tx() as c:
        row = _draft(c, draft_id)
        if row["status"] == DraftStatus.REJECTED:
            raise DraftError("the draft was rejected")
        _frozen(c, row)
        c.execute("UPDATE engine_drafts SET image_waived=true, updated_at=now() WHERE id=%s", (draft_id,))
        audit(c, actor, "engine:image_waived", "engine_draft", draft_id, {"version": row["version"]})


def set_image_link(db: Database, draft_id: str, key: str, *, actor: str,
                   registry: Callable[[], CapabilityRegistry] = load_capabilities) -> int:
    """The operator picks the page the image opens, or "none" for no link (D-060). Part of the approved content: a change
    is a new version and voids an approval, like an edit."""
    options = registry().link_options()
    if key != "none" and key not in options:
        raise DraftError(f"'{key}' is not a listed page")
    url = None if key == "none" else options[key]["url"]
    with db.tx() as c:
        row = _draft(c, draft_id)
        if row["status"] == DraftStatus.REJECTED:
            raise DraftError("the draft was rejected")
        _frozen(c, row)
        if not row.get("image_sha256"):
            raise DraftError("the draft has no image to link")
        v = _new_version(c, row, subject=row["subject"], body=row["body"], recipient=row["recipient"],
                         email_id=row["contact_email_id"], actor=actor, why="image_link",
                         image=(str(row["image_id"]), row["image_sha256"], url))
        audit(c, actor, "engine:image_link", "engine_draft", draft_id, {"url": url, "version": v})
    return v


def images_of(db: Database, draft_id: str) -> list[dict]:
    return db.all("SELECT id, attempt, sha256, width, height, alt_text, brief, link_url, image_model, cost_usd, review, problems, passed, "
                  "prompt_version, created_at FROM engine_draft_images WHERE draft_id=%s ORDER BY created_at", (draft_id,))


# ---------------------------------------------------------------- the task
@dataclass
class ImageDeps:
    llm: LLMGateway | None
    budget: EngineBudget
    cfg: EngineConfig
    generate: Callable[[str], Any] | None          # prompt -> object with data, media_type, model, cost_usd
    logo: dict | None = None                       # legacy logo_config(policy): stamped by code, never drawn
    usage: Any = None                              # usage dashboard (live generations only)
    registry: Callable[[], CapabilityRegistry] = load_capabilities   # pages the image may open (D-060)


def _facts(d) -> str:
    sol, opp, co = d.solution, d.opp, d.company
    steps = sol.get("steps") or {}
    design = sol.get("design") or {}
    return "\n".join([
        f"Company: {co['name']}",
        f"Industry (inferred from Maps categories, an assumption): {co.get('industry') or 'unknown'}",
        f"Opportunity: {opp['title']}",
        f"Current state: {opp.get('current_state') or ''}",
        f"Desired state: {opp.get('desired_state') or ''}",
        f"Recommended change: {sol['recommended']}",
        f"Current process: {sol['current_process']}",
        f"Proposed process: {sol['proposed_process']}",
        f"Simplify: {steps.get('simplify', '')}",
        f"Accelerate: {steps.get('accelerate', '')}",
        f"Automate (only what this says): {steps.get('automate', '')}",
        f"People still decide: {design.get('human_judgment', '')}",
        f"Outcome: {sol['outcome']}",
        f"Value in plain terms (no figures): {_value_line(sol['economics'])}",
    ])


def make_handlers(deps: ImageDeps) -> dict[str, Handler]:
    def image(ctx: TaskContext) -> dict[str, Any]:
        did = ctx.task["scope"]["draft_id"]
        im = deps.cfg.outreach.images
        row = ctx.db.one("SELECT * FROM engine_drafts WHERE id=%s", (did,))
        if row is None or row["status"] in (DraftStatus.REJECTED, DraftStatus.SENT):
            raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, "the draft is gone, rejected or sent")
        if not im.enabled:
            return {"skipped": "images are off"}
        if deps.llm is None or deps.generate is None:
            raise StopTask(TaskStatus.FAILED, TerminationReason.PROVIDER_UNAVAILABLE, "no model gateway or image provider configured")
        d = gather(ctx.db, deps.cfg, str(row["opportunity_id"]))
        allowed = d.solution["recommended"] in im.automation_solutions

        claim_numbers = {k: numbers_in(" ".join([c.text] + [s_["quote"] for s_ in c.sources])) for k, c in d.usable.items()}
        sol = d.solution
        design = design_numbers(" ".join([sol["proposed_process"], sol["outcome"], json.dumps(sol.get("steps") or {}),
                                          json.dumps(sol.get("design") or {})]))
        fmt = lambda ns: ", ".join(sorted(format(n, "f") for n in ns)) or "none"   # noqa: E731
        prompt = load_file_prompt(BRIEF_WORKER)
        pages = deps.registry().link_options(overview=False)
        payload = "\n".join([_facts(d), "",
                             "Step kinds allowed: " + ("AUTOMATED, HUMAN, DASHBOARD" if allowed else
                                                       "HUMAN and DASHBOARD only (the change is a process redesign, not software)"),
                             "", "Approved claims (before.source must be one of these labels; before.figure may use a "
                             "number that claim states, shown as today's state):",
                             *[f"{k} {c.text} | numbers: {fmt(claim_numbers[k])}" for k, c in d.usable.items()],
                             f"Numbers the proposed process states (source \"design\"): {fmt(design)}",
                             "A benefit figure uses only these process numbers; a claim's number never goes in a benefit "
                             "tile. No other number may appear. A benefit without a fitting number shows an icon instead "
                             "(figure \"\", source \"none\").",
                             "", "Pages the image may open (page: one key from this list, or \"none\" when no page "
                             "matches the problem or the industry):",
                             *[f"{k}: {o['line']}" for k, o in pages.items()]])
        res = engine_llm.structured(
            deps.llm, deps.budget, ctx.spend, worker=BRIEF_WORKER, instructions=prompt.text, sources=[], payload=payload,
            output_model=ImageBrief, tier=im.brief_tier, max_tokens=im.brief_max_tokens, prompt_version=prompt.version,
            semantic=lambda b: brief_problems(b, automation_allowed=allowed, source_terms=deps.cfg.outreach.source_terms,
                                              company_name=d.company["name"], claim_numbers=claim_numbers, design=design,
                                              max_words=im.max_words, pages=set(pages)))
        brief: ImageBrief = res.output
        link = None if brief.page == "none" else pages[brief.page]["url"]
        review_prompt = load_file_prompt(REVIEW_WORKER)
        approved_text = approved(brief)
        shown = figures(brief)
        sources = ([f'"{before_text(brief)}" (before scene, today\'s state) - source {brief.before.source}: '
                    f"{d.usable[brief.before.source].text}"] if brief.before.figure else []) + \
                  [f'"{benefit_text(x)}" (benefit tile) - source the proposed process: {sol["proposed_process"]}'
                   for x in brief.benefits if x.figure]
        n_before = ctx.db.one("SELECT count(*) AS n FROM engine_draft_images WHERE draft_id=%s", (did,))["n"]
        feedback: list[str] = []
        attempts: list[dict] = []
        for attempt in range(1, im.max_attempts + 1):
            if n_before + attempt > im.max_per_draft:
                break
            # Generate only if the review can be paid for too: an image paid for but never reviewed is waste.
            needed = Decimal(str(im.cost_estimate_usd)) + Decimal(str(im.review_reserve_usd))
            room = deps.budget.company_headroom(ctx.spend.campaign_id, ctx.spend.company_id, ctx.spend.stage)
            if room < needed:
                if attempts:
                    break                                  # earlier attempts are stored; stop before paying for another
                raise BudgetRefused(BudgetLevel.COMPANY, room, Decimal("0"), needed)
            text = image_prompt(brief, d.company["name"], d.company.get("industry") or "", feedback,
                                ai=d.solution["recommended"] == SolutionOption.AI)
            r = deps.budget.reserve(ctx.spend, Decimal(str(im.cost_estimate_usd)))
            try:
                img = deps.generate(text)
            except Exception as exc:
                deps.budget.settle(r, Decimal("0"), detail="image:generation failed (not billed)")
                if deps.usage is not None:
                    deps.usage.record("openrouter_image", "generate", cost_usd=0.0, ok=False, detail=str(exc)[:200])
                raise
            cost = Decimal(str(img.cost_usd)) if img.cost_usd is not None else Decimal(str(im.cost_estimate_usd))
            deps.budget.settle(r, cost, detail=f"image:{img.model}")
            if deps.usage is not None:
                deps.usage.record("openrouter_image", "generate", cost_usd=float(cost), ok=True, detail=img.model)
            jpeg, w, h = compress(img.data, im.max_width, im.max_bytes, deps.logo)
            review_payload = "\n".join([
                "Approved text strings (the only text that should appear): " + json.dumps(approved_text, ensure_ascii=False),
                BRAND_NOTE if deps.logo else "",
                ("Approved figures (any other number is unsupported): " + json.dumps(shown, ensure_ascii=False)) if shown
                else "Approved figures: none. Any number in the image is unsupported.",
                *(["Each figure and what its source states (a figure shown as a gain, saving or promise its source does "
                   "not state is unsupported):", *sources] if sources else []),
                "Story: before scene, three steps, after scene with benefit tiles, read left to right. A figure on the "
                "before scene is today's state; a benefit tile showing a problem figure (a wait, a delay) is unsupported.",
                f"Recommended change: {d.solution['recommended']}",
                f"Proposed process: {d.solution['proposed_process']}",
                f"People still decide: {(d.solution.get('design') or {}).get('human_judgment', '')}"])
            rv = engine_llm.structured(
                deps.llm, deps.budget, ctx.spend, worker=REVIEW_WORKER, instructions=review_prompt.text, sources=[],
                payload=review_payload, output_model=ImageReview, tier=im.review_tier, max_tokens=im.review_max_tokens,
                prompt_version=review_prompt.version, images=[("image/jpeg", jpeg)])
            review: ImageReview = rv.output
            problems = review_problems(review, deps.cfg, approved_text)
            sha = hashlib.sha256(jpeg).hexdigest()
            with ctx.db.tx() as c:
                iid = str(c.execute(
                    "INSERT INTO engine_draft_images(draft_id, task_id, attempt, sha256, media_type, bytes, width, height, alt_text, "
                    "brief, link_url, prompt_sha256, prompt_version, image_model, cost_usd, review, problems, passed) "
                    "VALUES (%s,%s,%s,%s,'image/jpeg',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (did, ctx.task["id"], attempt, sha, jpeg, w, h, brief.alt_text, J(brief.to_json()), link,
                     hashlib.sha256(text.encode()).hexdigest(), f"{prompt.version}+{review_prompt.version}", img.model, cost,
                     J(review.to_json()), J(problems), not problems)).fetchone()["id"])
            attempts.append({"attempt": attempt, "passed": not problems, "problems": problems, "cost_usd": float(cost)})
            if not problems:
                return attach(ctx, deps.cfg, did, iid, sha, attempts, link)
            feedback = problems + review.revision_notes
        with ctx.db.tx() as c:
            audit(c, "engine:image", "engine:image_failed", "engine_draft", did, {"attempts": attempts})
        return {"draft_id": did, "passed": False, "attempts": attempts,
                "note": "no image passed review; the draft keeps its current image (if any)"}

    return {"image": image}


def attach(ctx: TaskContext, cfg: EngineConfig, draft_id: str, image_id: str, sha: str, attempts: list[dict],
           link: str | None = None) -> dict[str, Any]:
    with ctx.db.tx() as c:
        row = _draft(c, draft_id)
        if row["status"] in (DraftStatus.REJECTED, DraftStatus.SENT):
            raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, "the draft was rejected or sent meanwhile")
        try:
            _frozen(c, row)
        except DraftError as exc:
            raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, str(exc))
        v = _new_version(c, row, subject=row["subject"], body=row["body"], recipient=row["recipient"],
                         email_id=row["contact_email_id"], actor="engine:image", why="image", image=(image_id, sha, link))
        audit(c, "engine:image", "engine:image_attached", "engine_draft", draft_id, {"image_id": image_id, "version": v})
    with ctx.db.tx() as c:
        status, found = _recheck(c, ctx.db, cfg, draft_id)
    return {"draft_id": draft_id, "passed": True, "image_id": image_id, "version": v, "status": status, "attempts": attempts}
