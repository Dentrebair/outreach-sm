"""Sales assessment, outreach readiness and ranking (Phase 5: FR-07, FR-08, CR-001 §10, D-005, D-042, D-052).

Everything here is computed by code from records earlier stages stored; no model call and no search.

* Desire, Urgency and Trust are three fields on the opportunity (D-042). Desire is the outcome the solution delivers
  and the value evidence behind it. Urgency is "evidenced" only when a usable company-specific claim backs the
  urgency dimension and the verifier did not judge it weak or absent; otherwise it is absent or unknown, never
  invented (AT-38). Trust is the strongest genuine mechanism the solution offers: real proof from the registry first,
  then a proposed artifact, labelled proposed.
* Readiness is set by evidence gates, not by a score (CR-001 §10). L3 needs computed economics, evidenced urgency,
  real proof and a named decision-maker; without them it is capped at L2 (AT-39).
* Ranking (plan §9.5): companies with evidence inside the 30-day window come first; then
  0.7 x best verified opportunity score + 0.2 x screening score + 0.1 x buyer access, normalised over the known
  parts (FR-03/FR-08 convention); additional independent opportunities break ties; counts are never summed. Only
  verified opportunities count (no score bypasses verification).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from dentrebair.engine.sheet import asks
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.enums import Basis, ClaimCheck, Readiness, SolutionOption, Verdict
from dentrebair.persistence.db import Database

VERIFIED = (Verdict.SUPPORTED.value, Verdict.VALIDATION_FIRST.value)
OPEN_STATES = ("candidate", "ready_for_review", "approved", "sent")


# ---------------------------------------------------------------- usable claims
@dataclass
class UsableClaim:
    id: str
    label: str
    text: str
    sources: list[dict]                       # {url, quote}


def usable_claims(db: Database, opportunity_id: str) -> dict[str, UsableClaim]:
    """Claims of the opportunity that may be used in outreach: confirmed by the verifier, still outreach-eligible and
    company-specific (an industry assumption is never a company fact). K labels are stable: by creation order."""
    rows = db.all("SELECT cl.* FROM engine_opportunity_claims oc JOIN engine_claims cl ON cl.id=oc.claim_id "
                  "WHERE oc.opportunity_id=%s ORDER BY cl.created_at, cl.id", (opportunity_id,))
    links = db.all("SELECT ce.claim_id, ce.quote, ev.url FROM engine_claim_evidence ce JOIN engine_evidence ev ON ev.id=ce.evidence_id "
                   "WHERE ce.claim_id = ANY(%s) AND ce.relation='supports' ORDER BY ev.retrieved_at, ev.id",
                   ([r["id"] for r in rows],))
    out: dict[str, UsableClaim] = {}
    for i, r in enumerate(rows, 1):
        if not (r["outreach_eligible"] and r["verification"] == ClaimCheck.CONFIRMED.value and not r["contradicted"]
                and r["basis"] != Basis.INDUSTRY_ASSUMPTION.value):
            continue
        src = [{"url": l["url"], "quote": l["quote"]} for l in links if l["claim_id"] == r["id"]]
        out[f"K{i}"] = UsableClaim(str(r["id"]), f"K{i}", r["text"], src)
    return out


# ---------------------------------------------------------------- Desire, Urgency, Trust
def _dim(opp: dict, name: str) -> dict:
    return (opp.get("dimensions") or {}).get(name) or {}


def assess(opp: dict, verification: dict, solution: dict, usable: dict[str, UsableClaim]) -> dict[str, dict]:
    ids = {c.id for c in usable.values()}
    value = _dim(opp, "commercial_value")
    desire = {"outcome": solution["outcome"], "value_hypothesis": opp["value_hypothesis"],
              "commercial_value_score": value.get("score"),
              "claims": [c for c in value.get("claims") or [] if c in ids],
              "economics": {"roi": solution["economics"]["roi"], "basis": solution["economics"]["basis"]}}
    u = _dim(opp, "urgency")
    backed = [c for c in u.get("claims") or [] if c in ids]
    verifier_view = (verification.get("urgency") or {}).get("status", "unknown")
    if u.get("score") is not None and backed and verifier_view not in ("weak", "absent"):
        urgency = {"status": "evidenced", "claims": backed, "note": u.get("rationale", "")}
    elif verifier_view in ("weak", "absent"):
        urgency = {"status": "absent", "claims": [], "note": (verification.get("urgency") or {}).get("note", "")}
    else:
        urgency = {"status": "unknown", "claims": [], "note": u.get("rationale") or "no evidenced timing pressure"}
    items = solution.get("trust") or []
    real = [t for t in items if t.get("status") == "exists"]
    proposed = [t for t in items if t.get("status") == "proposed"]
    trust = ({"status": "proof_available", "item": real[0], "others": real[1:] + proposed} if real
             else {"status": "proposed_only", "item": proposed[0], "others": proposed[1:]} if proposed
             else {"status": "none", "item": None, "others": []})
    return {"desire": desire, "urgency": urgency, "trust": trust}


def provisional(opp: dict, evidenced: set[str]) -> dict[str, Any]:
    """D-054: Desire, Urgency and Trust for an opportunity that has not been verified, from its research record only.
    `evidenced`: IDs of its company-evidenced, uncontradicted claims. Always labelled provisional and never used in
    outreach; urgency is at best "indicated" (unverified), trust at best a proposed intervention."""
    value, u, t = _dim(opp, "commercial_value"), _dim(opp, "urgency"), _dim(opp, "trust_potential")
    mappings = opp.get("mappings") or []
    urgency_modules = [m["module"] for m in mappings if m["kind"] == "urgency" and m["basis"] == "evidence"
                       and set(m["claims"]) & evidenced]
    backed = [c for c in u.get("claims") or [] if c in evidenced]
    if (u.get("score") is not None and backed) or urgency_modules:
        urgency = {"status": "indicated", "modules": urgency_modules,
                   "note": u.get("rationale") or "an urgency module cites company evidence; not verified"}
    else:
        urgency = {"status": "unknown", "modules": [], "note": "no evidenced reason to act now in the research"}
    iv = opp.get("intervention")
    return {"provisional": True,
            "desire": {"outcomes": opp.get("outcomes") or [], "value_hypothesis": opp.get("value_hypothesis"),
                       "commercial_value_score": value.get("score"),
                       "modules": [m["module"] for m in mappings if m["kind"] == "economic"]},
            "urgency": urgency,
            "trust": {"status": "proposed" if iv else "none", "intervention": iv, "trust_potential_score": t.get("score")}}


# ---------------------------------------------------------------- readiness gates
@dataclass
class Gate:
    level: Readiness
    name: str
    passed: bool


@dataclass
class ReadinessResult:
    level: Readiness | None
    gates: list[Gate] = field(default_factory=list)

    @property
    def missing(self) -> list[str]:
        """What stands between this level and the next one up (or L1, when there is none)."""
        nxt = {None: Readiness.L1, Readiness.L1: Readiness.L2, Readiness.L2: Readiness.L3}.get(self.level)
        return [f"{g.level.value}: {g.name}" for g in self.gates if not g.passed and g.level == nxt]


def readiness(*, company: dict, opp: dict, verification: dict, solution: dict, usable: dict[str, UsableClaim],
              sales: dict[str, dict], buyer: dict | None, cfg: EngineConfig) -> ReadinessResult:
    """CR-001 §10 evidence gates. Each level needs every gate of the levels below it."""
    rec = solution["recommended"]
    sufficient = any(o.get("kind") == rec and o.get("sufficient") for o in solution.get("options") or [])
    feasible = (verification.get("feasibility") or {}).get("status") != "doubtful"
    evidence_score = _dim(opp, "evidence_quality").get("score")
    gates = [
        Gate(Readiness.L1, "verified company identity", company.get("identity_status") == "confirmed"),
        Gate(Readiness.L1, "at least one usable company-specific claim, or an offer from the sheet asked as a question "
             "(D-088, D-089)", bool(usable) or asks(opp)),
        Gate(Readiness.L1, "plausible opportunity (verified, not contradicted)", verification.get("verdict") in VERIFIED
             and opp["state"] in OPEN_STATES),
        Gate(Readiness.L1, "relevant buyer role", opp["category"] in cfg.buyers.roles),
        Gate(Readiness.L1, "feasible service (a change is needed and it is feasible)", rec != SolutionOption.NO_CHANGE and feasible),
        Gate(Readiness.L2, "company-specific evidence supports it (verdict supported)", verification.get("verdict") == Verdict.SUPPORTED),
        Gate(Readiness.L2, "credible business outcome", bool((solution.get("outcome") or "").strip())),
        Gate(Readiness.L2, "feasible solution approach (recommended option judged sufficient)", sufficient),
        Gate(Readiness.L2, "a trust-building mechanism", sales["trust"]["status"] != "none"),
        Gate(Readiness.L2, "contradiction assessment completed", verification.get("id") is not None),
        Gate(Readiness.L3, f"strong evidence (evidence quality {cfg.outreach.strong_evidence_score}+)",
             evidence_score is not None and evidence_score >= cfg.outreach.strong_evidence_score),
        Gate(Readiness.L3, "defensible economics (computed by code)", solution["economics"]["roi"] == "computed"),
        Gate(Readiness.L3, "genuine timing (evidenced urgency)", sales["urgency"]["status"] == "evidenced"),
        Gate(Readiness.L3, "real proof artifact (registry)", sales["trust"]["status"] == "proof_available"),
        Gate(Readiness.L3, "identified decision-maker", buyer is not None and buyer.get("fit") == "owner_of_outcome"),
    ]
    level = None
    for lv in (Readiness.L1, Readiness.L2, Readiness.L3):
        if all(g.passed for g in gates if g.level == lv):
            level = lv
        else:
            break
    return ReadinessResult(level, gates)


# ---------------------------------------------------------------- ranking (FR-08, plan §9.5)
def _normalised(parts: dict[str, tuple[float, Decimal | None]]) -> tuple[Decimal | None, Decimal]:
    known = {k: (w, v) for k, (w, v) in parts.items() if v is not None}
    total = sum(Decimal(str(w)) for w, _ in known.values())
    coverage = total / sum(Decimal(str(w)) for w, _ in parts.values())
    if not known or total == 0:
        return None, coverage
    score = sum(Decimal(str(w)) * v for w, v in known.values()) / total
    return score.quantize(Decimal("0.1")), coverage.quantize(Decimal("0.001"))


def buyer_access(db: Database, opportunity_id: str) -> Decimal | None:
    """100: a buyer with a usable address; 50: a named buyer without one; 0: buyer search ran, nobody found;
    unknown until buyer discovery has run."""
    b = db.one("SELECT oc.contact_id FROM engine_opportunity_contacts oc WHERE oc.opportunity_id=%s AND oc.is_buyer",
               (opportunity_id,))
    if b:
        ok = db.one("SELECT 1 AS x FROM engine_contact_emails WHERE contact_id=%s AND (status='VALID' OR source='operator')",
                    (b["contact_id"],))
        return Decimal(100) if ok else Decimal(50)
    ran = db.one("SELECT 1 AS x FROM engine_research_tasks WHERE kind='buyer' AND scope->>'opportunity_id'=%s "
                 "AND status='completed'", (opportunity_id,))
    return Decimal(0) if ran else None


def rank(db: Database, campaign_id: str, cfg: EngineConfig, today: dt.date) -> list[dict[str, Any]]:
    w = cfg.outreach.ranking
    since = today - dt.timedelta(days=w.recent_days)
    out = []
    for co in db.all("SELECT c.* FROM engine_companies c JOIN engine_campaign_companies cc ON cc.company_id=c.id "
                     "WHERE cc.campaign_id=%s ORDER BY c.name", (campaign_id,)):
        opps = db.all("SELECT * FROM engine_opportunities WHERE campaign_id=%s AND company_id=%s", (campaign_id, co["id"]))
        verified = [o for o in opps if o["verdict"] in VERIFIED and o["state"] in OPEN_STATES]
        if not verified:
            continue
        solved = {r["opportunity_id"] for r in db.all("SELECT opportunity_id FROM engine_solutions WHERE opportunity_id = ANY(%s)",
                                                      ([o["id"] for o in verified],))}
        picked = db.one("SELECT selected_opportunity_id AS id FROM engine_opportunity_selections WHERE company_id=%s "
                        "AND campaign_id=%s AND step='reassessment' ORDER BY created_at DESC LIMIT 1", (co["id"], campaign_id))
        # D-056: reassessment's latest pick leads, then the opportunity that reached solution engineering, whatever its score
        best = max(verified, key=lambda o: (picked is not None and o["id"] == picked["id"], o["id"] in solved,
                                            o["score"] is not None, o["score"] or 0))
        screen = db.one("SELECT score FROM engine_company_assessments WHERE company_id=%s AND campaign_id=%s "
                        "ORDER BY version DESC LIMIT 1", (co["id"], campaign_id))
        access = buyer_access(db, str(best["id"]))
        score, coverage = _normalised({"opportunity": (w.opportunity, best["score"]),
                                       "qualification": (w.qualification, screen["score"] if screen else None),
                                       "buyer_access": (w.buyer_access, access)})
        recent = db.one("SELECT 1 AS x FROM engine_evidence WHERE company_id=%s AND published_at >= %s AND superseded_at IS NULL "
                        "LIMIT 1", (co["id"], since)) is not None
        others = sum(1 for o in opps if o["id"] != best["id"] and o["state"] not in ("rejected", "monitor"))
        out.append({"company_id": str(co["id"]), "company": co["name"], "tier": 1 if recent else 2, "score": score,
                    "coverage": coverage, "opportunity_id": str(best["id"]), "opportunity": best["title"],
                    "opportunity_score": best["score"], "verdict": best["verdict"], "readiness": best["readiness"],
                    "contact_pending": best["contact_pending"], "state": best["state"],
                    "screening_score": screen["score"] if screen else None, "buyer_access": access, "other_opportunities": others})
    out.sort(key=lambda r: (r["tier"], r["score"] is None, -(r["score"] or 0), -r["other_opportunities"], r["company"]))
    for i, r in enumerate(out, 1):
        r["rank"] = i
    return out


def metrics(db: Database, campaign_id: str) -> dict[str, Any]:
    """FR-08: qualified opportunities per research hour and research cost per qualified opportunity. A zero
    denominator gives null, never zero or infinity. Qualified = drafted for review or further."""
    q = db.one("SELECT count(*) AS n FROM engine_opportunities WHERE campaign_id=%s AND readiness IS NOT NULL "
               "AND state IN ('ready_for_review','approved','sent','closed')", (campaign_id,))["n"]
    t = db.one("SELECT COALESCE(sum(extract(epoch FROM finished_at - started_at)), 0) AS secs, COALESCE(sum(cost_usd), 0) AS cost "
               "FROM engine_research_tasks WHERE campaign_id=%s AND started_at IS NOT NULL AND finished_at IS NOT NULL", (campaign_id,))
    hours = Decimal(str(t["secs"])) / 3600
    cost = Decimal(str(t["cost"]))
    return {"qualified_opportunities": q, "research_hours": hours.quantize(Decimal("0.001")), "research_cost_usd": cost,
            "qualified_per_hour": (Decimal(q) / hours).quantize(Decimal("0.01")) if hours > 0 else None,
            "cost_per_qualified_usd": (cost / q).quantize(Decimal("0.0001")) if q else None}
