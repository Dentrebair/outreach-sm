"""Excel import/export (OpenPyXL). PostgreSQL stays authoritative; the workbook is a copy.

Import supports continuing from an existing prospect list: rows are matched to companies by
website domain (then normalised name), so a re-import never duplicates a company or repeats
completed research.
"""
from __future__ import annotations

import io
import re
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from dentrebair.config import ROOT
from dentrebair.orchestrator.state import S

EXPORT_DIR = ROOT / "exports"
HEADER_FILL = PatternFill("solid", fgColor="1F3A5F")
HEADER_FONT = Font(bold=True, color="FFFFFF")

SHEETS = {
    "Companies": ["Company name", "Website", "LinkedIn", "Geography", "Industry", "Size", "Growth signals", "Priority", "Status",
                  "Status reason", "Playbook", "Why this playbook"],
    "Opportunities": ["Company", "Challenge", "Evidence URLs", "Process", "Root cause", "Second-order effects", "Simplification",
                      "Algorithm applicability", "Automation scope (central %)", "Automation scope (conservative %)", "Solution",
                      "Outcomes", "Qualification", "Qualification reasons"],
    "Contacts": ["Name", "Role", "Company", "Seniority", "LinkedIn", "Recent activity (7/30/90d)", "Email", "Verification status",
                 "Employment verified"],
    "Outreach": ["Recipient", "Sender", "Subject", "Message", "Approval", "Sending status", "Date", "Reply", "Next action"],
    "Rejected and learning": ["Type", "Company / target", "Reason or correction", "Uncertainties", "Detail", "Date"],
}

NEXT_ACTION = {"APPROVAL_REQUIRED": "Operator review", "NEEDS_OPERATOR": "Operator edit (failed evaluation)", "APPROVED": "Awaiting send",
               "QUEUED": "Sending", "SENT": "Monitor replies", "DRAFT": "Re-evaluate", "REJECTED": "None", "CANCELLED": "None",
               "RESEARCH_REQUESTED": "More research"}


def _j(items, key=None, sep="\n") -> str:
    out = []
    for it in items or []:
        out.append(str(it.get(key, "")) if key and isinstance(it, dict) else str(it))
    return sep.join(x for x in out if x)


def build_workbook(rt, campaign_id: str) -> Workbook:
    db = rt.db
    wb = Workbook()
    wb.remove(wb.active)
    ws = {name: wb.create_sheet(name) for name in SHEETS}
    for name, cols in SHEETS.items():
        ws[name].append(cols)

    prospects = rt.repo.list_prospects(campaign_id)
    for p in prospects:
        signals = "; ".join(f"{s.get('type')}: {s.get('summary')}" for s in p["growth_signals"] or [])
        ws["Companies"].append([p["company_name"], p["website"], p["company_linkedin"], p["geography"] or p["country"], p["industry"],
                                p["size_estimate"], signals, float(p["priority"]) if p["priority"] is not None else None,
                                p["state"], p["status_reason"],
                                f"{p['playbook_name']} v{p['playbook_version']}" if p.get("playbook_name") else None, p.get("playbook_reason")])

        ev = {e["ref"]: e for e in rt.repo.list_evidence(str(p["id"]))}
        for o in rt.repo.opportunities_for(str(p["id"])):
            if o["invalidated"]:
                continue
            proc = rt.repo.get_artifact(str(o["process_artifact_id"]))["payload"] if o["process_artifact_id"] else {}
            sol = rt.repo.get_artifact(str(o["solution_artifact_id"]))["payload"] if o["solution_artifact_id"] else {}
            refs = {r for a in proc.get("activities", []) for r in a.get("evidence_refs", [])} | set(proc.get("root_cause", {}).get("evidence_refs", []))
            urls = sorted({ev[r]["url"] for r in refs if r in ev})
            activities = "; ".join(f"{a['ref']} {a['name']} ({a['role']}, {'confirmed' if a['basis'] == 'CONFIRMED' else 'assumed'})"
                                   for a in proc.get("activities", []))
            effects = "; ".join(f"[{e['order']}] {e['department']}: {e['description']} ({e['classification']})" for e in proc.get("effects", []))
            simp = "; ".join(f"{s['stage']}: {s['description']}" for s in sol.get("simplification", []))
            alg = sol.get("algorithm", {})
            alg_txt = (f"{'Qualifies' if o['algorithm_qualifies'] else 'Not required/not qualified'}: {alg.get('recommended_algorithm') or '-'}"
                       f" vs baseline {alg.get('simpler_baseline') or '-'}")
            solution = "; ".join(c["name"] + ": " + c["description"] for c in sol.get("automation", []))
            outcomes = "; ".join(x["description"] for x in sol.get("expected_outcomes", []))
            ws["Opportunities"].append([p["company_name"], o["challenge"], "\n".join(urls), f"{proc.get('process_name', '')}: {activities}",
                                        proc.get("root_cause", {}).get("statement"), effects, simp, alg_txt,
                                        float(o["scope_central"]) if o["scope_central"] is not None else None,
                                        float(o["scope_conservative"]) if o["scope_conservative"] is not None else None,
                                        solution, outcomes, o["decision"], "\n".join(o["decision_reasons"])])
            if o["decision"] != "QUALIFIED":
                ws["Rejected and learning"].append(["Opportunity " + o["decision"], p["company_name"], "\n".join(o["decision_reasons"]),
                                                    "; ".join(proc.get("material_uncertainties", []) + sol.get("remaining_unknowns", [])),
                                                    o["challenge"], o["created_at"].date().isoformat()])

        if p["state"] in (S.REJECTED.value, S.REJECTED_DISCOVERY.value) and not rt.repo.opportunities_for(str(p["id"])):
            ws["Rejected and learning"].append(["Prospect " + p["state"], p["company_name"], p["status_reason"], "", "",
                                                p["updated_at"].date().isoformat()])

    seen_companies = {str(p["company_id"]) for p in prospects}
    for cid in seen_companies:
        company = rt.repo.get_company(cid)
        for c in rt.repo.contacts_for_company(cid):
            act = c["activity"] or {}
            ws["Contacts"].append([c["full_name"], c["role"], company["name"], c["seniority"], c["linkedin_url"],
                                   f"{act.get('d7', 'UNKNOWN')}/{act.get('d30', 'UNKNOWN')}/{act.get('d90', 'UNKNOWN')}",
                                   c.get("email"), (c.get("verification_status") or "NONE") + (" (mock)" if c.get("is_mock") else ""),
                                   c["employment_status"]])

    msgs = db.all(
        "SELECT m.*, mb.address AS sender, (SELECT approved_by || ' ' || status FROM message_approvals a WHERE a.message_id=m.id "
        "ORDER BY created_at DESC LIMIT 1) AS approval, (SELECT status || CASE WHEN dry_run THEN ' (dry run)' ELSE '' END FROM outbox o "
        "WHERE o.message_id=m.id ORDER BY created_at DESC LIMIT 1) AS send_status, (SELECT classification FROM mailbox_events e "
        "JOIN outbox o ON o.id=e.outbox_id WHERE o.message_id=m.id AND e.kind IN ('REPLY','OPT_OUT') ORDER BY e.created_at DESC LIMIT 1) AS reply "
        "FROM messages m JOIN mailboxes mb ON mb.id=m.mailbox_id JOIN opportunities o ON o.id=m.opportunity_id "
        "JOIN prospects p ON p.id=o.prospect_id WHERE p.campaign_id=%s ORDER BY m.created_at", (campaign_id,))
    for m in msgs:
        ws["Outreach"].append([m["recipient"], m["sender"], m["subject"], m["body"], m["approval"], m["send_status"] or m["status"],
                               m["updated_at"].date().isoformat(), m["reply"], NEXT_ACTION.get(m["status"], "")])

    for f in db.all("SELECT f.* FROM feedback f WHERE f.human_validated ORDER BY created_at DESC LIMIT 500"):
        ws["Rejected and learning"].append(["Operator correction: " + f["category"], f"{f['target_type']} {f['target_id']}",
                                            (f["comment"] or "")[:2000], "", f["attributed_stage"] or "", f["created_at"].date().isoformat()])
    for k in db.all("SELECT * FROM knowledge_items WHERE validated ORDER BY created_at DESC LIMIT 200"):
        ws["Rejected and learning"].append(["Validated learning: " + k["kind"], k["industry"] or "", k["title"], "",
                                            str(k["body"].get("summary", ""))[:2000], k["created_at"].date().isoformat()])

    for sheet in ws.values():
        for cell in sheet[1]:
            cell.fill, cell.font = HEADER_FILL, HEADER_FONT
        sheet.freeze_panes = "A2"
        for i, _ in enumerate(sheet[1], 1):
            sheet.column_dimensions[get_column_letter(i)].width = 28
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
    return wb


def export_workbook(rt, campaign_id: str, path: Path | None = None) -> Path:
    campaign = rt.repo.get_campaign(campaign_id)
    EXPORT_DIR.mkdir(exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", campaign["name"].lower()).strip("-")[:40]
    path = path or EXPORT_DIR / f"{slug}-{str(campaign_id)[:8]}.xlsx"
    build_workbook(rt, campaign_id).save(path)
    return path


def workbook_bytes(rt, campaign_id: str) -> bytes:
    buf = io.BytesIO()
    build_workbook(rt, campaign_id).save(buf)
    return buf.getvalue()


def import_workbook(rt, campaign_id: str, source: str | Path | bytes, actor: str = "operator", filename: str = "import.xlsx") -> dict:
    """Import an .xlsx or .csv (path or bytes) of companies and optional contacts. See persistence/importer.py."""
    from dentrebair.persistence.importer import import_file
    if isinstance(source, bytes):
        return import_file(rt, campaign_id, source, filename, actor)
    p = Path(source)
    return import_file(rt, campaign_id, p.read_bytes(), p.name, actor)
