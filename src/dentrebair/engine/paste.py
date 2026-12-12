"""D-069: companies pasted as free text on Add companies, read into the same rows an uploaded file gives (D-068).

Reading makes the list's campaign straight away, still pending (`config.pending`), so the one model call is charged to
it (sourcing stage) and the operator can check the result before anything starts. Code keeps only what the text
holds: a website, link, email, LinkedIn handle, phone or name the model returns that is not written in the pasted text
is dropped and listed. The rows then go through `uploads.parse`, so a pasted list is checked exactly like a file, and
Start imports them into the same campaign with `uploads.import_upload`.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import re
from dataclasses import dataclass, field

from pydantic import Field

from dentrebair.agents.llm import LLMGateway, WorkerFailed
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.engine import llm as engine_llm
from dentrebair.engine.base import StrictModel
from dentrebair.engine.budget import BudgetRefused, EngineBudget, Spend
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.enums import CampaignStatus, Stage
from dentrebair.engine.identity import canonical_domain
from dentrebair.engine.repo import create_campaign
from dentrebair.engine.states import audit
from dentrebair.engine.tasks import start_campaign
from dentrebair.engine.untrusted import as_data
from dentrebair.engine.uploads import COLUMNS, MAX_CONTACTS, UploadError, parse
from dentrebair.integrations.reachhunt.client import linkedin_handle
from dentrebair.persistence.db import Database, J

WORKER = "engine_paste"
FILENAME = "pasted.csv"                   # read as CSV; the board says "your pasted text"
MIN_CHARS = 20


class PastedContact(StrictModel):
    name: str = Field(max_length=120)
    title: str | None = Field(default=None, max_length=160)
    linkedin: str | None = Field(default=None, max_length=300)
    email: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=60)


class PastedCompany(StrictModel):
    name: str = Field(max_length=200)
    website: str | None = Field(default=None, max_length=300)
    country: str | None = Field(default=None, max_length=60)
    city: str | None = Field(default=None, max_length=100)
    challenge: str | None = Field(default=None, max_length=2000)
    challenge_link: str | None = Field(default=None, max_length=1000)
    challenge_date: str | None = Field(default=None, max_length=10)
    contacts: list[PastedContact] = Field(default_factory=list, max_length=MAX_CONTACTS)


class PastedList(StrictModel):
    companies: list[PastedCompany] = Field(max_length=50)
    nothing_found: str | None = Field(default=None, max_length=400)


# ---------------------------------------------------------------- keeping only what the text holds
def _plain(text: str) -> str:
    words = (w.strip(".") for w in re.sub(r"[^0-9a-z@.]+", " ", text.lower()).split())
    return " " + " ".join(w for w in words if w) + " "


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 3]


@dataclass
class Grounded:
    text: str
    plain: str = field(init=False)
    lower: str = field(init=False)
    digits: str = field(init=False)
    dropped: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.plain, self.lower = _plain(self.text), self.text.lower()
        self.digits = re.sub(r"\D", "", self.text)

    def named(self, value: str | None) -> bool:
        """The words of `value`, in order, appear in the text (case, punctuation and spacing aside)."""
        p = _plain(value or "").strip()
        return bool(p) and f" {p} " in self.plain

    def keep(self, value: str | None, ok: bool, what: str) -> str | None:
        if value and not ok:
            self.dropped.append(f"{what} {value[:80]!r} is not written in your text; left out")
            return None
        return value or None


def ground(text: str, out: PastedList) -> tuple[list[dict], list[str]]:
    """The model's companies as upload rows (`uploads.COLUMNS`), keeping only values the text holds."""
    g, rows = Grounded(text), []
    for co in out.companies:
        if not g.named(co.name):
            g.dropped.append(f"company {co.name[:80]!r} is not written in your text; left out")
            continue
        site = co.website
        domain = canonical_domain(site if not site or "//" in site else f"https://{site}") if site else None
        website = g.keep(site, bool(domain) and domain in g.lower, f"{co.name}: website")
        city = g.keep(co.city, g.named(co.city), f"{co.name}: city")
        country = co.country
        if country and not (g.named(country) or (len(country) == 2 and f" {country.lower()} " in g.plain) or city):
            country = g.keep(country, False, f"{co.name}: country")
        challenge = co.challenge
        if challenge:
            words = _words(challenge)
            said = sum(1 for w in words if w in g.lower)
            challenge = g.keep(challenge, not words or said / len(words) >= 0.8, f"{co.name}: challenge")
        link = g.keep(co.challenge_link, bool(co.challenge_link) and co.challenge_link.rstrip(".,;)") in text,
                      f"{co.name}: challenge link")
        date = co.challenge_date
        if date and not (re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) and date[:4] in text):
            date = g.keep(date, False, f"{co.name}: challenge date")
        base = {"Company": co.name, "Website": website, "Country": country, "City": city, "Challenge": challenge,
                "Challenge link": link, "Challenge date": date}
        people = []
        for ct in co.contacts:
            if not g.named(ct.name):
                g.dropped.append(f"{co.name}: contact {ct.name[:80]!r} is not written in your text; left out")
                continue
            handle = linkedin_handle(ct.linkedin if not ct.linkedin or "//" in ct.linkedin else f"https://{ct.linkedin}") \
                if ct.linkedin else None
            phone = re.sub(r"\D", "", ct.phone or "")
            people.append({
                "Contact name": ct.name,
                "Title": g.keep(ct.title, g.named(ct.title), f"{co.name}: {ct.name}'s title"),
                "LinkedIn": g.keep(ct.linkedin, bool(handle) and handle.lower() in g.lower, f"{co.name}: {ct.name}'s LinkedIn"),
                "Email": g.keep(ct.email, bool(ct.email) and ct.email.lower() in g.lower, f"{co.name}: {ct.name}'s email"),
                "Phone": g.keep(ct.phone, len(phone) >= 7 and phone in g.digits, f"{co.name}: {ct.name}'s phone"),
            })
        rows += [{**base, **p} for p in people] or [base]
    return rows, g.dropped


def to_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COLUMNS, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: ("" if v is None else v) for k, v in r.items()})
    return buf.getvalue()


# ---------------------------------------------------------------- reading the text into a pending campaign
class PasteError(ValueError):
    """The text could not be read; nothing was started. `campaign_id`: the pending list, when one was made."""

    def __init__(self, message: str, campaign_id: str | None = None):
        super().__init__(message)
        self.campaign_id = campaign_id


def default_name(today: dt.date | None = None) -> str:
    return f"Pasted list, {(today or dt.date.today()).strftime('%-d %b')}"


def read(db: Database, cfg: EngineConfig, budget: EngineBudget, llm: LLMGateway | None, *, text: str, actor: str,
         campaign_id: str | None = None) -> str:
    """Read the text with one model call and keep the result on the list's pending campaign (made here when
    `campaign_id` is None). Returns the campaign id."""
    text = (text or "").strip()
    if len(text) < MIN_CHARS:
        raise PasteError("paste a few lines about the company or companies first")
    if len(text) > cfg.paste.max_chars:
        raise PasteError(f"the text is {len(text):,} characters; the limit is {cfg.paste.max_chars:,}. Split it into two lists")
    if llm is None:
        raise PasteError("no model is set up (OPENROUTER_API_KEY), so the text cannot be read; upload a file instead")
    if campaign_id is None:
        campaign_id = create_campaign(db, default_name(), cfg, actor=actor,
                                      config={"upload": True, "source": "paste", "pending": True, "filename": FILENAME})
    elif not is_pending(db.one("SELECT config FROM engine_research_campaigns WHERE id=%s", (campaign_id,))):
        raise PasteError("this list has already been started")
    start_campaign(db, campaign_id, actor)                 # a reservation needs a running campaign; set back below
    prompt = load_file_prompt(WORKER)
    try:
        res = engine_llm.structured(llm, budget, Spend(campaign_id, Stage.SOURCING), worker=WORKER, instructions=prompt.text,
                                    sources=[as_data("N1", "operator://pasted-text", text, max_chars=cfg.paste.max_chars)],
                                    payload="Read the operator's notes in source N1.", output_model=PastedList,
                                    tier=cfg.paste.model_tier, max_tokens=cfg.paste.max_tokens, prompt_version=prompt.version)
        out = res.output
    except (WorkerFailed, BudgetRefused) as exc:
        raise PasteError(f"the text could not be read: {str(exc)[:300]}", campaign_id) from exc
    finally:
        db.run("UPDATE engine_research_campaigns SET status=%s, updated_at=now() WHERE id=%s",
               (CampaignStatus.DRAFT.value, campaign_id))
    rows, dropped = ground(text, out)
    with db.tx() as c:
        c.execute("UPDATE engine_research_campaigns SET config = config || %s WHERE id=%s",
                  (J({"paste": {"text": text, "csv": to_csv(rows), "dropped": dropped, "nothing_found": out.nothing_found}}),
                   campaign_id))
        audit(c, actor, "engine:paste_read", "engine_campaign", campaign_id,
              {"companies": len(out.companies), "rows": len(rows), "dropped": len(dropped)})
    return campaign_id


def is_pending(campaign: dict | None) -> bool:
    return bool(campaign and (campaign.get("config") or {}).get("pending"))


@dataclass
class Preview:
    campaign: dict
    text: str
    companies: list
    problems: list[str]
    cost_usd: float


def preview(db: Database, campaign_id: str) -> Preview | None:
    camp = db.one("SELECT * FROM engine_research_campaigns WHERE id=%s", (campaign_id,))
    if not is_pending(camp):
        return None
    paste = camp["config"].get("paste") or {}
    companies, problems = [], list(paste.get("dropped") or [])
    if paste.get("csv"):
        try:
            parsed = parse("pasted.csv", paste["csv"].encode())
            companies = parsed.companies
            problems += [why for _, why in parsed.rejected] + parsed.warnings
        except UploadError as exc:
            problems.append(str(exc))
    if not companies and paste.get("nothing_found"):
        problems.append(paste["nothing_found"])
    cost = db.one("SELECT COALESCE(SUM(amount),0) AS s FROM budget_ledger WHERE engine_campaign_id=%s AND kind='cost_usd' "
                  "AND entry='actual'", (campaign_id,))["s"]
    return Preview(camp, paste.get("text") or "", companies, problems, float(cost))


def discard(db: Database, campaign_id: str, actor: str) -> None:
    with db.tx() as c:
        c.execute("UPDATE engine_research_campaigns SET status=%s, updated_at=now() WHERE id=%s AND config ? 'pending'",
                  (CampaignStatus.STOPPED.value, campaign_id))
        audit(c, actor, "engine:paste_discarded", "engine_campaign", campaign_id, {})

