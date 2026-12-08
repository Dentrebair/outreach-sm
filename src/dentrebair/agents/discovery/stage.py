"""Stage 1: company discovery and identity verification."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from dentrebair.agents.base import run_worker
from dentrebair.agents.investigation.stage import knowledge_hints
from dentrebair.agents.investigation.research import plan_queries
from dentrebair.agents.llm import WorkerFailed
from dentrebair.integrations.search.base import SearchQuery
from dentrebair.integrations.search.fetch import registrable_domain
from dentrebair.orchestrator.budget import Budget, BudgetExceeded
from dentrebair.orchestrator.state import S, transition
from dentrebair.policies.evidence import excerpt_in_source
from dentrebair.policies.injection import screen, wrap_untrusted
from dentrebair.schemas.campaign import CampaignParams
from dentrebair.schemas.research import CandidateList, IdentityCheck, SearchQueryPlan
from dentrebair.telemetry.tracing import correlation, span

AGGREGATOR_DOMAINS = ("linkedin.com", "facebook.com", "instagram.com", "x.com", "twitter.com", "youtube.com", "wikipedia.org",
                      "justdial.com", "indiamart.com", "glassdoor.com", "indeed.com", "naukri.com", "crunchbase.com", "zaubacorp.com",
                      "tofler.in", "google.com", "trustpilot.com", "reddit.com", "quora.com", "medium.com", "yelp.com")


def discovery_budget(rt, campaign: dict, params: CampaignParams) -> Budget:
    d = rt.policy.get("budgets.discovery")
    return Budget(db=rt.db, campaign_id=str(campaign["id"]), prospect_id=None, scope="discovery",
                  limits={"search_queries": float(d["search_queries"]), "model_calls": float(d["model_calls"]),
                          "sources": float(params.prospect_count * 2 + 10)},
                  campaign_cost_limit=min(params.max_campaign_cost, rt.settings.max_campaign_cost))


def _country(params: CampaignParams) -> str | None:
    for g in params.geography:
        if len(g) == 2 and g.isalpha():
            return g.upper()
    return None


def discover(rt, campaign: dict, actor: str = "system", search: bool = True) -> dict:
    """Find new companies (if `search`) and verify the identity of every NEW prospect, discovered or imported."""
    params = CampaignParams(**campaign["params"])
    cid = str(campaign["id"])
    budget = discovery_budget(rt, campaign, params)
    tools = rt.tools.for_principal("discovery")
    stats = {"queries": 0, "results": 0, "candidates": 0, "new_prospects": 0, "duplicates": 0, "verified": 0, "rejected": 0}

    active = [p for p in rt.repo.list_prospects(cid) if p["state"] not in (S.REJECTED_DISCOVERY.value, S.DUPLICATE.value)]
    needed = params.prospect_count - len(active)
    with correlation(campaign_id=cid, stage="discovery"), span("stage.discovery", "AGENT", needed=needed):
        if search and needed > 0:
            payload = (f"Campaign parameters: {params.model_dump_json(exclude={'sending_mode', 'daily_send_limit'})}\n"
                       f"Companies still needed: {needed}\n\nValidated research hints (not evidence):\n"
                       f"{knowledge_hints(rt, params.industry, ['research_strategy', 'source_type'])}")
            plan = run_worker(rt, "discovery_query_planner", payload, SearchQueryPlan, budget).output
            queries, skipped = plan_queries(plan.queries, "", skip_terms=list(rt.policy.get("research.skip_query_terms") or []),
                                            similarity=1.0)   # places and industries differ by one word: only exact rewordings are repeats
            stats["skipped_queries"] = len(skipped)
            country = _country(params)

            def _search(q: str):
                try:
                    return tools.invoke("web.search", SearchQuery(query=q, count=10, country=country), budget).results
                except BudgetExceeded:
                    return []
                except Exception:
                    return []

            workers = int(rt.policy.get("budgets.parallel_discovery_workers", 4))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                batches = list(ex.map(_search, queries))
            stats["queries"] = len(queries)
            seen, results = set(), []
            for b in batches:
                for r in b:
                    if r.url not in seen:
                        seen.add(r.url)
                        results.append(r)
            stats["results"] = len(results)

            for i in range(0, len(results), 25):
                if needed <= 0:
                    break
                chunk = results[i:i + 25]
                urls = {r.url for r in chunk}
                block = "\n".join(wrap_untrusted(f"R{j}", r.url, screen(f"{r.title}\n{r.snippet}\n(age: {r.page_age})").text)
                                  for j, r in enumerate(chunk, 1))

                def _check(cl: CandidateList, urls=urls) -> list[str]:
                    return [f"{c.name}: signal URL {s.source_url} is not one of the provided results"
                            for c in cl.candidates for s in c.signals if s.source_url not in urls]
                try:
                    cands = run_worker(rt, "discovery_candidate_extractor",
                                       f"Campaign: {params.industry} / {params.business_category} / {params.geography} / "
                                       f"{params.company_size} / {params.target_opportunity} {params.seasonal_event}\n\nSearch results:\n{block}",
                                       CandidateList, budget, semantic=_check).output.candidates
                except (WorkerFailed, BudgetExceeded):
                    break
                stats["candidates"] += len(cands)
                for cand in cands:
                    if needed <= 0:
                        break
                    website = cand.website
                    if website and any(registrable_domain(website).endswith(d) for d in AGGREGATOR_DOMAINS):
                        website = None
                    if not website:
                        continue   # no first-party website: identity cannot be verified
                    company_id, _ = rt.repo.upsert_company(name=cand.name, website=website, linkedin_url=cand.linkedin_url,
                                                           country=cand.country or _country(params),
                                                           geography=", ".join(params.geography), industry=params.industry)
                    elsewhere = rt.repo.company_investigated_elsewhere(
                        company_id, cid, int(rt.policy.get("research.reinvestigate_after_days", 365)))
                    pid, created = rt.repo.add_prospect(cid, company_id, S.NEW.value, [s.model_dump(mode="json") for s in cand.signals])
                    if not created:
                        stats["duplicates"] += 1
                        continue
                    stats["new_prospects"] += 1
                    if elsewhere:
                        transition(rt.db, pid, S.DUPLICATE, reason=f"investigated in campaign {elsewhere['campaign_id']} within recency window",
                                   actor=actor)
                        stats["duplicates"] += 1
                        continue
                    needed -= 1

        # identity verification of every NEW prospect (discovered or imported), bounded parallel
        new = rt.repo.list_prospects(cid, [S.NEW.value])
        workers = int(rt.policy.get("budgets.parallel_discovery_workers", 4))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            outcomes = list(ex.map(lambda p: _verify_identity(rt, p, params, budget, actor), new))
        stats["verified"] = sum(1 for o in outcomes if o == S.VERIFIED)
        stats["rejected"] = sum(1 for o in outcomes if o == S.REJECTED_DISCOVERY)
    return stats


def _verify_identity(rt, prospect: dict, params: CampaignParams, budget: Budget, actor: str) -> S | None:
    pid = str(prospect["id"])
    with correlation(prospect_id=pid, campaign_id=str(prospect["campaign_id"]), stage="discovery.identity"):
        if not prospect.get("website"):
            transition(rt.db, pid, S.REJECTED_DISCOVERY, reason="no first-party website to verify identity", actor=actor)
            return S.REJECTED_DISCOVERY
        tools = rt.tools.for_principal("discovery")
        try:
            page = tools.invoke("web.fetch", {"url": prospect["website"]}, budget)
        except BudgetExceeded:
            return None
        if page.status not in ("OK", "FIXTURE") or not page.text.strip():
            transition(rt.db, pid, S.REJECTED_DISCOVERY, reason=f"website not retrievable ({page.status}: {page.error})", actor=actor)
            return S.REJECTED_DISCOVERY
        screened = screen(page.text[:12000])
        rt.repo.upsert_source(url=page.final_url or page.url, title=page.title, source_type="company_site", published_at=page.published_at,
                              content_text=screened.text, fetch_status=page.status, injection_flags=screened.flags)
        payload = (f"Candidate: {prospect['company_name']} | website {prospect['website']}\n"
                   f"Campaign: industry {params.industry} / {params.business_category}; geography {params.geography}; "
                   f"size {params.company_size or 'any'}; maturity {params.business_maturity or 'any'}\n\n"
                   + wrap_untrusted("S1", page.final_url or page.url, screened.text))
        try:
            check = run_worker(rt, "discovery_identity_verifier", payload, IdentityCheck, budget).output
        except (WorkerFailed, BudgetExceeded) as exc:
            transition(rt.db, pid, S.FAILED, reason=f"identity verification failed: {exc}"[:500], actor=actor)
            return S.FAILED
        verified_excerpts = [e for e in check.supporting_excerpts if excerpt_in_source(e, screened.text, min_chars=15)]
        reasons = []
        if not check.is_company_website:
            reasons.append("not the company's own website")
        if not check.matches_candidate:
            reasons.append("site does not match the candidate company")
        if not check.industry_relevant:
            reasons.append("not relevant to campaign industry")
        if check.geography_match is False:
            reasons.append("outside campaign geography")
        if check.size_plausible is False:
            reasons.append("company size outside campaign range")
        if not check.commercially_active:
            reasons.append("no sign of active commercial operation")
        if not verified_excerpts:
            reasons.append("no supporting excerpt found verbatim on the site")
        identity = check.model_dump(mode="json") | {"verified_excerpts": verified_excerpts, "source_url": page.final_url or page.url}
        rt.repo.set_company_identity(str(prospect["company_id"]), not reasons, identity, check.country)
        if reasons:
            transition(rt.db, pid, S.REJECTED_DISCOVERY, reason="; ".join(reasons), actor=actor)
            return S.REJECTED_DISCOVERY
        transition(rt.db, pid, S.VERIFIED, reason="identity, relevance and commercial activity verified", actor=actor)
        return S.VERIFIED
