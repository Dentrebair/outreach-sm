"""Stage 4: decision-maker intelligence and contact enrichment (only for QUALIFIED opportunities).

People come from the company's own team/about pages and from web-search results, including
LinkedIn profiles and posts as indexed by the search provider (see indexed_profiles.py).
"""
from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import urljoin

from dentrebair.agents.base import run_worker
from dentrebair.agents.contacts.indexed_profiles import (activity_from_results, has_recent_relevant_post, is_profile_url, post_query,
                                                         profile_queries)
from dentrebair.agents.investigation.research import run_searches
from dentrebair.execution.suppression import is_suppressed
from dentrebair.integrations.enrichment.adapter import EnrichmentBatch, EnrichmentRequest, is_role_account
from dentrebair.integrations.reachhunt.client import linkedin_handle
from dentrebair.integrations.search.base import SearchQuery
from dentrebair.integrations.search.fetch import registrable_domain
from dentrebair.orchestrator.budget import Budget, BudgetExceeded
from dentrebair.persistence.db import J
from dentrebair.policies.evidence import excerpt_in_source
from dentrebair.policies.injection import screen, wrap_untrusted
from dentrebair.schemas.outreach import ContactList, Seniority
from dentrebair.telemetry.tracing import span

TEAM_PATHS = ("/about", "/about-us", "/team", "/our-team", "/leadership", "/company")
RANK = {Seniority.FUNCTIONAL_DECISION_MAKER: 0, Seniority.FOUNDER_CEO: 1, Seniority.ONE_LEVEL_BELOW: 2, Seniority.OPERATIONAL_CHAMPION: 3}


def research_contacts(rt, prospect: dict, opportunity: dict, budget: Budget) -> tuple[int, int, int, str]:
    """Returns (contacts found, eligible emails, emails awaiting enrichment, reason)."""
    tools = rt.tools.for_principal("contacts")
    name = prospect["company_name"]
    process = rt.repo.get_artifact(str(opportunity["process_artifact_id"]))["payload"]
    departments = sorted({a.get("department", "") for a in process.get("activities", []) if a.get("department")})[:3]

    provided = rt.db.all("SELECT * FROM contacts WHERE company_id=%s AND origin='operator_import'", (prospect["company_id"],))
    if provided:
        # The operator supplied the people: use them instead of searching (their emails still need verification).
        provided.sort(key=lambda r: RANK.get(Seniority(r["seniority"]), 9) if r.get("seniority") else 9)
        activity_cap = int(rt.policy.get("contacts.max_activity_lookups", 2))
        stored = []
        for i, r in enumerate(provided[: int(rt.policy.get("contacts.max_contacts_per_company", 4))]):
            li = r["linkedin_url"] if r["linkedin_url"] and is_profile_url(r["linkedin_url"]) else None
            if li:
                activity = _indexed_activity(rt, tools, budget, r["full_name"], name, opportunity["challenge"], [],
                                             lookup=i < activity_cap, handle=linkedin_handle(li))
                rt.db.run("UPDATE contacts SET activity=%s, updated_at=now() WHERE id=%s", (J(activity), r["id"]))
            stored.append((str(r["id"]), SimpleNamespace(full_name=r["full_name"]), li))
        return _finish(rt, tools, budget, stored, prospect.get("domain"), name, "from the import file")

    queries = [f'"{name}" founder OR CEO OR "managing director"', f'"{name}" leadership team']
    queries += profile_queries(name, departments)
    results = run_searches(tools, queries, budget, prospect.get("country"))

    pages: list[tuple[str, str]] = []   # (url, text) of company-owned pages
    if prospect.get("website"):
        for path in TEAM_PATHS[:4]:
            try:
                f = tools.invoke("web.fetch", {"url": urljoin(prospect["website"], path)}, budget)
            except BudgetExceeded:
                break
            if f.status in ("OK", "FIXTURE") and f.text.strip():
                pages.append((f.final_url or f.url, screen(f.text[:12000]).text))
                break

    corpus: dict[str, str] = {r.url: screen(f"{r.title}\n{r.snippet}").text for r in results}
    corpus.update({u: t for u, t in pages})
    if not corpus:
        return 0, 0, 0, "no contact sources found"

    blocks = "\n".join(wrap_untrusted(f"S{i}", u, t) for i, (u, t) in enumerate(corpus.items(), 1))
    payload = (f"Company: {name} ({prospect.get('website')})\nBusiness challenge: {opportunity['challenge']}\n"
               f"Departments involved: {departments}\nRoles in the process: {process.get('roles', [])}\n\nSources:\n{blocks}")

    urls = set(corpus)

    def _check(cl: ContactList) -> list[str]:
        errs = []
        for c in cl.contacts:
            bad = [u for u in c.source_urls + ([c.linkedin_url] if c.linkedin_url else []) + c.recent_relevant_posts if u not in urls]
            if bad:
                errs.append(f"{c.full_name}: URLs not among provided sources {bad[:3]}")
        return errs

    with span("stage.contacts.identify", "CHAIN"):
        found = run_worker(rt, "contact_identifier", payload, ContactList, budget, semantic=_check).output

    company_domain = prospect.get("domain")
    max_contacts = int(rt.policy.get("contacts.max_contacts_per_company", 4))
    ranked = sorted(found.contacts, key=lambda c: RANK[c.seniority])[:max_contacts]
    activity_cap = int(rt.policy.get("contacts.max_activity_lookups", 2))
    stored = []
    for c in ranked:
        supporting = [u for u in c.source_urls if excerpt_in_source(c.role_excerpt, corpus.get(u, ""), min_chars=10)]
        own_site = any(company_domain and registrable_domain(u).endswith(company_domain) for u in supporting)
        if not supporting:
            continue      # name/role not found verbatim in any source: discard
        employment = "VERIFIED" if own_site else "UNVERIFIED"   # an indexed profile snippet may be out of date
        linkedin_url = c.linkedin_url if c.linkedin_url and is_profile_url(c.linkedin_url) else None
        activity = _indexed_activity(rt, tools, budget, c.full_name, name, opportunity["challenge"], results,
                                     lookup=len(stored) < activity_cap, handle=linkedin_handle(linkedin_url))
        cid = rt.repo.upsert_contact(company_id=str(prospect["company_id"]), full_name=c.full_name, role=c.role,
                                     seniority=c.seniority.value, relevance=c.relevance_to_challenge, linkedin_url=linkedin_url,
                                     country=prospect.get("country"), employment_status=employment,
                                     employment_evidence=[{"url": u, "excerpt": c.role_excerpt} for u in supporting],
                                     source_urls=c.source_urls, activity=activity)
        stored.append((cid, c, linkedin_url))
    return _finish(rt, tools, budget, stored, company_domain, name, "verified-by-source")


def _finish(rt, tools, budget: Budget, stored: list, company_domain: str | None, name: str, label: str) -> tuple[int, int, int, str]:
    """Email lookup/verification for the chosen contacts: pattern guessing verified by Reacher first, then the provider."""
    enrich_cap = int(rt.policy.get("contacts.max_enrichments_per_company", 2))
    allowed = set(rt.policy.get("contacts.eligible_verification_statuses") or ["VALID"])
    candidates = [(cid, c, li) for cid, c, li in stored[:enrich_cap] if not is_suppressed(rt.db, contact_id=cid, linkedin_url=li)]
    eligible = pending = 0
    note = ""
    if rt.email_finder is not None:
        for cid, c, li in candidates:
            _find_by_pattern(rt, tools, budget, cid, c.full_name, company_domain, name, li)
        found = [x for x in candidates if _has_eligible_email(rt, x[0])]
        eligible = len(found)
        candidates = [x for x in candidates if x not in found]     # only the rest go on to the provider
    if rt.enrichment.asynchronous:
        e, pending, note = _request_async_enrichment(rt, tools, budget, candidates, company_domain, name)
        eligible += e
    else:
        for cid, c, li in candidates:
            if not company_domain:
                break
            parts = c.full_name.split()
            req = EnrichmentRequest(full_name=c.full_name, first_name=parts[0], last_name=parts[-1] if len(parts) > 1 else None,
                                    company_domain=company_domain, company_name=name, linkedin_url=li)
            try:
                res = tools.invoke("contacts.enrich", req, budget)
            except BudgetExceeded:
                break
            if res.email:
                rt.repo.add_contact_email(contact_id=cid, email=res.email, status=res.status.value, verified_at=res.checked_at,
                                          provider=res.provider, provider_ref=res.provider_ref, contact_source=f"{res.provider}:find_and_verify",
                                          confidence=res.confidence, failure_reason=res.failure_reason, is_mock=res.is_mock)
                ok = (res.status.value in allowed and not is_suppressed(rt.db, email=res.email)
                      and (rt.policy.get("contacts.allow_role_accounts", False) or not is_role_account(res.email)))
                eligible += int(ok)
        if rt.enrichment.name == "disabled" and candidates:
            note = " (no email enrichment provider configured)"
    reason = f"{len(stored)} contact(s) {label}, {eligible} with eligible email, {pending} awaiting email enrichment{note}"
    return len(stored), eligible, pending, reason


def _find_by_pattern(rt, tools, budget: Budget, cid: str, full_name: str, company_domain: str | None, company: str,
                     linkedin_url: str | None) -> None:
    """Verify addresses already known for the contact (e.g. from the import file); if none is valid, guess and verify."""
    if _has_eligible_email(rt, cid):
        return
    for row in rt.db.all("SELECT email FROM contact_emails WHERE contact_id=%s AND verification_status='NOT_VERIFIED'", (cid,)):
        if is_suppressed(rt.db, email=row["email"]):
            continue
        res = tools.invoke("contacts.verify_email", {"email": row["email"]}, budget)
        _store_finder_result(rt, cid, res, "reacher:verify_known")
    if _has_eligible_email(rt, cid) or not company_domain:
        return
    recheck = int(rt.policy.get("contacts.finder_recheck_days", 30))
    if rt.db.one("SELECT 1 FROM contacts WHERE id=%s AND email_finder_at > now() - make_interval(days => %s)", (cid, recheck)):
        return                                    # searched recently; the outcome is in email_finder_note
    parts = full_name.split()
    req = EnrichmentRequest(full_name=full_name, first_name=parts[0] if parts else None, last_name=parts[-1] if len(parts) > 1 else None,
                            company_domain=company_domain, company_name=company, linkedin_url=linkedin_url)
    with span("stage.contacts.find_email", "TOOL"):
        res = tools.invoke("contacts.find_email", req, budget)
    if res.email and not is_suppressed(rt.db, email=res.email):
        _store_finder_result(rt, cid, res, "reacher:pattern_guess")
    rt.db.run("UPDATE contacts SET email_finder_at=now(), email_finder_note=%s, updated_at=now() WHERE id=%s",
              ((f"found {res.email}" if res.email else res.status.value) + (f" ({res.failure_reason})" if res.failure_reason else ""), cid))


def _store_finder_result(rt, cid: str, res, source: str) -> None:
    rt.repo.add_contact_email(contact_id=cid, email=res.email, status=res.status.value, verified_at=res.checked_at, provider=res.provider,
                              provider_ref=None, contact_source=source, confidence=None, failure_reason=res.failure_reason, is_mock=False)


def _request_async_enrichment(rt, tools, budget: Budget, candidates: list, company_domain: str | None, company: str) -> tuple[int, int, str]:
    """Queue contacts with a LinkedIn profile for email lookup; count any already-found eligible emails."""
    reqs, with_profile = [], []
    for cid, c, li in candidates:
        if li:
            reqs.append(EnrichmentRequest(full_name=c.full_name, company_domain=company_domain or "", company_name=company, linkedin_url=li))
            with_profile.append(cid)
        else:
            rt.db.run("UPDATE contacts SET enrichment_status='NO_PROFILE' WHERE id=%s AND enrichment_status='NOT_REQUESTED'", (cid,))
    if reqs:
        tools.invoke("contacts.request_enrichment", EnrichmentBatch(requests=reqs), budget)
        rt.db.run("UPDATE contacts SET enrichment_status='REQUESTED', enrichment_requested_at=COALESCE(enrichment_requested_at, now()) "
                  "WHERE id = ANY(%s) AND enrichment_status IN ('NOT_REQUESTED','NO_PROFILE')", (with_profile,))
    ids = [cid for cid, _, _ in candidates]
    pending = int(rt.db.one("SELECT COUNT(*) AS n FROM contacts WHERE id = ANY(%s) AND enrichment_status='REQUESTED'", (ids,))["n"]) if ids else 0
    eligible = sum(1 for cid in ids if _has_eligible_email(rt, cid))
    note = "" if reqs else " (no LinkedIn profile found for email lookup)"
    return eligible, pending, note


def _has_eligible_email(rt, contact_id: str) -> bool:
    allowed = set(rt.policy.get("contacts.eligible_verification_statuses") or ["VALID"])
    rows = rt.db.all("SELECT email, verification_status FROM contact_emails WHERE contact_id=%s", (contact_id,))
    return any(r["verification_status"] in allowed and not is_suppressed(rt.db, email=r["email"])
               and (rt.policy.get("contacts.allow_role_accounts", False) or not is_role_account(r["email"])) for r in rows)


def best_contact(rt, company_id: str) -> dict | None:
    allowed = set(rt.policy.get("contacts.eligible_verification_statuses") or ["VALID"])
    rows = [r for r in rt.repo.contacts_for_company(company_id)
            if r.get("email") and r["verification_status"] in allowed and not is_suppressed(rt.db, email=r["email"], contact_id=str(r["id"]))]
    # Seniority fit first; among equals, prefer someone recently posting about the problem, then a verified role.
    rows.sort(key=lambda r: (RANK.get(Seniority(r["seniority"]), 9) if r.get("seniority") else 9,
                             0 if has_recent_relevant_post(r.get("activity")) else 1,
                             0 if r["employment_status"] == "VERIFIED" else 1))
    return rows[0] if rows else None


def _indexed_activity(rt, tools, budget: Budget, full_name: str, company: str, challenge: str, known_results: list,
                      lookup: bool, handle: str | None = None) -> dict:
    """Recent activity from LinkedIn posts in the search index. One extra query per looked-up contact."""
    results = list(known_results)
    min_terms = int(rt.policy.get("contacts.activity_relevance_min_terms", 2))
    if lookup:
        try:
            results += tools.invoke("web.search", SearchQuery(query=post_query(full_name, company), count=10), budget).results
        except Exception:
            pass   # budget or search failure: activity stays UNKNOWN
    return activity_from_results(results, full_name, challenge, min_terms=min_terms, handle=handle, company=company)
