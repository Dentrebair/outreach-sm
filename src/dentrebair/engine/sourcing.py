"""Sourcing (D-030, D-040, D-042): Maps search by term and city, Maps lookup by place ID, and CSV import.

Every company gets an identity record at creation (place ID or a resolving domain). Exact duplicates (same place ID
or canonical domain) are linked, not created again. A different record that may be the same business (same phone, or
a matching name in the same city) is created for manual review and is not screened (AT-10). The industry is inferred
from Maps categories through the static registry and stored as an inference, never as a company fact.
"""
from __future__ import annotations

import csv
import hashlib
import io
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

import psycopg
from pydantic import Field

from dentrebair.engine import evidence as ev
from dentrebair.engine.base import StrictModel
from dentrebair.engine.enums import Stage, TaskStatus, TerminationReason
from dentrebair.engine.identity import canonical_domain, domain_resolves, find_ambiguous, find_existing
from dentrebair.engine.providers.base import Place, PlaceIds, Places, PlacesSearch, Provider
from dentrebair.engine.registry import Registry, load_registry
from dentrebair.engine.screening import screen_task
from dentrebair.engine.states import audit
from dentrebair.engine.tasks import Handler, StopTask, TaskContext, TaskSpec, enqueue
from dentrebair.persistence.db import Database, J

Outcome = Literal["created", "duplicate", "needs_review"]


class SourceScope(StrictModel):
    term: str | None = None
    city: str | None = None
    country: str = Field(min_length=2, max_length=2)
    max_places: int | None = Field(default=None, ge=1, le=50)
    place_ids: list[str] = Field(default_factory=list, max_length=50)
    discovery_mode: Literal["maps", "csv"] = "maps"


def maps_search_task(campaign_id: str, *, term: str, city: str, country: str, max_places: int) -> TaskSpec:
    scope = SourceScope(term=term, city=city, country=country.upper(), max_places=max_places)
    return TaskSpec(campaign_id=campaign_id, company_id=None, stage=Stage.SOURCING, kind="source_maps",
                    objective=f"Find up to {max_places} '{term}' businesses in {city}, {country.upper()} on Google Maps",
                    idempotency_key=f"source:{campaign_id}:{term.lower()}|{city.lower()}|{country.upper()}|{max_places}",
                    scope=scope.to_json())


def place_ids_task(campaign_id: str, place_ids: list[str], country: str, discovery_mode: str = "csv") -> TaskSpec:
    digest = hashlib.sha256("|".join(sorted(place_ids)).encode()).hexdigest()[:16]
    scope = SourceScope(country=country.upper(), place_ids=place_ids, discovery_mode=discovery_mode)  # type: ignore[arg-type]
    return TaskSpec(campaign_id=campaign_id, company_id=None, stage=Stage.SOURCING, kind="source_maps",
                    objective=f"Read the Maps records of {len(place_ids)} imported companies",
                    idempotency_key=f"source:{campaign_id}:ids:{digest}", scope=scope.to_json())


def _insert(c: psycopg.Connection, campaign_id: str, *, name: str, discovery_mode: str, place_id: str | None, domain: str | None,
            country: str | None, city: str | None, website: str | None, phone: str | None, identity_note: str | None,
            place: Place | None, search_term: str | None, registry: Registry, is_mock: bool) -> str:
    industry = registry.match_industry(place.categories, search_term) if place else None
    archetypes = registry.industries[industry].archetypes if industry else []
    row = c.execute(
        "INSERT INTO engine_companies(name, place_id, canonical_domain, country, city, website, phone, address, latitude, longitude, "
        "categories, industry, archetypes, maps_record, search_term, identity_status, identity_note, discovery_mode, is_mock) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (name, place_id, domain, country, city, website, phone, place.address if place else None,
         place.latitude if place else None, place.longitude if place else None, J(place.categories if place else []), industry,
         J(archetypes), J(place) if place else None, search_term, "needs_review" if identity_note else "confirmed",
         identity_note, discovery_mode, is_mock)).fetchone()
    cid = str(row["id"])
    c.execute("INSERT INTO engine_campaign_companies(campaign_id, company_id) VALUES (%s,%s) ON CONFLICT DO NOTHING", (campaign_id, cid))
    return cid


def ingest_place(db: Database, campaign_id: str, place: Place, *, country: str, search_term: str | None, discovery_mode: str,
                 task_id: str | None, registry: Registry) -> tuple[str, Outcome]:
    domain = canonical_domain(place.website)
    country = (place.country or country).upper()
    with db.tx() as c:
        existing = find_existing(c, place_id=place.place_id, domain=domain)
        if existing:
            c.execute("INSERT INTO engine_campaign_companies(campaign_id, company_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                      (campaign_id, existing["id"]))
            return str(existing["id"]), "duplicate"
        amb = find_ambiguous(c, name=place.name, city=place.city, country=country, phone=place.phone)
        note = f"may be the same business as '{amb['name']}' ({amb['id']}): {amb['why']}" if amb else None
        cid = _insert(c, campaign_id, name=place.name, discovery_mode=discovery_mode, place_id=place.place_id, domain=domain,
                      country=country, city=place.city, website=place.website, phone=place.phone, identity_note=note, place=place,
                      search_term=search_term, registry=registry, is_mock=place.is_mock)
        ev.store(c, cid, task_id, ev.from_place(place))
        audit(c, "engine:sourcing", "engine:company_created", "engine_company", cid,
              {"place_id": place.place_id, "domain": domain, "identity": "needs_review" if amb else "confirmed"})
    return cid, ("needs_review" if amb else "created")


def _screen_if_new(db: Database, campaign_id: str, company_id: str, outcome: Outcome) -> bool:
    """Created companies are screened. A duplicate is screened only if it is still new and nobody has queued it."""
    if outcome == "needs_review":
        return False
    if outcome == "duplicate":
        return screen_if_ready(db, campaign_id, company_id)
    return enqueue(db, screen_task(campaign_id, company_id))[1]


def screen_if_ready(db: Database, campaign_id: str, company_id: str) -> bool:
    """Queue screening for a company that is still new and confirmed: once per list (D-091), and not while it is
    being screened for another list."""
    row = db.one("SELECT state, identity_status FROM engine_companies WHERE id=%s", (company_id,))
    queued = db.one("SELECT 1 AS x FROM engine_research_tasks WHERE company_id=%s AND kind='screen' AND "
                    "(campaign_id=%s OR status IN ('queued','running'))", (company_id, campaign_id))
    if row["state"] != "new" or row["identity_status"] != "confirmed" or queued:
        return False
    return enqueue(db, screen_task(campaign_id, company_id))[1]


@dataclass
class SourcingDeps:
    places: list[Provider] = field(default_factory=list)
    registry: Registry = field(default_factory=load_registry)


def make_handlers(deps: SourcingDeps) -> dict[str, Handler]:
    def source_maps(ctx: TaskContext) -> dict[str, Any]:
        scope = SourceScope.parse_json(ctx.task["scope"])
        if not deps.places:
            raise StopTask(TaskStatus.FAILED, TerminationReason.PROVIDER_UNAVAILABLE,
                           "the app does not search for companies (D-088, sourcing.company_search is off); upload a list instead")
        if scope.place_ids:
            res = ctx.call("sourcing", "by_place_ids", PlaceIds(place_ids=scope.place_ids), Places, deps.places)
        elif scope.term and scope.city and scope.max_places:
            res = ctx.call("sourcing", "search", PlacesSearch(term=scope.term, city=scope.city, country=scope.country,
                                                              max_places=scope.max_places), Places, deps.places)
        else:
            raise StopTask(TaskStatus.FAILED, TerminationReason.NO_PROGRESS, "scope needs a term, city and max_places, or place IDs")
        if not res.ok:
            raise StopTask(TaskStatus.FAILED, TerminationReason.PROVIDER_UNAVAILABLE, "; ".join(res.errors)[:500])
        counts: Counter[str] = Counter()
        campaign = str(ctx.task["campaign_id"])
        for place in res.value.places:
            cid, outcome = ingest_place(ctx.db, campaign, place, country=scope.country, search_term=scope.term,
                                        discovery_mode=scope.discovery_mode, task_id=str(ctx.task["id"]), registry=deps.registry)
            counts[outcome] += 1
            counts["queued_for_screening"] += int(_screen_if_new(ctx.db, campaign, cid, outcome))
        if scope.place_ids:
            counts["not_found"] = len(set(scope.place_ids) - {p.place_id for p in res.value.places})
        return {"places": len(res.value.places), **counts, "cost_usd": str(res.cost_usd)}

    return {"source_maps": source_maps}


# ---------------------------------------------------------------- CSV import
CSV_COLUMNS = {"name", "country", "website", "city", "phone", "place_id"}


class CsvRow(StrictModel):
    name: str = Field(min_length=2, max_length=200)
    country: str = Field(pattern=r"^[A-Za-z]{2}$")
    website: str | None = None
    city: str | None = None
    phone: str | None = None
    place_id: str | None = None


@dataclass
class ImportReport:
    created: int = 0
    duplicate: int = 0
    needs_review: int = 0
    maps_lookups: int = 0
    rejected: list[tuple[int, str]] = field(default_factory=list)
    tasks: list[str] = field(default_factory=list)


def import_csv(db: Database, campaign_id: str, text: str, *, resolve: Callable[[str], bool] = domain_resolves,
               is_mock: bool = False) -> ImportReport:
    """Rows need a name, a two-letter country and a place ID or a website whose domain resolves (AT-11)."""
    report = ImportReport()
    reader = csv.DictReader(io.StringIO(text))
    headers = {h.strip().lower() for h in (reader.fieldnames or [])}
    if not {"name", "country"} <= headers or headers - CSV_COLUMNS:
        raise ValueError(f"CSV columns must include name and country and may only be {sorted(CSV_COLUMNS)}; got {sorted(headers)}")
    by_country: dict[str, list[str]] = {}
    for line, raw in enumerate(reader, start=2):
        values = {k.strip().lower(): (v.strip() or None) if isinstance(v, str) else None for k, v in raw.items() if k}
        try:
            row = CsvRow.parse_json(values)
        except ValueError as exc:
            report.rejected.append((line, f"invalid row: {str(exc).splitlines()[0]}"))
            continue
        country = row.country.upper()
        if row.place_id:
            by_country.setdefault(country, []).append(row.place_id)
            report.maps_lookups += 1
            continue
        domain = canonical_domain(row.website)
        if not domain:
            report.rejected.append((line, "needs a place_id or a company website"))
            continue
        if not resolve(domain):
            report.rejected.append((line, f"{domain} does not resolve"))
            continue
        with db.tx() as c:
            existing = find_existing(c, place_id=None, domain=domain)
            if existing:
                c.execute("INSERT INTO engine_campaign_companies(campaign_id, company_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                          (campaign_id, existing["id"]))
                cid, outcome = str(existing["id"]), "duplicate"
            else:
                amb = find_ambiguous(c, name=row.name, city=row.city, country=country, phone=row.phone)
                note = f"may be the same business as '{amb['name']}' ({amb['id']}): {amb['why']}" if amb else None
                cid = _insert(c, campaign_id, name=row.name, discovery_mode="csv", place_id=None, domain=domain, country=country,
                              city=row.city, website=row.website, phone=row.phone, identity_note=note, place=None, search_term=None,
                              registry=load_registry(), is_mock=is_mock)
                audit(c, "engine:import", "engine:company_created", "engine_company", cid, {"domain": domain, "line": line})
                outcome = "needs_review" if amb else "created"
        setattr(report, outcome, getattr(report, outcome) + 1)
        _screen_if_new(db, campaign_id, cid, outcome)                                  # type: ignore[arg-type]
    for country, ids in by_country.items():
        for i in range(0, len(ids), 50):
            tid, _ = enqueue(db, place_ids_task(campaign_id, ids[i:i + 50], country))
            report.tasks.append(tid)
    return report
