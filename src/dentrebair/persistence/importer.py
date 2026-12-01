"""Import companies and (optionally) contacts from .xlsx or .csv.

One row per company or per contact: rows that share a company (same website domain, else same name) are merged,
and each row with a contact name adds that person. Continuation-safe: companies already in the campaign and
contacts already stored are not duplicated, and companies investigated recently in another campaign are marked
DUPLICATE instead of being researched again.

Emails supplied in the file are stored as NOT_VERIFIED. They are never sent to until verified (for example by
ReachHunt "Enrich email" via the contact's LinkedIn profile).
"""
from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timezone
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from dentrebair.orchestrator.state import S, transition

ALIASES: dict[str, tuple[str, ...]] = {
    "company": ("company name", "company", "organisation", "organization", "business", "business name", "account", "account name", "name"),
    "website": ("official website", "website", "company website", "url", "domain", "site", "web", "company domain"),
    "company_linkedin": ("company linkedin", "company linkedin url", "linkedin company", "linkedin page"),
    "country": ("country", "country code", "company country"),
    "geography": ("geography", "location", "city", "region", "state", "hq"),
    "industry": ("industry", "product / segment", "product/segment", "segment", "sector", "category", "vertical"),
    "size": ("size", "company size", "size / traction signal", "traction", "employees", "headcount", "no. of employees",
             "number of employees"),
    "contact_name": ("contact name", "primary decision maker", "secondary contact", "contact", "full name", "person", "person name",
                     "decision maker", "decision-maker", "lead name"),
    "first_name": ("first name", "firstname", "given name"),
    "last_name": ("last name", "lastname", "surname", "family name"),
    "role": ("role", "title", "job title", "designation", "position", "contact title", "contact role"),
    "email": ("email", "e-mail", "email address", "work email", "contact email", "business email", "professional email"),
    "linkedin": ("person linkedin", "linkedin", "linkedin url", "contact linkedin", "linkedin profile", "profile url"),
    "notes": ("notes", "note", "comments", "comment"),
    "rank": ("rank", "priority rank"),
    "outreach_status": ("outreach status", "contact status", "status"),
    # the operator's own research: steers the agent's research, never used as evidence
    "public_says": ("what public sources actually say", "source summary", "research notes"),
    "hypothesis": ("possible operational bottleneck (hypothesis)", "possible operational bottleneck", "hypothesis", "bottleneck"),
    "suggested_automation": ("recommended initial automation", "recommended automation"),
    "why_contact": ("why contact", "why this contact"),
}
SOURCE_COLUMN = re.compile(r"^(public |supporting )?source( \d+)?( url| link)?$")
EMAIL_OK = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.IGNORECASE)

COUNTRY_CODES = {
    "united states": "US", "usa": "US", "us": "US", "united states of america": "US", "america": "US",
    "united kingdom": "GB", "uk": "GB", "great britain": "GB", "england": "GB", "scotland": "GB", "wales": "GB",
    "ireland": "IE", "india": "IN", "canada": "CA", "australia": "AU", "new zealand": "NZ", "germany": "DE", "france": "FR",
    "netherlands": "NL", "the netherlands": "NL", "belgium": "BE", "spain": "ES", "italy": "IT", "portugal": "PT", "austria": "AT",
    "switzerland": "CH", "sweden": "SE", "norway": "NO", "denmark": "DK", "finland": "FI", "poland": "PL", "czech republic": "CZ",
    "united arab emirates": "AE", "uae": "AE", "saudi arabia": "SA", "qatar": "QA", "singapore": "SG", "malaysia": "MY",
    "indonesia": "ID", "philippines": "PH", "thailand": "TH", "vietnam": "VN", "japan": "JP", "south korea": "KR", "korea": "KR",
    "china": "CN", "hong kong": "HK", "taiwan": "TW", "south africa": "ZA", "nigeria": "NG", "kenya": "KE", "egypt": "EG",
    "brazil": "BR", "mexico": "MX", "argentina": "AR", "chile": "CL", "colombia": "CO", "israel": "IL", "turkey": "TR",
}
_CONTACTED = re.compile(r"\b(sent|contacted|emailed|messaged|replied|reply|meeting|called|follow[- ]?up|in conversation|responded)\b", re.I)
_NOT = re.compile(r"\b(not|no|yet to|to be|pending|draft|planned|todo|to do)\b", re.I)


def _norm(h) -> str:
    return re.sub(r"\s+", " ", str(h or "").strip().lower().replace("_", " "))


def country_code(v: str | None) -> str | None:
    if not v:
        return None
    v = v.strip()
    if len(v) == 2 and v.isalpha():
        return v.upper()
    return COUNTRY_CODES.get(v.lower())


def already_contacted(status: str | None) -> bool:
    return bool(status) and bool(_CONTACTED.search(status)) and not _NOT.search(status)


def _xlsx_grids(data: bytes) -> list[tuple[str, list[list]]]:
    """Every sheet as a grid; a hyperlinked cell whose text is not itself a URL yields the link target."""
    wb = load_workbook(io.BytesIO(data), data_only=True)
    out = []
    for ws in wb.worksheets:
        grid = []
        for row in ws.iter_rows():
            vals = []
            for c in row:
                v = c.value
                link = c.hyperlink.target if c.hyperlink is not None and c.hyperlink.target else None
                if link and not (isinstance(v, str) and v.strip().lower().startswith(("http://", "https://"))):
                    v = link
                vals.append(v)
            grid.append(vals)
        out.append((ws.title, grid))
    return out


def _map_header(header: list[str]) -> dict:
    col: dict = {}
    for field, names in ALIASES.items():          # alias priority order; each column used once
        for alias in names:
            if alias in header and field not in col and header.index(alias) not in col.values():
                col[field] = header.index(alias)
    col["sources"] = [i for i, h in enumerate(header) if SOURCE_COLUMN.match(h) and i not in col.values()]
    return col


def _locate(grid: list[list]) -> tuple[int, dict] | None:
    """The header row (within the first 15 rows) with a company column and the most recognised columns."""
    best = None
    for i, r in enumerate(grid[:15]):
        col = _map_header([_norm(h) for h in r])
        if "company" not in col:
            continue
        score = len(col) - 1 + len(col["sources"])
        if best is None or score > best[2]:
            best = (i, col, score)
    return (best[0], best[1]) if best else None


def _rows(grid: list[list], header_row: int, col: dict, secondary: bool) -> list[dict]:
    rows = []
    for r in grid[header_row + 1:]:
        row: dict = {}
        for field, i in col.items():
            if field == "sources":
                continue
            v = r[i] if i < len(r) else None
            if v not in (None, ""):
                row[field] = str(v).strip()
        row["sources"] = [str(r[i]).strip() for i in col["sources"] if i < len(r) and str(r[i] or "").strip().lower().startswith("http")]
        if row.get("company"):
            row["_secondary"] = secondary
            rows.append(row)
    return rows


def read_table(data: bytes, filename: str) -> list[dict]:
    """Rows as {canonical_field: value, "sources": [...], "_secondary": bool}.

    .xlsx: every sheet is scanned; the sheet with the richest company table is the main list, and sheets with a
    "Secondary contact" column add extra contacts. .csv: any delimiter, UTF-8 with or without BOM.
    """
    if filename.lower().endswith(".csv") or not data[:2] == b"PK":
        text = data.decode("utf-8-sig", errors="replace")
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        grids = [("csv", [r for r in csv.reader(io.StringIO(text), dialect)])]
    else:
        grids = _xlsx_grids(data)
    main, extra = None, []
    for title, grid in grids:
        grid = [r for r in grid if any(c not in (None, "") for c in r)]
        found = _locate(grid)
        if not found:
            continue
        hdr, col = found
        is_secondary = any(_norm(h) == "secondary contact" for h in grid[hdr])
        rows = _rows(grid, hdr, col, is_secondary)
        if is_secondary:
            extra += rows
        elif main is None or len(col) + len(rows) > main[0]:
            main = (len(col) + len(rows), rows)
    if main is None:
        raise ValueError("no sheet has a company name column (e.g. 'Company'); download the template for the expected columns")
    return main[1] + extra


def _website(v: str | None) -> str | None:
    if not v:
        return None
    v = v.strip()
    return v if v.startswith(("http://", "https://")) else "https://" + v.lstrip("/")


def _seniority(role: str | None) -> str:
    r = (role or "").lower()
    if re.search(r"\b(founder|co-founder|ceo|chief executive|managing director|owner|proprietor|partner|president)\b", r):
        return "FOUNDER_CEO"
    if re.search(r"\b(head|director|vp|vice president|chief|gm|general manager|lead)\b", r):
        return "FUNCTIONAL_DECISION_MAKER"
    if re.search(r"\b(manager|supervisor)\b", r):
        return "ONE_LEVEL_BELOW"
    return "OPERATIONAL_CHAMPION"


def _leads(row: dict) -> list[dict]:
    """The operator's research as starting points for the agent. They steer research; they are never evidence."""
    notes = "; ".join(x for x in (row.get("hypothesis") and f"hypothesis: {row['hypothesis']}",
                                  row.get("public_says") and f"sources say: {row['public_says']}",
                                  row.get("suggested_automation") and f"suggested automation: {row['suggested_automation']}") if x)
    leads = [{"type": "OPERATOR_SOURCE", "summary": notes[:600] or "source listed in the import file", "source_url": u}
             for u in row.get("sources", [])]
    if notes and not leads:
        leads.append({"type": "OPERATOR_NOTE", "summary": notes[:600], "source_url": None})
    return leads


def import_rows(rt, campaign_id: str, rows: list[dict], actor: str = "operator") -> dict:
    stats = {"rows": len(rows), "companies_added": 0, "already_in_campaign": 0, "duplicate_elsewhere": 0, "already_contacted": 0,
             "contacts_added": 0, "emails_unverified": 0, "invalid_emails": 0, "unmatched_contacts": 0}
    recency = int(rt.repo.get_campaign(campaign_id)["params"].get("evidence_recency_days", 365))
    seen: dict[str, str] = {}          # company name key -> company_id (this file)
    for row in rows:
        iso = country_code(row.get("country"))
        if row.get("_secondary"):
            company_id = seen.get(_name_key(row["company"]))
            if company_id is None:
                found = rt.repo.find_company(row["company"], None)
                company_id = str(found["id"]) if found else None
            if company_id is None:
                stats["unmatched_contacts"] += 1
                continue
        else:
            website = _website(row.get("website"))
            company_li = row.get("company_linkedin")
            if row.get("linkedin") and "/company/" in row["linkedin"] and not company_li:    # a company page in the person column
                company_li = row.pop("linkedin")
            company_id, _ = rt.repo.upsert_company(name=row["company"], website=website, linkedin_url=company_li, country=iso,
                                                   geography=row.get("geography") or row.get("country"), industry=row.get("industry"),
                                                   size_estimate=(row.get("size") or "")[:200] or None)
            if _name_key(row["company"]) not in seen:
                seen[_name_key(row["company"])] = company_id
                elsewhere = rt.repo.company_investigated_elsewhere(company_id, campaign_id, recency)
                pid, created = rt.repo.add_prospect(campaign_id, company_id, S.NEW.value, _leads(row), source="file_import")
                rank = re.match(r"\d+", row.get("rank") or "")
                if created and rank:
                    rt.repo.set_priority(pid, 1000 - int(rank.group()))          # Rank 1 is researched first
                if not created:
                    stats["already_in_campaign"] += 1
                elif already_contacted(row.get("outreach_status")):
                    transition(rt.db, pid, S.DUPLICATE, actor=actor,
                               reason=f"already contacted outside the agent (Outreach Status: {row['outreach_status'][:80]})")
                    stats["already_contacted"] += 1
                elif elsewhere:
                    transition(rt.db, pid, S.DUPLICATE, reason=f"investigated in campaign {elsewhere['campaign_id']}", actor=actor)
                    stats["duplicate_elsewhere"] += 1
                else:
                    stats["companies_added"] += 1

        name = row.get("contact_name") or " ".join(x for x in (row.get("first_name"), row.get("last_name")) if x)
        if not name:
            continue
        person_li = row.get("linkedin") if row.get("linkedin", "").lower().startswith("http") else None
        existed = rt.db.one("SELECT 1 FROM contacts WHERE company_id=%s AND name_key=%s", (company_id, _name_key(name)))
        cid = rt.repo.upsert_contact(company_id=company_id, full_name=name, role=row.get("role"), seniority=_seniority(row.get("role")),
                                     relevance=row.get("why_contact") or row.get("notes") or "provided by operator", linkedin_url=person_li,
                                     country=iso, employment_status="OPERATOR_PROVIDED",
                                     employment_evidence=[{"source": "operator import", "role": row.get("role"),
                                                           "supporting_source": (row.get("sources") or [None])[0]}], source_urls=row.get("sources", []))
        rt.db.run("UPDATE contacts SET origin='operator_import' WHERE id=%s", (cid,))
        stats["contacts_added"] += 0 if existed else 1
        email = (row.get("email") or "").strip().lower()
        if email:
            if not EMAIL_OK.match(email):
                stats["invalid_emails"] += 1
                continue
            rt.repo.add_contact_email(contact_id=cid, email=email, status="NOT_VERIFIED", verified_at=None, provider="operator",
                                      provider_ref=None, contact_source="operator_import", confidence=None,
                                      failure_reason="supplied in import file; not yet verified", is_mock=False)
            stats["emails_unverified"] += 1
    rt.repo.audit(actor, "file:import", "campaign", campaign_id, stats | {"at": datetime.now(timezone.utc).isoformat()})
    return stats


def _name_key(name: str) -> str:
    from dentrebair.persistence.repo import name_key
    return name_key(name)


def import_file(rt, campaign_id: str, data: bytes, filename: str, actor: str = "operator") -> dict:
    return import_rows(rt, campaign_id, read_table(data, filename), actor)


def import_path(rt, campaign_id: str, path: str | Path, actor: str = "operator") -> dict:
    p = Path(path)
    return import_file(rt, campaign_id, p.read_bytes(), p.name, actor)


TEMPLATE_COLUMNS = ["Company name", "Website", "Country", "Industry", "Company size", "Company LinkedIn",
                    "Contact name", "Title", "Email", "LinkedIn"]


def template_bytes() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Companies"
    ws.append(TEMPLATE_COLUMNS)
    ws.append(["Example Foods Pvt Ltd", "examplefoods.example", "IN", "Packaged food", "50-200", "",
               "Asha Rao", "Head of Operations", "asha@examplefoods.example", "https://www.linkedin.com/in/asha-rao-example"])
    ws.append(["Example Foods Pvt Ltd", "examplefoods.example", "IN", "Packaged food", "50-200", "",
               "Vikram Shetty", "Founder & CEO", "", ""])
    ws.append(["Another Company Ltd", "anothercompany.example", "GB", "Logistics", "", "", "", "", "", ""])
    for c in ws[1]:
        c.font = Font(bold=True)
    for i in range(1, len(TEMPLATE_COLUMNS) + 1):
        ws.column_dimensions[chr(64 + i)].width = 24
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
