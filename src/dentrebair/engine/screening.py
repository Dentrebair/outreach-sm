"""Screening (D-041, D-042, D-043): Maps record, Indeed, homepage and conditional reviews, one model call, code decides.

For a company from an uploaded list (D-086) it only reads the homepage and checks your pain points (their links and
quotes), with no model call and no score, and hands the company to research; the board shows it as part of Researched.

Screening makes no web search (its search ceiling is 0, AT-09). The one exception is the targeted search for a
company whose viability or complexity is unknown but which shows a specific promising signal (D-036, D-043): it runs
as a separate `screen_followup` task in the research stage, so it counts against the research search ceiling and the
company's 6 searches (D-046).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from urllib.parse import urlparse
from decimal import Decimal
from typing import Any, Callable

from dentrebair.agents.llm import LLMGateway
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.engine import evidence as ev
from dentrebair.engine import llm as engine_llm
from dentrebair.engine.budget import EngineBudget
from dentrebair.engine.config import DIMENSIONS, EngineConfig
from dentrebair.engine.enums import CompanyReason, CompanyState, Stage, TaskStatus, TerminationReason
from dentrebair.engine.identity import canonical_domain, on_shared_host, search_name
from dentrebair.engine.providers.base import (Jobs, JobsRequest, Place, Provider, ReviewBatch, ReviewsRequest, SearchPage,
                                              SearchRequest)
from dentrebair.engine.scoring import ScreeningOutput, compute, ground, route
from dentrebair.engine.states import audit, transition_company
from dentrebair.engine.tasks import Handler, StopTask, TaskContext, TaskSpec, enqueue
from dentrebair.engine.untrusted import as_data
from dentrebair.persistence.db import J

WORKER = "engine_screening"
GOOGLE_REVIEWS_LIMIT = 10
TRUSTPILOT_LIMIT = 20


@dataclass
class ScreeningDeps:
    llm: LLMGateway | None
    budget: EngineBudget
    cfg: EngineConfig
    jobs: list[Provider] = field(default_factory=list)
    reviews: list[Provider] = field(default_factory=list)
    search: list[Provider] = field(default_factory=list)
    fetcher: Any = None                                   # SecureFetcher or FixtureFetcher
    today: Callable[[], dt.date] = dt.date.today


def screen_task(campaign_id: str, company_id: str) -> TaskSpec:
    return TaskSpec(campaign_id=campaign_id, company_id=company_id, stage=Stage.SCREENING, kind="screen",
                    objective="Screen the company on commercial viability, operational complexity and momentum",
                    idempotency_key=f"screen:{campaign_id}:{company_id}")


def _company(ctx: TaskContext) -> dict:
    return ctx.db.one("SELECT * FROM engine_companies WHERE id=%s", (ctx.task["company_id"],))


def _skip_reason(ctx: TaskContext, co: dict) -> str | None:
    if co["state"] != CompanyState.NEW:
        return f"company is already {co['state']}"
    if co["identity_status"] != "confirmed":
        return "identity needs manual review (AT-10)"
    if ctx.db.one("SELECT 1 AS x FROM engine_company_assessments WHERE task_id=%s", (ctx.task["id"],)):
        return "this task already recorded an assessment"
    return None


def _store(ctx: TaskContext, company_id: str, items: list[ev.EvidenceIn]) -> int:
    if not items:
        return 0
    with ctx.db.tx() as c:
        return ev.store(c, company_id, str(ctx.task["id"]), items)


# ---------------------------------------------------------------- evidence collection
def collect_jobs(ctx: TaskContext, deps: ScreeningDeps, co: dict) -> tuple[str, bool]:
    """Returns (note, whether the provider answered)."""
    if not deps.jobs:
        return "jobs: no jobs provider configured; hiring unknown", False
    if not co["country"]:
        return "jobs: country unknown; hiring unknown", False
    name = search_name(co["name"])
    res = ctx.call("screening", "by_company", JobsRequest(company_name=name, country=co["country"], city=co["city"]), Jobs,
                   deps.jobs)
    if not res.ok:
        return "jobs: provider unavailable; hiring unknown", False
    if not res.value.supported:
        return f"jobs: Indeed does not cover {co['country']}; hiring unknown", False
    matched = [j for j in res.value.jobs if ev.job_matches(j, company=co["name"], city=co["city"], country=co["country"])]
    _store(ctx, str(co["id"]), [ev.from_job(j) for j in matched])
    return f"jobs: {len(matched)} of {len(res.value.jobs)} postings matched the employer and location", True


def collect_homepage(ctx: TaskContext, deps: ScreeningDeps, co: dict) -> tuple[str, bool]:
    if not co["website"]:
        return "homepage: no website listed", False
    if deps.fetcher is None:
        return "homepage: no fetcher configured", False
    try:
        page = deps.fetcher.fetch(co["website"])
    except Exception as exc:                       # FetchRefused, network errors: nothing is stored (AT-11)
        return f"homepage: not fetched ({getattr(exc, 'status', type(exc).__name__)}); nothing stored", False
    text = " ".join((page.text or "").split())
    if len(text) < 80:
        return "homepage: fetched but no readable text; nothing stored", False
    is_mock = page.status == "FIXTURE"
    item = ev.EvidenceIn(source_type="homepage", url=page.final_url or page.url, publisher=canonical_domain(page.final_url),
                         title=(page.title or None), published_at=None, retrieval_status="fetched",
                         excerpt=text[: deps.cfg.screening.homepage_chars], is_mock=is_mock)
    _store(ctx, str(co["id"]), [item])
    return "homepage: fetched", True


LINKEDIN_HOSTS = ("linkedin.com", "lnkd.in")
QUOTE_CONTEXT = 1500                                     # characters kept either side of a found quote
LINKED_CHARS = 8000                                      # the most kept from one linked page


def _is_linkedin(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in LINKEDIN_HOSTS)


def _around(text: str, quote: str) -> str | None:
    """The passage around the quote, or the quote alone when it matches only after normalising (quote marks, case)."""
    from dentrebair.engine.opportunities import quote_found
    if not quote_found(quote, text):
        return None
    bare = " ".join(quote.split()).strip(" \"'“”‘’")
    i = text.lower().find(bare.lower())
    if i < 0:
        return bare
    return text[max(0, i - QUOTE_CONTEXT): i + len(quote) + QUOTE_CONTEXT]


def _evidence_id(ctx: TaskContext, company_id: str, item: ev.EvidenceIn) -> str | None:
    if item.source_type in ev.WEB_PAGES:
        row = ctx.db.one("SELECT id FROM engine_evidence WHERE company_id=%s AND url_key=%s AND superseded_at IS NULL",
                         (company_id, ev.url_key(item.url)))
    else:
        row = ctx.db.one("SELECT id FROM engine_evidence WHERE company_id=%s AND url=%s AND content_hash=%s",
                         (company_id, item.url, ev.content_hash(item.excerpt)))
    return str(row["id"]) if row else None


def _mark(ctx: TaskContext, point: dict, status: str, note: str, evidence_id: str | None = None) -> None:
    ctx.db.run("UPDATE engine_pain_points SET status=%s, status_note=%s, evidence_id=%s, checked_at=now() WHERE id=%s",
               (status, note[:300], evidence_id, point["id"]))


def collect_linked(ctx: TaskContext, deps: ScreeningDeps, co: dict) -> list[str]:
    """D-068, D-074: check the operator's pain points. A linked page is opened once; each pain point's quote found on it
    makes the passage around it evidence. A page with no quote counts only when it names the company (D-038). LinkedIn
    pages need a login, so a quote pasted from one is stored as the operator's quote, marked unchecked."""
    from dentrebair.engine.uploads import pain_points
    cid = str(co["id"])
    todo = [p for p in pain_points(ctx.db, str(ctx.task["campaign_id"]), cid) if p["status"] == "unchecked" and p["url"]]
    if not todo:
        return []
    counts: dict[str, int] = {}

    def done(point: dict, status: str, note: str, evidence_id: str | None = None) -> None:
        _mark(ctx, point, status, note, evidence_id)
        counts[status] = counts.get(status, 0) + 1

    pages: dict[str, list[dict]] = {}
    for p in todo:
        if not _is_linkedin(p["url"]):
            pages.setdefault(p["url"], []).append(p)
        elif not p["quote"]:
            done(p, "no_quote", "LinkedIn pages cannot be opened; add the post's words in Quote for it to count")
        else:
            item = ev.EvidenceIn(source_type="operator_quote", url=p["url"], publisher="LinkedIn (quote from your sheet)",
                                 title=p["evidence_type"] or "LinkedIn post", published_at=p["said_on"],
                                 retrieval_status="operator", excerpt=" ".join(p["quote"].split()), is_mock=False)
            _store(ctx, cid, [item])
            done(p, "pasted", "your quote from LinkedIn, not checked by the app", _evidence_id(ctx, cid, item))
    for url, points in pages.items():
        if deps.fetcher is None:
            for p in points:
                done(p, "unreadable", "no fetcher configured")
            continue
        try:
            page = deps.fetcher.fetch(url)
        except Exception as exc:                       # FetchRefused, network errors: nothing is stored (AT-11)
            for p in points:
                done(p, "unreadable", f"the page could not be opened ({getattr(exc, 'status', type(exc).__name__)})")
            continue
        text = " ".join((page.text or "").split())
        final = page.final_url or url
        if len(text) < 80:
            for p in points:
                done(p, "unreadable", "the page opened but has no readable text")
            continue
        found: list[tuple[dict, str]] = []
        for p in points:
            if p["quote"]:
                passage = _around(text, p["quote"])
                if passage:
                    found.append((p, passage))
                else:
                    done(p, "not_found", "the page opened, but the quote is not on it")
            elif ev.grounded_hit(url=final, text=text, company=co):
                found.append((p, text[: deps.cfg.screening.homepage_chars]))
            else:
                done(p, "no_quote", "the page does not name the company with its domain or city; add a quote from it")
        if not found:
            continue
        excerpt = " … ".join(dict.fromkeys(passage for _, passage in found))[:LINKED_CHARS]
        item = ev.EvidenceIn(source_type="linked_page", url=final, publisher=canonical_domain(final), title=page.title or None,
                             published_at=next((p["said_on"] for p, _ in found if p["said_on"]), None),
                             retrieval_status="fetched", excerpt=excerpt, is_mock=page.status == "FIXTURE")
        _store(ctx, cid, [item])
        eid = _evidence_id(ctx, cid, item)
        for p, _ in found:
            done(p, "found", "quote found on the page" if p["quote"] else "the page names the company", eid)
    return [f"your pain points: {', '.join(f'{n} {STATUS_NOTE[s]}' for s, n in sorted(counts.items()))}"]


STATUS_NOTE = {"found": "checked as evidence", "pasted": "LinkedIn quote(s) taken as yours", "not_found": "quote not on its page",
               "unreadable": "page could not be opened", "no_quote": "without a quote that could be used"}


def google_reviews_wanted(place: Place | None, min_count: int) -> tuple[bool, str]:
    """D-041 / AT-08: lowest-rated Google reviews only with `min_count`+ reviews and at least one 1 or 2 star."""
    if place is None:
        return False, "no Maps record"
    if (place.review_count or 0) < min_count:
        return False, f"{place.review_count or 0} reviews, fewer than {min_count}"
    if place.stars is None or place.stars.one + place.stars.two < 1:
        return False, "no 1 or 2 star reviews"
    if place.latitude is None or place.longitude is None:
        return False, "no map coordinates"
    return True, "wanted"


def collect_reviews(ctx: TaskContext, deps: ScreeningDeps, co: dict, place: Place | None) -> tuple[list[str], bool]:
    """Returns (notes, whether any review provider answered)."""
    notes, answered = [], False
    if not deps.reviews:
        return ["reviews: no reviews provider configured"], False
    wanted, why = google_reviews_wanted(place, deps.cfg.screening.google_reviews_min_count)
    if wanted:
        req = ReviewsRequest(source="google_lowest", place_id=place.place_id, latitude=place.latitude, longitude=place.longitude,
                             limit=GOOGLE_REVIEWS_LIMIT)
        res = ctx.call("screening", "fetch", req, ReviewBatch, deps.reviews)
        answered |= res.ok
        if res.ok:
            n = _store(ctx, str(co["id"]), ev.from_reviews("google_lowest", res.value.reviews, url=ev.maps_url(place),
                                                           is_mock=res.value.is_mock))
            notes.append(f"google lowest-rated reviews: {n} stored")
        else:
            notes.append("google lowest-rated reviews: provider unavailable")
    else:
        notes.append(f"google lowest-rated reviews: not pulled ({why})")
    domain = co["canonical_domain"]
    if domain and not on_shared_host(domain):
        res = ctx.call("screening", "fetch", ReviewsRequest(source="trustpilot", domain=domain, limit=TRUSTPILOT_LIMIT),
                       ReviewBatch, deps.reviews)
        answered |= res.ok
        if res.ok:
            n = _store(ctx, str(co["id"]), ev.from_reviews("trustpilot", res.value.reviews,
                                                           url=f"https://www.trustpilot.com/review/{domain}",
                                                           is_mock=res.value.is_mock))
            notes.append(f"trustpilot: {n} reviews stored" if n else "trustpilot: no reviews for this domain")
        else:
            notes.append("trustpilot: provider unavailable")
    else:
        notes.append("trustpilot: not checked (no own domain)")
    return notes, answered


# ---------------------------------------------------------------- assessment
ROUTE_STATE: dict[str, tuple[CompanyState, CompanyReason | None] | None] = {
    "research": (CompanyState.SCREENED, None),
    "deprioritised": (CompanyState.REJECTED, CompanyReason.DEPRIORITISED),
    "insufficient_evidence": (CompanyState.REJECTED, CompanyReason.INSUFFICIENT_EVIDENCE),
    "monitor": (CompanyState.MONITOR, CompanyReason.INSUFFICIENT_EVIDENCE),
    "inactive": (CompanyState.REJECTED, CompanyReason.INACTIVE),
    "targeted_search": None,                       # stays new until the follow-up search has run
}


def _empty_dimensions() -> dict[str, dict]:
    return {d: {"score": None, "rationale": "not assessed", "evidence": []} for d in DIMENSIONS}


def record(ctx: TaskContext, deps: ScreeningDeps, co: dict, *, dimensions: dict, score: Decimal | None, coverage: Decimal,
           route_name: str, notes: list[str], promising_signal: str | None = None, targeted_query: str | None = None,
           model: str | None = None, prompt_version: str | None = None) -> dict[str, Any]:
    """Write the assessment and the state change in one transaction. Code, not the model, changes state."""
    cid = str(co["id"])
    today = deps.today()
    if route_name not in ("research", "inactive", "targeted_search") and ctx.db.one(
            "SELECT 1 AS x FROM engine_company_notes WHERE campaign_id=%s AND company_id=%s", (ctx.task["campaign_id"], cid)):
        notes = notes + [f"you uploaded this company, so it is researched although screening routed it to {route_name}"]
        route_name = "research"                                                # D-068
    with ctx.db.tx() as c:
        state = c.execute("SELECT state FROM engine_companies WHERE id=%s FOR UPDATE", (cid,)).fetchone()["state"]
        if state != CompanyState.NEW:
            return {"skipped": f"company became {state} while screening"}
        version = c.execute("SELECT COALESCE(MAX(version),0)+1 AS v FROM engine_company_assessments WHERE company_id=%s",
                            (cid,)).fetchone()["v"]
        c.execute("INSERT INTO engine_company_assessments(company_id, campaign_id, task_id, version, dimensions, score, coverage, "
                  "route, promising_signal, notes, model, prompt_version) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                  (cid, ctx.task["campaign_id"], ctx.task["id"], version, J(dimensions), score, coverage, route_name,
                   promising_signal, J(notes), model, prompt_version))
        target = ROUTE_STATE[route_name]
        if target:
            review_on = today + dt.timedelta(days=deps.cfg.screening.monitor_review_days) if target[0] == CompanyState.MONITOR else None
            transition_company(c, cid, target[0], actor=f"engine:{ctx.task['lease_owner']}", reason=target[1], review_on=review_on)
        audit(c, "engine:screening", "engine:screened", "engine_company", cid,
              {"route": route_name, "score": str(score) if score is not None else None, "coverage": str(coverage),
               "version": version})
    if route_name == "research":
        enqueue(ctx.db, TaskSpec(campaign_id=str(ctx.task["campaign_id"]), company_id=cid, stage=Stage.RESEARCH, kind="research",
                                 objective="Map the company to its priority lenses, record claims and find opportunities",
                                 idempotency_key=f"research:{ctx.task['campaign_id']}:{cid}"))
    if route_name == "targeted_search":
        enqueue(ctx.db, TaskSpec(campaign_id=str(ctx.task["campaign_id"]), company_id=cid, stage=Stage.RESEARCH, kind="screen_followup",
                                 objective="One targeted search to confirm the promising signal, then screen again",
                                 idempotency_key=f"screen_followup:{ctx.task['campaign_id']}:{cid}",
                                 scope={"query": targeted_query, "signal": promising_signal}))
    return {"route": route_name, "score": str(score) if score is not None else None, "coverage": str(coverage),
            "version": version, "notes": notes}


def _source_text(label: str, row: dict) -> str:
    when = row["published_at"].isoformat() if row["published_at"] else "undated"
    head = f"{label} | {row['source_type']} | {row['publisher'] or 'unknown publisher'} | {when}"
    return f"{head}\n{row['excerpt']}"


def assess(ctx: TaskContext, deps: ScreeningDeps, co: dict, notes: list[str], *, followup_done: bool) -> dict[str, Any]:
    rows = ctx.db.all("SELECT * FROM engine_evidence WHERE company_id=%s AND superseded_at IS NULL "
                      "ORDER BY source_type, published_at DESC NULLS LAST, id", (co["id"],))
    cfg = deps.cfg.screening
    if not rows:                                  # nothing to read: no model call
        notes = notes + ["no evidence was collected"]
        return record(ctx, deps, co, dimensions=_empty_dimensions(), score=None, coverage=Decimal("0"),
                      route_name="monitor" if followup_done else "insufficient_evidence", notes=notes)
    if deps.llm is None:
        raise StopTask(TaskStatus.FAILED, TerminationReason.PROVIDER_UNAVAILABLE, "no model gateway configured")
    labels = {f"E{i}": r for i, r in enumerate(rows, 1)}
    sources = [as_data(label, r["url"], _source_text(label, r)) for label, r in labels.items()]
    flagged = [s.source_id for s in sources if s.flagged]
    if flagged:
        notes = notes + [f"instruction-like text removed from {', '.join(flagged)}"]
    today = deps.today()
    payload = "\n".join([
        f"Company: {co['name']}",
        f"Location: {co['city'] or 'unknown city'}, {co['country'] or 'unknown country'}",
        f"Maps categories: {', '.join(co['categories'] or []) or 'none'}",
        f"Today's date: {today.isoformat()} (momentum window starts {(today - dt.timedelta(days=cfg.momentum_window_days)).isoformat()})",
        "Sources: " + "; ".join(f"{k} {r['source_type']} {r['published_at'] or 'undated'}" for k, r in labels.items()),
        "Collection notes: " + ("; ".join(notes) if notes else "none"),
    ])
    prompt = load_file_prompt(WORKER)
    result = engine_llm.structured(deps.llm, deps.budget, ctx.spend, worker=WORKER, instructions=prompt.text, sources=sources,
                                   payload=payload, output_model=ScreeningOutput, tier=cfg.model_tier, max_tokens=cfg.max_tokens,
                                   prompt_version=prompt.version)
    g = ground(result.output, labels=set(labels), dated={k: r["published_at"] for k, r in labels.items()}, today=today, cfg=cfg)
    score, coverage = compute(g.dimensions, cfg)
    r = route(g.dimensions, score, coverage, cfg, targeted_query=g.targeted_query, followup_done=followup_done)
    for d in g.dimensions.values():               # store evidence ids, not prompt labels
        d["evidence"] = [str(labels[e]["id"]) for e in d["evidence"]]
    return record(ctx, deps, co, dimensions=g.dimensions, score=score, coverage=coverage, route_name=r, notes=notes + g.notes,
                  promising_signal=g.promising_signal, targeted_query=g.targeted_query, model=result.model,
                  prompt_version=result.prompt_version)


def from_sheet(ctx: TaskContext, co: dict) -> bool:
    """D-079: the company came from an uploaded list in this campaign."""
    return ctx.db.one("SELECT 1 AS x FROM engine_company_notes WHERE campaign_id=%s AND company_id=%s",
                      (ctx.task["campaign_id"], str(co["id"]))) is not None


# ---------------------------------------------------------------- handlers
def make_handlers(deps: ScreeningDeps) -> dict[str, Handler]:
    def screen(ctx: TaskContext) -> dict[str, Any]:
        co = _company(ctx)
        skip = _skip_reason(ctx, co)
        if skip:
            return {"skipped": skip}
        place = Place.parse_json(co["maps_record"]) if co["maps_record"] else None
        if place is not None and place.permanently_closed:          # inactive: no model call, no paid calls
            return record(ctx, deps, co, dimensions=_empty_dimensions(), score=None, coverage=Decimal("0"), route_name="inactive",
                          notes=["Maps lists the business as permanently closed"])
        notes = list(ctx.partial.get("notes") or [])
        sheet = from_sheet(ctx, co)               # D-079: your sheet carries the pain points; no job or review pulls
        if sheet and "jobs" not in ctx.partial:
            notes.append("jobs and reviews: not pulled, the uploaded sheet carries the pain points")
            ctx.save_partial(jobs=True, reviews=True, notes=notes)
        if "jobs" not in ctx.partial:
            notes.append(collect_jobs(ctx, deps, co)[0])
            ctx.save_partial(jobs=True, notes=notes)
        if "homepage" not in ctx.partial:
            notes.append(collect_homepage(ctx, deps, co)[0])
            ctx.save_partial(homepage=True, notes=notes)
        if "reviews" not in ctx.partial:
            notes += collect_reviews(ctx, deps, co, place)[0]
            ctx.save_partial(reviews=True, notes=notes)
        if "linked" not in ctx.partial:
            notes += collect_linked(ctx, deps, co)
            ctx.save_partial(linked=True, notes=notes)
        if sheet:                                 # D-086: no screening score for your list; research starts at once
            return record(ctx, deps, co, dimensions=_empty_dimensions(), score=None, coverage=Decimal("0"), route_name="research",
                          notes=notes + ["not scored: you uploaded this company, so it goes straight to research"])
        return assess(ctx, deps, co, notes, followup_done=False)

    def screen_followup(ctx: TaskContext) -> dict[str, Any]:
        co = _company(ctx)
        skip = _skip_reason(ctx, co)
        if skip:
            return {"skipped": skip}
        query = (ctx.task["scope"] or {}).get("query")
        notes: list[str] = []
        if not query:
            notes.append("targeted search: no query")
        elif not deps.search:
            notes.append("targeted search: no search provider configured")
        elif deps.budget.search_allowance(str(ctx.task["campaign_id"]), str(co["id"]), Stage.RESEARCH) < 1:
            notes.append("targeted search: web search is off for this campaign (D-074)")
        else:
            res = ctx.call("screening_followup", "search", SearchRequest(query=query, max_results=5), SearchPage, deps.search)
            if res.ok:
                kept = [h for h in res.value.hits if ev.grounded_hit(url=h.url, text=f"{h.title} {h.snippet}", company=co)]
                _store(ctx, str(co["id"]), [ev.EvidenceIn(source_type="search_result", url=h.url, publisher=canonical_domain(h.url),
                                                          title=h.title or None, published_at=h.published_at,
                                                          retrieval_status="snippet", excerpt=f"{h.title}\n{h.snippet}".strip(),
                                                          is_mock=res.value.is_mock)
                                            for h in kept if h.url.startswith(("http://", "https://")) and (h.title or h.snippet)])
                notes.append(f"targeted search: {len(kept)} of {len(res.value.hits)} results were about this company")
            else:
                notes.append("targeted search: provider unavailable")
        return assess(ctx, deps, co, notes, followup_done=True)

    return {"screen": screen, "screen_followup": screen_followup}
