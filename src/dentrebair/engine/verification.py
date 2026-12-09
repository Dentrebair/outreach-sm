"""Independent verification of the selected opportunity (Phase 4: CR-001 §11, D-031, D-032, D-050).

One opportunity per company is verified: the one a playbook enriched, otherwise the best enrichment-eligible one,
otherwise an operator exception. The verifier is a different model family from the generator (D-032). It sees the
opportunity's claims with their quotes and excerpts, plus at most one contradiction-focused search; it does not
research the company again.

The model reports; code decides (AT-31 to AT-33):
  * contradictions and existing-solution evidence count only when their quote is in the cited source;
  * an adequate existing solution backed by evidence rejects the opportunity (AT-31);
  * a core claim the verifier judges contradicted, with a grounded contradicting quote, rejects it; a grounded
    contradiction that only weakens the proposition caps it at validation-first, and the weakened claims stop being
    usable, so contradicted evidence never reaches outreach as support (AT-32);
  * finding no contradiction proves nothing: "supported" needs positive evidence, either a verified company
    statement or two confirmed claims from independent sources; one confirmed claim allows validation-first only;
    none means insufficient evidence (AT-33);
  * the model's verdict can lower code's ceiling, never raise it; claims it finds unsupported, overstated or
    contradicted stop being usable in outreach.
Supported and validation-first opportunities go on to solution engineering; contradicted ones are rejected;
insufficient ones go to monitor.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from pydantic import Field

from dentrebair.agents.llm import LLMGateway
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.engine import llm as engine_llm
from dentrebair.engine.base import StrictModel
from dentrebair.engine.budget import EngineBudget
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.enums import (VERDICT_RANK, Basis, ClaimCheck, Classification, OpportunityReason, OpportunityState,
                                     Stage, TaskStatus, TerminationReason, Verdict)
from dentrebair.engine.opportunities import quote_found
from dentrebair.engine.providers.base import Provider
from dentrebair.engine import selection
from dentrebair.engine.research import _company_lines, _source, company_query, grounded_search, retry_note
from dentrebair.engine.states import audit, transition_opportunity
from dentrebair.engine.tasks import Handler, StopTask, TaskContext, TaskSpec, enqueue
from dentrebair.persistence.db import Database, J

WORKER = "engine_verification"
CORE_ROLES = ("current_state", "playbook")
BAD_CHECKS = (ClaimCheck.OVERSTATED, ClaimCheck.UNSUPPORTED, ClaimCheck.CONTRADICTED)


# ---------------------------------------------------------------- model-facing schema
class Quoted(StrictModel):
    source: str = Field(pattern=r"^E\d+$")
    quote: str = Field(min_length=3, max_length=400)


class CheckOut(StrictModel):
    claim: str = Field(pattern=r"^K\d+$")
    status: ClaimCheck
    note: str = Field(default="", max_length=300)


class ContradictionOut(Quoted):
    about: str = Field(max_length=300)                    # which claim or part of the proposition it contradicts
    claims: list[str] = Field(default_factory=list, max_length=10)


class ExistingSolutionOut(StrictModel):
    status: Literal["adequate", "partial", "none_found", "unknown"]
    evidence: list[Quoted] = Field(default_factory=list, max_length=3)
    note: str = Field(default="", max_length=400)


class Assessment(StrictModel):
    status: str = Field(max_length=20)
    note: str = Field(default="", max_length=400)


class VerifierOutput(StrictModel):
    opportunity_id: str = Field(max_length=64)
    claim_checks: list[CheckOut] = Field(default_factory=list, max_length=40)
    contradictions: list[ContradictionOut] = Field(default_factory=list, max_length=6)
    existing_solution: ExistingSolutionOut
    better_explanation: str | None = Field(default=None, max_length=400)
    non_ai_alternative: Assessment                      # status: sufficient, partial, insufficient, unknown
    feasibility: Assessment                             # status: feasible, doubtful, unknown
    urgency: Assessment                                 # status: genuine, weak, absent, unknown
    economics: Assessment                               # status: reasonable, doubtful, unknown
    verdict: Verdict
    reason: str = Field(max_length=500)


# ---------------------------------------------------------------- selection
def select_opportunity(db: Database, campaign_id: str, company_id: str) -> dict | None:
    return select_with_reason(db, campaign_id, company_id)[0]


SELECT_REASONS = ("the opportunity a playbook enriched (it earns verification; outreach is decided after reassessment)",
                  "the best-scoring enrichment-eligible opportunity", "the best-scoring operator exception")


def select_with_reason(db: Database, campaign_id: str, company_id: str) -> tuple[dict | None, str]:
    """D-031: the playbook's opportunity, else the best enrichment-eligible one, else the best operator exception."""
    rows = db.all("SELECT o.*, EXISTS (SELECT 1 FROM engine_research_tasks t WHERE t.campaign_id=o.campaign_id "
                  "AND t.stage='playbook' AND t.scope->>'opportunity_id' = o.id::text) AS enriched "
                  "FROM engine_opportunities o WHERE o.campaign_id=%s AND o.company_id=%s AND o.state='candidate' "
                  "ORDER BY o.score DESC NULLS LAST, o.created_at, o.id", (campaign_id, company_id))
    tests = (lambda o: o["enriched"], lambda o: o["enrichment_eligible"], lambda o: o["exception_by"] == "operator")
    for test, why in zip(tests, SELECT_REASONS):
        hit = next((o for o in rows if test(o)), None)
        if hit:
            return hit, why
    return None, "no enriched, enrichment-eligible or operator-exception opportunity"


def verify_task(campaign_id: str, company_id: str) -> TaskSpec:
    return TaskSpec(campaign_id=campaign_id, company_id=company_id, stage=Stage.VERIFICATION, kind="verify",
                    objective="Independently verify the selected opportunity", idempotency_key=f"verify:{campaign_id}:{company_id}")


def replacement_task(campaign_id: str, company_id: str, opportunity_id: str, replaces: str) -> TaskSpec:
    """D-056: the one replacement verification a company may get after reassessment."""
    return TaskSpec(campaign_id=campaign_id, company_id=company_id, stage=Stage.VERIFICATION, kind="verify",
                    objective="Verify a stronger existing opportunity after the selected one was weakened",
                    idempotency_key=f"verify:{campaign_id}:{company_id}:replacement",
                    scope={"opportunity_id": opportunity_id, "replaces": replaces})


def queue_verification(db: Database, campaign_id: str, company_id: str) -> dict[str, Any]:
    """Queued once per company per campaign, after any playbook for it has finished."""
    if db.one("SELECT 1 AS x FROM engine_research_tasks WHERE campaign_id=%s AND company_id=%s AND stage='playbook' "
              "AND status='queued'", (campaign_id, company_id)):
        return {"queued": False, "reason": "a playbook is still queued"}
    opp = select_opportunity(db, campaign_id, company_id)
    if opp is None:
        return {"queued": False, "reason": "no eligible, enriched or exception opportunity"}
    tid, created = enqueue(db, verify_task(campaign_id, company_id))
    return {"queued": created, "task_id": tid, "opportunity": opp["title"]}


# ---------------------------------------------------------------- code's verdict
@dataclass
class ClaimInfo:
    id: str
    role: str
    text: str
    classification: Classification
    basis: Basis
    contradicted: bool
    outreach_eligible: bool
    refs: list[dict]                           # evidence_id, label, relation, quote

    @property
    def company_evidenced(self) -> bool:
        return self.basis != Basis.INDUSTRY_ASSUMPTION and not self.contradicted


@dataclass
class Decision:
    verdict: Verdict
    reason: OpportunityReason | None
    reasons: list[str] = field(default_factory=list)


def decide(claims: dict[str, ClaimInfo], checks: dict[str, ClaimCheck], contradictions: list[dict],
           existing: tuple[str, int], feasibility: str, model_verdict: Verdict) -> Decision:
    """`contradictions` and `existing` (status, grounded evidence count) are already grounded by the caller."""
    why: list[str] = []
    core = {k: c for k, c in claims.items() if c.role in CORE_ROLES}
    status, existing_refs = existing
    if status == "adequate" and existing_refs:
        return Decision(Verdict.CONTRADICTED, OpportunityReason.ADEQUATE_SOLUTION,
                        ["the company already has an adequate solution, with evidence"])
    if contradictions and model_verdict == Verdict.CONTRADICTED:
        return Decision(Verdict.CONTRADICTED, OpportunityReason.CONTRADICTED,
                        ["the verifier judged the opportunity contradicted, with grounded evidence"])
    judged = [k for k in core if checks.get(k) == ClaimCheck.CONTRADICTED]
    quoted = {k for c in contradictions for k in c.get("claims") or []}
    disproved = [k for k in judged if k in quoted]          # judged contradicted and a grounded quote names it
    broken = [k for k in judged if k not in quoted]         # judged contradicted, no quote against it
    confirmed = [c for k, c in core.items() if checks.get(k) == ClaimCheck.CONFIRMED and c.company_evidenced
                 and c.classification != Classification.HYPOTHESIS]
    if disproved and not confirmed:
        return Decision(Verdict.CONTRADICTED, OpportunityReason.CONTRADICTED,
                        [f"grounded evidence contradicts core claims {', '.join(disproved)} and no core claim is confirmed"])
    sources = {r["evidence_id"] for c in confirmed for r in c.refs if r["relation"] == "supports" and r["evidence_id"]}
    if any(c.basis == Basis.COMPANY_STATEMENT and c.classification == Classification.VERIFIED_FACT for c in confirmed):
        ceiling = Verdict.SUPPORTED
        why.append("a verified company statement confirms the current state")
    elif len(confirmed) >= 2 and len(sources) >= 2:
        ceiling = Verdict.SUPPORTED
        why.append(f"{len(confirmed)} confirmed claims from {len(sources)} independent sources")
    elif confirmed:
        ceiling = Verdict.VALIDATION_FIRST
        why.append("only one confirmed line of evidence: a hypothesis to validate, not proof")
    else:
        ceiling = Verdict.INSUFFICIENT_EVIDENCE
        why.append("no core claim was confirmed; finding no contradiction is not proof")
    caps = [ceiling]
    if disproved:                                       # the claims are out; the rest of the case still stands
        caps.append(Verdict.VALIDATION_FIRST)
        why.append(f"grounded evidence contradicts core claims {', '.join(disproved)}, but other core claims are "
                   "confirmed; validation-first at most")
    elif contradictions:
        caps.append(Verdict.VALIDATION_FIRST)
        why.append("grounded evidence weakens the proposition without disproving a core claim; validation-first at most")
    if broken:                                          # judged contradicted, but no source quoted: cannot reject
        caps.append(Verdict.VALIDATION_FIRST)
        why.append(f"the verifier judged {', '.join(broken)} contradicted without quoting a source; validation-first at most")
    if status == "adequate":
        caps.append(Verdict.VALIDATION_FIRST)
        why.append("the verifier suspects an adequate existing solution without evidence; validation-first at most")
    if feasibility == "doubtful":
        caps.append(Verdict.VALIDATION_FIRST)
        why.append("feasibility is doubtful; validation-first at most")
    mv = model_verdict
    if mv == Verdict.CONTRADICTED:                      # no grounded contradiction: not grounds to reject
        mv = Verdict.INSUFFICIENT_EVIDENCE
        why.append("the verifier said contradicted but quoted no contradicting source; treated as insufficient evidence")
    caps.append(mv)
    verdict = min(caps, key=VERDICT_RANK.__getitem__)
    if VERDICT_RANK[mv] < VERDICT_RANK[ceiling]:
        why.append(f"lowered to the verifier's verdict ({model_verdict.value})")
    return Decision(verdict, OpportunityReason.INSUFFICIENT_EVIDENCE if verdict == Verdict.INSUFFICIENT_EVIDENCE else None, why)


# ---------------------------------------------------------------- the task
@dataclass
class VerificationDeps:
    llm: LLMGateway | None
    budget: EngineBudget
    cfg: EngineConfig
    search: list[Provider] = field(default_factory=list)
    today: Callable[[], dt.date] = dt.date.today
    on_verified: Callable[[str, str, str], dict] | None = None     # (campaign, company, opportunity) -> solution queueing


def load_claims(db: Database, opportunity_id: str) -> tuple[dict[str, ClaimInfo], dict[str, dict]]:
    """K-labelled claims of the opportunity and E-labelled evidence they cite."""
    rows = db.all("SELECT cl.*, oc.role FROM engine_opportunity_claims oc JOIN engine_claims cl ON cl.id=oc.claim_id "
                  "WHERE oc.opportunity_id=%s ORDER BY cl.created_at, cl.id", (opportunity_id,))
    links = db.all("SELECT ce.*, ev.id AS ev_id FROM engine_claim_evidence ce JOIN engine_evidence ev ON ev.id=ce.evidence_id "
                   "WHERE ce.claim_id = ANY(%s) ORDER BY ev.retrieved_at, ev.id", ([r["id"] for r in rows],))
    evidence = {r["id"]: r for r in db.all("SELECT * FROM engine_evidence WHERE id = ANY(%s) ORDER BY retrieved_at, id",
                                           (list({l["evidence_id"] for l in links}),))}
    labels = {f"E{i}": row for i, row in enumerate(evidence.values(), 1)}
    label_of = {row["id"]: k for k, row in labels.items()}
    claims = {}
    for i, r in enumerate(rows, 1):
        refs = [{"evidence_id": str(l["evidence_id"]), "label": label_of[l["evidence_id"]], "relation": l["relation"],
                 "quote": l["quote"]} for l in links if l["claim_id"] == r["id"]]
        claims[f"K{i}"] = ClaimInfo(str(r["id"]), r["role"], r["text"], Classification(r["classification"]), Basis(r["basis"]),
                                    r["contradicted"], r["outreach_eligible"], refs)
    return claims, labels


def _search(ctx: TaskContext, deps: VerificationDeps, co: dict, opp: dict) -> tuple[list[dict], list[str]]:
    log: list[dict] = list(ctx.partial.get("searches") or [])
    allowance = min(deps.cfg.verification.max_searches,
                    deps.budget.search_allowance(str(ctx.task["campaign_id"]), str(co["id"]), Stage.VERIFICATION))
    if log or allowance < 1:
        return log, ([] if log else ["no verification search left for this company"])
    if not deps.search:
        return log, ["no search provider configured; verified on stored evidence only"]
    gap = ctx.db.one("SELECT query FROM engine_intelligence_gaps WHERE opportunity_id=%s AND kind='existing_solutions' "
                     "AND query IS NOT NULL AND status='open' ORDER BY seq LIMIT 1", (opp["id"],))
    query = company_query(co, gap["query"] if gap else f"{opp['process'][:80]} software OR system OR complaints")
    entry = grounded_search(ctx, deps.search, co, query, site_only=False, module="verification",
                            max_results=deps.cfg.verification.results_per_query)
    log.append({**entry, "purpose": "existing solution or contradiction"})
    ctx.save_partial(searches=log)
    return log, ([f"search unavailable: {query}"] if entry.get("error") else [])


def _ground(items: list[Quoted], labels: dict[str, dict], what: str, notes: list[str]) -> list[dict]:
    kept = []
    for q in items:
        row = labels.get(q.source)
        if row is None or not quote_found(q.quote, row["excerpt"]):
            notes.append(f"{what}: quote not found in {q.source}, ignored")
            continue
        kept.append({"evidence_id": str(row["id"]), "label": q.source, "quote": q.quote, "url": row["url"],
                     **({"about": q.about, "claims": q.claims} if isinstance(q, ContradictionOut) else {})})
    return kept


def make_handlers(deps: VerificationDeps) -> dict[str, Handler]:
    def verify(ctx: TaskContext) -> dict[str, Any]:
        cid, co_id = str(ctx.task["campaign_id"]), str(ctx.task["company_id"])
        if ctx.db.one("SELECT 1 AS x FROM engine_verifications WHERE task_id=%s", (ctx.task["id"],)):
            return {"skipped": "this task already recorded its verification"}
        scope = ctx.task.get("scope") or {}
        if scope.get("opportunity_id"):
            opp = ctx.db.one("SELECT * FROM engine_opportunities WHERE id=%s AND state='candidate'", (scope["opportunity_id"],))
            why = "replacement chosen at reassessment"
        else:
            opp, why = select_with_reason(ctx.db, cid, co_id)
        if opp is None:
            raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, "no opportunity to verify")
        if not scope.get("opportunity_id") and not ctx.partial.get("selection_recorded"):
            selection.record(ctx.db, campaign_id=cid, company_id=co_id, step="verification", selected=str(opp["id"]),
                             rationale=why, summary=selection.candidates(ctx.db, cid, co_id),
                             reasons={str(opp["id"]): why}, task_id=str(ctx.task["id"]))
            ctx.save_partial(selection_recorded=True)
        if deps.llm is None:
            raise StopTask(TaskStatus.FAILED, TerminationReason.PROVIDER_UNAVAILABLE, "no model gateway configured")
        co = ctx.db.one("SELECT * FROM engine_companies WHERE id=%s", (co_id,))
        notes: list[str] = []
        queries, search_notes = _search(ctx, deps, co, opp)
        notes += search_notes
        claims, labels = load_claims(ctx.db, str(opp["id"]))
        have = {r["id"] for r in labels.values()}
        new = [r for r in ctx.db.all("SELECT * FROM engine_evidence WHERE company_id=%s AND task_id=%s AND superseded_at IS NULL "
                                     "ORDER BY retrieved_at, id", (co_id, ctx.task["id"])) if r["id"] not in have]
        labels.update({f"E{len(labels) + i}": r for i, r in enumerate(new, 1)})
        claim_lines = [f"{k} [{c.role}; {c.classification.value}; {c.basis.value}{'; contradicted' if c.contradicted else ''}] "
                       f"{c.text} | evidence: " + "; ".join(f"{r['label']} {r['relation']} \"{r['quote']}\"" for r in c.refs)
                       for k, c in claims.items()]
        payload = "\n".join(_company_lines(co, deps.today()) + [
            f"opportunity_id: {opp['id']}",
            f"Opportunity: {opp['title']} | process: {opp['process']} | constraint: {opp['constraint_text']} | "
            f"current state: {opp['current_state']} | desired state: {opp['desired_state']} | value hypothesis: "
            f"{opp['value_hypothesis']}",
            "Alternative explanations already noted: " + ("; ".join(opp["alternative_explanations"]) or "none"),
            "Existing solutions already noted: " + ("; ".join(opp["existing_solutions"]) or "none"),
            "Non-AI alternatives already noted: " + ("; ".join(opp["non_ai_alternatives"]) or "none"),
            "Claims:", *claim_lines,
            "New search results for this verification: " + (", ".join(k for k, r in labels.items() if r["id"] in {n["id"] for n in new})
                                                            or "none")])
        prompt = load_file_prompt(WORKER)
        res = engine_llm.structured(deps.llm, deps.budget, ctx.spend, worker=WORKER, instructions=prompt.text,
                                    sources=[_source(k, r, 1500) for k, r in labels.items()], payload=payload,
                                    output_model=VerifierOutput, tier=deps.cfg.verification.model_tier,
                                    max_tokens=deps.cfg.verification.max_tokens, prompt_version=prompt.version)
        out: VerifierOutput = res.output
        notes += retry_note(WORKER, res)
        if out.opportunity_id != str(opp["id"]):
            raise StopTask(TaskStatus.FAILED, TerminationReason.INVALID_MODEL_OUTPUT,
                           f"verifier echoed opportunity {out.opportunity_id!r}, expected {opp['id']}")
        checks: dict[str, ClaimCheck] = {}
        for c in out.claim_checks:
            if c.claim in claims and c.claim not in checks:
                checks[c.claim] = c.status
            elif c.claim not in claims:
                notes.append(f"check of unknown claim {c.claim} ignored")
        contradictions = _ground(out.contradictions, labels, "contradiction", notes)
        existing = _ground(out.existing_solution.evidence, labels, "existing solution", notes)
        d = decide(claims, checks, contradictions, (out.existing_solution.status, len(existing)), out.feasibility.status,
                   out.verdict)
        return record(ctx, deps, opp, out, d, claims, checks, contradictions, existing, queries, notes, res.model, res.prompt_version)

    return {"verify": verify}


def record(ctx: TaskContext, deps: VerificationDeps, opp: dict, out: VerifierOutput, d: Decision, claims: dict[str, ClaimInfo],
           checks: dict[str, ClaimCheck], contradictions: list[dict], existing: list[dict], queries: list[dict],
           notes: list[str], model: str | None, prompt_version: str | None) -> dict[str, Any]:
    oid = str(opp["id"])
    actor = "engine:verification"
    with ctx.db.tx() as c:
        vid = str(c.execute(
            "INSERT INTO engine_verifications(company_id, campaign_id, opportunity_id, task_id, verdict, model_verdict, reasons, "
            "claim_checks, contradictions, existing_solution, better_explanation, non_ai_alternative, feasibility, urgency, "
            "economics, queries, notes, model, prompt_version) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "RETURNING id",
            (ctx.task["company_id"], ctx.task["campaign_id"], oid, ctx.task["id"], d.verdict.value, out.verdict.value, J(d.reasons),
             J([{"claim_id": claims[k].id, "label": k, "status": v.value} for k, v in checks.items()]), J(contradictions),
             J({"status": out.existing_solution.status, "evidence": existing, "note": out.existing_solution.note}),
             J({"text": out.better_explanation}) if out.better_explanation else None, J(out.non_ai_alternative.to_json()),
             J(out.feasibility.to_json()), J(out.urgency.to_json()), J(out.economics.to_json()), J(queries), J(notes), model,
             prompt_version)).fetchone()["id"])
        for k, status in checks.items():
            c.execute("UPDATE engine_claims SET verification=%s, outreach_eligible = outreach_eligible AND %s WHERE id=%s",
                      (status.value, status not in BAD_CHECKS, claims[k].id))
        c.execute("UPDATE engine_opportunities SET verdict=%s, updated_at=now() WHERE id=%s", (d.verdict.value, oid))
        if d.verdict == Verdict.CONTRADICTED:
            transition_opportunity(c, oid, OpportunityState.REJECTED, actor=actor, reason=d.reason)
        elif d.verdict == Verdict.INSUFFICIENT_EVIDENCE:
            transition_opportunity(c, oid, OpportunityState.MONITOR, actor=actor, reason=d.reason)
        audit(c, actor, "engine:verified", "engine_opportunity", oid,
              {"verdict": d.verdict.value, "model_verdict": out.verdict.value, "reasons": d.reasons})
    result: dict[str, Any] = {"verification_id": vid, "opportunity": opp["title"], "verdict": d.verdict.value,
                              "model_verdict": out.verdict.value, "contradictions": len(contradictions),
                              "claims_downgraded": sum(1 for v in checks.values() if v in BAD_CHECKS)}
    proceed, result["reassessment"] = reassess(ctx, deps, oid, d.verdict, out.existing_solution.status, len(existing))
    if proceed and deps.on_verified:
        result["solution"] = deps.on_verified(str(ctx.task["campaign_id"]), str(ctx.task["company_id"]), proceed)
    return result


PROCEEDS = (Verdict.SUPPORTED, Verdict.VALIDATION_FIRST)


def reassess(ctx: TaskContext, deps: VerificationDeps, oid: str, verdict: Verdict, existing_status: str,
             existing_refs: int) -> tuple[str | None, dict[str, Any]]:
    """D-056. Returns (opportunity that goes on to solution engineering, or None; what was decided)."""
    cid, co_id = str(ctx.task["campaign_id"]), str(ctx.task["company_id"])
    rc = deps.cfg.verification.reassessment
    scope = ctx.task.get("scope") or {}
    summary = selection.candidates(ctx.db, cid, co_id)
    by_id = {c["opportunity_id"]: c for c in summary}
    current = by_id[oid]
    tid = str(ctx.task["id"])

    def done(selected: str | None, rationale: str, reasons: dict[str, str], extra: dict[str, Any],
             proceed: bool = True) -> tuple[str | None, dict]:
        """`selected` is the primary opportunity; it goes on to solution engineering unless `proceed` is False."""
        selection.record(ctx.db, campaign_id=cid, company_id=co_id, step="reassessment", selected=selected,
                         rationale=rationale, summary=summary, reasons=reasons, task_id=tid)
        return (selected if proceed else None), {"selected": selected, "rationale": rationale, **extra}

    if scope.get("replaces"):                               # the replacement's verification is in: compare the two
        original = by_id.get(scope["replaces"])
        if original is None or original["verdict"] is None:
            ok = verdict in PROCEEDS
            return done(oid if ok else None, "replacement verified; the original has no verdict to compare",
                        {oid: f"verdict {verdict.value}"}, {})
        win, lose = (current, original) if selection.stronger(current, original) else (original, current)
        go = win["opportunity_id"] if Verdict(win["verdict"]) in PROCEEDS else None
        rationale = (f"replacement {current['verdict']} with {current['evidence']['usable']} usable claims (score "
                     f"{current['score']}) against original {original['verdict']} with {original['evidence']['usable']} "
                     f"(score {original['score']}): {'the replacement' if win is current else 'the original'} is stronger"
                     + ("" if go else "; neither verdict allows solution engineering"))
        return done(go, rationale, {win["opportunity_id"]: "stronger after both verifications",
                                    lose["opportunity_id"]: "weaker after both verifications"}, {"compared": True})

    why = selection.weakened(verdict, existing_status, existing_refs)
    keep = oid if verdict in PROCEEDS else None
    if not why:
        return done(keep, "verification did not weaken the selected opportunity; it stays primary",
                    {oid: f"verdict {verdict.value}, no grounded existing solution"}, {})
    if not rc.enabled or rc.max_replacements < 1:
        return done(keep, f"weakened ({'; '.join(why)}); reassessment is switched off", {oid: "; ".join(why)}, {})
    alt, reasons = selection.pick_replacement(current, summary, rc.score_window)
    if alt is None:
        return done(keep, f"weakened ({'; '.join(why)}); no existing alternative is at least as well evidenced and within "
                    f"{rc.score_window} points", {oid: "; ".join(why), **reasons}, {})
    tid_new, created = enqueue(ctx.db, replacement_task(cid, co_id, alt["opportunity_id"], oid))
    reasons[alt["opportunity_id"]] = (f"replacement candidate: {alt['evidence']['usable']} usable claims against "
                                      f"{current['evidence']['usable']}, score {alt['score']} against {current['score']}; "
                                      "verified next, no playbook")
    reasons[oid] = f"weakened by verification ({'; '.join(why)}); kept as history and compared after the replacement"
    with ctx.db.tx() as c:
        audit(c, "engine:verification", "engine:reassessed", "engine_opportunity", oid,
              {"weakened": why, "replacement": alt["opportunity_id"], "task_id": tid_new, "queued": created})
    return done(alt["opportunity_id"], f"weakened ({'; '.join(why)}); a stronger existing opportunity is verified before "
                "anything goes to solution engineering", reasons, {"replacement_task": tid_new, "queued": created}, proceed=False)
