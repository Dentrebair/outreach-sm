"""What the model steps are told about a company, and the one grounded web search the contact step makes."""
from __future__ import annotations

import datetime as dt
from typing import Any

from dentrebair.engine import evidence as ev
from dentrebair.engine.identity import on_shared_host, search_name
from dentrebair.engine.providers.base import Provider, SearchPage, SearchRequest
from dentrebair.engine.tasks import TaskContext
from dentrebair.engine.untrusted import UntrustedText, as_data


def source(label: str, row: dict, chars: int | None = None) -> UntrustedText:
    """An evidence row as labelled, untrusted data for a prompt."""
    when = row["published_at"].isoformat() if row["published_at"] else "undated"
    text = row["excerpt"] if chars is None else row["excerpt"][:chars]
    return as_data(label, row["url"], f"{label} | {row['source_type']} | {row['publisher'] or 'unknown publisher'} | {when}\n{text}")


def company_lines(co: dict, today: dt.date) -> list[str]:
    return [f"Company: {co['name']}",
            f"Location: {co['city'] or 'unknown city'}, {co['country'] or 'unknown country'}",
            f"Website domain: {co['canonical_domain'] or 'none'}",
            f"Today's date: {today.isoformat()}"] + ([co["operator_note"]] if co.get("operator_note") else [])


def with_note(db, co: dict, campaign_id: str) -> dict:
    """D-068, D-074: the company with the operator's pain points for the model payloads, each labelled as evidence
    (its page is a source) or as a lead, never a fact."""
    from dentrebair.engine.uploads import note_line, pain_points
    return {**co, "operator_note": note_line(pain_points(db, campaign_id, str(co["id"])))}


def retry_note(worker: str, res) -> list[str]:
    """Validation retries are paid for (D-025); record why they happened."""
    if res.attempts <= 1:
        return []
    return [f"{worker}: {res.attempts} model attempts; first error: {(res.validation_errors or ['unknown'])[0][:200]}"]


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
