"""The first step for a company from an uploaded list (D-088): the sheet is the research.

It checks the sheet's pain points (their links and quotes), with no model call, and hands the company to
`sheet.prepare`, which chooses the offer and queues the contact step. Nothing is scored or researched here.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from dentrebair.engine import evidence as ev
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.enums import CompanyState, Stage
from dentrebair.engine.identity import canonical_domain
from dentrebair.engine.tasks import Handler, TaskContext, TaskSpec, enqueue
from dentrebair.persistence.db import Database

LINKEDIN_HOSTS = ("linkedin.com", "lnkd.in")


@dataclass
class ScreeningDeps:
    cfg: EngineConfig
    fetcher: Any = None                                   # SecureFetcher or FixtureFetcher


def screen_task(campaign_id: str, company_id: str) -> TaskSpec:
    return TaskSpec(campaign_id=campaign_id, company_id=company_id, stage=Stage.SCREENING, kind="screen",
                    objective="Check the sheet's pain points and choose what to offer",
                    idempotency_key=f"screen:{campaign_id}:{company_id}")


def screen_if_ready(db: Database, campaign_id: str, company_id: str) -> bool:
    """Queue the check for a company that is still new and confirmed: once per list (D-091), and not while it is
    being checked for another list."""
    row = db.one("SELECT state, identity_status FROM engine_companies WHERE id=%s", (company_id,))
    queued = db.one("SELECT 1 AS x FROM engine_research_tasks WHERE company_id=%s AND kind='screen' AND "
                    "(campaign_id=%s OR status IN ('queued','running'))", (company_id, campaign_id))
    if row["state"] != "new" or row["identity_status"] != "confirmed" or queued:
        return False
    return enqueue(db, screen_task(campaign_id, company_id))[1]


def _company(ctx: TaskContext) -> dict:
    return ctx.db.one("SELECT * FROM engine_companies WHERE id=%s", (ctx.task["company_id"],))


def _skip_reason(ctx: TaskContext, co: dict) -> str | None:
    if co["state"] != CompanyState.NEW:
        return f"company is already {co['state']}"
    if co["identity_status"] != "confirmed":
        return "identity needs manual review (AT-10)"
    return None


def _store(ctx: TaskContext, company_id: str, items: list[ev.EvidenceIn]) -> int:
    if not items:
        return 0
    with ctx.db.tx() as c:
        return ev.store(c, company_id, str(ctx.task["id"]), items)


# ---------------------------------------------------------------- the sheet's pain points
QUOTE_CONTEXT = 1500                                     # characters kept either side of a found quote
LINKED_CHARS = 8000                                      # the most kept from one linked page


def _is_linkedin(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in LINKEDIN_HOSTS)


def _around(text: str, quote: str) -> str | None:
    """The passage around the quote, or the quote alone when it matches only after normalising (quote marks, case)."""
    from dentrebair.engine.text import quote_found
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


# ---------------------------------------------------------------- handler
def make_handlers(deps: ScreeningDeps) -> dict[str, Handler]:
    def screen(ctx: TaskContext) -> dict[str, Any]:
        from dentrebair.engine.sheet import prepare
        co = _company(ctx)
        skip = _skip_reason(ctx, co)
        if skip:
            return {"skipped": skip}
        notes = list(ctx.partial.get("notes") or [])
        if "linked" not in ctx.partial:
            notes += collect_linked(ctx, deps, co)
            ctx.save_partial(linked=True, notes=notes)
        return prepare(ctx, co, notes)

    return {"screen": screen}
