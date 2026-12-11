"""Plain operator text (playbook instructions and their generated sections) as readable HTML.

The text stays exactly as written; only its layout changes: a `**Step 1: ...**` line becomes a heading, `- ` lines
become a list, a short "Label:" opening a paragraph is set in bold, runs of short questions become a list, and a long
paragraph is split into one point per sentence. Everything is escaped first, so no markup from the text runs.
"""
from __future__ import annotations

import re

from markupsafe import Markup, escape

ABBREV = ("e.g.", "i.e.", "etc.", "vs.", "approx.", "incl.", "no.")
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
_HEADING = re.compile(r"^\s*\*\*(.+?)\*\*\s*:?\s*$")
_LABEL = re.compile(r"^([A-Z][A-Za-z/ -]{1,40}?):\s+(\S.*)$")
_BOLD = re.compile(r"\*\*(.+?)\*\*")
LONG = 220            # characters: a paragraph longer than this with several sentences becomes points


def _inline(text: str) -> str:
    return _BOLD.sub(r"<strong>\1</strong>", str(escape(text)))


def sentences(text: str) -> list[str]:
    guarded = text
    for i, a in enumerate(ABBREV):
        guarded = re.sub(re.escape(a), f"\x00{i}\x00", guarded, flags=re.I)
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z(\"'`])", guarded)
    out = []
    for p in parts:
        for i, a in enumerate(ABBREV):
            p = p.replace(f"\x00{i}\x00", a)
        if p.strip():
            out.append(p.strip())
    return out


def _paragraph(text: str) -> str:
    m = _LABEL.match(text)
    label, rest = (m.group(1), m.group(2)) if m and len(m.group(1).split()) <= 4 else (None, text)
    parts = sentences(rest)
    if len(rest) > LONG and len(parts) >= 3:
        items = "".join(f"<li>{_inline(s)}</li>" for s in parts)
        head = f'<p class="rd-label"><strong>{escape(label)}</strong></p>' if label else ""
        return f'{head}<ul class="rd-points">{items}</ul>'
    if label:
        return f'<p><strong>{escape(label)}:</strong> {_inline(rest)}</p>'
    return f"<p>{_inline(text)}</p>"


def readable(text: str | None) -> Markup:
    if not text:
        return Markup("")
    lines = [ln.rstrip() for ln in str(text).replace("\r\n", "\n").split("\n")]
    html: list[str] = []
    para: list[str] = []
    bullets: list[str] = []
    questions: list[str] = []

    def flush_para():
        if para:
            html.append(_paragraph(" ".join(para)))
            para.clear()

    def flush_bullets():
        if bullets:
            html.append('<ul class="rd-points">' + "".join(f"<li>{_inline(b)}</li>" for b in bullets) + "</ul>")
            bullets.clear()

    def flush_questions():
        if len(questions) >= 2:
            html.append('<ul class="rd-points">' + "".join(f"<li>{_inline(q)}</li>" for q in questions) + "</ul>")
        else:
            html.extend(f"<p>{_inline(q)}</p>" for q in questions)
        questions.clear()

    def flush_all():
        flush_para(); flush_bullets(); flush_questions()

    for ln in lines:
        s = ln.strip()
        if not s:
            flush_para(); flush_bullets()
            continue
        h = _HEADING.match(s)
        if h:
            flush_all()
            html.append(f'<h4 class="rd-step">{escape(h.group(1).strip())}</h4>')
            continue
        if _BULLET.match(s):
            flush_para(); flush_questions()
            bullets.append(_BULLET.sub("", s))
            continue
        if s.endswith("?") and len(s) <= 120 and not para:
            flush_bullets()
            questions.append(s)
            continue
        flush_bullets(); flush_questions()
        para.append(s)
    flush_all()
    return Markup('<div class="readable">' + "".join(html) + "</div>")
