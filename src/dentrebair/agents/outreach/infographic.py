"""Workflow infographic for an outreach email.

1. A worker writes an InfographicBrief: exact label text (rendered verbatim) kept apart from what to draw.
2. The operator's image template (prompts/infographic_image.md) is filled from the brief. Only quoted strings are
   meant to be rendered, which stops design notes leaking into the picture.
3. The image model draws it; the result is compressed to an email-friendly JPEG.
4. An independent vision evaluator transcribes the image and checks it: no typos or leaked instructions, no figures
   beyond the computed estimate, no logos, no implied automation of approvals/negotiation/physical work, readable.
5. At most `max_attempts` generations; the last review's notes are fed back into the next attempt.
The operator approves the exact image with the email (its SHA-256 is part of the approved content hash).
"""
from __future__ import annotations

import hashlib
import io
import re

from PIL import Image

from dentrebair.agents.base import compact, run_worker
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.orchestrator.budget import Budget
from dentrebair.persistence.db import J
from dentrebair.schemas.outreach import ImageEvaluation, InfographicBrief, StepKind
from dentrebair.telemetry.tracing import span

_NUM = re.compile(r"\d[\d,.]*\d|\d")


def rendered_strings(brief: InfographicBrief) -> list[str]:
    out = [brief.heading, brief.subtitle, brief.outcome_line]
    for s in brief.steps:
        out += [s.title, s.caption]
    return out + list(brief.dashboard_labels) + list(brief.customer_journey)


def brief_validator(allowed_numbers: set[str], needs_human_step: bool):
    def check(b: InfographicBrief) -> list[str]:
        errs = []
        for text in rendered_strings(b):
            bad = [n for n in _NUM.findall(text) if n not in allowed_numbers]
            if bad:
                errs.append(f"'{text}' contains numbers {bad}; only the approved estimate may be quoted")
        if any(_NUM.search(lbl) for lbl in b.dashboard_labels):
            errs.append("dashboard labels must not contain numbers")
        kinds = {s.kind for s in b.steps}
        if StepKind.AUTOMATED not in kinds:
            errs.append("at least one step must be AUTOMATED")
        if needs_human_step and StepKind.HUMAN not in kinds:
            errs.append("the process has human decision points: include a HUMAN step for them")
        for s in b.steps:
            if len(s.title.split()) > 5 or len(s.caption.split()) > 12:
                errs.append(f"step '{s.title}' text too long (title <= 5 words, caption <= 12 words)")
        if len(b.heading.split()) > 8:
            errs.append("heading too long (<= 7 words)")
        return errs
    return check


def assemble_prompt(brief: InfographicBrief, company: str, industry: str, feedback: list[str] | None = None) -> str:
    template = load_file_prompt("infographic_image").text
    kind_style = {StepKind.AUTOMATED: "soft green panel, labelled as Automated",
                  StepKind.HUMAN: "panel with an orange indicator showing a person deciding",
                  StepKind.DASHBOARD: "owner dashboard panel"}
    steps = "\n".join(f'{i}. Title: "{s.title}" | Caption: "{s.caption}" | Style: {kind_style[s.kind]} | Draw: {s.visual}'
                      for i, s in enumerate(brief.steps, 1))
    text = [f'Heading: "{brief.heading}"', f'Subtitle: "{brief.subtitle}"', "Steps (left to right, joined by arrows):", steps]
    if brief.dashboard_labels:
        text.append("Dashboard metric labels (labels only, no numbers): " + ", ".join(f'"{x}"' for x in brief.dashboard_labels))
    text.append("Customer journey strip: " + " -> ".join(f'"{x}"' for x in brief.customer_journey))
    text.append(f'Outcome line: "{brief.outcome_line}"')
    spec = (f"\n\n## Filled input for this image\nCompany (do not draw a logo or write the company name unless it is quoted below): "
            f"{company}\nIndustry: {industry}\nIndustry visuals: {brief.industry_visuals}\n\n"
            "## Exact text\nRender ONLY the quoted strings below, spelled exactly as given. Text after 'Style:' and 'Draw:' "
            "describes the design and must never appear in the image.\n"
            "Screens, spreadsheets, emails, documents and dashboards inside the illustrations must show abstract lines, bars "
            "and blocks instead of readable words or numbers; the quoted strings are the only readable text in the image. "
            "No app or brand icons (no email, spreadsheet or chat app logos).\n" + "\n".join(text))
    if feedback:
        spec += "\n\n## Corrections from the review of the previous attempt\n" + "\n".join(f"- {f}" for f in feedback)
    return template + spec


def compress(data: bytes, max_width: int, max_bytes: int) -> tuple[bytes, int, int]:
    """JPEG for email: resize to max_width, lower quality until under max_bytes."""
    im = Image.open(io.BytesIO(data)).convert("RGB")
    if im.width > max_width:
        im.thumbnail((max_width, 10_000), Image.LANCZOS)
    for quality in (85, 80, 72, 65, 58):
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=quality, optimize=True, progressive=True)
        if buf.tell() <= max_bytes:
            break
    return buf.getvalue(), im.width, im.height


def evaluation_passed(ev: ImageEvaluation, policy) -> tuple[bool, list[str]]:
    cfg = policy.get("outreach.infographic") or {}
    problems = []
    for field in ("text_errors", "leaked_instructions", "unsupported_figures", "logos_or_brands"):
        if getattr(ev, field):
            problems.append(f"{field}: {'; '.join(getattr(ev, field))[:300]}")
    if ev.automates_human_work:
        problems.append("implies human approvals, negotiation or physical work are automated")
    if ev.readability < int(cfg.get("min_readability", 4)):
        problems.append(f"readability {ev.readability}/5")
    if ev.matches_solution < int(cfg.get("min_match", 4)):
        problems.append(f"matches solution {ev.matches_solution}/5")
    return not problems, problems


def build_infographic(rt, ctx, message_id: str, budget: Budget | None, actor: str = "outreach_drafter") -> tuple[str | None, bool, dict]:
    """Returns (asset_id of the last attempt, passed, summary)."""
    cfg = rt.policy.get("outreach.infographic") or {}
    estimate = ctx.estimate
    allowed = set(_NUM.findall(estimate.phrase)) if estimate else set()
    human_points = ctx.solution.get("human_decision_points") or []
    facts = {
        "company": ctx.prospect["company_name"], "industry": ctx.prospect.get("industry"),
        "challenge": ctx.challenge.get("statement"),
        "current_process": [{"activity": a.get("name"), "role": a.get("role"), "manual": a.get("is_manual")} for a in ctx.process.get("activities", [])],
        "proposed_automation": [{"name": c["name"], "description": c["description"]} for c in ctx.components[:4]],
        "human_responsibilities": human_points,
        "expected_outcomes": [o["description"] for o in ctx.outcomes[:3]],
        "approved_estimate": estimate.phrase if estimate else None,
    }
    with span("stage.outreach.infographic.brief", "CHAIN"):
        brief = run_worker(rt, "infographic_brief", f"Facts (use only these):\n{compact(facts)}", InfographicBrief, budget,
                           semantic=brief_validator(allowed, bool(human_points))).output
    approved_text = rendered_strings(brief)
    feedback: list[str] = []
    asset_id, passed, summary = None, False, {}
    tools = rt.tools.for_principal("outreach")
    for attempt in range(1, int(cfg.get("max_attempts", 2)) + 1):
        prompt = assemble_prompt(brief, ctx.prospect["company_name"], ctx.prospect.get("industry") or "", feedback)
        with span("stage.outreach.infographic.generate", "CHAIN", attempt=attempt):
            img = tools.invoke("image.generate", {"prompt": prompt}, budget)
        jpeg, w, h = compress(img.data, int(cfg.get("max_width", 1200)), int(cfg.get("max_bytes", 250_000)))
        payload = (f"Approved text strings (the only text that should appear):\n{compact(approved_text)}\n\n"
                   f"Approved estimate (the only number allowed): {estimate.phrase if estimate else 'none'}\n"
                   f"Proposed solution: {compact(facts['proposed_automation'])}\nHuman responsibilities: {compact(human_points)}")
        with span("stage.outreach.infographic.evaluate", "EVALUATOR", attempt=attempt):
            ev = run_worker(rt, "infographic_evaluator", payload, ImageEvaluation, budget, images=[("image/jpeg", jpeg)]).output
        passed, problems = evaluation_passed(ev, rt.policy)
        summary = {"attempt": attempt, "passed": passed, "problems": problems, "model": img.model, "cost_usd": img.cost_usd,
                   "bytes": len(jpeg), "size": [w, h]}
        row = rt.db.one(
            "INSERT INTO message_assets(message_id, sha256, media_type, bytes, width, height, alt_text, brief, prompt_sha256, model, cost_usd, "
            "evaluation, passed) VALUES (%s,%s,'image/jpeg',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (message_id, hashlib.sha256(jpeg).hexdigest(), jpeg, w, h, brief.alt_text, J(brief), hashlib.sha256(prompt.encode()).hexdigest(),
             img.model, img.cost_usd, J({**ev.model_dump(), "problems": problems}), passed))
        asset_id = str(row["id"])
        if passed:
            break
        feedback = problems + ev.revision_notes
    return asset_id, passed, summary
