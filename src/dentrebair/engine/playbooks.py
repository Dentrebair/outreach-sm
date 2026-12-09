"""Optional playbook (Phase 3: CR-001 §9, D-041, D-042, D-048, D-049).

Routing is code, never the model (AT-27). After research, and when the operator marks an exception:
  1. Candidate opportunities, in this order (D-048):
       a. enrichment-eligible (score >= threshold), best score first;
       b. operator exceptions below the threshold;
       c. the best below-threshold opportunity with a critical public gap, tried automatically; it is marked as an
          engine exception and needs human review before any outreach.
  2. Its gaps are filtered, cheapest test first: severity critical or material (AT-24), not private (AT-28), still
     open, a kind the routing table maps to a playbook, no fresh completed run of that playbook (AT-30), and the
     budget allows it without touching the verification and buyer reserve (AT-24, AT-54).
  3. Surviving gaps are grouped by playbook; groups are ranked by (most severe gap, more critical gaps, more material
     gaps, lower estimated cost, fixed playbook order) and the first group of the first candidate wins (AT-23).
  4. At most `max_activations` per company per campaign; a further request is refused (AT-26).

The `playbook` task: PB-01, PB-02, PB-06 and PB-11 may search (at most `max_searches`, grounded like research); the
others are analysis templates with zero searches (AT-25, D-054). PB-03 also receives the diagnostic patterns mapped on
the opportunity (D-054); a deadline (PB-06) or purchasing window (PB-11) is resolved only with an official or company
source. One model call returns findings tied to the task's gaps. Code
rejects mismatched IDs (AT-29), queues findings about anything else as unrelated signals (AT-29), grounds every
finding like a research claim, and decides which gaps are resolved. Cost and duration come from the application.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Literal

import yaml
from pydantic import Field

from dentrebair.agents.llm import LLMGateway, WorkerFailed
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.engine import llm as engine_llm
from dentrebair.engine.base import StrictModel
from dentrebair.engine.budget import BudgetRefused, EngineBudget
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.enums import (Classification, GapKind, GapSeverity, PlaybookId, Stage, TaskStatus,
                                     TerminationReason)
from dentrebair.engine.identity import canonical_domain
from dentrebair.engine.intelligence import load_taxonomy
from dentrebair.engine.opportunities import ClaimOut, GroundedClaim, ground_claims
from dentrebair.engine.providers.base import Provider
from dentrebair.engine.registry import Registry
from dentrebair.engine.scoring import weighted
from dentrebair.engine.research import (_company_lines, _source, company_query, grounded_search, registry_sources,
                                        retry_note, usable_rows)
from dentrebair.engine.states import audit
from dentrebair.engine.tasks import Handler, StopTask, TaskContext, TaskSpec
from dentrebair.engine.untrusted import as_data
from dentrebair.persistence.db import Database, J

WORKER = "engine_playbook"
PATH = Path(__file__).with_name("playbooks.yaml")
SEVERITY_RANK = {GapSeverity.CRITICAL: 0, GapSeverity.MATERIAL: 1}


# ---------------------------------------------------------------- versioned guidance (AT-60)
class PlaybookDef(StrictModel):
    version: str = Field(pattern=r"^\d+\.\d+\.\d+$")
    name: str
    question: str
    guidance: str = Field(min_length=50)


@lru_cache(maxsize=1)
def load_playbooks() -> dict[PlaybookId, PlaybookDef]:
    raw = yaml.safe_load(PATH.read_text(encoding="utf-8"))
    out = {PlaybookId(k): PlaybookDef.parse_json(v) for k, v in raw.items()}
    if set(out) != set(PlaybookId):
        raise ValueError(f"{PATH.name} must define every playbook exactly once")
    return out


def prompt_sha(prompt_text: str, pb: PlaybookDef, extra: str = "") -> str:
    """Hash of everything the run was told: prompt, playbook guidance and (PB-03) the mapped patterns."""
    tail = f"\n---\n{extra}" if extra else ""
    return hashlib.sha256(f"{prompt_text}\n---\n{pb.version}\n{pb.guidance}{tail}".encode()).hexdigest()


def pattern_block(opp: dict) -> str:
    """D-054: the diagnostic patterns mapped on the opportunity, for a PB-03 run. Empty when none are mapped."""
    tax = load_taxonomy()
    lines = []
    for m in opp.get("mappings") or []:
        mod = tax.patterns.get(m["module"])
        if mod:
            basis = "supported by recorded claims" if m["basis"] == "evidence" else "industry prior, not a company fact"
            lines.append(f"- {m['module']} {mod.name}: {mod.investigation} ({basis})")
    return ("DIAGNOSTIC PATTERNS mapped on this opportunity (test each against the sources):\n" + "\n".join(lines)) if lines else ""


# ---------------------------------------------------------------- model-facing schema
class Finding(ClaimOut):
    gaps: list[str] = Field(default_factory=list, max_length=6)
    confidence: Literal["low", "medium", "high"]
    reasoning: str = Field(max_length=600)


class Signal(StrictModel):
    text: str = Field(min_length=3, max_length=300)
    source: str | None = Field(default=None, pattern=r"^E\d+$")


class PlaybookOutput(StrictModel):
    playbook_id: str = Field(max_length=10)          # echoed; checked by code, so not an enum here
    opportunity_id: str = Field(max_length=64)
    research_question: str = Field(max_length=400)
    findings: list[Finding] = Field(default_factory=list, max_length=12)
    alternative_explanations: list[str] = Field(default_factory=list, max_length=5)
    assumptions: list[str] = Field(default_factory=list, max_length=8)
    resolved_gaps: list[str] = Field(default_factory=list, max_length=11)
    remaining_gaps: list[str] = Field(default_factory=list, max_length=11)
    needs_private_info: bool
    private_info: str | None = Field(default=None, max_length=300)
    recommended_next_actions: list[str] = Field(default_factory=list, max_length=5)
    unrelated_signals: list[Signal] = Field(default_factory=list, max_length=5)
    unresolved_reason: str | None = Field(default=None, max_length=300)   # "official_source_silent: note" (D-056)
    rescore: list[str] = Field(default_factory=list, max_length=4)       # "urgency: 3 | C2 | rationale" (D-056)


# ---------------------------------------------------------------- effectiveness (D-056)
UNRESOLVED = ("not_public", "official_source_silent", "wrong_playbook", "question_mismatch", "insufficient_findings",
              "needs_private_info")


def parse_unresolved(text: str | None, notes: list[str]) -> tuple[str, str]:
    """'official_source_silent: the decree page gives no date' -> (category, note). Unknown -> ('unstated', text)."""
    raw = (text or "").strip()
    head, _, note = raw.partition(":")
    category = head.strip().lower()
    if category in UNRESOLVED:
        return category, note.strip()[:300]
    if raw:
        notes.append(f"unresolved reason {raw[:60]!r}: not a known category, recorded as unstated")
    return "unstated", raw[:300]


def apply_rescore(lines: list[str], dims: dict[str, dict], claim_ids: dict[str, str], notes: list[str]
                  ) -> tuple[dict[str, dict], list[dict]]:
    """Dimensions the playbook's findings change. Raising a score (or giving one where it was unknown) needs a grounded,
    company-evidenced finding of this run; lowering it or making it unknown is always allowed (conservative)."""
    from dentrebair.engine.opportunities import _DIMENSION, _NULL
    from dentrebair.engine.config import OPPORTUNITY_DIMENSIONS
    new = {k: dict(v) for k, v in dims.items()}
    changes: list[dict] = []
    for raw in lines:
        m = _DIMENSION.match(raw or "")
        name = m.group(1) if m else None
        if name not in OPPORTUNITY_DIMENSIONS or any(c["dimension"] == name for c in changes):
            notes.append(f"rescore {raw[:40]!r}: not a dimension or listed twice, ignored")
            continue
        value = (m.group(2) or "").strip().lower()
        score = int(value) if value.isdigit() and int(value) <= 10 else None
        if score is None and value not in _NULL:
            notes.append(f"rescore {name}: {value!r} is not 0-10, ignored")
            continue
        cited = [claim_ids[k] for k in re.findall(r"\bC\d+\b", m.group(3) or "") if k in claim_ids]
        before = (dims.get(name) or {}).get("score")
        raising = score is not None and (before is None or score > before)
        if raising and not cited:
            notes.append(f"rescore {name}: raising it needs a grounded finding of this run, ignored")
            continue
        if score == before:
            continue
        rationale = (m.group(4) or "").strip()[:600]
        new[name] = {"score": score, "rationale": rationale, "claims": cited}
        changes.append({"dimension": name, "before": before, "after": score, "claims": cited, "rationale": rationale})
    return new, changes


# ---------------------------------------------------------------- routing
@dataclass
class Group:
    playbook: PlaybookId
    gaps: list[dict]
    mode: Literal["search", "template"]
    estimate: Decimal

    def key(self, order: list[PlaybookId]) -> tuple:
        sev = [GapSeverity(g["severity"]) for g in self.gaps]
        return (min(SEVERITY_RANK[s] for s in sev), -sev.count(GapSeverity.CRITICAL), -sev.count(GapSeverity.MATERIAL),
                self.estimate, order.index(self.playbook))


def playbook_task(campaign_id: str, company_id: str, opportunity_id: str, g: Group, version: str, tier: str,
                  selection_reason: str | None = None) -> TaskSpec:
    return TaskSpec(campaign_id=campaign_id, company_id=company_id, stage=Stage.PLAYBOOK, kind="playbook",
                    objective=f"{g.playbook}: close {len(g.gaps)} gap(s) on one opportunity",
                    idempotency_key=f"playbook:{campaign_id}:{opportunity_id}:{g.playbook}:{version}",
                    scope={"opportunity_id": opportunity_id, "playbook_id": g.playbook.value, "playbook_version": version,
                           "gap_ids": [str(x["id"]) for x in g.gaps], "mode": g.mode, "tier": tier,
                           **({"selection_reason": selection_reason} if selection_reason else {})})


def fresh_run(db: Database, opportunity_id: str, playbook: PlaybookId, version: str, fresh_days: int) -> dict | None:
    return db.one("SELECT * FROM engine_playbook_runs WHERE opportunity_id=%s AND playbook_id=%s AND playbook_version=%s "
                  "AND status='completed' AND created_at > now() - make_interval(days => %s) ORDER BY created_at DESC LIMIT 1",
                  (opportunity_id, playbook.value, version, fresh_days))


def activations(conn, campaign_id: str, company_id: str) -> int:
    return conn.execute("SELECT count(*) AS n FROM engine_research_tasks WHERE campaign_id=%s AND company_id=%s "
                        "AND stage='playbook' AND status <> 'cancelled'", (campaign_id, company_id)).fetchone()["n"]


def candidate_groups(db: Database, budget: EngineBudget, cfg: EngineConfig, campaign_id: str, company_id: str,
                     opp: dict, gaps: list[dict], notes: list[str]) -> list[Group]:
    pc = cfg.playbooks
    books = load_playbooks()
    headroom = budget.company_headroom(campaign_id, company_id, Stage.PLAYBOOK)
    searches = budget.search_allowance(campaign_id, company_id, Stage.PLAYBOOK)
    groups: dict[PlaybookId, Group] = {}
    for g in gaps:
        sev = GapSeverity(g["severity"])
        if sev not in SEVERITY_RANK or g["status"] != "open" or g["kind"] is None:
            continue
        pb = pc.routing.get(GapKind(g["kind"]))
        if pb is None:
            continue
        if pb not in groups:
            mode = pc.mode(pb)
            groups[pb] = Group(pb, [], mode, pc.estimated_usd[mode])
        groups[pb].gaps.append(g)
    kept = []
    for pb, grp in groups.items():
        prior = fresh_run(db, str(opp["id"]), pb, books[pb].version, pc.fresh_days)
        if prior:
            notes.append(f"{opp['title']}: {pb} skipped, fresh run {prior['id']} reused")
        elif headroom < grp.estimate:
            notes.append(f"{opp['title']}: {pb} skipped, ${headroom} left before the reserve, needs about ${grp.estimate}")
        elif grp.mode == "search" and searches < 1:
            notes.append(f"{opp['title']}: {pb} skipped, no playbook searches left")
        else:
            kept.append(grp)
    return sorted(kept, key=lambda x: x.key(pc.order))


def route(db: Database, budget: EngineBudget, cfg: EngineConfig, campaign_id: str, company_id: str, *,
          actor: str = "engine:router") -> dict[str, Any]:
    """Choose at most one playbook for one company and queue it. Returns the decision, which is also audited."""
    pc = cfg.playbooks
    notes: list[str] = []
    decision: dict[str, Any] = {"activated": None, "notes": notes}
    with db.tx() as c:
        used = activations(c, campaign_id, company_id)
    if used >= pc.max_activations:
        decision["refused"] = f"pilot limit: {used} playbook activation(s) already used for this company (max {pc.max_activations})"
        return _audit(db, actor, company_id, decision)
    opps = db.all("SELECT * FROM engine_opportunities WHERE campaign_id=%s AND company_id=%s AND state='candidate' "
                  "ORDER BY score DESC NULLS LAST, created_at, id", (campaign_id, company_id))
    gaps_by: dict[str, list[dict]] = {}
    for g in db.all("SELECT * FROM engine_intelligence_gaps WHERE opportunity_id = ANY(%s) ORDER BY seq",
                    ([o["id"] for o in opps],)):
        gaps_by.setdefault(str(g["opportunity_id"]), []).append(g)

    def critical_public(o: dict) -> bool:
        return any(g["severity"] == GapSeverity.CRITICAL and g["status"] == "open" and g["kind"]
                   and GapKind(g["kind"]) in pc.routing for g in gaps_by.get(str(o["id"]), []))

    tiers: list[tuple[str, list[dict]]] = [
        ("eligible", [o for o in opps if o["enrichment_eligible"]]),
        ("operator_exception", [o for o in opps if not o["enrichment_eligible"] and o["exception_by"] == "operator"])]
    auto: list[dict] = []
    if pc.auto_exception:
        auto = [o for o in opps if not o["enrichment_eligible"] and o["exception_by"] != "operator" and critical_public(o)]
        tiers.append(("auto_exception", auto[:1]))
    reasons: dict[str, str] = {}
    for tier, candidates in tiers:
        for o in candidates:
            groups = candidate_groups(db, budget, cfg, campaign_id, company_id, o, gaps_by.get(str(o["id"]), []), notes)
            if not groups:
                reasons[str(o["id"])] = f"{tier}: no critical or material public gap a playbook can test within budget"
                continue
            why = _selection_reason(o, opps, tier, groups[0])
            reasons[str(o["id"])] = why
            result = _activate(db, cfg, campaign_id, company_id, o, groups[0], tier, decision, actor, why)
            _record_routing(db, campaign_id, company_id, o, opps, tiers, auto, reasons, why)
            return result
    decision["reason"] = ("no routable critical or material public gap within budget" if opps else "no open opportunity")
    if opps:
        _record_routing(db, campaign_id, company_id, None, opps, tiers, auto, reasons, decision["reason"])
    return _audit(db, actor, company_id, decision)


TIER_TEXT = {"eligible": "enrichment-eligible opportunity", "operator_exception": "operator exception",
             "auto_exception": "opportunity below the enrichment threshold with a critical public gap"}


def _selection_reason(o: dict, opps: list[dict], tier: str, grp: Group) -> str:
    others = [x for x in opps if x["id"] != o["id"] and x["score"] is not None]
    margin = ""
    if others and o["score"] is not None:
        nxt = max(others, key=lambda x: x["score"])
        margin = f"; next best scores {nxt['score']} (margin {o['score'] - nxt['score']} points)"
    gap = next((g["item"] for g in grp.gaps if g["severity"] == GapSeverity.CRITICAL), grp.gaps[0]["item"])
    return (f"{tier}: highest-scoring {TIER_TEXT[tier]} ({o['score']}) with a gap {grp.playbook.value} can test "
            f"({gap}){margin}. Score only; a playbook earns verification, not outreach")


def _record_routing(db: Database, campaign_id: str, company_id: str, chosen: dict | None, opps: list[dict],
                    tiers: list[tuple[str, list[dict]]], auto: list[dict], reasons: dict[str, str], rationale: str) -> None:
    from dentrebair.engine import selection
    for o in opps:
        oid = str(o["id"])
        if oid in reasons:
            continue
        tier = next((name for name, cands in tiers if any(c["id"] == o["id"] for c in cands)), None)
        if tier and chosen is not None:
            reasons[oid] = f"{tier}: ranked below the selected opportunity (score {o['score']} against {chosen['score']})"
        elif any(c["id"] == o["id"] for c in auto):
            reasons[oid] = "an automatic exception goes only to the best-scoring opportunity with a critical public gap"
        else:
            reasons[oid] = ("not eligible for a playbook: below the enrichment threshold, no operator exception and no "
                            "open critical gap a playbook routes")
    selection.record(db, campaign_id=campaign_id, company_id=company_id, step="playbook_routing",
                     selected=str(chosen["id"]) if chosen else None, rationale=rationale,
                     summary=selection.candidates(db, campaign_id, company_id), reasons=reasons)


def _activate(db: Database, cfg: EngineConfig, campaign_id: str, company_id: str, opp: dict, grp: Group, tier: str,
              decision: dict, actor: str, why: str | None = None) -> dict[str, Any]:
    version = load_playbooks()[grp.playbook].version
    spec = playbook_task(campaign_id, company_id, str(opp["id"]), grp, version, tier, why)
    with db.tx() as c:
        c.execute("SELECT 1 FROM engine_companies WHERE id=%s FOR UPDATE", (company_id,))   # one router at a time per company
        if activations(c, campaign_id, company_id) >= cfg.playbooks.max_activations:
            decision["refused"] = "pilot limit reached while routing"
            return _audit(db, actor, company_id, decision)
        if tier == "auto_exception":
            worst = next(g for g in grp.gaps if g["severity"] == GapSeverity.CRITICAL) if any(
                g["severity"] == GapSeverity.CRITICAL for g in grp.gaps) else grp.gaps[0]
            c.execute("UPDATE engine_opportunities SET exception_by='engine', exception_reason=%s, updated_at=now() WHERE id=%s",
                      (f"best opportunity below the enrichment threshold with a critical public gap ({worst['item']}); "
                       "needs human review before any outreach", opp["id"]))
        row = c.execute("INSERT INTO engine_research_tasks(campaign_id, company_id, stage, kind, objective, scope, limits, "
                        "idempotency_key, max_attempts) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT (idempotency_key) DO NOTHING RETURNING id",
                        (spec.campaign_id, spec.company_id, spec.stage.value, spec.kind, spec.objective, J(spec.scope),
                         J({"max_searches": cfg.playbooks.max_searches if grp.mode == "search" else 0}),
                         spec.idempotency_key, cfg.task_attempts)).fetchone()
    decision["activated"] = {"opportunity_id": str(opp["id"]), "opportunity": opp["title"], "playbook": grp.playbook.value,
                             "version": version, "mode": grp.mode, "tier": tier, "gaps": [g["item"] for g in grp.gaps],
                             "task_id": str(row["id"]) if row else None, "queued": row is not None}
    return _audit(db, actor, company_id, decision)


def _audit(db: Database, actor: str, company_id: str, decision: dict) -> dict:
    with db.tx() as c:
        audit(c, actor, "engine:playbook_routed", "engine_company", company_id, decision)
    return decision


def mark_exception(db: Database, budget: EngineBudget, cfg: EngineConfig, opportunity_id: str, reason: str, *,
                   actor: str) -> dict[str, Any]:
    """D-048 (b): the operator lets a below-threshold opportunity be enriched, then routing runs for its company."""
    if not reason.strip():
        raise ValueError("an exception needs a reason")
    with db.tx() as c:
        o = c.execute("UPDATE engine_opportunities SET exception_by='operator', exception_reason=%s, updated_at=now() "
                      "WHERE id=%s AND state='candidate' RETURNING company_id, campaign_id", (reason.strip(), opportunity_id)).fetchone()
        if o is None:
            raise ValueError("no candidate opportunity with that ID")
        audit(c, actor, "engine:opportunity_exception", "engine_opportunity", opportunity_id, {"reason": reason.strip()})
    return route(db, budget, cfg, str(o["campaign_id"]), str(o["company_id"]), actor=actor)


# ---------------------------------------------------------------- the task
@dataclass
class PlaybookDeps:
    llm: LLMGateway | None
    budget: EngineBudget
    cfg: EngineConfig
    registry: Registry
    search: list[Provider] = field(default_factory=list)
    today: Callable[[], dt.date] = dt.date.today
    on_finished: Callable[[str, str], dict] | None = None    # (campaign, company): queue verification (Phase 4)


def official_source(url: str) -> bool:
    """A government, regulator or EU page (D-049 heuristic for PB-06 deadlines)."""
    d = canonical_domain(url) or ""
    labels = d.split(".")
    return d.endswith((".gov", ".mil")) or d == "europa.eu" or d.endswith(".europa.eu") or d == "u.ae" or \
        any(l in {"gov", "gob", "gouv", "govt", "go"} for l in labels[:-1])


def _searches(ctx: TaskContext, deps: PlaybookDeps, co: dict, gaps: list[dict]) -> tuple[list[dict], list[str]]:
    log: list[dict] = list(ctx.partial.get("searches") or [])
    allowance = min(int(ctx.task["limits"].get("max_searches", 0)),
                    deps.budget.search_allowance(str(ctx.task["campaign_id"]), str(co["id"]), Stage.PLAYBOOK))
    queries = list(dict.fromkeys(company_query(co, g["query"]) for g in gaps if g["query"]))
    if not queries:
        return log, ["no public query was proposed for these gaps; existing evidence analysed"]
    if not deps.search:
        return log, ["no search provider configured; existing evidence analysed"]
    done = {e["query"] for e in log}
    notes = []
    for q in queries[:allowance]:
        if q in done:
            continue
        entry = grounded_search(ctx, deps.search, co, q, site_only=False, module="playbook",
                                max_results=deps.cfg.playbooks.results_per_query)
        if entry.get("error"):
            notes.append(f"search unavailable: {q}")
        log.append(entry)
        ctx.save_partial(searches=log)
    if len(queries) > allowance:
        notes.append(f"{len(queries) - allowance} query(ies) skipped: {allowance} playbook search(es) allowed")
    return log, notes


def _rows(ctx: TaskContext, deps: PlaybookDeps, co: dict) -> list[dict]:
    """Usable evidence plus everything this task found, so new search results are never capped away."""
    rows = usable_rows(ctx.db, co, deps.cfg, deps.today())
    have = {r["id"] for r in rows}
    rows += [r for r in ctx.db.all("SELECT * FROM engine_evidence WHERE company_id=%s AND task_id=%s AND superseded_at IS NULL "
                                   "ORDER BY retrieved_at, id", (co["id"], ctx.task["id"])) if r["id"] not in have]
    return rows


def _record_run(c, ctx: TaskContext, *, opp_id: str, pb: PlaybookId, version: str, sha: str, mode: str, question: str,
                gap_ids: list[str], queries: list[dict], status: str, outcome: str | None, model: str | None,
                notes: list[str], started: float, **extra: Any) -> str:
    cost = c.execute("SELECT cost_usd FROM engine_research_tasks WHERE id=%s", (ctx.task["id"],)).fetchone()["cost_usd"]
    cols = {"company_id": ctx.task["company_id"], "campaign_id": ctx.task["campaign_id"], "opportunity_id": opp_id,
            "task_id": ctx.task["id"], "playbook_id": pb.value, "playbook_version": version, "prompt_sha256": sha, "mode": mode,
            "research_question": question, "gap_ids": J(gap_ids), "queries": J(queries), "status": status, "outcome": outcome,
            "notes": J(notes), "cost_usd": cost, "duration_ms": int((time.monotonic() - started) * 1000), "model": model,
            **{k: J(v) for k, v in extra.items()}}
    return str(c.execute(f"INSERT INTO engine_playbook_runs({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) "
                         "RETURNING id", tuple(cols.values())).fetchone()["id"])


def make_handlers(deps: PlaybookDeps) -> dict[str, Handler]:
    def playbook(ctx: TaskContext) -> dict[str, Any]:
        """Whatever the run's outcome (completed, reused, needs private information, rejected, out of budget or a failed
        model call), verification of the company's opportunity follows. Errors that will be retried do not queue it."""
        try:
            result = run(ctx)
        except (StopTask, BudgetRefused, WorkerFailed):
            _finished(ctx)
            raise
        result["verification"] = _finished(ctx)
        return result

    def _finished(ctx: TaskContext) -> dict | None:
        if deps.on_finished is None:
            return None
        return deps.on_finished(str(ctx.task["campaign_id"]), str(ctx.task["company_id"]))

    def run(ctx: TaskContext) -> dict[str, Any]:
        started = time.monotonic()
        scope = ctx.task["scope"]
        pb, version = PlaybookId(scope["playbook_id"]), scope["playbook_version"]
        opp_id = scope["opportunity_id"]
        book = load_playbooks()[pb]
        if book.version != version:
            raise StopTask(TaskStatus.FAILED, TerminationReason.NO_PROGRESS,
                           f"{pb} is now version {book.version}; this task was queued for {version}")
        if ctx.db.one("SELECT 1 AS x FROM engine_playbook_runs WHERE task_id=%s", (ctx.task["id"],)):
            return {"skipped": "this task already recorded its run"}
        prior = fresh_run(ctx.db, opp_id, pb, version, deps.cfg.playbooks.fresh_days)
        if prior:                                                                       # AT-30
            return {"reused": str(prior["id"]), "outcome": prior["outcome"]}
        opp = ctx.db.one("SELECT * FROM engine_opportunities WHERE id=%s", (opp_id,))
        gaps = ctx.db.all("SELECT * FROM engine_intelligence_gaps WHERE id = ANY(%s) AND status='open' ORDER BY seq",
                          (scope["gap_ids"],))
        if not gaps:
            raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, "every targeted gap is already closed")
        if deps.llm is None:
            raise StopTask(TaskStatus.FAILED, TerminationReason.PROVIDER_UNAVAILABLE, "no model gateway configured")
        co = ctx.db.one("SELECT * FROM engine_companies WHERE id=%s", (ctx.task["company_id"],))
        notes: list[str] = []
        queries: list[dict] = []
        if scope["mode"] == "search":
            queries, search_notes = _searches(ctx, deps, co, gaps)
            notes += search_notes
        rows = _rows(ctx, deps, co)
        labels = {f"E{i}": r for i, r in enumerate(rows, 1)}
        registry = registry_sources(list(co["archetypes"] or []), deps.registry)
        gap_labels = {f"G{i}": g for i, g in enumerate(gaps, 1)}
        known = ctx.db.all("SELECT cl.text, cl.classification, cl.basis FROM engine_opportunity_claims oc JOIN engine_claims cl "
                           "ON cl.id=oc.claim_id WHERE oc.opportunity_id=%s ORDER BY cl.created_at, cl.id", (opp_id,))
        prompt = load_file_prompt(WORKER)
        patterns = pattern_block(opp) if pb == PlaybookId.PB03 else ""
        sha = prompt_sha(prompt.text, book, patterns)
        instructions = (f"{prompt.text}\n\nPLAYBOOK {pb.value} {book.name} (version {book.version})\n"
                        f"Question: {book.question}\n{book.guidance}" + (f"\n{patterns}" if patterns else ""))
        payload = "\n".join(_company_lines(co, deps.today()) + [
            f"playbook_id: {pb.value}", f"opportunity_id: {opp_id}",
            f"Opportunity: {opp['title']} | process: {opp['process']} | constraint: {opp['constraint_text']} | "
            f"current state: {opp['current_state']} | desired state: {opp['desired_state']} | gap: {opp['gap']}",
            "Recorded claims (context, not citable): " + ("; ".join(
                f"K{i} [{k['classification']}, {k['basis']}] {k['text']}" for i, k in enumerate(known, 1)) or "none"),
            "Gaps to address: " + "; ".join(f"{k} [{g['severity']}, {g['kind']}] {g['item']}: {g['reason']}"
                                            for k, g in gap_labels.items()),
            ("Searches made for this task: " + str(len(queries))) if scope["mode"] == "search"
            else "Analysis template: no searches; use the sources given",
            "Company sources: " + "; ".join(f"{k} {r['source_type']} {r['published_at'] or 'undated'}" for k, r in labels.items()),
            "Industry assumption sources: " + (", ".join(registry) or "none")])
        sources = [_source(k, r) for k, r in labels.items()]
        sources += [as_data(k, f"registry:{k}", f"{k} | industry assumption\n{text}") for k, text in registry.items()]
        res = engine_llm.structured(deps.llm, deps.budget, ctx.spend, worker=WORKER, instructions=instructions, sources=sources,
                                    payload=payload, output_model=PlaybookOutput, tier=deps.cfg.playbooks.model_tier,
                                    max_tokens=deps.cfg.playbooks.max_tokens, prompt_version=prompt.version)
        out: PlaybookOutput = res.output
        notes += retry_note(WORKER, res)
        common = dict(opp_id=opp_id, pb=pb, version=version, sha=sha, mode=scope["mode"], gap_ids=[str(g["id"]) for g in gaps],
                      queries=queries, model=res.model, started=started)

        if out.playbook_id != pb.value or out.opportunity_id != opp_id:                # AT-29: mismatched IDs
            notes.append(f"rejected: output echoed playbook {out.playbook_id!r} and opportunity {out.opportunity_id!r}")
            with ctx.db.tx() as c:
                run_id = _record_run(c, ctx, question=book.question, status="rejected", outcome=None, notes=notes, **common)
                audit(c, "engine:playbook", "engine:playbook_rejected", "engine_playbook_run", run_id, {"reason": "mismatched ids"})
            ctx.save_partial(run_id=run_id)
            raise StopTask(TaskStatus.FAILED, TerminationReason.INVALID_MODEL_OUTPUT, notes[-1])

        on_task, unrelated = [], []
        for f in out.findings:                                                           # AT-29: drift
            known_gaps = [x for x in f.gaps if x in gap_labels]
            if not known_gaps:
                unrelated.append(Signal(text=f.text[:300], source=next((r.source for r in f.evidence if r.source in labels), None)))
                notes.append(f"{f.key}: addresses none of this task's gaps, queued as an unrelated signal")
                continue
            if len(known_gaps) < len(f.gaps):
                notes.append(f"{f.key}: unknown gap labels dropped")
            on_task.append(f.model_copy(update={"gaps": known_gaps}))
        unrelated += out.unrelated_signals
        grounded, claim_notes = ground_claims(on_task, sources=labels, registry=registry, company_domain=co["canonical_domain"])
        notes += claim_notes
        by_key = {f.key: f for f in on_task}

        def settles(label: str) -> bool:
            gap = gap_labels[label]
            for k, cl in grounded.items():
                if label not in by_key[k].gaps or not cl.company_evidenced or cl.classification == Classification.HYPOTHESIS:
                    continue
                if gap["kind"] in (GapKind.DEADLINE, GapKind.PURCHASING_WINDOW) and not any(
                        r.relation == "supports" and r.evidence_id and (official_source(labels[r.label]["url"])
                                                                        or cl.basis.value == "company_statement")
                        for r in cl.refs):
                    continue                        # PB-06/PB-11: a deadline or purchasing window needs an official or company source
                return True
            return False

        resolved = [x for x in dict.fromkeys(out.resolved_gaps) if x in gap_labels and settles(x)]
        for x in out.resolved_gaps:
            if x in gap_labels and x not in resolved:
                notes.append(f"{x}: claimed resolved, but no grounded finding settles it; left open")
        private = out.needs_private_info and not resolved
        outcome = ("needs_private_info" if private else "resolved" if len(resolved) == len(gap_labels)
                   else "partially_resolved" if resolved else "unresolved")
        with ctx.db.tx() as c:
            run_id = _record_run(c, ctx, question=out.research_question or book.question,
                                 status="needs_private_info" if private else "completed", outcome=outcome, notes=notes,
                                 findings=[], resolved_gaps=[str(gap_labels[x]["id"]) for x in resolved],
                                 remaining_gaps=[str(g["id"]) for k, g in gap_labels.items() if k not in resolved],
                                 alternative_explanations=out.alternative_explanations, assumptions=out.assumptions,
                                 next_actions=out.recommended_next_actions, **common)
            detail = _store_findings(c, ctx, run_id, opp_id, grounded, by_key, gap_labels)
            evidenced = {k: d["claim_id"] for k, d in zip(grounded, detail)
                         if grounded[k].company_evidenced and grounded[k].classification != Classification.HYPOTHESIS}
            dims, rescored = apply_rescore(out.rescore, opp["dimensions"] or {}, evidenced, notes)
            score_after = opp["score"]
            if rescored:
                score_after, coverage = weighted(dims, deps.cfg.research.weights)
                c.execute("UPDATE engine_opportunities SET dimensions=%s, score=%s, coverage=%s, updated_at=now() WHERE id=%s",
                          (J(dims), score_after, coverage, opp_id))
            if outcome == "resolved":
                why, why_note = None, None
            elif private:
                why, why_note = "needs_private_info", (out.private_info or "")[:300]
            else:
                why, why_note = parse_unresolved(out.unresolved_reason, notes)
            c.execute("UPDATE engine_playbook_runs SET findings=%s, selection_reason=%s, unresolved_reason=%s, unresolved_note=%s, "
                      "score_before=%s, score_after=%s, rescored=%s, notes=%s WHERE id=%s",
                      (J(detail), scope.get("selection_reason"), why, why_note, opp["score"], score_after, J(rescored),
                       J(notes), run_id))
            for x in resolved:
                c.execute("UPDATE engine_intelligence_gaps SET status='resolved', resolved_by=%s WHERE id=%s",
                          (run_id, gap_labels[x]["id"]))
            if private:
                c.execute("UPDATE engine_intelligence_gaps SET status='validation_required' WHERE id = ANY(%s)",
                          ([g["id"] for g in gaps],))
            for s in unrelated:
                c.execute("INSERT INTO engine_unrelated_signals(company_id, playbook_run_id, signal, evidence_id) VALUES (%s,%s,%s,%s)",
                          (co["id"], run_id, s.text, labels[s.source]["id"] if s.source in labels else None))
            audit(c, "engine:playbook", "engine:playbook_run", "engine_playbook_run", run_id,
                  {"playbook": pb.value, "version": version, "outcome": outcome, "findings": len(grounded),
                   "unrelated": len(unrelated)})
        result = {"run_id": run_id, "playbook": pb.value, "outcome": outcome, "findings": len(grounded),
                  "resolved": len(resolved), "unrelated_signals": len(unrelated), "searches": len(queries),
                  "unresolved_reason": why, "score_before": str(opp["score"]) if opp["score"] is not None else None,
                  "score_after": str(score_after) if score_after is not None else None}
        if private:
            ctx.save_partial(**result)
            raise StopTask(TaskStatus.NEEDS_PRIVATE_INFO, TerminationReason.NEEDS_PRIVATE_INFO,
                           out.private_info or "only the company can answer these gaps")
        return result

    return {"playbook": playbook}


def _store_findings(c, ctx: TaskContext, run_id: str, opp_id: str, grounded: dict[str, GroundedClaim],
                    by_key: dict[str, Finding], gap_labels: dict[str, dict]) -> list[dict]:
    detail = []
    for k, cl in grounded.items():
        claim_id = str(c.execute(
            "INSERT INTO engine_claims(company_id, playbook_run_id, text, lens, classification, basis, contradicted, outreach_eligible) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (ctx.task["company_id"], run_id, cl.text, cl.lens.value, cl.classification.value, cl.basis.value, cl.contradicted,
             cl.outreach_eligible)).fetchone()["id"])
        for r in cl.refs:
            if r.evidence_id:
                c.execute("INSERT INTO engine_claim_evidence(claim_id, evidence_id, relation, quote) VALUES (%s,%s,%s,%s) "
                          "ON CONFLICT DO NOTHING", (claim_id, r.evidence_id, r.relation, r.quote))
        c.execute("INSERT INTO engine_opportunity_claims(opportunity_id, claim_id, role) VALUES (%s,%s,'playbook') "
                  "ON CONFLICT DO NOTHING", (opp_id, claim_id))
        f = by_key[k]
        detail.append({"claim_id": claim_id, "gaps": [str(gap_labels[x]["id"]) for x in f.gaps], "confidence": f.confidence,
                       "reasoning": f.reasoning})
    return detail
