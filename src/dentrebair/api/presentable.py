"""Small display helpers for the operator pages: friendly dates, playbook titles and scenario lists."""
from __future__ import annotations

import datetime as dt
import re


def when(value) -> str:
    """'Today, 23:29', 'Yesterday, 08:05', '7 Dec, 23:29' or '7 Dec 2025, 23:29'."""
    if not value:
        return ""
    if not isinstance(value, dt.datetime):
        return day(value)
    now = dt.datetime.now(value.tzinfo) if value.tzinfo else dt.datetime.now()
    t = value.strftime("%H:%M")
    d = value.date()
    if d == now.date():
        return f"Today, {t}"
    if d == now.date() - dt.timedelta(days=1):
        return f"Yesterday, {t}"
    return f"{day(value)}, {t}"


def day(value) -> str:
    """'7 Dec' this year, '7 Dec 2025' otherwise."""
    if not value:
        return ""
    if isinstance(value, str):
        try:
            value = dt.date.fromisoformat(value[:10])
        except ValueError:
            return value
    d = value.date() if isinstance(value, dt.datetime) else value
    year = "" if d.year == dt.date.today().year else f" {d.year}"
    return f"{d.day} {d.strftime('%b')}{year}"


def pb_title(text: str | None) -> str:
    """The playbook's name from the first line of an instruction ('Playbook 5 - Revenue leakage-based outreach')."""
    first = (text or "").strip().split("\n", 1)[0]
    first = re.split(r"\s+Objective:", first, maxsplit=1)[0]
    first = re.sub(r"^\s*playbook\s*\d+\s*[-–—:]\s*", "", first, flags=re.I)
    first = first[:90].strip(" -—")
    return first[:1].upper() + first[1:] if first else "Untitled playbook"


def pb_objective(text: str | None) -> str:
    m = re.search(r"Objective:\s*(.+?)(?:(?<=[.!?])\s|\n|$)", text or "", re.S)
    return m.group(1).strip() if m else ""


def scenarios(text: str | None) -> list[str]:
    """'- ' lines of a 'when to use' text as a list."""
    return [re.sub(r"^\s*[-*•]\s*", "", ln).strip() for ln in (text or "").splitlines() if ln.strip()]


def words(value) -> str:
    """'HUMAN_VALIDATED' -> 'Human validated', '1 discovery' -> 'Discovery'."""
    v = re.sub(r"^\d+\s+", "", str(value or "")).replace("_", " ").strip()
    return v[:1].upper() + v[1:].lower() if v else ""


def qty(value) -> str:
    """2.0 -> '2', 0.705 -> '0.71', None -> 'no data yet'."""
    if value is None:
        return "No data yet"
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{f:,.0f}" if f == int(f) else f"{f:,.2f}".rstrip("0").rstrip(".") if abs(f) >= 0.01 else f"{f:.4f}"


def list_label(name: str | None, limit: int = 28) -> str:
    """D-077: a list's tab name: an upload's file name without 'Upload', the date, the extension or underscores,
    cut to `limit` characters. The full name goes in the tab's title."""
    text = re.sub(r"^Upload\s+", "", (name or "").strip())
    text = re.sub(r"^dentrebair[\s_-]+", "", text, flags=re.I)      # D-110: the sender's own name tells nothing apart
    text = re.sub(r"\s+\d{4}-\d{2}-\d{2}$", "", text)
    text = re.sub(r"\.(xlsx|csv)$", "", text, flags=re.I)
    text = " ".join(text.replace("_", " ").split()) or "Untitled list"
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def prose(value) -> str:
    """System text for the screen, never the operator's own drafts: each "; " becomes a new sentence, and the first
    letter is a capital ("checking whether they are on LinkedIn; the step runs every 2 minutes" -> "Checking whether
    they are on LinkedIn. The step runs every 2 minutes"). Keeps the rest of each word as it was ("LinkedIn")."""
    from dentrebair.engine.plain_errors import plain
    text = plain(str(value or "").strip())             # D-111: a technical error in plain words first
    text = re.sub(r"\s*;\s*(\S)", lambda m: ". " + m.group(1).upper(), text).rstrip(";").strip()
    return text[:1].upper() + text[1:]
