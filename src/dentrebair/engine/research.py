"""Research and opportunities (D-041, D-042, D-047): the `research` task for a screened company.

1. Revalidate stale evidence (D-029): job postings, reviews and the homepage are collected again when past their
   freshness period; old rows are kept as history (AT-20). Fresh evidence from screening is reused as is (AT-12).
2. Plan (one small model call): choose 3-4 priority lenses from the archetypes and the evidence, and decide whether
   up to 2 searches are needed. When the evidence already covers the lenses, no search is made (AT-13).
3. Search: at most the research search ceiling and the company's remaining searches. A result is kept only if it
   ties to the company's domain, city, address or phone (AT-61), and each page is stored once (AT-63).
4. Analyse (one model call): claims, opportunities and graded gaps. Code checks quotes, sets each claim's basis and
   classification cap, drops ungrounded opportunities, scores and merges them (engine.opportunities).
5. Record everything in one transaction. With opportunities the company becomes `researched`; with none it goes to
   `monitor` with the closest weak signal and the reason ("nothing solid", AT-64).
"""
from __future__ import annotations

import datetime as dt
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable

from dentrebair.agents.llm import LLMGateway
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.engine import evidence as ev
from dentrebair.engine import llm as engine_llm
from dentrebair.engine.budget import EngineBudget
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.enums import CompanyReason, CompanyState, GapSeverity, Lens, Stage, TaskStatus, TerminationReason
from dentrebair.engine.capabilities import load_capabilities
from dentrebair.engine.identity import on_shared_host, search_name
from dentrebair.engine.intelligence import load_taxonomy
from dentrebair.engine.opportunities import (GroundedClaim, GroundedOpportunity, NothingSolid, ResearchOutput, ResearchPlan,
                                             ground_claims, ground_opportunities)
from dentrebair.engine.providers.base import Place, Provider, SearchPage, SearchRequest
from dentrebair.engine.registry import Registry
from dentrebair.engine.screening import ScreeningDeps, collect_homepage, collect_jobs, collect_linked, collect_reviews
from dentrebair.engine.states import audit, transition_company
from dentrebair.engine.tasks import Handler, StopTask, TaskContext, TaskSpec, enqueue
from dentrebair.engine.untrusted import UntrustedText, as_data
from dentrebair.persistence.db import J

PLAN_WORKER = "engine_research_plan"
WORKER = "engine_research"
REVALIDATE = {"jobs": ["job_posting"], "homepage": ["homepage"], "reviews": ["google_review", "trustpilot_review"]}


@dataclass
class ResearchDeps:
    llm: LLMGateway | None
    budget: EngineBudget
    cfg: EngineConfig
    registry: Registry
    collectors: ScreeningDeps                       # jobs, reviews and fetcher, reused to revalidate stale evidence
    search: list[Provider] = field(default_factory=list)
    today: Callable[[], dt.date] = dt.date.today
    on_researched: Callable[[str, str], dict] | None = None   # (campaign, company) -> playbook routing decision (Phase 3)


def research_task(campaign_id: str, company_id: str, retry: int = 0) -> TaskSpec:
    key = f"research:{campaign_id}:{company_id}" + (f":retry-{retry}" if retry else "")
    return TaskSpec(campaign_id=campaign_id, company_id=company_id, stage=Stage.RESEARCH, kind="research",
                    objective="Map the company to its priority lenses, record claims and find opportunities",
                    idempotency_key=key)


def queue_research(db, campaign_id: str, *, retry_failed: bool = False) -> dict[str, int]:
    """Queue research for the campaign's screened companies that have none yet. With `retry_failed`, a company whose
    latest research task failed gets a new task under a new key; the failed task stays as history."""
    rows = db.all("SELECT c.id FROM engine_campaign_companies cc JOIN engine_companies c ON c.id=cc.company_id "
                  "WHERE cc.campaign_id=%s AND c.state='screened'", (campaign_id,))
    queued = retried = 0
    for r in rows:
        co = str(r["id"])
        _, created = enqueue(db, research_task(campaign_id, co))
        queued += int(created)
        if created or not retry_failed:
            continue
        tasks = db.all("SELECT status FROM engine_research_tasks WHERE campaign_id=%s AND company_id=%s AND kind='research' "
                       "ORDER BY created_at DESC, id DESC", (campaign_id, co))
        if tasks and tasks[0]["status"] in (TaskStatus.FAILED.value, TaskStatus.DEAD_LETTER.value):
            retried += int(enqueue(db, research_task(campaign_id, co, retry=len(tasks)))[1])
    return {"screened": len(rows), "queued": queued, "retried": retried}


def suggested_lenses(archetypes: list[str], registry: Registry) -> list[Lens]:
    """CR-001 §5 mapping: lenses shared by more of the company's archetypes first. A starting point, not the choice."""
    counts: Counter[Lens] = Counter()
    order: list[Lens] = []
    for a in archetypes:
        for lens in registry.archetypes[a].lenses if a in registry.archetypes else []:
            counts[lens] += 1
            if lens not in order:
                order.append(lens)
    return sorted(order, key=lambda l: (-counts[l], order.index(l)))[:4]


def registry_sources(archetypes: list[str], registry: Registry) -> dict[str, str]:
    """R-labelled industry assumptions (D-030): context for hypotheses, never company facts."""
    out = {}
    for i, key in enumerate([a for a in archetypes if a in registry.archetypes], 1):
        a = registry.archetypes[key]
        out[f"R{i}"] = (f"Industry assumption about {a.label.lower()} businesses in general, not about this company. "
                        f"Typical workflows: {'; '.join(a.workflows)}. Constraints: {'; '.join(a.constraints)}. "
                        f"Economic drivers: {'; '.join(a.economic_drivers)}. Existing software: {'; '.join(a.existing_software)}. "
                        f"Non-AI alternatives: {'; '.join(a.non_ai_alternatives)}.")
    return out


# ---------------------------------------------------------------- steps
def revalidate(ctx: TaskContext, deps: ResearchDeps, co: dict) -> list[str]:
    rows = ev.current(ctx.db, str(co["id"]))
    stale = ev.stale_types(rows, deps.today())
    notes = []
    place = Place.parse_json(co["maps_record"]) if co["maps_record"] else None
    for name, types in REVALIDATE.items():
        if not stale & set(types):
            continue
        started = ctx.db.one("SELECT now() AS t")["t"]
        if name == "jobs":
            note, ok = collect_jobs(ctx, deps.collectors, co)
        elif name == "homepage":
            note, ok = collect_homepage(ctx, deps.collectors, co)
        else:
            notes_r, ok = collect_reviews(ctx, deps.collectors, co, place)
            note = "; ".join(notes_r)
        if ok:                                       # the new collection replaces the old one; old rows become history
            with ctx.db.tx() as c:
                n = c.execute("UPDATE engine_evidence SET superseded_at=now() WHERE company_id=%s AND source_type = ANY(%s) "
                              "AND superseded_at IS NULL AND retrieved_at < %s", (co["id"], types, started)).rowcount
            notes.append(f"revalidated {name}: {note}; {n} older rows kept as history")
        else:
            notes.append(f"could not revalidate {name} ({note}); stale rows are not used")
    if stale & {"maps_listing", "maps_review"}:
        notes.append("Maps record is past its freshness period; used as is (refreshing it is a sourcing cost)")
    return notes


def usable_rows(db, co: dict, cfg: EngineConfig, today: dt.date) -> list[dict]:
    """Current, fresh evidence (Maps rows are used even when old), capped per type, newest first."""
    rows = ev.current(db, str(co["id"]))
    keep: list[dict] = []
    per: Counter[str] = Counter()
    rows = sorted(rows, key=lambda r: (r["source_type"], -(r["published_at"] or dt.date.min).toordinal()))
    for r in rows:
        if r["fresh_until"] is not None and r["fresh_until"] < today and r["source_type"] not in ("maps_listing", "maps_review"):
            continue
        cap = cfg.research.max_sources.get(r["source_type"])
        if cap is not None and per[r["source_type"]] >= cap:
            continue
        per[r["source_type"]] += 1
        keep.append(r)
    return keep


def _source(label: str, row: dict, chars: int | None = None) -> UntrustedText:
    when = row["published_at"].isoformat() if row["published_at"] else "undated"
    text = row["excerpt"] if chars is None else row["excerpt"][:chars]
    return as_data(label, row["url"], f"{label} | {row['source_type']} | {row['publisher'] or 'unknown publisher'} | {when}\n{text}")


def _company_lines(co: dict, today: dt.date) -> list[str]:
    return [f"Company: {co['name']}",
            f"Location: {co['city'] or 'unknown city'}, {co['country'] or 'unknown country'}",
            f"Website domain: {co['canonical_domain'] or 'none'}",
            f"Maps categories: {', '.join(co['categories'] or []) or 'none'}",
            f"Industry (inferred from Maps categories, an assumption): {co['industry'] or 'unknown'}",
            f"Today's date: {today.isoformat()}"] + ([co["operator_note"]] if co.get("operator_note") else [])


def with_note(db, co: dict, campaign_id: str) -> dict:
    """D-068, D-074: the company with the operator's pain points for the model payloads, each labelled as evidence
    (its page is a source) or as a lead, never a fact."""
    from dentrebair.engine.uploads import note_line, pain_points
    return {**co, "operator_note": note_line(pain_points(db, campaign_id, str(co["id"])))}


def industry_priorities_line(registry: Registry, industry: str | None) -> str:
    """D-054: the industry's priority modules, labelled as an assumption that company evidence overrides."""
    pri = registry.priorities(industry)
    tax = load_taxonomy()
    named = [f"{m} {tax.module(m).name}" for m in pri.modules() if tax.module(m)]
    return ("Industry research priorities (an assumption about the industry, never a company fact; look here first, "
            "but company evidence overrides them and other modules may apply): " + ("; ".join(named) or "none"))


def retry_note(worker: str, res) -> list[str]:
    """Validation retries are paid for (D-025); record why they happened."""
    if res.attempts <= 1:
        return []
    return [f"{worker}: {res.attempts} model attempts; first error: {(res.validation_errors or ['unknown'])[0][:200]}"]


def plan(ctx: TaskContext, deps: ResearchDeps, co: dict, rows: list[dict], allowance: int) -> tuple[ResearchPlan, list[str]]:
    labels = {f"E{i}": r for i, r in enumerate(rows, 1)}
    suggested = suggested_lenses(list(co["archetypes"] or []), deps.registry)
    payload = "\n".join(_company_lines(co, deps.today()) + [
        f"Lenses suggested by the company's archetypes (a starting point): {', '.join(l.value for l in suggested) or 'none'}",
        f"Searches you may request: {allowance}",
        "Sources: " + "; ".join(f"{k} {r['source_type']} {r['published_at'] or 'undated'}" for k, r in labels.items())])
    prompt = load_file_prompt(PLAN_WORKER)
    res = engine_llm.structured(deps.llm, deps.budget, ctx.spend, worker=PLAN_WORKER, instructions=prompt.text,
                                sources=[_source(k, r, 500) for k, r in labels.items()], payload=payload,
                                output_model=ResearchPlan, tier=deps.cfg.research.model_tier,
                                max_tokens=deps.cfg.research.plan_max_tokens, prompt_version=prompt.version)
    return res.output, retry_note(PLAN_WORKER, res)


def company_query(co: dict, query: str) -> str:
    """Every query names the company (quoted) unless it already names it or its domain."""
    name, domain = search_name(co["name"]), co["canonical_domain"]
    named = name.lower() in query.lower() or (domain and domain in query.lower())
    return (query if named else f'"{name}" {query}')[:160]


def grounded_search(ctx: TaskContext, providers: list[Provider], co: dict, query: str, *, site_only: bool, module: str,
                    max_results: int) -> dict:
    """One search. Only results tied to this company are stored (AT-61), each page once (AT-63)."""
    domain = co["canonical_domain"]
    site = [domain] if site_only and domain and not on_shared_host(domain) else []
    res = ctx.call(module, "search", SearchRequest(query=query, include_domains=site, max_results=max_results), SearchPage, providers)
    entry: dict[str, Any] = {"query": query, "site_only": bool(site)}
    if not res.ok:
        return {**entry, "results": None, "error": "provider unavailable"}
    kept = [h for h in res.value.hits if h.url.startswith(("http://", "https://")) and (h.title or h.snippet)
            and ev.grounded_hit(url=h.url, text=f"{h.title} {h.snippet}", company=co)]
    items = [ev.EvidenceIn(source_type="search_result", url=h.url, publisher=None, title=h.title or None,
                           published_at=h.published_at, retrieval_status="snippet",
                           excerpt=f"{h.title}\n{h.snippet}".strip(), is_mock=res.value.is_mock) for h in kept]
    with ctx.db.tx() as c:
        new = ev.store(c, str(co["id"]), str(ctx.task["id"]), items)
    return {**entry, "results": len(res.value.hits), "tied_to_company": len(kept), "new_evidence": new}


def run_searches(ctx: TaskContext, deps: ResearchDeps, co: dict, p: ResearchPlan, allowance: int) -> tuple[list[dict], list[str]]:
    log: list[dict] = list(ctx.partial.get("searches") or [])
    notes: list[str] = []
    if p.evidence_sufficient or not p.queries:
        return log, [f"no search: {p.reason}" if p.reason else "no search needed"]
    if not deps.search:
        return log, ["no search provider configured; research used existing evidence only"]
    done = {entry["query"] for entry in log}
    for q in p.queries[:allowance]:
        query = company_query(co, q.query)
        if query in done:
            continue
        entry = {"lens": q.lens.value, "question": q.question,
                 **grounded_search(ctx, deps.search, co, query, site_only=q.site_only, module="research",
                                   max_results=deps.cfg.research.results_per_query)}
        if entry.get("error"):
            notes.append(f"search unavailable: {query}")
        log.append(entry)
        ctx.save_partial(searches=log)
    if len(p.queries) > allowance:
        notes.append(f"{len(p.queries) - allowance} planned search(es) skipped: the company has {allowance} research search(es) left")
    return log, notes


def analyse(ctx: TaskContext, deps: ResearchDeps, co: dict, rows: list[dict], lenses: list[Lens],
            notes: list[str]) -> tuple[ResearchOutput, dict[str, dict], dict[str, str], str, str, list[str]]:
    labels = {f"E{i}": r for i, r in enumerate(rows, 1)}
    registry = registry_sources(list(co["archetypes"] or []), deps.registry)
    sources = [_source(k, r) for k, r in labels.items()]
    sources += [as_data(k, f"registry:{k}", f"{k} | industry assumption\n{text}") for k, text in registry.items()]
    payload = "\n".join(_company_lines(co, deps.today()) + [
        f"Priority lenses: {', '.join(l.value for l in lenses)}",
        industry_priorities_line(deps.registry, co["industry"]),
        "Company sources: " + "; ".join(f"{k} {r['source_type']} {r['published_at'] or 'undated'}" for k, r in labels.items()),
        "Industry assumption sources: " + (", ".join(registry) or "none"),
        "Collection notes: " + ("; ".join(notes) if notes else "none")])
    prompt = load_file_prompt(WORKER)
    instructions = f"{prompt.text}\n\n{load_taxonomy().describe()}"      # D-054: one source of truth, intelligence.yaml
    res = engine_llm.structured(deps.llm, deps.budget, ctx.spend, worker=WORKER, instructions=instructions, sources=sources,
                                payload=payload, output_model=ResearchOutput, tier=deps.cfg.research.model_tier,
                                max_tokens=deps.cfg.research.max_tokens, prompt_version=prompt.version)
    return res.output, labels, registry, res.model, res.prompt_version, retry_note(WORKER, res)


def record(ctx: TaskContext, deps: ResearchDeps, co: dict, *, lenses: list[Lens], queries: list[dict],
           claims: dict[str, GroundedClaim], opps: list[GroundedOpportunity], nothing: NothingSolid | None, notes: list[str],
           model: str | None, prompt_version: str | None) -> dict[str, Any]:
    cid = str(co["id"])
    today = deps.today()
    with ctx.db.tx() as c:
        state = c.execute("SELECT state FROM engine_companies WHERE id=%s FOR UPDATE", (cid,)).fetchone()["state"]
        if state != CompanyState.SCREENED:
            return {"skipped": f"company became {state} while researching"}
        version = c.execute("SELECT COALESCE(MAX(version),0)+1 AS v FROM engine_company_research WHERE company_id=%s",
                            (cid,)).fetchone()["v"]
        rid = str(c.execute(
            "INSERT INTO engine_company_research(company_id, campaign_id, task_id, version, priority_lenses, queries, opportunities, "
            "nothing_solid, notes, model, prompt_version) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (cid, ctx.task["campaign_id"], ctx.task["id"], version, J([l.value for l in lenses]), J(queries), len(opps),
             J(nothing) if nothing else None, J(notes), model, prompt_version)).fetchone()["id"])
        ids: dict[str, str] = {}
        for k, cl in claims.items():
            ids[k] = str(c.execute(
                "INSERT INTO engine_claims(company_id, research_id, text, lens, classification, basis, contradicted, outreach_eligible) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (cid, rid, cl.text, cl.lens.value, cl.classification.value, cl.basis.value, cl.contradicted,
                 cl.outreach_eligible)).fetchone()["id"])
            for r in cl.refs:
                if r.evidence_id:
                    c.execute("INSERT INTO engine_claim_evidence(claim_id, evidence_id, relation, quote) VALUES (%s,%s,%s,%s) "
                              "ON CONFLICT DO NOTHING", (ids[k], r.evidence_id, r.relation, r.quote))
        for o in opps:
            out = o.out
            oid = str(c.execute(
                "INSERT INTO engine_opportunities(company_id, campaign_id, research_id, title, category, process, constraint_text, "
                "current_state, desired_state, gap, awareness, value_hypothesis, alternative_explanations, existing_solutions, "
                "non_ai_alternatives, archetypes, dimensions, score, coverage, enrichment_eligible, merged_from, recommended_playbook, "
                "outcomes, discovery, mappings, intervention) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (cid, ctx.task["campaign_id"], rid, out.title, out.category.value, out.process, out.constraint, out.current_state,
                 out.desired_state, out.gap, out.awareness, out.value_hypothesis, J(out.alternative_explanations),
                 J(out.existing_solutions), J(out.non_ai_alternatives), J(o.archetypes),
                 J({n: {**d, "claims": [ids[k] for k in d["claims"]]} for n, d in o.dimensions.items()}), o.score, o.coverage,
                 o.eligible, J(o.merged_from), out.recommended_playbook, J(o.outcomes),
                 J([{**d, "claims": [ids[k] for k in d["claims"]]} for d in o.discovery]),
                 J([{**m, "claims": [ids[k] for k in m["claims"]]} for m in o.mappings]),
                 J(o.intervention) if o.intervention else None)).fetchone()["id"])
            for role, keys in (("current_state", o.current_claims), ("supporting", o.supporting_claims)):
                for k in keys:
                    c.execute("INSERT INTO engine_opportunity_claims(opportunity_id, claim_id, role) VALUES (%s,%s,%s) "
                              "ON CONFLICT DO NOTHING", (oid, ids[k], role))
            for g in o.gaps:
                private = g.severity == GapSeverity.PRIVATE       # only the company can tell us (AT-28)
                c.execute("INSERT INTO engine_intelligence_gaps(opportunity_id, item, severity, reason, kind, query, status) "
                          "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                          (oid, g.item, g.severity.value, g.reason, g.kind, None if private else g.query,
                           "validation_required" if private else "open"))
        actor = f"engine:{ctx.task['lease_owner']}"
        if opps:
            transition_company(c, cid, CompanyState.RESEARCHED, actor=actor)
        else:
            transition_company(c, cid, CompanyState.MONITOR, actor=actor, reason=CompanyReason.INSUFFICIENT_EVIDENCE,
                               review_on=today + dt.timedelta(days=deps.cfg.screening.monitor_review_days))
        audit(c, "engine:research", "engine:researched", "engine_company", cid,
              {"version": version, "claims": len(claims), "opportunities": len(opps), "nothing_solid": nothing is not None})
    return {"version": version, "claims": len(claims), "opportunities": len(opps),
            "eligible": sum(1 for o in opps if o.eligible), "nothing_solid": nothing.to_json() if nothing else None}


# ---------------------------------------------------------------- handler
def make_handlers(deps: ResearchDeps) -> dict[str, Handler]:
    def research(ctx: TaskContext) -> dict[str, Any]:
        co = ctx.db.one("SELECT * FROM engine_companies WHERE id=%s", (ctx.task["company_id"],))
        co = with_note(ctx.db, co, str(ctx.task["campaign_id"]))
        if co["state"] != CompanyState.SCREENED:
            return {"skipped": f"company is {co['state']}, not screened"}
        if ctx.db.one("SELECT 1 AS x FROM engine_company_research WHERE task_id=%s", (ctx.task["id"],)):
            return {"skipped": "this task already recorded its research"}
        if deps.llm is None:
            raise StopTask(TaskStatus.FAILED, TerminationReason.PROVIDER_UNAVAILABLE, "no model gateway configured")
        today = deps.today()
        notes = list(ctx.partial.get("notes") or [])
        if "revalidated" not in ctx.partial:
            notes += revalidate(ctx, deps, co)
            notes += collect_linked(ctx, deps.collectors, co)   # D-074: pain points of a company screened in another list
            ctx.save_partial(revalidated=True, notes=notes)
        allowance = min(deps.budget.search_allowance(str(ctx.task["campaign_id"]), str(co["id"]), Stage.RESEARCH),
                        deps.cfg.research.max_queries)
        if "plan" in ctx.partial:
            p = ResearchPlan.parse_json(ctx.partial["plan"])
        elif allowance < 1:                     # D-074: no web search for this campaign, so no search plan is paid for
            lenses = suggested_lenses(list(co["archetypes"] or []), deps.registry)[:4] or list(Lens)[:4]
            p = ResearchPlan(priority_lenses=lenses, evidence_sufficient=True,
                             reason="web search is off; research works from your sheet and the homepage")
            ctx.save_partial(plan=p.to_json(), notes=notes)
        else:
            p, plan_notes = plan(ctx, deps, co, usable_rows(ctx.db, co, deps.cfg, today), allowance)
            notes += plan_notes
            ctx.save_partial(plan=p.to_json(), notes=notes)
        queries, search_notes = run_searches(ctx, deps, co, p, allowance)
        notes += search_notes
        rows = usable_rows(ctx.db, co, deps.cfg, today)
        out, labels, registry, model, version, analysis_notes = analyse(ctx, deps, co, rows, p.priority_lenses, notes)
        notes += analysis_notes
        claims, claim_notes = ground_claims(out.claims, sources=labels, registry=registry, company_domain=co["canonical_domain"])
        opps, opp_notes = ground_opportunities(out, claims, archetypes=set(deps.registry.archetypes), cfg=deps.cfg.research,
                                               priors=set(deps.registry.priorities(co["industry"]).modules()),
                                               case_studies=bool(load_capabilities().case_studies))
        notes += claim_notes + opp_notes
        nothing = None
        if not opps:
            nothing = out.nothing_solid or NothingSolid(
                closest_signal="none recorded",
                reason="every proposed opportunity lacked company evidence" if out.opportunities else "no opportunity was proposed")
        result = record(ctx, deps, co, lenses=p.priority_lenses, queries=queries, claims=claims, opps=opps, nothing=nothing,
                        notes=notes, model=model, prompt_version=version)
        if opps and deps.on_researched and "skipped" not in result:
            result["playbook"] = deps.on_researched(str(ctx.task["campaign_id"]), str(co["id"]))
        return result

    return {"research": research}
