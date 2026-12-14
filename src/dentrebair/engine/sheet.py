"""D-088: an uploaded company goes straight from its sheet to contacts and drafts.

The operator's sheet is the research. Once screening's first part has checked the pain points' links and quotes
(`screening.collect_linked`), this step chooses what to offer, with no model call:

1. the first pain point, in the sheet's order, whose quote was found on its page (or a pasted LinkedIn quote): an
   evidence-backed offer, drafted at L2; every evidenced pain point becomes an approved claim the drafts may cite;
2. otherwise the sheet's first automation suggestion: an offer that states no fact about the company, drafted at L1
   as a question (`sheet_offer='automation'`, no claims);
3. D-089: otherwise the sheet's first pain point whose quote was not found, offered the same way, as a question;
4. otherwise a general offer (`sheet_offer='general'`): the drafts choose an automation that fits the business the
   sheet describes (its industry, business model and other columns) and ask whether it applies.

No company stops here for want of an offer (D-089).

D-102: the sheet may also carry the outreach itself (email subject and body, LinkedIn note and message); see
`draft_for` and `addressee` below.

It writes the records the buyer and draft steps read (a research row, the claims, the opportunity, a verification
and a solution, all marked as from the sheet) and queues the buyer step. Code, not a model, decides all of it.
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from dentrebair.engine.enums import CompanyState
from dentrebair.engine.opportunities import source_basis
from dentrebair.engine.states import audit, transition_company
from dentrebair.engine.tasks import TaskContext
from dentrebair.persistence.db import J

ACTOR = "engine:sheet"
SCORE = {"pain_point": Decimal("80"), "automation": Decimal("50"), "general": Decimal("30")}   # evidenced offers first
QUESTION_OFFERS = ("automation", "general")          # offers that state no company fact and are asked as a question
GENERAL = {"text": "An automation that fits their kind of business", "angle": None, "seq": None}
MAX_CLAIMS = 4
TRUST = [{"status": "proposed", "kind": "walkthrough",
          "description": "a short walkthrough of how this would work in their business"}]


def asks(opp: dict | None) -> bool:
    """True for an offer from the sheet that states no fact about the company (D-088, D-089)."""
    return bool(opp) and opp.get("sheet_offer") in QUESTION_OFFERS


def choose(points: list[dict]) -> tuple[str, dict, list[dict]]:
    """(kind, the row offered, the evidenced pain points to cite). Sheet order decides; there is always an offer."""
    from dentrebair.engine.uploads import EVIDENCED
    evidenced = [p for p in points if p["kind"] == "pain_point" and p["status"] in EVIDENCED and p["evidence_id"]]
    if evidenced:
        return "pain_point", evidenced[0], evidenced[:MAX_CLAIMS]
    offers = [p for p in points if p["kind"] == "automation"] or [p for p in points if p["kind"] == "pain_point"]
    return ("automation", offers[0], []) if offers else ("general", GENERAL, [])


def prepare(ctx: TaskContext, co: dict, notes: list[str]) -> dict[str, Any]:
    """Choose the offer and write its records; queue the buyer step."""
    from dentrebair.engine.buyers import queue_buyer
    from dentrebair.engine.uploads import pain_points
    cid, camp = str(co["id"]), str(ctx.task["campaign_id"])
    points = pain_points(ctx.db, camp, cid)
    picked = choose(points)
    with ctx.db.tx() as c:
        state = c.execute("SELECT state FROM engine_companies WHERE id=%s FOR UPDATE", (cid,)).fetchone()["state"]
        if state != CompanyState.NEW:
            return {"skipped": f"company became {state} before its sheet was read"}
        version = c.execute("SELECT COALESCE(MAX(version),0)+1 AS v FROM engine_company_research WHERE company_id=%s",
                            (cid,)).fetchone()["v"]
        kind, row, cite = picked
        rid = str(c.execute("INSERT INTO engine_company_research(company_id, campaign_id, task_id, version, priority_lenses, "
                            "opportunities, notes) VALUES (%s,%s,%s,%s,'[]',1,%s) RETURNING id",
                            (cid, camp, ctx.task["id"], version, J(notes + [f"offer from your sheet: {kind}"]))).fetchone()["id"])
        claim_ids = []
        for p in cite:
            source = c.execute("SELECT * FROM engine_evidence WHERE id=%s", (p["evidence_id"],)).fetchone()
            claim = str(c.execute(
                "INSERT INTO engine_claims(company_id, research_id, text, lens, classification, basis, outreach_eligible, "
                "verification) VALUES (%s,%s,%s,'work','reported_claim',%s,true,'confirmed') RETURNING id",
                (cid, rid, p["text"][:600], source_basis(source, co["canonical_domain"]).value)).fetchone()["id"])
            c.execute("INSERT INTO engine_claim_evidence(claim_id, evidence_id, relation, quote) VALUES (%s,%s,'supports',%s)",
                      (claim, p["evidence_id"], (p["quote"] or source["excerpt"])[:600]))
            claim_ids.append(claim)
        offer = row["text"][:300]
        hint = (row["angle"] or "").strip()
        evidenced = kind == "pain_point"
        current = row["text"] if evidenced else "not known: an offer from your sheet, no fact about the company"
        oid = str(c.execute(
            "INSERT INTO engine_opportunities(company_id, campaign_id, research_id, title, category, process, constraint_text, "
            "current_state, desired_state, gap, value_hypothesis, dimensions, score, coverage, enrichment_eligible, verdict, "
            "sheet_offer) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'{}',%s,1,false,%s,%s) RETURNING id",
            (cid, camp, rid, offer, "problem_resolution" if evidenced else "capability_unlock", row["text"], row["text"],
             current, hint or offer, row["text"], hint or offer, SCORE[kind],
             "supported" if evidenced else "validation_first", kind)).fetchone()["id"])
        for i, claim in enumerate(claim_ids):
            c.execute("INSERT INTO engine_opportunity_claims(opportunity_id, claim_id, role) VALUES (%s,%s,%s)",
                      (oid, claim, "current_state" if i == 0 else "supporting"))
        why = ("the pain point's quote was found on its page" if evidenced else
               "nothing specific in your sheet; a general offer that fits their kind of business, stating no fact about "
               "the company" if kind == "general" else
               "no pain point has evidence; offered what your sheet suggests, stating no fact about the company")
        vid = str(c.execute(
            "INSERT INTO engine_verifications(company_id, campaign_id, opportunity_id, task_id, verdict, model_verdict, reasons, "
            "existing_solution, non_ai_alternative, feasibility, urgency, economics) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,'{}','{}',%s,%s,'{}') RETURNING id",
            (cid, camp, oid, ctx.task["id"], "supported" if evidenced else "validation_first",
             "supported" if evidenced else "validation_first", J([f"from your sheet (D-088): {why}"]),
             J({"status": "plausible"}), J({"status": "unknown", "note": "not assessed: from your sheet"}))).fetchone()["id"])
        c.execute("INSERT INTO engine_solutions(company_id, campaign_id, opportunity_id, verification_id, task_id, current_process, "
                  "proposed_process, outcome, steps, options, recommended, design, trust, economics, notes) "
                  "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'[]',%s,'conventional_automation','{}',%s,%s,%s)",
                  (cid, camp, oid, vid, ctx.task["id"], current, hint or offer, hint or offer,
                   J([{"kind": "conventional_automation", "sufficient": True}]), J(TRUST),
                   J({"roi": "not_computed", "basis": "not computed: from your sheet"}), J(["from your sheet (D-088)"])))
        transition_company(c, cid, CompanyState.SCREENED, actor=ACTOR)
        transition_company(c, cid, CompanyState.RESEARCHED, actor=ACTOR)
        audit(c, ACTOR, "engine:sheet_offer", "engine_opportunity", oid,
              {"kind": kind, "row": row["seq"], "claims": len(claim_ids)})
    queued = queue_buyer(ctx.db, camp, cid, oid)
    return {"offer": kind, "opportunity_id": oid, "claims": len(claim_ids), "buyer": queued, "notes": notes}


# ---------------------------------------------------------------- D-102: drafts written in the sheet
PLACEHOLDER = re.compile(r"\[\s*([a-z _]{2,30})\s*\]|\{\{?\s*([a-z _]{2,30})\s*\}?\}", re.I)
FIRST_NAME = {"first name", "firstname", "first_name", "name", "contact name", "contact first name"}
COMPANY = {"company", "company name", "companyname", "company_name"}


def sheet_drafts(db: Any, campaign_id: str, company_id: str) -> list[dict]:
    return db.all("SELECT * FROM engine_sheet_drafts WHERE campaign_id=%s AND company_id=%s ORDER BY seq",
                  (campaign_id, company_id))


def addressee(db: Any, campaign_id: str, company_id: str, uploaded: list[dict]) -> dict | None:
    """The uploaded contact the sheet's drafts are written to (the first one named), who is then the buyer."""
    from dentrebair.engine.buyers import person_key
    by_key = {person_key(u["full_name"]): u for u in uploaded}
    return next((by_key[d["contact_key"]] for d in sheet_drafts(db, campaign_id, company_id)
                 if d["contact_key"] in by_key), None)


def draft_for(db: Any, campaign_id: str, company_id: str, contact_name: str | None) -> dict | None:
    """The sheet's texts for this contact: the ones on their own row, else the ones on a row with no contact. Texts
    written to someone else are never used for this contact."""
    from dentrebair.engine.buyers import person_key
    rows = sheet_drafts(db, campaign_id, company_id)
    key = person_key(contact_name) if contact_name else None
    return next((r for r in rows if key and r["contact_key"] == key), None) or \
        next((r for r in rows if r["contact_key"] is None), None)


def fill(text: str | None, contact_name: str | None, company_name: str | None) -> str | None:
    """[First name] and [Company] filled in; any other placeholder is left for the operator (see `placeholders`)."""
    if not text:
        return text
    first = (contact_name or "").split()[0] if (contact_name or "").split() else None

    def one(m: re.Match) -> str:
        name = " ".join((m.group(1) or m.group(2)).lower().split())
        if name in FIRST_NAME and first:
            return first
        if name in COMPANY and company_name:
            return company_name
        return m.group(0)
    return PLACEHOLDER.sub(one, text)


def placeholders(*texts: str | None) -> list[str]:
    """Placeholders still in the texts, like [Pain point] or {{role}}."""
    return list(dict.fromkeys(m.group(0) for t in texts if t for m in PLACEHOLDER.finditer(t)))
