"""Opportunity selection audit and reassessment (D-056).

Every time code picks one of a company's opportunities (playbook routing, verification, reassessment), it records
all of the company's opportunities with their score, coverage, company evidence and mapped modules, which one was
picked and why, and why each other one was not.

Reassessment runs after verification. Being enriched by a playbook earns an opportunity its verification, nothing
more (no sunk cost): when verification weakens it (a verdict below supported, or a grounded existing solution), an
unverified alternative of the same company may replace it if

  * its company evidence (usable, company-evidenced claims) is at least as strong as what the weakened one has
    left after verification, and
  * its score is no more than `score_window` points lower.

The best such alternative (most company evidence, then score) gets one replacement verification inside the existing
verification budget; no playbook runs for it. When that verification finishes, the stronger verdict goes on to
solution engineering (ties: more company evidence, then score, then the original). Nothing else is researched.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from dentrebair.engine.enums import VERDICT_RANK, Verdict
from dentrebair.persistence.db import Database, J

STEPS = ("playbook_routing", "verification", "reassessment")


def evidence_profile(db: Database, opportunity_id: str) -> dict[str, Any]:
    """Usable company evidence behind one opportunity, by basis and classification."""
    rows = db.all("SELECT cl.basis, cl.classification, cl.contradicted, cl.outreach_eligible FROM engine_opportunity_claims oc "
                  "JOIN engine_claims cl ON cl.id=oc.claim_id WHERE oc.opportunity_id=%s", (opportunity_id,))
    usable = [r for r in rows if r["basis"] != "industry_assumption" and not r["contradicted"] and r["outreach_eligible"]]
    by_basis: dict[str, int] = {}
    for r in usable:
        by_basis[r["basis"]] = by_basis.get(r["basis"], 0) + 1
    return {"usable": len(usable), "total": len(rows), "verified_facts": sum(r["classification"] == "verified_fact" for r in usable),
            "by_basis": dict(sorted(by_basis.items()))}


def candidates(db: Database, campaign_id: str, company_id: str) -> list[dict[str, Any]]:
    rows = db.all("SELECT * FROM engine_opportunities WHERE campaign_id=%s AND company_id=%s "
                  "ORDER BY score DESC NULLS LAST, created_at, id", (campaign_id, company_id))
    return [{"opportunity_id": str(o["id"]), "title": o["title"], "score": _num(o["score"]), "coverage": _num(o["coverage"]),
             "state": o["state"], "verdict": o["verdict"], "enrichment_eligible": o["enrichment_eligible"],
             "evidence": evidence_profile(db, str(o["id"])),
             "modules": [f"{m['module']} ({m['basis']})" for m in (o.get("mappings") or [])]} for o in rows]


def record(conn, *, campaign_id: str, company_id: str, step: str, selected: str | None, rationale: str,
           summary: list[dict[str, Any]], reasons: dict[str, str], task_id: str | None = None) -> None:
    """`reasons`: opportunity id -> why it was picked or passed over. `conn` is a connection or a Database."""
    assert step in STEPS
    rows = [{**c, "status": "selected" if c["opportunity_id"] == selected else "passed_over",
             "reason": reasons.get(c["opportunity_id"], "not considered at this step")} for c in summary]
    sql = ("INSERT INTO engine_opportunity_selections(campaign_id, company_id, step, selected_opportunity_id, rationale, "
           "candidates, task_id) VALUES (%s,%s,%s,%s,%s,%s,%s)")
    params = (campaign_id, company_id, step, selected, rationale, J(rows), task_id)
    if isinstance(conn, Database):
        conn.run(sql, params)
    else:
        conn.execute(sql, params)


def weakened(verdict: Verdict, existing_status: str, existing_refs: int) -> list[str]:
    """Why verification weakened the opportunity; empty when it did not."""
    why = []
    if verdict != Verdict.SUPPORTED:
        why.append(f"verdict {verdict.value}")
    if existing_status in ("adequate", "partial") and existing_refs:
        why.append(f"the company already has a {existing_status} solution, with evidence")
    return why


def pick_replacement(current: dict[str, Any], summary: list[dict[str, Any]], window: Decimal
                     ) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """The strongest unverified alternative that is at least as well evidenced and within the score window."""
    reasons: dict[str, str] = {}
    cur_ev, cur_score = current["evidence"]["usable"], current["score"] or Decimal(0)
    fits = []
    for c in summary:
        oid = c["opportunity_id"]
        if oid == current["opportunity_id"]:
            continue
        if c["state"] != "candidate" or c["verdict"] is not None:
            reasons[oid] = f"not an unverified open candidate (state {c['state']}, verdict {c['verdict'] or 'none'})"
            continue
        score = c["score"] or Decimal(0)
        if c["evidence"]["usable"] < cur_ev:
            reasons[oid] = (f"weaker company evidence ({c['evidence']['usable']} usable claims against {cur_ev} left on the "
                            "verified opportunity)")
        elif score < cur_score - window:
            reasons[oid] = f"score {score} is more than {window} points below {cur_score}"
        else:
            fits.append(c)
    fits.sort(key=lambda c: (-c["evidence"]["usable"], -(c["score"] or Decimal(0)), c["opportunity_id"]))
    for c in fits[1:]:
        reasons[c["opportunity_id"]] = "qualified, but another alternative has more company evidence or a higher score"
    return (fits[0] if fits else None), reasons


def stronger(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Is verified opportunity `a` (the replacement) stronger than `b` (the original)? Ties keep the original."""
    ka = (VERDICT_RANK[Verdict(a["verdict"])], a["evidence"]["usable"], a["score"] or Decimal(0))
    kb = (VERDICT_RANK[Verdict(b["verdict"])], b["evidence"]["usable"], b["score"] or Decimal(0))
    return ka > kb


def _num(v: Any) -> Any:
    return None if v is None else Decimal(str(v))
