"""Source gathering and evidence extraction (shared by investigation and contact research)."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

from dentrebair.agents.base import compact, run_worker
from dentrebair.agents.llm import WorkerFailed
from dentrebair.integrations.search.base import SearchQuery, SearchResult
from dentrebair.integrations.search.fetch import domain_blocked, registrable_domain
from dentrebair.orchestrator.budget import Budget, BudgetExceeded
from dentrebair.orchestrator.tools import ToolBox
from dentrebair.policies.evidence import apply_verification, excerpt_in_source
from dentrebair.policies.injection import screen, wrap_untrusted
from dentrebair.schemas.research import EvidenceExtraction
from dentrebair.telemetry.tracing import span

_SOURCE_TYPES = [
    (r"(trustpilot|google\.[a-z.]+/maps|glassdoor|ambitionbox|justdial|indiamart|yelp|g2\.com|capterra|mouthshut|/reviews?\b)", "review"),
    (r"(indeed\.|naukri|linkedin\.com/jobs|/careers|/jobs|lever\.co|greenhouse\.io|workable|instahyre|foundit)", "job_post"),
    (r"linkedin\.com/(in|posts|pulse|feed|company)", "social_snippet"),
    (r"(reddit\.com|quora\.com|forum|community|discourse)", "forum"),
    (r"(mca\.gov|companieshouse|opencorporates|zaubacorp|tofler|crunchbase|sec\.gov)", "registry_or_financial"),
    (r"(news|times|economictimes|livemint|yourstory|inc42|techcrunch|forbes|business-standard|moneycontrol)", "news"),
    (r"(youtube\.com|podcast|interview)", "interview"),
]
_PRIORITY = {"company_site": 5, "review": 4, "job_post": 4, "social_snippet": 3, "news": 3, "interview": 3, "forum": 2,
             "registry_or_financial": 2, "other": 1}


def classify_source(url: str, company_domain: str | None) -> str:
    if company_domain and registrable_domain(url).endswith(company_domain):
        return "company_site"
    for rx, kind in _SOURCE_TYPES:
        if re.search(rx, url, re.IGNORECASE):
            return kind
    return "other"


_STOP = {"the", "a", "an", "and", "or", "of", "for", "in", "on", "at", "to", "with", "by", "from", "about", "is", "are",
         "its", "their", "company", "business", "inc", "ltd", "llc", "pvt", "private", "limited"}


def _query_shape(query: str, company: str) -> tuple[frozenset[str], frozenset[str]]:
    """(site filters, topic words) of a query: the company's name and filler words removed, plurals folded."""
    sites = frozenset(m.lower().rstrip("/") for m in re.findall(r"site:(\S+)", query, re.IGNORECASE))
    text = re.sub(r"site:\S+", " ", query.lower())
    name = {w for w in re.findall(r"[a-z0-9]+", company.lower())}
    words = set()
    for w in re.findall(r"[a-z0-9]+", text):
        if w in _STOP or w in name:
            continue
        words.add(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return sites, frozenset(words)


def plan_queries(candidates: list[str], company: str, *, already_run: list[str] = (), skip_terms: list[str] = (),
                 similarity: float = 0.6) -> tuple[list[str], list[str]]:
    """Drop queries that would waste a search: ones about skipped topics (news, press, funding: small businesses rarely
    appear there) and near-repeats of a query already kept or already run. Two queries are near-repeats when they filter
    the same sites and their topic words overlap by `similarity` or more (Jaccard). Returns (kept, dropped)."""
    skip = [re.compile(rf"\b{re.escape(t.lower())}\b") for t in skip_terms if t.strip()]
    seen = [_query_shape(q, company) for q in already_run]
    kept, dropped = [], []
    for q in candidates:
        q = " ".join(q.split())
        if not q:
            continue
        if any(rx.search(q.lower()) for rx in skip):
            dropped.append(q)
            continue
        sites, words = _query_shape(q, company)
        dup = False
        for s2, w2 in seen:
            if s2 != sites:
                continue
            union = words | w2
            if not union or len(words & w2) / len(union) >= similarity:
                dup = True
                break
        if dup:
            dropped.append(q)
            continue
        seen.append((sites, words))
        kept.append(q)
    return kept, dropped


def run_searches(tools: ToolBox, queries: list[str], budget: Budget, country: str | None = None,
                 count: int = 8) -> list[SearchResult]:
    seen: set[str] = set()
    out: list[SearchResult] = []
    for q in queries:
        try:
            resp = tools.invoke("web.search", SearchQuery(query=q, count=count, country=country), budget)
        except BudgetExceeded as exc:
            if exc.kind == "search_queries":
                break          # research ends here; the decision is made on the evidence gathered so far
            raise
        except Exception:
            continue
        for r in resp.results:
            key = r.url.rstrip("/").lower()
            if key not in seen:
                seen.add(key)
                out.append(r)
    return out


def select_sources(results: list[SearchResult], company_domain: str | None, limit: int, exclude: set[str]) -> list[SearchResult]:
    scored = []
    per_domain: dict[str, int] = {}
    for i, r in enumerate(results):
        if r.url.rstrip("/").lower() in exclude:
            continue
        kind = classify_source(r.url, company_domain)
        scored.append((-_PRIORITY.get(kind, 1), i, r))
    scored.sort(key=lambda x: (x[0], x[1]))
    out: list[SearchResult] = []
    for _, _, r in scored:
        d = registrable_domain(r.url)
        if per_domain.get(d, 0) >= 3:
            continue
        per_domain[d] = per_domain.get(d, 0) + 1
        out.append(r)
        if len(out) >= limit:
            break
    return out


def _parse_age(page_age: str | None) -> date | None:
    if not page_age:
        return None
    m = re.search(r"(\d{4}-\d{2}-\d{2})", page_age)
    if m:
        try:
            return date.fromisoformat(m.group(1))
        except ValueError:
            return None
    return None


def collect_evidence(rt, *, prospect: dict, results: list[SearchResult], tools: ToolBox, budget: Budget,
                     reuse_days: int = 30) -> list[str]:
    """Fetch/screen/store sources and extract verified evidence. Returns new evidence refs."""
    blocked = list(rt.policy.get("research.blocked_fetch_domains") or [])
    max_chars = int(rt.policy.get("research.max_source_chars", 20000))
    cap = float(rt.policy.get("evidence.unverified_confidence_cap", 0.3))
    company_domain = prospect.get("domain")
    already = rt.repo.evidence_sources_for_prospect(str(prospect["id"]))
    new_refs: list[str] = []

    for r in results:
        if r.url in already:
            continue
        source_type = classify_source(r.url, company_domain)
        text, title, published, status = None, r.title, _parse_age(r.page_age), "SNIPPET_ONLY"
        existing = rt.repo.get_source_by_url(r.url)
        fresh = existing and existing["content_text"] and existing["fetched_at"] > datetime.now(timezone.utc) - timedelta(days=reuse_days)
        if fresh and existing["fetch_status"] in ("OK", "FIXTURE"):
            text, title, published, status = existing["content_text"], existing["title"] or title, existing["published_at"] or published, existing["fetch_status"]
        elif not domain_blocked(r.url, blocked):
            try:
                fetched = tools.invoke("web.fetch", {"url": r.url}, budget)
            except BudgetExceeded as exc:
                if exc.kind != "sources":
                    raise
                break          # page budget spent: stop collecting, keep what we have
            if fetched.status in ("OK", "FIXTURE") and fetched.text.strip():
                text, title, published, status = fetched.text, fetched.title or title, fetched.published_at or published, fetched.status
        if text is None:
            text = f"{r.title}\n{r.snippet}".strip()
            status = "SNIPPET_ONLY"
        screened = screen(text[:max_chars])
        source_id = rt.repo.upsert_source(url=r.url, title=title, source_type=source_type, published_at=published,
                                          content_text=screened.text, fetch_status=status, injection_flags=screened.flags)
        if len(screened.text.strip()) < 40:
            rt.repo.mark_source_examined(str(prospect["id"]), r.url, "TOO_SHORT")
            continue
        payload = (f"Today: {date.today().isoformat()}\nTarget company: {prospect['company_name']} (website: {prospect.get('website') or 'unknown'})\n"
                   f"Source type: {source_type}; published: {published or 'unknown'}; retrieval: {status}\n\n"
                   + wrap_untrusted("S1", r.url, screened.text))
        try:
            with span("stage.investigation.extract", "CHAIN", source_url=r.url, source_type=source_type,
                      injection_flagged=screened.flagged):
                res = run_worker(rt, "evidence_extractor", payload, EvidenceExtraction, budget)
        except WorkerFailed:
            rt.repo.mark_source_examined(str(prospect["id"]), r.url, "EXTRACTION_FAILED")
            continue
        ext = res.output
        if not ext.is_about_target_company:
            rt.repo.mark_source_examined(str(prospect["id"]), r.url, "NOT_ABOUT_COMPANY")
            continue
        idx = rt.repo.next_evidence_index(str(prospect["id"]))
        for item in ext.items:
            verified = excerpt_in_source(item.excerpt, screened.text)
            cls, conf = apply_verification(item.classification, item.confidence, verified, cap)
            ref = f"E{idx}"
            idx += 1
            rt.repo.add_evidence(prospect_id=str(prospect["id"]), source_id=source_id, ref=ref, claim=item.claim,
                                 excerpt=item.excerpt[:1500], classification=cls.value, temporal_status=item.temporal_status.value,
                                 topic=item.topic, observed_date=item.observed_date or ext.page_published_date or published,
                                 confidence=conf, excerpt_verified=verified)
            new_refs.append(ref)
        rt.repo.mark_source_examined(str(prospect["id"]), r.url, "EVIDENCE" if ext.items else "NO_ITEMS")
    return new_refs


def payload_json(obj) -> str:
    return compact(obj)
