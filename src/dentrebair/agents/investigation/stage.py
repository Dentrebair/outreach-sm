"""Stage 2: business investigation and process reconstruction."""
from __future__ import annotations

from datetime import date

from dentrebair.agents.base import combine, evidence_pack, evidence_records, ref_validator, run_worker
from dentrebair.agents.investigation.research import collect_evidence, plan_queries, run_searches, select_sources
from dentrebair.agents.playbooks import choose_playbook, research_focus
from dentrebair.integrations.search.base import SearchResult
from dentrebair.orchestrator.budget import Budget
from dentrebair.policies.evidence import challenge_support
from dentrebair.schemas.campaign import CampaignParams
from dentrebair.schemas.common import TemporalStatus
from dentrebair.schemas.research import InvestigationReport, ProcessModel, ResearchPlan
from dentrebair.telemetry.tracing import span

REF_FIELDS = ["evidence_refs", "resolution_evidence_refs"]


def prospect_budget(rt, prospect: dict, params: CampaignParams) -> Budget:
    b = rt.policy.get("budgets.per_prospect")
    limits = {"search_queries": float(params.max_search_queries_per_prospect or b["search_queries"]), "sources": float(b["sources"]),
              "model_calls": float(b["model_calls"]), "tokens": float(b["tokens"]),
              "cost_usd": min(params.max_research_cost_per_prospect, rt.settings.max_research_cost_per_prospect),
              "enrichments": float(rt.policy.get("contacts.max_enrichments_per_company", 2)),
              "images": float(rt.policy.get("outreach.infographic.max_images_per_prospect", 4))}
    return Budget(db=rt.db, campaign_id=str(prospect["campaign_id"]), prospect_id=str(prospect["id"]), scope="prospect",
                  limits=limits, campaign_cost_limit=min(params.max_campaign_cost, rt.settings.max_campaign_cost),
                  duration_limit_s=float(b["duration_seconds"]))


def knowledge_hints(rt, industry: str | None, kinds: list[str]) -> str:
    rows = rt.repo.knowledge_for(industry, kinds)
    if not rows:
        return "(none)"
    return "\n".join(f"- [{r['kind']}] {r['title']}: {r['body'].get('summary', '')}" for r in rows)


def _baseline_queries(name: str, params: CampaignParams) -> list[str]:
    # Customer reviews are the main evidence for small businesses. Trustpilot is read from search snippets only.
    q = [f'"{name}" reviews complaints', f'site:trustpilot.com "{name}"', f'"{name}" hiring operations']
    if params.seasonal_event or params.target_opportunity:
        q.append(f'"{name}" {params.seasonal_event or params.target_opportunity}')
    return q


def _window(params: CampaignParams) -> str:
    if params.evidence_recency_days:
        return (f"{params.evidence_recency_days} days preferred, not required: older evidence of a problem with no sign it "
                "was fixed still counts (it is ranked lower)")
    return "no date preference (judge from the evidence itself whether the problem is still current)"


def _signals_text(prospect: dict) -> str:
    sig = prospect.get("growth_signals") or []
    return "\n".join(f"- {s.get('type')}: {s.get('summary')} ({s.get('source_url')})" for s in sig) or "(none)"


def investigate(rt, prospect: dict, params: CampaignParams, budget: Budget,
                use_playbooks: bool = True) -> tuple[InvestigationReport | None, list[ProcessModel], str]:
    """Returns (report, process models, reason). Report None means nothing worth reconstructing.

    With active playbooks, the selector picks one for this company here (recorded on the prospect) and orders the
    viable challenges by fit, so the processes reconstructed are the ones the playbook suits best.
    """
    tools = rt.tools.for_principal("investigation")
    pid = str(prospect["id"])
    hints = knowledge_hints(rt, params.industry, ["research_strategy", "source_type", "industry_process", "challenge"])
    focus = research_focus(rt.db, params.playbooks) if use_playbooks else ""
    focus_block = (f"\n\nWhat the operator's playbooks look for (search for evidence of these too; evidence rules still apply):\n{focus}"
                   if focus else "")

    name = prospect["company_name"]
    skip_terms = list(rt.policy.get("research.skip_query_terms") or [])
    baseline = _baseline_queries(name, params)
    with span("stage.investigation.plan", "CHAIN"):
        plan_payload = (f"Company: {prospect['company_name']} | website: {prospect.get('website')} | country: {prospect.get('country')}\n"
                        f"Industry: {params.industry} / {params.business_category}\nTarget opportunity: {params.target_opportunity} "
                        f"| seasonal event: {params.seasonal_event}\nEvidence recency: {_window(params)}\n"
                        f"Leads from discovery or the operator's import file (reasons to look and hypotheses to test, never evidence):\n"
                        f"{_signals_text(prospect)}\n\nValidated research hints (not evidence):\n{hints}{focus_block}\n\n"
                        f"Already searched (do not repeat or reword):\n" + "\n".join(f"- {q}" for q in baseline))
        plan = run_worker(rt, "research_planner", plan_payload, ResearchPlan, budget).output
        queries, dropped = plan_queries(baseline + plan.queries, name, skip_terms=skip_terms)
    searched, skipped = list(queries), list(dropped)
    max_sources = int(budget.limits.get("sources", 18))

    results = run_searches(tools, queries, budget, prospect.get("country"))
    signal_urls = [s.get("source_url") for s in (prospect.get("growth_signals") or []) if s.get("source_url")]
    results = [SearchResult(title="discovery signal", url=u) for u in signal_urls] + results
    chosen = select_sources(results, prospect.get("domain"), max_sources // 2 + 2, set())
    collect_evidence(rt, prospect=prospect, results=chosen, tools=tools, budget=budget)

    report = None
    iterations = int(rt.policy.get("budgets.per_prospect.followup_iterations", 2))
    for it in range(iterations + 1):
        records = evidence_records(rt.repo.list_evidence(pid))
        payload = (f"Today: {date.today().isoformat()}\nCompany: {prospect['company_name']} ({prospect.get('website')})\n"
                   f"Campaign focus: {params.industry}; {params.target_opportunity}; {params.seasonal_event}\n"
                   f"Evidence recency window: {_window(params)}\n\nEvidence pack:\n{evidence_pack(records)}\n\n"
                   f"Industry knowledge (hints only, never evidence for this company):\n{hints}{focus_block}\n\n"
                   f"Already searched (suggest only new angles):\n" + "\n".join(f"- {q}" for q in searched))
        with span("stage.investigation.synthesis", "CHAIN", iteration=it):
            report = run_worker(rt, "investigator", payload, InvestigationReport, budget,
                                semantic=ref_validator(set(records), REF_FIELDS)).output
        followups = [q for oq in report.open_questions if oq.decision_relevant for q in oq.suggested_queries]
        if it == iterations or not followups:
            break
        used = len(rt.repo.evidence_sources_for_prospect(pid))
        remaining = max_sources - used
        if remaining <= 0:
            break
        new, dropped = plan_queries(followups, name, already_run=searched, skip_terms=skip_terms)
        skipped += dropped
        if not new:
            break
        searched += new[:4]
        more = run_searches(tools, new[:4], budget, prospect.get("country"))
        exclude = rt.repo.evidence_sources_for_prospect(pid)
        collect_evidence(rt, prospect=prospect, results=select_sources(more, prospect.get("domain"), min(4, remaining), exclude),
                         tools=tools, budget=budget)

    rt.repo.save_artifact(pid, "research_queries", {"searched": searched,
                                                    "skipped": [q for q in dict.fromkeys(skipped) if q not in searched]})
    records = evidence_records(rt.repo.list_evidence(pid))
    viable = [c for c in report.challenges
              if c.is_operational and c.temporal_status in (TemporalStatus.CURRENT, TemporalStatus.UNKNOWN)
              and challenge_support(c.classification, c.evidence_refs, records)[0]]
    if use_playbooks:     # every researched company gets a playbook category, qualified or not
        _, viable = choose_playbook(rt, prospect, params.playbooks, report, viable, budget)
    if not viable:
        return report, [], "no current, evidence-backed operational challenge found"

    processes: list[ProcessModel] = []
    max_ch = int(rt.policy.get("research.max_challenges_to_reconstruct", 2))
    tech = "\n".join(f"- {t.name}: {t.function_covered} [{t.classification.value}] {t.evidence_refs}" for t in report.existing_technology) or "(none found)"
    for ch in viable[:max_ch]:
        payload = (f"Company: {prospect['company_name']}\nChallenge {ch.ref}: {ch.statement}\nAffected process: {ch.affected_process}\n"
                   f"Consequences claimed: {[c.text for c in ch.consequences]}\nExisting technology found:\n{tech}\n\n"
                   f"Evidence pack:\n{evidence_pack(records)}\n\nIndustry process knowledge (hints only):\n"
                   f"{knowledge_hints(rt, params.industry, ['industry_process', 'root_cause'])}")

        def _check(pm: ProcessModel, ref=ch.ref) -> list[str]:
            errs = [] if pm.challenge_ref == ref else [f"challenge_ref must be {ref}"]
            refs = [a.ref for a in pm.activities]
            if len(refs) != len(set(refs)):
                errs.append("activity refs must be unique")
            return errs

        with span("stage.investigation.process", "CHAIN", challenge_ref=ch.ref):
            pm = run_worker(rt, "process_reconstructor", payload, ProcessModel, budget,
                            semantic=combine(ref_validator(set(records), ["evidence_refs"]), _check)).output
        processes.append(pm)
    return report, processes, f"{len(viable)} viable challenge(s); {len(processes)} process model(s) reconstructed"
