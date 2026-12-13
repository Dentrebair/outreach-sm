"""D-068, D-088: a list of companies the operator uploads, with each company's pain points, automation suggestions and
up to four contacts.

One row per pain point, automation or contact (.xlsx or .csv); rows with the same website (or, without one, the same
name) are one company. Only the company's name is required; every other value is taken as given, and a value the app
cannot use is reported as a warning, never a reason to leave the row out. Columns the app has no field for are kept
per company as the operator's context for the drafts (`engine_company_notes.extra`).

D-088: the sheet is the research. A pain point counts as evidence once its quote is found on its linked page (a
LinkedIn quote counts as the operator's, unchecked); the first evidenced one becomes the opportunity. A company with
none is offered the sheet's first automation suggestion, which states no fact about the company. Uploaded contacts are
tied to the company by the operator (anchor `operator_upload`): the buyer step chooses among them and looks on the web
only when none of them owns the problem. An uploaded email is a recipient the operator supplied; an uploaded LinkedIn
profile goes onto the LinkedIn route (D-063).
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from dentrebair.engine.buyers import person_key
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.identity import canonical_domain, find_ambiguous, find_existing
from dentrebair.engine.registry import load_registry
from dentrebair.engine.repo import create_campaign
from dentrebair.engine.sourcing import _insert, screen_if_ready
from dentrebair.engine.states import audit
from dentrebair.engine.tasks import start_campaign
from dentrebair.integrations.reachhunt.client import linkedin_handle
from dentrebair.persistence.db import Database, J

COLUMNS = ["Company", "Website", "Country", "City", "Pain point", "Evidence type", "Link", "Quote", "Date", "Angle",
           "Automation", "Why it fits", "Contact name", "Title", "LinkedIn", "Email", "Phone"]
COLUMN_NOTES = {
    "Company": "Required. The company's name.",
    "Website": "Optional. Rows with the same website are one company. Without one, the app cannot look up email "
               "addresses, so give the contacts' LinkedIn or email.",
    "Country": "Optional. Two-letter code (IN, AE, SA, GB, US) or the country's name.",
    "City": "Optional.",
    "Pain point": "Optional. What the company struggles with, one per row (repeat the company on each row). "
                  "It counts only with a link and a quote; without them it is left unused.",
    "Evidence type": "Optional. Where it was seen: job posting, LinkedIn post, news, review, company page.",
    "Link": "The exact page that shows the pain point. Needed for it to count as evidence.",
    "Quote": "A sentence copied word for word from that page. The app opens the page and checks the quote is "
             "there; LinkedIn posts cannot be opened, so a LinkedIn quote counts as yours, unchecked.",
    "Date": "Optional. When it was said (YYYY-MM-DD).",
    "Angle": "Optional. How we could help with it: a hint for the drafts, never stated as a fact.",
    "Automation": "Optional, on a row of its own. An automation to offer when no pain point has evidence; the message "
                  "names it as common for businesses like theirs and asks whether it applies.",
    "Why it fits": "Optional. Why that automation suits this kind of business: a hint for the drafts, never a fact.",
    "Contact name": "Optional. One contact per row, up to four per company. With no contact, the app finds one.",
    "Title": "The contact's job title. Used to choose the best contact for the opportunity.",
    "LinkedIn": "Optional. Their profile link (linkedin.com/in/...). With one, the first message goes on LinkedIn.",
    "Email": "Optional. Used as the recipient you supplied.",
    "Phone": "Optional. Shown on the company page; nothing calls it.",
}
HEADERS = {
    "company": "company", "company name": "company", "name": "company", "organisation": "company", "organization": "company",
    "website": "website", "company website": "website", "domain": "website", "url": "website",
    "country": "country", "city": "city",
    "challenge": "challenge", "challenges": "challenge", "pain point": "challenge", "pain points": "challenge",
    "problem": "challenge",
    "challenge link": "challenge_url", "challenge source": "challenge_url", "source": "challenge_url", "source link": "challenge_url",
    "link": "challenge_url", "evidence link": "challenge_url", "post link": "challenge_url",
    "challenge date": "challenge_date", "date": "challenge_date",
    "quote": "quote", "evidence quote": "quote", "exact quote": "quote", "evidence": "quote",
    "evidence type": "evidence_type", "source type": "evidence_type", "type": "evidence_type",
    "angle": "angle", "our angle": "angle", "how we can help": "angle",
    "automation": "automation", "automations": "automation", "suggested automation": "automation", "automation idea": "automation",
    "offer": "automation", "why it fits": "why_fits", "why": "why_fits", "fit": "why_fits", "rationale": "why_fits",
    "contact name": "contact_name", "contact": "contact_name", "full name": "contact_name", "person": "contact_name",
    "title": "title", "role": "title", "designation": "title", "job title": "title", "position": "title",
    "linkedin": "linkedin", "linkedin url": "linkedin", "linkedin profile": "linkedin", "profile": "linkedin",
    "email": "email", "email address": "email", "phone": "phone", "mobile": "phone", "phone number": "phone",
}
COUNTRIES = {"india": "IN", "united arab emirates": "AE", "uae": "AE", "saudi arabia": "SA", "ksa": "SA", "qatar": "QA",
             "oman": "OM", "kuwait": "KW", "bahrain": "BH", "united kingdom": "GB", "uk": "GB", "england": "GB",
             "united states": "US", "usa": "US", "singapore": "SG", "australia": "AU", "canada": "CA"}
MAX_CONTACTS = 4
MAX_PAIN_POINTS = 10
EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[a-z]{2,}$", re.I)
ACTOR = "engine:upload"


class UploadError(ValueError):
    """Nothing could be imported; `rejected` says why, row by row."""

    def __init__(self, message: str, rejected: list[tuple[int, str]] | None = None):
        super().__init__(message)
        self.rejected = rejected or []


@dataclass
class Contact:
    line: int
    name: str
    title: str | None
    linkedin: str | None
    email: str | None
    phone: str | None


@dataclass
class PainPoint:
    line: int
    text: str
    evidence_type: str | None = None
    url: str | None = None
    quote: str | None = None
    said_on: dt.date | None = None
    angle: str | None = None
    kind: str = "pain_point"                     # or 'automation' (D-088)


@dataclass
class Company:
    line: int
    name: str
    domain: str | None
    website: str | None
    country: str | None
    city: str | None
    challenge: str | None = None
    challenge_url: str | None = None
    challenge_date: dt.date | None = None
    contacts: list[Contact] = field(default_factory=list)
    pain_points: list[PainPoint] = field(default_factory=list)
    extra: dict[str, list[str]] = field(default_factory=dict)       # columns the app has no field for (D-088)


@dataclass
class Parsed:
    companies: list[Company]
    rejected: list[tuple[int, str]]
    warnings: list[str]


# ---------------------------------------------------------------- reading the file
def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)                          # a phone number typed as a number
    if isinstance(value, dt.datetime):
        value = value.date()
    text = " ".join(str(value).split())
    return text or None


def read_rows(filename: str, data: bytes) -> list[tuple[int, dict[str, Any]]]:
    """(line number, {header: cell}) for every non-empty row of the first sheet (.xlsx) or the CSV."""
    if filename.lower().endswith(".xlsx"):
        from openpyxl import load_workbook
        try:
            ws = load_workbook(io.BytesIO(data), read_only=True, data_only=True).worksheets[0]
        except Exception as exc:
            raise UploadError(f"could not open the spreadsheet: {type(exc).__name__}") from exc
        grid = [list(r) for r in ws.iter_rows(values_only=True)]
    elif filename.lower().endswith(".csv"):
        try:
            grid = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
        except UnicodeDecodeError as exc:
            raise UploadError("the CSV is not UTF-8 text; save it as CSV UTF-8 or upload the .xlsx") from exc
    else:
        raise UploadError("upload an .xlsx or .csv file")
    if not grid:
        raise UploadError("the file is empty")
    headers = [_text(h) or "" for h in grid[0]]
    rows = []
    for n, cells in enumerate(grid[1:], start=2):
        row = {headers[i]: cells[i] for i in range(min(len(headers), len(cells))) if headers[i]}
        if any(_text(v) for v in row.values()):
            rows.append((n, row))
    return rows


def _header(name: str) -> str | None:
    return HEADERS.get(" ".join(name.lower().replace("_", " ").replace("-", " ").split()))


def _country(value: str | None) -> str | None:
    if not value:
        return None
    if re.fullmatch(r"[A-Za-z]{2}", value):
        return value.upper()
    return COUNTRIES.get(value.lower().strip(" ."))


def _date(value: Any) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = _text(value)
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d %b %Y", "%d %B %Y"):
        try:
            return dt.datetime.strptime(text or "", fmt).date()
        except ValueError:
            continue
    raise ValueError(text)


def parse(filename: str, data: bytes) -> Parsed:
    """Group the rows by company (website, else name) and read every value. Nothing is written. Only a row without a
    company name is left out; anything else the app cannot use is a warning (D-088)."""
    raw = read_rows(filename, data)
    if not raw:
        raise UploadError("the file has a header row but no data")
    names = {h: _header(h) for h in raw[0][1]}
    if "company" not in set(names.values()):
        raise UploadError("the first row needs a Company column (the company's name)")
    rejected: list[tuple[int, str]] = []
    warnings: list[str] = []
    companies: dict[str, Company] = {}
    for line, cells in raw:
        v: dict[str, Any] = {}
        extra: dict[str, str] = {}
        for h, cell in cells.items():
            key = names.get(h) or _header(h)
            if key is None:
                if _text(cell):
                    extra[h] = _text(cell)
            elif key not in v:
                v[key] = cell if key == "challenge_date" else _text(cell)
        name, website, country = v.get("company"), v.get("website"), _country(v.get("country"))
        if not name:
            rejected.append((line, "needs the company's name"))
            continue
        if v.get("country") and not country:
            warnings.append(f"line {line}: country {v['country']!r} is not a two-letter code or a known name; left blank")
        url = website if not website or "//" in website else f"https://{website}"
        domain = canonical_domain(url)
        if website and not domain:
            warnings.append(f"line {line}: website {website[:80]!r} is not a web address; left blank")
            url = None
        key = domain or f"name:{' '.join(name.lower().split())}"
        co = companies.get(key)
        if co is None:
            co = companies[key] = Company(line, name[:200], domain, url if domain else None, country, v.get("city"))
        elif co.name.lower() != name.lower() or (country and co.country and co.country != country):
            warnings.append(f"line {line}: {domain} is already listed as {co.name}{f' ({co.country})' if co.country else ''}; kept that")
        if country and not co.country:
            co.country = country
        for h, value in extra.items():
            seen = co.extra.setdefault(h, [])
            if value not in seen:
                seen.append(value[:1000])
        _pain_point(line, v, co, warnings)
        _automation(line, v, co, warnings)
        contact = _contact(line, v, co, warnings)
        if contact:
            co.contacts.append(contact)
    return Parsed(list(companies.values()), rejected, warnings)


def _add_point(line: int, p: PainPoint, co: Company, warnings: list[str]) -> None:
    same = (p.kind, " ".join(p.text.lower().split()), p.url, p.quote)
    if any((q.kind, " ".join(q.text.lower().split()), q.url, q.quote) == same for q in co.pain_points):
        return                                      # the same row repeated on a contact row
    if len(co.pain_points) >= MAX_PAIN_POINTS:
        warnings.append(f"line {line}: {co.name} has more than {MAX_PAIN_POINTS} pain points and automations; this one was left out")
        return
    co.pain_points.append(p)


def _pain_point(line: int, v: dict, co: Company, warnings: list[str]) -> None:
    """D-074: a row's pain point, with its link, quote, date and angle. The first one is also the company's note."""
    text = v.get("challenge")
    if not text:
        if v.get("quote") or v.get("challenge_url"):
            warnings.append(f"line {line}: a link or quote needs its pain point in the same row; ignored")
        return
    url = v.get("challenge_url")
    if url and not re.match(r"^https?://", url):
        warnings.append(f"line {line}: link {url[:80]!r} is not a web address; ignored")
        url = None
    said_on = None
    if _text(v.get("challenge_date")):
        try:
            said_on = _date(v["challenge_date"])
        except ValueError:
            warnings.append(f"line {line}: date {_text(v['challenge_date'])!r} not understood; left blank")
    _add_point(line, PainPoint(line, text[:2000], (v.get("evidence_type") or "")[:60] or None, url,
                               (v.get("quote") or "")[:1500] or None, said_on, (v.get("angle") or "")[:600] or None), co, warnings)
    if co.challenge is None:
        co.challenge, co.challenge_url, co.challenge_date = text[:2000], url, said_on


def _automation(line: int, v: dict, co: Company, warnings: list[str]) -> None:
    """D-088: an automation the operator suggests for the company, with why it fits that kind of business."""
    text = v.get("automation")
    if text:
        _add_point(line, PainPoint(line, text[:2000], angle=(v.get("why_fits") or "")[:600] or None, kind="automation"),
                   co, warnings)
    elif v.get("why_fits"):
        warnings.append(f"line {line}: 'why it fits' needs its automation in the same row; ignored")


def _contact(line: int, v: dict, co: Company, warnings: list[str]) -> Contact | None:
    name = v.get("contact_name")
    rest = [v.get(k) for k in ("title", "linkedin", "email", "phone")]
    if not name:
        if any(rest):
            warnings.append(f"line {line}: {co.name}: a contact needs a name; this row's contact was left out")
        return None
    if not person_key(name) or len(name) < 3:
        warnings.append(f"line {line}: {co.name}: {name!r} is not a person's name; contact left out")
        return None
    if any(person_key(c.name) == person_key(name) for c in co.contacts):
        return None                                 # the same person repeated on a pain point row
    if len(co.contacts) >= MAX_CONTACTS:
        warnings.append(f"line {line}: {co.name}: more than {MAX_CONTACTS} contacts; {name} was left out")
        return None
    linkedin, email = v.get("linkedin"), (v.get("email") or "").lower() or None
    if linkedin and not linkedin_handle(linkedin if "//" in linkedin else f"https://{linkedin}"):
        warnings.append(f"line {line}: {co.name}: {name}'s LinkedIn {linkedin[:80]!r} is not a profile link "
                        "(linkedin.com/in/...); contact kept without it")
        linkedin = None
    elif linkedin and "//" not in linkedin:
        linkedin = f"https://{linkedin}"
    if email and not EMAIL_RE.match(email):
        warnings.append(f"line {line}: {co.name}: {name}'s email {email!r} is not an address; contact kept without it")
        email = None
    return Contact(line, name[:80], (v.get("title") or "")[:100] or None, linkedin, email, v.get("phone"))


# ---------------------------------------------------------------- writing it
@dataclass
class UploadResult:
    campaign_id: str
    upload_id: str
    report: dict


def import_upload(db: Database, cfg: EngineConfig, *, filename: str, data: bytes, campaign_name: str | None,
                  company_usd: Decimal | None, actor: str, is_mock: bool = False,
                  campaign_id: str | None = None) -> UploadResult:
    """Make the upload's campaign and its companies, notes and contacts, in the order given; queue screening for the
    first batch (D-071: the operator starts each next one with `release_next`). `campaign_id`: a pasted list's campaign, made when the text was read (D-069); it is used instead of a new one."""
    parsed = parse(filename, data)
    rejected, companies = list(parsed.rejected), parsed.companies
    if not companies:
        raise UploadError("no company in the file could be imported", sorted(rejected))
    per = company_usd if company_usd is not None else cfg.budgets.upload_company_usd
    name = (campaign_name or "").strip()[:120]
    if campaign_id:
        cid = campaign_id
        db.run("UPDATE engine_research_campaigns SET name=COALESCE(%s, name), config=config - 'pending', updated_at=now() "
               "WHERE id=%s", (name or None, cid))
    else:
        cid = create_campaign(db, name or f"Upload {filename[:60]} {dt.date.today().isoformat()}", cfg, actor=actor,
                              config={"upload": True, "filename": filename[:200]})
    reserve = min(cfg.budgets.company_reserve_usd, (per / 3).quantize(Decimal("0.01")))
    db.run("UPDATE engine_research_campaigns SET company_budget_usd=%s, company_reserve_usd=%s, budget_usd=%s WHERE id=%s",
           (per, reserve, per * len(companies), cid))
    start_campaign(db, cid, actor)
    report: dict[str, Any] = {"created": [], "duplicate": [], "needs_review": [], "contacts": 0,
                              "rejected": [], "warnings": parsed.warnings, "company_usd": str(per)}
    with db.tx() as c:
        uid = str(c.execute("INSERT INTO engine_uploads(campaign_id, filename, rows, report, created_by) VALUES (%s,%s,%s,%s,%s) "
                            "RETURNING id", (cid, filename[:200], sum(1 + len(co.contacts) for co in companies), J({}), actor)
                            ).fetchone()["id"])
    registry = load_registry()
    for position, co in enumerate(companies, start=1):
        with db.tx() as c:
            existing = find_existing(c, place_id=None, domain=co.domain)
            if existing:
                company_id, outcome = str(existing["id"]), "duplicate"
                c.execute("INSERT INTO engine_campaign_companies(campaign_id, company_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                          (cid, company_id))
            else:
                amb = find_ambiguous(c, name=co.name, city=co.city, country=co.country, phone=None)
                note = f"may be the same business as '{amb['name']}' ({amb['id']}): {amb['why']}" if amb else None
                company_id = _insert(c, cid, name=co.name, discovery_mode="csv", place_id=None, domain=co.domain,
                                     country=co.country, city=co.city, website=co.website, phone=None, identity_note=note,
                                     place=None, search_term=None, registry=registry, is_mock=is_mock)
                outcome = "needs_review" if amb else "created"
            c.execute("INSERT INTO engine_company_notes(campaign_id, company_id, upload_id, challenge, challenge_url, "
                      "challenge_date, position, extra) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                      (cid, company_id, uid, co.challenge, co.challenge_url, co.challenge_date, position,
                       J({h: "; ".join(vals)[:1500] for h, vals in co.extra.items()})))
            for seq, p in enumerate(co.pain_points, start=1):
                checked = p.kind == "pain_point" and p.url
                c.execute("INSERT INTO engine_pain_points(campaign_id, company_id, upload_id, seq, line, text, evidence_type, url, "
                          "quote, said_on, angle, kind, status, checked_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                          (cid, company_id, uid, seq, p.line, p.text, p.evidence_type, p.url, p.quote, p.said_on, p.angle,
                           p.kind, "unchecked" if checked else "no_link", None if checked else dt.datetime.now(dt.timezone.utc)))
            for pos, ct in enumerate(co.contacts, start=1):
                _store_contact(c, company_id, uid, pos, ct, is_mock)
            report["contacts"] += len(co.contacts)
            audit(c, actor, "engine:company_uploaded", "engine_company", company_id,
                  {"campaign_id": cid, "upload_id": uid, "outcome": outcome, "contacts": len(co.contacts),
                   "challenge": bool(co.challenge), "pain_points": len(co.pain_points), "extra_columns": sorted(co.extra)})
        report[outcome].append({"line": co.line, "name": co.name, "domain": co.domain, "company_id": company_id})
    release_next(db, cfg, cid)
    report["rejected"] = sorted(rejected)
    db.run("UPDATE engine_uploads SET report=%s WHERE id=%s", (J(report), uid))
    return UploadResult(cid, uid, report)


# ---------------------------------------------------------------- batches (D-071)
@dataclass
class Batches:
    size: int
    total: int
    released: int
    ready: bool = False            # the companies let in so far are all finished: the next batch can start

    @property
    def count(self) -> int:
        return -(-self.total // self.size)

    @property
    def current(self) -> int:
        """The batch being worked on: the last one let in."""
        return max(1, -(-self.released // self.size))

    @property
    def waiting(self) -> int:
        return self.total - self.released


def batches(db: Database, cfg: EngineConfig, campaign_id: str) -> Batches | None:
    row = db.one("SELECT count(*) AS total, count(released_at) AS released FROM engine_company_notes WHERE campaign_id=%s",
                 (campaign_id,))
    if not row or not row["total"]:
        return None
    return Batches(cfg.budgets.upload_batch_size, row["total"], row["released"],
                   row["released"] < row["total"] and batch_ready(db, campaign_id))


def batch_ready(db: Database, campaign_id: str) -> bool:
    """Every company let in so far is finished on the board: drafts waiting for the operator, stopped, or waiting for
    them."""
    from dentrebair.engine.board import statuses
    let_in = [str(r["company_id"]) for r in db.all(
        "SELECT company_id FROM engine_company_notes WHERE campaign_id=%s AND released_at IS NOT NULL", (campaign_id,))]
    return not let_in or all(st.finished for st in statuses(db, campaign_id, company_ids=let_in))


def release_next(db: Database, cfg: EngineConfig, campaign_id: str, actor: str = "engine:batches") -> list[str]:
    """Let the list's next `upload_batch_size` companies into the pipeline, in the order given: the first batch on upload,
    each later one when the operator presses Start the next (D-071), and only once `batch_ready`. Only while the list
    is running. Returns the companies let in; screening is queued for those still new and confirmed (an identity
    question is answered on the company page first)."""
    camp = db.one("SELECT status FROM engine_research_campaigns WHERE id=%s", (campaign_id,))
    if camp is None or camp["status"] != "running":
        return []
    nxt = [str(r["company_id"]) for r in db.all(
        "SELECT company_id FROM engine_company_notes WHERE campaign_id=%s AND released_at IS NULL ORDER BY position LIMIT %s",
        (campaign_id, cfg.budgets.upload_batch_size))]
    if not nxt or not batch_ready(db, campaign_id):
        return []
    with db.tx() as c:
        done = [str(r["company_id"]) for r in c.execute(
            "UPDATE engine_company_notes SET released_at=now() WHERE campaign_id=%s AND company_id = ANY(%s::uuid[]) "
            "AND released_at IS NULL RETURNING company_id", (campaign_id, nxt)).fetchall()]
        if done:
            audit(c, actor, "engine:batch_released", "engine_research_campaign", campaign_id,
                  {"companies": len(done)})
    for company_id in done:
        screen_if_ready(db, campaign_id, company_id)
    return done


def release_companies(db: Database, campaign_id: str, company_ids: list[str], actor: str) -> list[str]:
    """D-078: let chosen companies into the pipeline now, ahead of their batch (the operator pressed Run on them)."""
    camp = db.one("SELECT status FROM engine_research_campaigns WHERE id=%s", (campaign_id,))
    if camp is None or camp["status"] != "running" or not company_ids:
        return []
    with db.tx() as c:
        done = [str(r["company_id"]) for r in c.execute(
            "UPDATE engine_company_notes SET released_at=now() WHERE campaign_id=%s AND company_id = ANY(%s::uuid[]) "
            "AND released_at IS NULL RETURNING company_id", (campaign_id, company_ids)).fetchall()]
        if done:
            audit(c, actor, "engine:companies_released", "engine_research_campaign", campaign_id, {"companies": done})
    for company_id in done:
        screen_if_ready(db, campaign_id, company_id)
    return done


# ---------------------------------------------------------------- deleting a list (D-073)
CONTACTED = ("inviting", "invited", "accepted", "messaged", "replied", "emailing", "emailed")   # LinkedIn states that reached a person


def delete_list(db: Database, campaign_id: str, actor: str) -> dict[str, int]:
    """Remove an uploaded or pasted list so its companies can be added again from scratch: the list, its tasks, research,
    drafts, and the companies that are in no other list (with their contacts). Companies also in another list only lose
    this list's work. Spending rows stay, unlinked, so totals are unchanged; the audit log keeps the deletion. Refused
    once anyone in it was contacted (a LinkedIn request or a live email), so sent outreach never loses its record."""
    with db.tx() as c:
        camp = c.execute("SELECT id, name, config FROM engine_research_campaigns WHERE id=%s FOR UPDATE", (campaign_id,)).fetchone()
        if camp is None or not is_upload_campaign(camp):
            raise UploadError("only an uploaded or pasted list can be deleted here")
        sent = c.execute("SELECT count(*) AS n FROM outbox o JOIN engine_drafts d ON d.id=o.engine_draft_id "
                         "WHERE d.campaign_id=%s AND NOT o.dry_run", (campaign_id,)).fetchone()["n"]
        asked = c.execute("SELECT count(*) AS n FROM engine_linkedin_outreach l JOIN engine_opportunities o ON o.id=l.opportunity_id "
                          "WHERE o.campaign_id=%s AND l.state = ANY(%s)",
                          (campaign_id, list(CONTACTED))).fetchone()["n"]
        if sent or asked:
            raise UploadError(f"{sent + asked} of its prospects were already contacted, so the list keeps its record; "
                              "stop it instead")
        only = [str(r["company_id"]) for r in c.execute(
            "SELECT company_id FROM engine_campaign_companies cc WHERE campaign_id=%s AND NOT EXISTS "
            "(SELECT 1 FROM engine_campaign_companies o WHERE o.company_id=cc.company_id AND o.campaign_id<>cc.campaign_id)",
            (campaign_id,)).fetchall()]
        c.execute("UPDATE engine_research_campaigns SET status='stopped', updated_at=now() WHERE id=%s", (campaign_id,))
        c.execute("UPDATE budget_ledger SET engine_campaign_id=NULL, engine_task_id=NULL, engine_company_id=NULL "
                  "WHERE engine_campaign_id=%s OR engine_company_id = ANY(%s::uuid[]) OR engine_task_id IN "
                  "(SELECT id FROM engine_research_tasks WHERE campaign_id=%s)", (campaign_id, only, campaign_id))
        c.execute("DELETE FROM outbox WHERE dry_run AND engine_draft_id IN (SELECT id FROM engine_drafts WHERE campaign_id=%s)",
                  (campaign_id,))
        c.execute("DELETE FROM engine_companies WHERE id = ANY(%s::uuid[])", (only,))
        c.execute("DELETE FROM engine_research_campaigns WHERE id=%s", (campaign_id,))
        audit(c, actor, "engine:list_deleted", "engine_research_campaign", campaign_id,
              {"name": camp["name"], "companies_removed": len(only)})
    return {"companies_removed": len(only)}


def released(db: Database, campaign_id: str, company_id: str) -> bool:
    """Not part of an upload, or its batch was let in."""
    row = db.one("SELECT released_at FROM engine_company_notes WHERE campaign_id=%s AND company_id=%s",
                 (campaign_id, company_id))
    return row is None or row["released_at"] is not None


def _store_contact(c, company_id: str, upload_id: str, position: int, ct: Contact, is_mock: bool) -> None:
    row = c.execute(
        "INSERT INTO engine_contacts(company_id, full_name, name_key, role, anchor, evidence, profile_url, phone, verified_on, is_mock) "
        "VALUES (%s,%s,%s,%s,'operator_upload',%s,%s,%s,current_date,%s) ON CONFLICT (company_id, name_key) DO UPDATE SET "
        "profile_url=COALESCE(EXCLUDED.profile_url, engine_contacts.profile_url), phone=COALESCE(EXCLUDED.phone, engine_contacts.phone), "
        "role=CASE WHEN engine_contacts.anchor='operator_upload' THEN EXCLUDED.role ELSE engine_contacts.role END, updated_at=now() "
        "RETURNING id",
        (company_id, ct.name, person_key(ct.name), ct.title or "unknown", J([{"source": "operator_upload", "upload_id": upload_id,
                                                                            "line": ct.line}]),
         ct.linkedin, ct.phone, is_mock)).fetchone()
    if ct.email:
        c.execute("INSERT INTO engine_contact_emails(contact_id, email, status, source, note) VALUES (%s,%s,'NOT_VERIFIED','operator',%s) "
                  "ON CONFLICT (contact_id, email) DO UPDATE SET source='operator'", (row["id"], ct.email, "from your upload"))
    c.execute("INSERT INTO engine_upload_contacts(upload_id, company_id, contact_id, position, line) VALUES (%s,%s,%s,%s,%s) "
              "ON CONFLICT DO NOTHING", (upload_id, company_id, row["id"], position, ct.line))


# ---------------------------------------------------------------- what the other stages read
def note_for(db: Database, campaign_id: str, company_id: str) -> dict | None:
    return db.one("SELECT * FROM engine_company_notes WHERE campaign_id=%s AND company_id=%s", (campaign_id, company_id))


def pain_points(db: Database, campaign_id: str, company_id: str) -> list[dict]:
    """D-074: the pain points the campaign's sheet gave for the company, in the sheet's order."""
    return db.all("SELECT * FROM engine_pain_points WHERE campaign_id=%s AND company_id=%s ORDER BY seq", (campaign_id, company_id))


EVIDENCED = ("found", "pasted")
STATUS_WORDS = {
    "unchecked": "Not checked yet", "no_link": "No link, so a hint only", "no_quote": "No usable quote, so a hint only",
    "found": "Evidence: checked on the page", "not_found": "Quote not on the page, so a hint only",
    "unreadable": "Page could not be opened, so a hint only",
    "pasted": "Evidence: your LinkedIn quote, not checked by the app",
}


def note_line(points: list[dict]) -> str | None:
    """The operator's pain points for a model payload. Checked ones are also among the company sources and are cited
    there; the rest are leads, never facts. An angle is the operator's idea for the drafts, never a company fact."""
    if not points:
        return None
    lines = []
    for p in points:
        if p["kind"] == "automation":
            why = f" Why it fits (the operator's view, not a fact): {' '.join(p['angle'].split())[:300]}" if p["angle"] else ""
            lines.append(f"A{p['seq']} (an automation the operator suggests, not a fact): {' '.join(p['text'].split())[:600]}.{why}")
            continue
        when = f", {p['said_on'].isoformat()}" if p["said_on"] else ""
        kind = f"{p['evidence_type']}, " if p["evidence_type"] else ""
        state = ("evidence: its page is in the company sources; cite that source, not this line"
                 if p["status"] in EVIDENCED else "a lead to check, not evidence; never state it as a fact or cite it")
        angle = f" Operator's angle (an idea for the message, not a fact): {' '.join(p['angle'].split())[:300]}" if p["angle"] else ""
        lines.append(f"P{p['seq']} ({kind}{state}{when}): {' '.join(p['text'].split())[:600]}.{angle}")
    return "Operator's pain points and automation suggestions from their sheet:\n" + "\n".join(lines)


def uploaded_contacts(db: Database, campaign_id: str, company_id: str) -> list[dict]:
    """The contacts the campaign's upload gave for the company, in the sheet's order, with the address supplied."""
    return db.all("SELECT ct.*, uc.position, uc.line, em.email, em.id AS email_id FROM engine_company_notes n "
                  "JOIN engine_upload_contacts uc ON uc.upload_id=n.upload_id AND uc.company_id=n.company_id "
                  "JOIN engine_contacts ct ON ct.id=uc.contact_id "
                  "LEFT JOIN LATERAL (SELECT e.email, e.id FROM engine_contact_emails e WHERE e.contact_id=ct.id AND e.source='operator' "
                  "ORDER BY e.created_at DESC LIMIT 1) em ON true "
                  "WHERE n.campaign_id=%s AND n.company_id=%s ORDER BY uc.position", (campaign_id, company_id))


def is_upload_campaign(campaign: dict | None) -> bool:
    return bool(campaign and (campaign.get("config") or {}).get("upload"))


def template_xlsx() -> bytes:
    """The upload template: the columns, and a second sheet saying what goes in each."""
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Companies"
    ws.append(COLUMNS)
    for i, col in enumerate(COLUMNS, start=1):
        ws.column_dimensions[ws.cell(1, i).column_letter].width = max(14, len(col) + 4)
    notes = wb.create_sheet("How to fill")
    notes.append(["Column", "What goes in it"])
    for col in COLUMNS:
        notes.append([col, COLUMN_NOTES[col]])
    notes.append([])
    notes.append(["", "One row per contact. Repeat the company's columns on each of its rows (up to four rows per "
                      "company). A company with no contact needs one row with the contact columns left empty."])
    notes.column_dimensions["A"].width = 18
    notes.column_dimensions["B"].width = 110
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
