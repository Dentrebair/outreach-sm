"""D-068, D-088: a list of companies the operator uploads, with each company's pain points, automation suggestions and
up to four contacts.

One row per pain point, automation or contact (.xlsx or .csv). D-089: every tab of a workbook is read, each with its
own header row; rows with the same Company ID, website or (without one) name are one company, whichever tab they are
on. Only the company's name is required; every other value is taken as given, and a value the app
cannot use is reported as a warning, never a reason to leave the row out. Columns the app has no field for are kept
per company as the operator's context for the drafts (`engine_company_notes.extra`).

D-088: the sheet is the research. A pain point counts as evidence once its quote is found on its linked page (a
LinkedIn quote counts as the operator's, unchecked); the first evidenced one becomes the opportunity. A company with
none is offered the sheet's first automation suggestion, which states no fact about the company; D-089: failing that,
an unchecked pain point or a general automation, asked as a question, so no company stops for want of an offer. Uploaded contacts are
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
from dentrebair.engine.identity import canonical_domain, find_existing
from dentrebair.engine.repo import create_campaign
from dentrebair.engine.screening import screen_if_ready
from dentrebair.engine.states import audit
from dentrebair.engine.tasks import start_campaign
from dentrebair.integrations.reachhunt.client import linkedin_handle
from dentrebair.persistence.db import Database, J

COLUMNS = ["Company", "Website", "Country", "City", "Pain point", "Evidence type", "Link", "Quote", "Date", "Angle",
           "Automation", "Why it fits", "Contact name", "Title", "LinkedIn", "Email", "Phone",
           "Email subject", "Email body", "LinkedIn note", "LinkedIn message"]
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
    "Email subject": "Optional. Your email's subject line, used word for word.",
    "Email body": "Optional. Your email, used word for word (blank lines between paragraphs). On a contact's row it is "
                  "for that contact, who is then the one contacted; on a row with no contact, for whoever is chosen. "
                  "[First name] is filled in.",
    "LinkedIn note": "Optional. The connection request note, used word for word. LinkedIn allows 300 characters.",
    "LinkedIn message": "Optional. The first LinkedIn message after they accept, used word for word.",
}
HEADERS = {
    "company": "company", "company name": "company", "name": "company", "organisation": "company", "organization": "company",
    "company id": "company_id", "company code": "company_id",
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
    "proposed solution": "automation", "primary opportunity": "automation", "task hypothesis": "automation",
    "opportunity": "automation", "solution": "automation", "use case": "automation", "ai opportunity": "automation",
    "automation opportunity": "automation", "validation question": "question", "question to ask": "question",
    "primary metric": "metric", "metric": "metric", "source url": "source_url",
    "contact name": "contact_name", "contact": "contact_name", "full name": "contact_name", "person": "contact_name",
    "decision maker": "contact_name", "decision maker name": "contact_name",
    "title": "title", "role": "title", "designation": "title", "job title": "title", "position": "title",
    "linkedin": "linkedin", "linkedin url": "linkedin", "linkedin profile": "linkedin", "profile": "linkedin",
    "email": "email", "email address": "email", "professional email": "email", "work email": "email", "phone": "phone", "mobile": "phone", "phone number": "phone",
    "subject": "email_subject", "subject line": "email_subject", "cold email": "email_body", "outreach email": "email_body",
    "first email": "email_body", "first message": "li_message", "dm": "li_message",
}
DRAFT_KEYS = ("email_subject", "email_body", "li_note", "li_message")     # D-102: the outreach texts, used word for word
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
class SheetDraft:
    line: int
    contact_key: str | None                      # person_key of the contact on the row; None: for whoever is chosen
    texts: dict[str, str]                        # DRAFT_KEYS -> text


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
    drafts: list[SheetDraft] = field(default_factory=list)          # D-102: the outreach texts the sheet gives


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


@dataclass
class Sheet:
    title: str | None                               # the tab's name; None for a CSV
    headers: list[str]
    rows: list[tuple[int, dict[str, Any]]]          # (line number, {header: cell}) for every non-empty row


def _grid_sheet(title: str | None, grid: list[list[Any]]) -> Sheet | None:
    if not any(_text(c) for r in grid for c in r):
        return None
    headers = [_text(h) or "" for h in grid[0]]
    rows = []
    for n, cells in enumerate(grid[1:], start=2):
        row = {headers[i]: cells[i] for i in range(min(len(headers), len(cells))) if headers[i]}
        if any(_text(v) for v in row.values()):
            rows.append((n, row))
    return Sheet(title, headers, rows)


def read_sheets(filename: str, data: bytes) -> list[Sheet]:
    """Every tab of an .xlsx that has a header row (D-089), or the one table of a CSV."""
    if filename.lower().endswith(".xlsx"):
        from openpyxl import load_workbook
        try:
            book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            sheets = [_grid_sheet(ws.title, [list(r) for r in ws.iter_rows(values_only=True)]) for ws in book.worksheets]
        except Exception as exc:
            raise UploadError(f"could not open the spreadsheet: {type(exc).__name__}") from exc
    elif filename.lower().endswith(".csv"):
        try:
            sheets = [_grid_sheet(None, list(csv.reader(io.StringIO(data.decode("utf-8-sig")))))]
        except UnicodeDecodeError as exc:
            raise UploadError("the CSV is not UTF-8 text; save it as CSV UTF-8 or upload the .xlsx") from exc
    else:
        raise UploadError("upload an .xlsx or .csv file")
    sheets = [sh for sh in sheets if sh is not None]
    if not sheets:
        raise UploadError("the file is empty")
    return sheets


def _header(name: str) -> str | None:
    key = " ".join(name.lower().replace("_", " ").replace("-", " ").split())
    return HEADERS.get(key) or _draft_header(key)


def _draft_header(key: str) -> str | None:
    """D-102: a column holding drafted outreach, under any reasonable name ("LinkedIn DM draft", "Email body copy")."""
    w = set(re.findall(r"[a-z]+", key))
    if "subject" in w:
        return "email_subject"
    if w & {"url", "link", "profile", "source", "status", "date", "id", "address"}:
        return None
    if w & {"note", "invite", "invitation", "connect", "connection"}:
        return "li_note"
    if w & {"linkedin", "dm", "inmail"} and w & {"message", "dm", "draft", "text", "msg", "copy", "first", "inmail"}:
        return "li_message"
    if w & {"email", "mail"} and w & {"body", "draft", "drafted", "message", "copy", "text", "content"}:
        return "email_body"
    if "body" in w:                                  # D-134: "Body" beside a Subject column is the email's text
        return "email_body"
    return None


def _para(value: Any) -> str | None:
    """A drafted text: paragraphs kept, spaces inside each line tidied."""
    if value is None:
        return None
    lines = [" ".join(line.split()) for line in str(value).replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip() or None


def _country(value: str | None) -> str | None:
    if not value:
        return None
    if re.fullmatch(r"[A-Za-z]{2}", value):
        return value.upper()
    from dentrebair.engine.countries import COUNTRY_CODES        # D-134: the one country list, not a short copy of it
    v = value.lower().strip()
    return COUNTRY_CODES.get(v) or COUNTRY_CODES.get(v.strip(" ."))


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


ROW_ONLY = ("question", "metric", "source_url")     # used with the row's automation; otherwise kept as context


def parse(filename: str, data: bytes) -> Parsed:
    """Read every tab and group its rows by company: Company ID, else website, else name (D-089). Nothing is written.
    Only a row whose company cannot be named is left out; anything else the app cannot use is a warning (D-088)."""
    sheets = read_sheets(filename, data)
    multi = len(sheets) > 1
    rejected: list[tuple[int, str]] = []
    warnings: list[str] = []
    readable = []
    for sh in sheets:
        names = {h: _header(h) for h in sh.headers}
        if {"company", "company_id"} & set(names.values()):
            readable.append((sh, names))
        elif multi:
            warnings.append(f"tab {sh.title!r} has no Company or Company ID column; not read")
    if not readable:
        raise UploadError("no tab has a Company column (the company's name)" if multi else
                          "the first row needs a Company column (the company's name)")
    if not any(sh.rows for sh, _ in readable):
        raise UploadError("the file has a header row but no data")
    companies: list[Company] = []
    index: dict[str, Company] = {}                  # "id:…", a domain, "name:…" -> the company
    for sh, names in readable:
        tab = f"tab {sh.title!r} " if multi else ""
        for line, cells in sh.rows:
            at = f"{tab}line {line}"
            v: dict[str, Any] = {}
            extra: dict[str, str] = {}
            source: dict[str, str] = {}
            for h, cell in cells.items():
                key = names.get(h) or _header(h)
                if key in ("email", "linkedin") and len((_text(cell) or "").split()) >= 8:
                    key = "email_body" if key == "email" else "li_message"     # a drafted text, not an address or link
                if key in DRAFT_KEYS:
                    if key not in v and _para(cell):
                        v[key], source[key] = _para(cell), h
                elif key is None:
                    if _text(cell):
                        extra[h] = _text(cell)
                elif key not in v and (key == "challenge_date" or _text(cell)):
                    v[key] = cell if key == "challenge_date" else _text(cell)
                    source[key] = h
            if not v.get("automation"):
                extra |= {source[k]: v.pop(k) for k in ROW_ONLY if v.get(k)}
            if not v.get("contact_name") and v.get("title"):
                extra[source["title"]] = v.pop("title")     # a role with no person is context (D-089)
            co = _company_for(at, line, v, index, companies, rejected, warnings, tab)
            if co is None:
                continue
            for h, value in extra.items():
                seen = co.extra.setdefault(h, [])
                if value[:1000] not in seen:
                    seen.append(value[:1000])
            _pain_point(at, line, v, co, warnings)
            _automation(at, line, v, co, warnings)
            _sheet_draft(at, line, v, co, warnings)
            contact = _contact(at, line, v, co, warnings)
            if contact:
                co.contacts.append(contact)
    no_subject = [co.name for co in companies if any(d.texts.get("email_body") and not d.texts.get("email_subject") for d in co.drafts)]
    no_body = [co.name for co in companies if any(d.texts.get("email_subject") and not d.texts.get("email_body") for d in co.drafts)]
    unused = list(dict.fromkeys(h for co in companies for h in co.extra))      # D-134: say which columns were not read
    hint = f" Columns the app did not use: {', '.join(unused[:12])}." if unused else ""
    if no_subject:
        warnings.append(f"{_few(no_subject)}: an email body with no subject, so the app writes the email itself. "
                        f"Add a column named Email subject.")
    if no_body:
        warnings.append(f"{_few(no_body)}: an email subject with no email text, so the app writes the email itself. "
                        f"Name the column with the email text Email body.{hint}")
    return Parsed(companies, rejected, warnings)


def _few(names: list[str]) -> str:
    """D-134: one warning for many companies, not one line each."""
    n = len(names)
    shown = ", ".join(names[:5]) + (f" and {n - 5} more" if n > 5 else "")
    return f"{n} {'company' if n == 1 else 'companies'} ({shown})"


def _company_for(at: str, line: int, v: dict, index: dict[str, Company], companies: list[Company],
                 rejected: list[tuple[int, str]], warnings: list[str], tab: str) -> Company | None:
    """The row's company, found by Company ID, then website, then name (only where a website cannot disagree), or
    created when the row names it. Every key the row carries then points at that company."""
    name, ident, country = v.get("company"), v.get("company_id"), _country(v.get("country"))
    website = v.get("website")
    if v.get("country") and not country:
        warnings.append(f"{at}: country {v['country']!r} is not a two-letter code or a known name; left blank")
    url = website if not website or "//" in website else f"https://{website}"
    domain = canonical_domain(url)
    if website and not domain:
        warnings.append(f"{at}: website {website[:80]!r} is not a web address; left blank")
    id_key = f"id:{ident.lower()}" if ident else None
    name_key = f"name:{' '.join(name.lower().split())}" if name else None
    co = (index.get(id_key) if id_key else None) or (index.get(domain) if domain else None)
    if co is None and name_key in index and (not domain or not index[name_key].domain):
        co = index[name_key]
    if co is None:
        if not name:
            rejected.append((line, f"{tab}needs the company's name" if not ident else
                             f"{tab}Company ID {ident!r} is not named on any tab"))
            return None
        co = Company(line, name[:200], domain, url if domain else None, country, v.get("city"))
        companies.append(co)
    elif domain and co.domain == domain and name and co.name.lower() != name.lower() and not id_key:
        warnings.append(f"{at}: {domain} is already listed as {co.name}{f' ({co.country})' if co.country else ''}; kept that")
    if domain and not co.domain:
        co.domain, co.website = domain, url
    if country and not co.country:
        co.country = country
    if v.get("city") and not co.city:
        co.city = v["city"]
    for k in (id_key, domain, name_key):
        if k:
            index.setdefault(k, co)
    return co


def _add_point(at: str, p: PainPoint, co: Company, warnings: list[str]) -> None:
    text = " ".join(p.text.lower().split())
    for q in co.pain_points:
        if p.kind == "automation" == q.kind and " ".join(q.text.lower().split()) == text:
            q.url = q.url or p.url                  # the same automation on another tab: keep what it adds
            more = [part for part in (p.angle or "").split("; ") if part and part not in (q.angle or "")]
            q.angle = "; ".join([q.angle] * bool(q.angle) + more)[:600] or None
            return
        if (q.kind, " ".join(q.text.lower().split()), q.url, q.quote) == (p.kind, text, p.url, p.quote):
            return                                  # the same row repeated on a contact row
    if len(co.pain_points) >= MAX_PAIN_POINTS:
        warnings.append(f"{at}: {co.name} has more than {MAX_PAIN_POINTS} pain points and automations; this one was left out")
        return
    co.pain_points.append(p)


def _pain_point(at: str, line: int, v: dict, co: Company, warnings: list[str]) -> None:
    """D-074: a row's pain point, with its link, quote, date and angle. The first one is also the company's note."""
    text = v.get("challenge")
    if not text:
        if v.get("quote") or v.get("challenge_url"):
            warnings.append(f"{at}: a link or quote needs its pain point in the same row; ignored")
        return
    url = v.get("challenge_url")
    if url and not re.match(r"^https?://", url):
        warnings.append(f"{at}: link {url[:80]!r} is not a web address; ignored")
        url = None
    said_on = None
    if _text(v.get("challenge_date")):
        try:
            said_on = _date(v["challenge_date"])
        except ValueError:
            warnings.append(f"{at}: date {_text(v['challenge_date'])!r} not understood; left blank")
    _add_point(at, PainPoint(line, text[:2000], (v.get("evidence_type") or "")[:60] or None, url,
                             (v.get("quote") or "")[:1500] or None, said_on, (v.get("angle") or "")[:600] or None), co, warnings)
    if co.challenge is None:
        co.challenge, co.challenge_url, co.challenge_date = text[:2000], url, said_on


def _automation(at: str, line: int, v: dict, co: Company, warnings: list[str]) -> None:
    """D-088: an automation the operator suggests for the company, with why it fits that kind of business. D-089: a
    proposed solution or opportunity column counts too; its metric and validation question become part of the hint."""
    text = v.get("automation")
    if not text:
        if v.get("why_fits"):
            warnings.append(f"{at}: 'why it fits' needs its automation in the same row; ignored")
        return
    hint = [v.get("why_fits"), v.get("metric") and f"measured by {v['metric']}",
            v.get("question") and f"question to ask: {v['question']}"]
    url = v.get("source_url") if re.match(r"^https?://", v.get("source_url") or "") else None
    _add_point(at, PainPoint(line, text[:2000], url=url, angle="; ".join(h for h in hint if h)[:600] or None,
                             kind="automation"), co, warnings)


def _sheet_draft(at: str, line: int, v: dict, co: Company, warnings: list[str]) -> None:
    """D-102: the row's drafted email and LinkedIn texts, for the contact named on the row (or for whoever is chosen).
    The same contact's texts on several rows or tabs are joined; the first one given for each text is kept."""
    texts = {k: v[k] for k in DRAFT_KEYS if v.get(k)}
    if not texts:
        return
    body = texts.get("email_body")
    if body and not texts.get("email_subject"):
        m = re.match(r"subject\s*:\s*(.+?)\s*\n+(.+)", body, re.I | re.S)       # "Subject: ..." on the body's first line
        if m:
            texts["email_subject"], texts["email_body"] = m.group(1).strip(), m.group(2).strip()
    name = v.get("contact_name")
    key = person_key(name) if name else None
    for d in co.drafts:
        if d.contact_key == key:
            for k, t in texts.items():
                d.texts.setdefault(k, t)
            return
    co.drafts.append(SheetDraft(line, key, texts))


def _contact(at: str, line: int, v: dict, co: Company, warnings: list[str]) -> Contact | None:
    name = v.get("contact_name")
    if not name:
        if v.get("linkedin") or v.get("email"):
            warnings.append(f"{at}: {co.name}: a contact needs a name; this row's contact was left out")
        return None
    if not person_key(name) or len(name) < 3:
        warnings.append(f"{at}: {co.name}: {name!r} is not a person's name; contact left out")
        return None
    linkedin, email = v.get("linkedin"), (v.get("email") or "").lower() or None
    if linkedin and not linkedin_handle(linkedin if "//" in linkedin else f"https://{linkedin}"):
        warnings.append(f"{at}: {co.name}: {name}'s LinkedIn {linkedin[:80]!r} is not a profile link "
                        "(linkedin.com/in/...); contact kept without it")
        linkedin = None
    elif linkedin and "//" not in linkedin:
        linkedin = f"https://{linkedin}"
    if email and not EMAIL_RE.match(email):
        warnings.append(f"{at}: {co.name}: {name}'s email {email!r} is not an address; contact kept without it")
        email = None
    title = (v.get("title") or "")[:100] or None
    for c in co.contacts:                           # the same person on another row or tab: keep what it adds
        if person_key(c.name) == person_key(name):
            c.title, c.linkedin, c.email, c.phone = c.title or title, c.linkedin or linkedin, c.email or email, c.phone or v.get("phone")
            return None
    if len(co.contacts) >= MAX_CONTACTS:
        warnings.append(f"{at}: {co.name}: more than {MAX_CONTACTS} contacts; {name} was left out")
        return None
    return Contact(line, name[:80], title, linkedin, email, v.get("phone"))


# ---------------------------------------------------------------- writing it
@dataclass
class UploadResult:
    campaign_id: str
    upload_id: str
    report: dict


def _insert_company(c, campaign_id: str, co: "Company", is_mock: bool) -> str:
    row = c.execute(
        "INSERT INTO engine_companies(name, canonical_domain, country, city, website, categories, archetypes, identity_status, "
        "discovery_mode, is_mock) VALUES (%s,%s,%s,%s,%s,'[]','[]','confirmed','csv',%s) RETURNING id",
        (co.name, co.domain, co.country, co.city, co.website, is_mock)).fetchone()
    cid = str(row["id"])
    c.execute("INSERT INTO engine_campaign_companies(campaign_id, company_id) VALUES (%s,%s) ON CONFLICT DO NOTHING", (campaign_id, cid))
    return cid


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
    reserve = min(cfg.budgets.company_reserve_usd, (per / 3).quantize(Decimal("0.01")))
    into = open_list(db, exclude=campaign_id)          # D-115: a new sheet joins the list already on the board
    if into:
        cid = into
        if campaign_id:                                # a pasted list: its companies go to the open list instead
            db.run("UPDATE engine_research_campaigns SET config=(config - 'pending') || %s, updated_at=now() WHERE id=%s",
                   (J({"merged_into": cid}), campaign_id))
        db.run("UPDATE engine_research_campaigns SET company_budget_usd=%s, company_reserve_usd=%s, updated_at=now() "
               "WHERE id=%s", (per, reserve, cid))           # the budget grows below, by the companies actually added
    else:
        if campaign_id:
            cid = campaign_id
            db.run("UPDATE engine_research_campaigns SET name=COALESCE(%s, name), config=config - 'pending', updated_at=now() "
                   "WHERE id=%s", (name or None, cid))
        else:
            cid = create_campaign(db, name or f"Upload {filename[:60]} {dt.date.today().isoformat()}", cfg, actor=actor,
                                  config={"upload": True, "filename": filename[:200]})
        db.run("UPDATE engine_research_campaigns SET company_budget_usd=%s, company_reserve_usd=%s, budget_usd=%s WHERE id=%s",
               (per, reserve, per * len(companies), cid))
    start_campaign(db, cid, actor)
    offset = db.one("SELECT COALESCE(max(position), 0) AS n FROM engine_company_notes WHERE campaign_id=%s", (cid,))["n"]
    refreshed: list[tuple[str, Company]] = []
    report: dict[str, Any] = {"created": [], "duplicate": [], "needs_review": [], "contacts": 0, "updated": [],
                              "appended": bool(into), "rejected": [], "warnings": parsed.warnings, "company_usd": str(per)}
    with db.tx() as c:
        uid = str(c.execute("INSERT INTO engine_uploads(campaign_id, filename, rows, report, created_by) VALUES (%s,%s,%s,%s,%s) "
                            "RETURNING id", (cid, filename[:200], sum(1 + len(co.contacts) for co in companies), J({}), actor)
                            ).fetchone()["id"])
    for position, co in enumerate(companies, start=offset + 1):
        with db.tx() as c:
            existing = find_existing(c, place_id=None, domain=co.domain) if co.domain else _same_name(c, co)
            if existing and c.execute("SELECT 1 FROM engine_company_notes WHERE campaign_id=%s AND company_id=%s",
                                      (cid, existing["id"])).fetchone():
                refreshed.append((str(existing["id"]), co))          # D-116: already in this list: its data is replaced
                continue
            if existing:
                company_id, outcome = str(existing["id"]), "duplicate"
                c.execute("INSERT INTO engine_campaign_companies(campaign_id, company_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                          (cid, company_id))
                _fresh_pass(c, company_id, cid, actor)
            else:
                company_id = _insert_company(c, cid, co, is_mock)
                outcome = "created"
            c.execute("INSERT INTO engine_company_notes(campaign_id, company_id, upload_id, challenge, challenge_url, "
                      "challenge_date, position, extra) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                      (cid, company_id, uid, co.challenge, co.challenge_url, co.challenge_date, position,
                       J({h: "; ".join(vals)[:1500] for h, vals in co.extra.items()})))
            _sheet_rows(c, cid, company_id, uid, co, is_mock)
            report["contacts"] += len(co.contacts)
            audit(c, actor, "engine:company_uploaded", "engine_company", company_id,
                  {"campaign_id": cid, "upload_id": uid, "outcome": outcome, "contacts": len(co.contacts),
                   "challenge": bool(co.challenge), "pain_points": len(co.pain_points), "sheet_drafts": len(co.drafts), "extra_columns": sorted(co.extra)})
        report[outcome].append({"line": co.line, "name": co.name, "domain": co.domain, "company_id": company_id})
    for company_id, co in refreshed:
        report["updated"].append(_refresh(db, cfg, cid, company_id, uid, co, actor, is_mock))
    if into:
        added = len(report["created"]) + len(report["duplicate"])
        db.run("UPDATE engine_research_campaigns SET budget_usd=budget_usd + %s WHERE id=%s", (per * added, cid))
    release_next(db, cfg, cid)
    report["rejected"] = sorted(rejected)
    db.run("UPDATE engine_uploads SET report=%s WHERE id=%s", (J(report), uid))
    return UploadResult(cid, uid, report)


def _sheet_rows(c, cid: str, company_id: str, uid: str, co: Company, is_mock: bool) -> None:
    """The company's pain points, the sheet's texts and its contacts, as this upload gives them."""
    for seq, p in enumerate(co.pain_points, start=1):
        checked = p.kind == "pain_point" and p.url
        c.execute("INSERT INTO engine_pain_points(campaign_id, company_id, upload_id, seq, line, text, evidence_type, url, "
                  "quote, said_on, angle, kind, status, checked_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                  (cid, company_id, uid, seq, p.line, p.text, p.evidence_type, p.url, p.quote, p.said_on, p.angle,
                   p.kind, "unchecked" if checked else "no_link", None if checked else dt.datetime.now(dt.timezone.utc)))
    for seq, d in enumerate(co.drafts, start=1):
        t = d.texts
        c.execute("INSERT INTO engine_sheet_drafts(campaign_id, company_id, upload_id, seq, line, contact_key, subject, body, "
                  "linkedin_note, linkedin_message) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                  (cid, company_id, uid, seq, d.line, d.contact_key, (t.get("email_subject") or "")[:200] or None,
                   (t.get("email_body") or "")[:5000] or None, (t.get("li_note") or "")[:1000] or None,
                   (t.get("li_message") or "")[:3000] or None))
    for pos, ct in enumerate(co.contacts, start=1):
        _store_contact(c, company_id, uid, pos, ct, is_mock)


def _refresh(db: Database, cfg: EngineConfig, cid: str, company_id: str, uid: str, co: Company, actor: str,
             is_mock: bool) -> dict:
    """D-116: a company already in the list, uploaded again: the sheet's data replaces what the last upload gave
    (notes, pain points, its texts; contacts are added or updated, never removed), and its drafts take the new texts
    for each part not yet sent. A company already moved to Contacts is left as it is."""
    from dentrebair.engine.drafts import apply_sheet
    out: dict[str, Any] = {"line": co.line, "name": co.name, "company_id": company_id, "changed": [], "kept": None}
    if db.one("SELECT moved_at FROM engine_campaign_companies WHERE campaign_id=%s AND company_id=%s",
              (cid, company_id))["moved_at"]:
        out["kept"] = "in Contacts"
        return out
    with db.tx() as c:
        old = {(r["text"], r["url"], r["quote"]): r for r in c.execute(
            "SELECT text, url, quote, status, checked_at FROM engine_pain_points WHERE campaign_id=%s AND company_id=%s",
            (cid, company_id)).fetchall()}
        c.execute("DELETE FROM engine_pain_points WHERE campaign_id=%s AND company_id=%s", (cid, company_id))
        c.execute("DELETE FROM engine_sheet_drafts WHERE campaign_id=%s AND company_id=%s", (cid, company_id))
        c.execute("UPDATE engine_company_notes SET upload_id=%s, challenge=%s, challenge_url=%s, challenge_date=%s, extra=%s "
                  "WHERE campaign_id=%s AND company_id=%s",
                  (uid, co.challenge, co.challenge_url, co.challenge_date,
                   J({h: "; ".join(vals)[:1500] for h, vals in co.extra.items()}), cid, company_id))
        _sheet_rows(c, cid, company_id, uid, co, is_mock)
        for (text, url, quote), r in old.items():           # a pain point given again keeps its check
            c.execute("UPDATE engine_pain_points SET status=%s, checked_at=%s WHERE campaign_id=%s AND company_id=%s "
                      "AND text=%s AND url IS NOT DISTINCT FROM %s AND quote IS NOT DISTINCT FROM %s",
                      (r["status"], r["checked_at"], cid, company_id, text, url, quote))
        audit(c, actor, "engine:company_reuploaded", "engine_company", company_id,
              {"campaign_id": cid, "upload_id": uid, "pain_points": len(co.pain_points), "sheet_drafts": len(co.drafts),
               "contacts": len(co.contacts)})
    sent = []
    for d in db.all("SELECT id, status FROM engine_drafts WHERE campaign_id=%s AND company_id=%s", (cid, company_id)):
        out["changed"] += apply_sheet(db, cfg, str(d["id"]), actor=actor)
        if d["status"] == "sent":
            sent.append("email")
    if db.one("SELECT 1 AS x FROM engine_linkedin_outreach l JOIN engine_opportunities o ON o.id=l.opportunity_id "
              "WHERE o.company_id=%s AND o.campaign_id=%s AND (l.inviting_at IS NOT NULL OR l.state<>'planned')",
              (company_id, cid)):
        sent.append("LinkedIn")
    out["kept"] = " and ".join(sent) + " already started, so kept" if sent else None
    return out


def open_list(db: Database, exclude: str | None = None) -> str | None:
    """D-115: the list on the Ranked opportunities board that a new sheet joins: the newest running upload list that
    still has a company not moved to Contacts. None when there is none, so the upload starts a list of its own."""
    row = db.one("SELECT k.id FROM engine_research_campaigns k WHERE k.status='running' AND (k.config->>'upload')='true' "
                 "AND NOT (k.config ? 'pending') AND NOT (k.config ? 'merged_into') AND k.id IS DISTINCT FROM %s::uuid "
                 "AND EXISTS (SELECT 1 FROM engine_campaign_companies cc WHERE cc.campaign_id=k.id AND cc.moved_at IS NULL) "
                 "ORDER BY k.created_at DESC LIMIT 1", (exclude,))
    return str(row["id"]) if row else None


CONTACTED = ("inviting", "invited", "accepted", "messaged", "replied", "emailing", "emailed")   # LinkedIn states that reached a person


def _same_name(c, co: Company) -> dict | None:
    """D-091: a company without a website is the one already known by exactly that name, city and country (also
    without a website); a similar name is a new company, never a question for the operator."""
    return c.execute("SELECT * FROM engine_companies WHERE canonical_domain IS NULL AND lower(name)=lower(%s) "
                     "AND country IS NOT DISTINCT FROM %s AND lower(COALESCE(city,''))=lower(COALESCE(%s,'')) "
                     "ORDER BY created_at LIMIT 1", (co.name, co.country, co.city)).fetchone()


def _fresh_pass(c, company_id: str, campaign_id: str, actor: str) -> None:
    """D-091: the sheet just uploaded is worked through afresh for a company the app already knows, whatever an earlier
    list left it at (stopped, waiting for an identity answer, drafted). Not once anyone there was contacted, nor while
    another list is still working on it."""
    contacted = c.execute(
        "SELECT EXISTS (SELECT 1 FROM outbox o JOIN engine_drafts d ON d.id=o.engine_draft_id WHERE d.company_id=%s "
        "AND NOT o.dry_run) OR EXISTS (SELECT 1 FROM engine_linkedin_outreach l JOIN engine_opportunities o "
        "ON o.id=l.opportunity_id WHERE o.company_id=%s AND l.state = ANY(%s)) OR EXISTS (SELECT 1 FROM "
        "engine_research_tasks WHERE company_id=%s AND campaign_id<>%s AND status IN ('queued','running')) AS x",
        (company_id, company_id, list(CONTACTED), company_id, campaign_id)).fetchone()["x"]
    if contacted:
        return
    before = c.execute("UPDATE engine_companies SET state='new', termination_reason=NULL, identity_status='confirmed', "
                       "identity_note=NULL, updated_at=now() WHERE id=%s AND (state<>'new' OR identity_status<>'confirmed') "
                       "RETURNING id", (company_id,)).fetchone()
    if before:
        audit(c, actor, "engine:company_fresh_pass", "engine_company", company_id, {"campaign_id": campaign_id})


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


# A company's rows that belong to one list, deleted in this order: the opportunities first (their drafts,
# contacts and LinkedIn steps go with them), then the tasks other rows point at, then the rest.
LIST_ROWS = ("engine_opportunities", "engine_drafts", "engine_research_tasks", "engine_opportunity_selections",
             "engine_solutions", "engine_verifications", "engine_company_research", "engine_company_assessments",
             "engine_playbook_runs", "engine_pain_points", "engine_sheet_drafts", "engine_company_notes", "engine_campaign_companies")


def delete_companies(db: Database, campaign_id: str, company_ids: list[str] | None, actor: str) -> dict[str, Any]:
    """D-090: remove companies from a list (D-092: any list, not only an uploaded one), whatever stage they reached. `None` (or every company
    of the list) removes the list too, so the sheet can be uploaded again. A company in no other list is deleted with
    its contacts; one also in another list loses only this list's work. Each email that really went out is kept,
    detached from its draft, so replies and opt-outs are still matched; spending rows stay, unlinked, so totals are
    unchanged; the suppression list is untouched; the audit log keeps the deletion."""
    with db.tx() as c:
        camp = c.execute("SELECT id, name, config FROM engine_research_campaigns WHERE id=%s FOR UPDATE", (campaign_id,)).fetchone()
        if camp is None:
            raise UploadError("that list no longer exists")
        listed = [str(r["company_id"]) for r in c.execute(
            "SELECT company_id FROM engine_campaign_companies WHERE campaign_id=%s UNION "
            "SELECT company_id FROM engine_research_tasks WHERE campaign_id=%s AND company_id IS NOT NULL",
            (campaign_id, campaign_id)).fetchall()]
        ids = listed if company_ids is None else [i for i in listed if i in set(map(str, company_ids))]
        if company_ids is not None and not ids:
            raise UploadError("none of those companies is in this list")
        whole = set(ids) == set(listed)
        only = [str(r["company_id"]) for r in c.execute(
            "SELECT company_id FROM engine_campaign_companies cc WHERE campaign_id=%s AND company_id = ANY(%s::uuid[]) "
            "AND NOT EXISTS (SELECT 1 FROM engine_campaign_companies o WHERE o.company_id=cc.company_id "
            "AND o.campaign_id<>cc.campaign_id)", (campaign_id, ids)).fetchall()]
        drafts = "SELECT id FROM engine_drafts WHERE campaign_id=%s AND company_id = ANY(%s::uuid[])"
        sent = c.execute(f"UPDATE outbox SET engine_draft_id=NULL WHERE NOT dry_run AND engine_draft_id IN ({drafts})",
                         (campaign_id, ids)).rowcount
        c.execute(f"DELETE FROM outbox WHERE dry_run AND engine_draft_id IN ({drafts})", (campaign_id, ids))
        c.execute("UPDATE budget_ledger SET engine_campaign_id=NULL, engine_task_id=NULL, engine_company_id=NULL "
                  "WHERE engine_company_id = ANY(%s::uuid[]) OR (engine_campaign_id=%s AND (%s OR engine_company_id = "
                  "ANY(%s::uuid[]))) OR engine_task_id IN (SELECT id FROM engine_research_tasks WHERE campaign_id=%s "
                  "AND company_id = ANY(%s::uuid[]))", (only, campaign_id, whole, ids, campaign_id, ids))
        for table in LIST_ROWS:
            c.execute(f"DELETE FROM {table} WHERE campaign_id=%s AND company_id = ANY(%s::uuid[])", (campaign_id, ids))
        c.execute("DELETE FROM engine_companies WHERE id = ANY(%s::uuid[])", (only,))
        if whole:
            c.execute("DELETE FROM engine_research_campaigns WHERE id=%s", (campaign_id,))
        audit(c, actor, "engine:list_deleted" if whole else "engine:companies_deleted", "engine_research_campaign",
              campaign_id, {"name": camp["name"], "companies": len(ids), "companies_removed": len(only),
                            "sent_emails_kept": sent})
    return {"companies": len(ids), "companies_removed": len(only), "list_deleted": whole, "sent_emails_kept": sent}


def delete_list(db: Database, campaign_id: str, actor: str) -> dict[str, Any]:
    """D-073, D-090: remove an uploaded list and all its companies, whatever stage they reached."""
    return delete_companies(db, campaign_id, None, actor)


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
