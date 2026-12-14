"""Buyer discovery for the verified, solved opportunity (Phase 5: FR-10, CR-001 §13, D-038, D-042, D-052).

Sources: up to two of the company's own pages (team, about, contact) through the safe fetcher (no search cost), the
homepage already stored, and at most one search, whose results are kept only when tied to this company (AT-61).
One model call reads people from those sources. Code then keeps a person only when:
  * the quoted text, naming the person, is really in the cited source, and the role is in that source;
  * a non-name anchor ties them to the company (D-038, AT-62): the source is the company's own site, the source
    shows a company-domain email, or the source is a profile page naming the company as employer;
  * any email given appears verbatim in the source and is on the company's domain (never invented, AT-42).
The buyer is the person who owns the affected outcome and budget (CR-001 §13): a founder or chief executive is
chosen only when nobody else owns the outcome. Their email is verified (Reacher, when configured): a published
address is checked; otherwise common patterns are tried and only an address the mail server accepts counts. A
guessed or catch-all address is never stored as verified (AT-41). When both got a real answer and neither confirmed an
address, ReachHunt is asked (D-062, email_lookup.py). Without a verified address the opportunity is contact-pending
and the draft is kept (AT-40).
"""
from __future__ import annotations

import datetime as dt
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Literal
from urllib.parse import urljoin

from pydantic import Field

from dentrebair.agents.llm import LLMGateway
from dentrebair.agents.prompts import load_file_prompt
from dentrebair.engine import evidence as ev
from dentrebair.engine import llm as engine_llm
from dentrebair.engine.base import StrictModel
from dentrebair.engine.budget import EngineBudget
from dentrebair.engine.config import EngineConfig
from dentrebair.engine.email_lookup import escalation, queue as queue_lookup
from dentrebair.engine.linkedin import queue as queue_linkedin
from dentrebair.engine.enums import OpportunityState, Stage, TaskStatus, TerminationReason
from dentrebair.engine.identity import canonical_domain, mentions_name, search_name
from dentrebair.engine.opportunities import normalise, quote_found
from dentrebair.engine.providers.base import Provider
from dentrebair.engine.research import _company_lines, _source, company_query, grounded_search, retry_note, with_note
from dentrebair.engine.states import audit
from dentrebair.engine.tasks import Handler, StopTask, TaskContext, TaskSpec, enqueue
from dentrebair.execution.suppression import is_suppressed
from dentrebair.persistence.db import Database, J

WORKER = "engine_buyers"
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PROFILE_RE = re.compile(r"^https?://([a-z]{2,3}\.)?(linkedin\.com/in/|xing\.com/profile/)", re.I)
TOP_ROLE_RE = re.compile(r"\b(founder|co-?founder|ceo|chief executive|chairman|president)\b", re.I)
SOURCE_TYPES = ("company_page", "homepage", "search_result")


# ---------------------------------------------------------------- model-facing schema
class PersonOut(StrictModel):
    name: str = Field(min_length=3, max_length=80)
    role: str = Field(min_length=2, max_length=100)
    source: str = Field(pattern=r"^E\d+$")
    quote: str = Field(min_length=5, max_length=300)        # verbatim from the source, naming the person
    email: str | None = Field(default=None, max_length=120)  # only if written in the source
    fit: Literal["owner_of_outcome", "adjacent", "unlikely"]
    relevance: str = Field(max_length=300)
    closeness: int | None = None         # 1-5: how directly the role runs the affected process (D-056); checked by code


class BuyerOutput(StrictModel):
    opportunity_id: str = Field(max_length=64)
    people: list[PersonOut] = Field(default_factory=list, max_length=8)
    nothing_found: str | None = Field(default=None, max_length=300)


# ---------------------------------------------------------------- checks
def person_key(name: str) -> str:
    norm = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z]+", norm))


def _named(text: str, name: str) -> bool:
    words = person_key(name).split()
    hay = f" {person_key(text)} "
    return len(words) >= 2 and all(f" {w} " in hay for w in words)


@dataclass
class Person:
    name: str
    role: str
    anchor: str
    evidence: list[dict]
    profile_url: str | None
    email: str | None
    fit: str
    relevance: str
    closeness: int | None = None


def check_person(p: PersonOut, row: dict | None, co: dict, notes: list[str]) -> Person | None:
    """Grounding and the D-038 identity anchor. Returns None (with a note) when the person cannot be kept."""
    if row is None:
        notes.append(f"{p.name}: cites unknown source {p.source}; dropped")
        return None
    text = row["excerpt"] or ""
    if not quote_found(p.quote, text) or not _named(p.quote, p.name):
        notes.append(f"{p.name}: the quote naming them is not in {p.source}; dropped")
        return None
    if normalise(p.role) not in normalise(text):
        notes.append(f"{p.name}: role {p.role!r} is not in {p.source}; dropped")
        return None
    domain = co["canonical_domain"]
    email = (p.email or "").strip().lower() or None
    if email and (email not in text.lower() or not domain or email.split("@")[-1] != domain):
        notes.append(f"{p.name}: email {email} is not written in the source on the company domain; ignored")
        email = None
    if domain and canonical_domain(row["url"]) == domain:
        anchor = "company_site"
    elif email:
        anchor = "company_email"
    elif PROFILE_RE.match(row["url"]) and mentions_name(text, search_name(co["name"])):
        anchor = "employer_on_profile"
    else:
        notes.append(f"{p.name}: only the name links them to the company (no company site, company email or employer "
                     "on a profile); not accepted as a buyer")
        return None
    return Person(p.name.strip(), p.role.strip(), anchor, [{"evidence_id": str(row["id"]), "url": row["url"], "quote": p.quote}],
                  row["url"] if PROFILE_RE.match(row["url"]) else None, email, p.fit, p.relevance,
                  p.closeness if p.closeness is not None and 1 <= p.closeness <= 5 else None)


def _upload_source(uploaded: list[dict], co: dict) -> dict:
    """The uploaded contacts as one source for the buyer model, which rates each role against the opportunity."""
    text = "\n".join(f"{u['full_name']}, {u['role']}, {co['name']}" for u in uploaded)
    return {"id": None, "url": f"upload:{uploaded[0]['line']}", "source_type": "operator_upload", "publisher": "your upload",
            "published_at": None, "excerpt": text}


def _uploaded_person(u: dict, fit: str, relevance: str, closeness: int | None) -> Person:
    return Person(u["full_name"], u["role"], "operator_upload", [{"source": "operator_upload", "line": u["line"]}],
                  u["profile_url"], u["email"], fit, relevance, closeness)


def from_upload(p: PersonOut, uploaded: list[dict], notes: list[str]) -> Person | None:
    """The model's rating of one of your contacts. Name, role, email and profile come from your upload, never the model."""
    u = next((u for u in uploaded if person_key(u["full_name"]) == person_key(p.name)), None)
    if u is None:
        notes.append(f"{p.name}: not one of your uploaded contacts; dropped")
        return None
    return _uploaded_person(u, p.fit, p.relevance, p.closeness if p.closeness is not None and 1 <= p.closeness <= 5 else None)


def choose_buyer(people: list[Person]) -> Person | None:
    """The owner of the affected outcome; a founder or chief executive only when nobody else owns it (CR-001 §13).
    Within a group, the role closest to the affected process wins, never the order the model listed people in (D-056)."""
    return buyer_choice(people)[0]


def buyer_choice(people: list[Person]) -> tuple[Person | None, str]:
    owners = [p for p in people if p.fit == "owner_of_outcome"]
    for label, group in (("owns the affected outcome", owners),
                         ("nobody named owns the outcome; closest adjacent role", [p for p in people if p.fit == "adjacent"])):
        if group:
            ranked = sorted(group, key=lambda p: (bool(TOP_ROLE_RE.search(p.role)), -(p.closeness or 0)))
            best = ranked[0]
            rest = ", ".join(f"{p.name} {p.closeness or '?'}" for p in ranked[1:])
            why = (f"{label}: {best.role}, closeness {best.closeness or 'unknown'}/5"
                   + (" (a founder or chief executive only because no one else qualifies)" if TOP_ROLE_RE.search(best.role) else "")
                   + (f"; others: {rest}" if rest else ""))
            return best, why
    return None, "nobody named owns or influences the outcome"


# ---------------------------------------------------------------- tasks
def buyer_task(campaign_id: str, company_id: str, opportunity_id: str) -> TaskSpec:
    return TaskSpec(campaign_id=campaign_id, company_id=company_id, stage=Stage.BUYER, kind="buyer",
                    objective="Find the person who owns the opportunity's outcome and verify their business email",
                    idempotency_key=f"buyer:{campaign_id}:{opportunity_id}", scope={"opportunity_id": opportunity_id})


def queue_buyer(db: Database, campaign_id: str, company_id: str, opportunity_id: str) -> dict[str, Any]:
    tid, created = enqueue(db, buyer_task(campaign_id, company_id, opportunity_id))
    return {"queued": created, "task_id": tid}


@dataclass
class BuyerDeps:
    llm: LLMGateway | None
    budget: EngineBudget
    cfg: EngineConfig
    search: list[Provider]
    fetcher: Any = None
    email: Any = None                          # ReacherFinder (verify / find) or None
    today: Callable[[], dt.date] = dt.date.today
    on_found: Callable[[str, str, str], dict] | None = None     # (campaign, company, opportunity) -> draft queueing
    reachhunt: bool = False                    # D-062: ReachHunt configured and switched on (the third way to find an email)
    linkedin: bool = False                     # D-063: ReachHunt configured and the LinkedIn check switched on


def _pages(ctx: TaskContext, deps: BuyerDeps, co: dict) -> list[str]:
    done = ctx.partial.get("pages")
    if done is not None:
        return []
    notes, kept = [], 0
    if not co["website"] or deps.fetcher is None or not co["canonical_domain"]:
        ctx.save_partial(pages=[])
        return ["company pages: no website or fetcher"]
    for path in deps.cfg.buyers.page_paths:
        if kept >= deps.cfg.buyers.max_pages:
            break
        url = urljoin(co["website"].rstrip("/") + "/", path.lstrip("/"))
        try:
            page = deps.fetcher.fetch(url)
        except Exception:                                   # refused, missing or unreachable: nothing stored
            continue
        final = page.final_url or page.url
        text = " ".join((page.text or "").split())
        if canonical_domain(final) != co["canonical_domain"] or len(text) < 80:
            continue                                        # redirected off the company's site, or empty
        with ctx.db.tx() as c:
            ev.store(c, str(co["id"]), str(ctx.task["id"]), [ev.EvidenceIn(
                source_type="company_page", url=final, publisher=co["canonical_domain"], title=page.title or None,
                published_at=None, retrieval_status="fetched", excerpt=text[: deps.cfg.buyers.page_chars],
                is_mock=page.status == "FIXTURE")])
        kept += 1
    ctx.save_partial(pages=[kept])
    return [f"company pages: {kept} fetched"]


def _search(ctx: TaskContext, deps: BuyerDeps, co: dict, role_query: str) -> list[str]:
    log: list[dict] = list(ctx.partial.get("searches") or [])
    allowance = min(deps.cfg.buyers.max_searches, deps.budget.search_allowance(str(ctx.task["campaign_id"]), str(co["id"]), Stage.BUYER))
    if log or allowance < 1:
        return [] if log else ["no buyer search left for this company"]
    if not deps.search:
        return ["no search provider configured; company pages only"]
    query = company_query(co, f"{role_query} {co['city'] or ''}".strip())
    entry = grounded_search(ctx, deps.search, co, query, site_only=False, module="buyers",
                            max_results=deps.cfg.buyers.results_per_query)
    log.append(entry)
    ctx.save_partial(searches=log)
    return [f"search unavailable: {query}"] if entry.get("error") else [f"search: {entry.get('tied_to_company', 0)} results tied to the company"]


def _verify_email(deps: BuyerDeps, db: Database, person: Person, co: dict, notes: list[str]) -> tuple[dict | None, Any]:
    """Steps 1 and 2 (D-062): a published address checked by Reacher, else Reacher's common patterns. Returns
    ({email, status, source, provider, note} or None, Reacher's answer or None). Only the verifier's VALID counts as verified."""
    from dentrebair.integrations.enrichment.adapter import EnrichmentRequest
    if person.email:
        source = "operator" if person.anchor == "operator_upload" else "published"   # D-068: the address you uploaded
        if is_suppressed(db, email=person.email):
            notes.append(f"{person.email} is suppressed; not used")
            return None, None
        if deps.email is None:
            return {"email": person.email, "status": "NOT_VERIFIED", "source": source, "provider": None,
                    "note": "from your upload" if source == "operator" else "published on a company source; no verifier configured"}, None
        r = deps.email.verify(person.email)
        return {"email": person.email, "status": r.status.value if r.status.value != "ERROR" else "UNKNOWN", "source": source,
                "provider": r.provider, "note": r.failure_reason}, r
    if deps.email is None or not co["canonical_domain"]:
        notes.append("no published email and no email verifier configured: contact-pending")
        return None, None
    if is_suppressed(db, email=f"x@{co['canonical_domain']}"):
        notes.append(f"domain {co['canonical_domain']} is suppressed; no address looked up")
        return None, None
    r = deps.email.find(EnrichmentRequest(full_name=person.name, company_domain=co["canonical_domain"], company_name=co["name"]))
    if not r.email:
        notes.append(f"no address confirmed by the mail server ({r.status.value}: {r.failure_reason or 'no detail'})")
        return None, r
    if is_suppressed(db, email=r.email):
        notes.append(f"{r.email} is suppressed; not used")
        return None, None
    return {"email": r.email.lower(), "status": r.status.value, "source": "pattern", "provider": r.provider, "note": r.failure_reason}, r


def usable(email: dict) -> bool:
    """An address the draft may go to: confirmed by the mail server, or the one you uploaded."""
    return email["status"] == "VALID" or email["source"] == "operator"


def third_step(deps: BuyerDeps, person: Person, co: dict, email: dict | None, answer: Any, notes: list[str]) -> str | None:
    """D-062: the reason ReachHunt may look for this buyer, or None (with a note saying why not)."""
    if email and usable(email):
        return None
    ok, why = escalation(person.email, deps.email, co["canonical_domain"], answer)
    if not ok:
        notes.append(why)
        return None
    if not deps.reachhunt:
        notes.append(f"steps 1 and 2 failed ({why}); ReachHunt is not configured or is switched off")
        return None
    notes.append(f"steps 1 and 2 failed ({why}); ReachHunt will look for the address")
    return why


MAX_ADDRESSED = 4      # D-080: contacts per company whose addresses are looked up (the sheet holds at most 4)


def addresses(deps: BuyerDeps, db: Database, people: list[Person], buyer_p: Person | None, co: dict,
              notes: list[str]) -> dict[str, tuple[dict | None, str | None]]:
    """D-080: steps 1 and 2 for every contact at once (the buyer first, at most MAX_ADDRESSED), side by side. Returns
    {person key: (address or None, the reason ReachHunt may look, or None)}."""
    from concurrent.futures import ThreadPoolExecutor
    order = ([buyer_p] if buyer_p else []) + [p for p in people if buyer_p is None or person_key(p.name) != person_key(buyer_p.name)]
    order = order[:MAX_ADDRESSED]

    def one(p: Person) -> tuple[dict | None, str | None, list[str]]:
        own: list[str] = []
        email, answer = _verify_email(deps, db, p, co, own)
        if co["canonical_domain"] and is_suppressed(db, email=f"x@{co['canonical_domain']}"):
            return email, None, own                        # a suppressed domain is never looked up
        return email, third_step(deps, p, co, email, answer, own), own

    with ThreadPoolExecutor(max_workers=max(1, len(order))) as pool:
        results = list(pool.map(one, order))
    found: dict[str, tuple[dict | None, str | None]] = {}
    for p, (email, lookup, own) in zip(order, results):
        found[person_key(p.name)] = (email, lookup)
        notes += [f"{p.name}: {n}" for n in own]
    return found


def _read_people(ctx: TaskContext, deps: BuyerDeps, co: dict, opp: dict, sol: dict, role: Any, rows: list[dict],
                 uploaded: list[dict], people: list[Person], notes: list[str]) -> tuple[str | None, str | None]:
    """One model call over these sources; the people it rates as fitting are added to `people` (no one twice)."""
    oid = str(opp["id"])
    labels = {f"E{i}": r for i, r in enumerate(rows, 1)}
    payload = "\n".join(_company_lines(co, deps.today()) + [
        f"opportunity_id: {oid}",
        f"Opportunity: {opp['title']} | process: {opp['process']} | outcome the solution delivers: {sol['outcome']}",
        f"Who usually owns this outcome and budget: {role.who}",
        "Sources: " + "; ".join(f"{k} {r['source_type']} {r['url']}" for k, r in labels.items())])
    prompt = load_file_prompt(WORKER)
    res = engine_llm.structured(deps.llm, deps.budget, ctx.spend, worker=WORKER, instructions=prompt.text,
                                sources=[_source(k, r, deps.cfg.buyers.page_chars) for k, r in labels.items()],
                                payload=payload, output_model=BuyerOutput, tier=deps.cfg.buyers.model_tier,
                                max_tokens=deps.cfg.buyers.max_tokens, prompt_version=prompt.version)
    out: BuyerOutput = res.output
    notes += retry_note(WORKER, res)
    if out.opportunity_id != oid:
        raise StopTask(TaskStatus.FAILED, TerminationReason.INVALID_MODEL_OUTPUT,
                       f"buyer output echoed opportunity {out.opportunity_id!r}, expected {oid}")
    seen = {person_key(p.name) for p in people}
    before = len(people)
    for p in out.people:
        if p.fit == "unlikely" or person_key(p.name) in seen:
            continue
        kept = from_upload(p, uploaded, notes) if uploaded else check_person(p, labels.get(p.source), co, notes)
        if kept:
            seen.add(person_key(kept.name))
            people.append(kept)
    if out.nothing_found and len(people) == before:
        notes.append(f"nothing solid: {out.nothing_found}")
    return res.model, res.prompt_version


def make_handlers(deps: BuyerDeps) -> dict[str, Handler]:
    def buyer(ctx: TaskContext) -> dict[str, Any]:
        oid = ctx.task["scope"]["opportunity_id"]
        if ctx.db.one("SELECT 1 AS x FROM engine_opportunity_contacts WHERE task_id=%s", (ctx.task["id"],)) or \
                ctx.partial.get("recorded"):
            return {"skipped": "this task already recorded its buyer"}
        opp = ctx.db.one("SELECT * FROM engine_opportunities WHERE id=%s", (oid,))
        sol = ctx.db.one("SELECT * FROM engine_solutions WHERE opportunity_id=%s ORDER BY created_at DESC LIMIT 1", (oid,))
        if opp is None or opp["state"] != OpportunityState.CANDIDATE or sol is None:
            raise StopTask(TaskStatus.STOPPED_NO_PROGRESS, TerminationReason.NO_PROGRESS, "the opportunity is not a solved candidate")
        if deps.llm is None:
            raise StopTask(TaskStatus.FAILED, TerminationReason.PROVIDER_UNAVAILABLE, "no model gateway configured")
        co = with_note(ctx.db, ctx.db.one("SELECT * FROM engine_companies WHERE id=%s", (ctx.task["company_id"],)),
                       str(ctx.task["campaign_id"]))
        role = deps.cfg.buyers.roles[opp["category"]]
        from dentrebair.engine.uploads import uploaded_contacts
        uploaded = uploaded_contacts(ctx.db, str(ctx.task["campaign_id"]), str(co["id"]))
        people: list[Person] = []
        notes: list[str] = []
        model = version = None
        from dentrebair.engine.sheet import addressee
        named = addressee(ctx.db, str(ctx.task["campaign_id"]), str(co["id"]), uploaded)    # D-102: the sheet's drafts name them
        if uploaded:                                     # D-068: your contacts first
            notes.append(f"{len(uploaded)} contact{'s' if len(uploaded) > 1 else ''} from your upload")
            model, version = _read_people(ctx, deps, co, opp, sol, role, [_upload_source(uploaded, co)], uploaded, people, notes)
        if named is None and not any(p.fit == "owner_of_outcome" for p in people):
            # D-086: none of your contacts (or none at all) owns this outcome: look on the company's pages and the web
            if uploaded:
                notes.append("none of your contacts owns this outcome; looking on the company's pages and the web")
            notes += _pages(ctx, deps, co) + _search(ctx, deps, co, role.query)
            rows = ctx.db.all("SELECT * FROM engine_evidence WHERE company_id=%s AND source_type = ANY(%s) "
                              "AND superseded_at IS NULL ORDER BY (task_id IS NOT DISTINCT FROM %s) DESC, retrieved_at DESC, id LIMIT 12",
                              (co["id"], list(SOURCE_TYPES), ctx.task["id"]))
            if rows:
                m, v = _read_people(ctx, deps, co, opp, sol, role, rows, [], people, notes)
                model, version = m or model, v or version
            else:
                notes.append("no company page, homepage or search result to read people from")
        buyer_p, why = buyer_choice(people)
        if named is not None:
            buyer_p = next((p for p in people if person_key(p.name) == person_key(named["full_name"])), None)
            if buyer_p is None:
                buyer_p = _uploaded_person(named, "adjacent", "the drafts in your sheet are written to them", None)
                people.append(buyer_p)
            why = f"the drafts in your sheet are written to {named['full_name']}"
        elif uploaded and buyer_p is None:
            first = uploaded[0]
            buyer_p = _uploaded_person(first, "adjacent", "chosen because you uploaded them; the model did not rate any of "
                                                          "your contacts as owning this outcome", None)
            people.append(buyer_p)
            why = f"none of your contacts clearly owns this outcome; the first one you listed: {first['full_name']}"
        found = addresses(deps, ctx.db, people, buyer_p, co, notes)
        result = record(ctx, opp, co, people, buyer_p, found, notes, model, version, why, linkedin=deps.linkedin)
        if deps.on_found:
            result["draft"] = deps.on_found(str(ctx.task["campaign_id"]), str(co["id"]), oid)
        return result

    return {"buyer": buyer}


def record(ctx: TaskContext, opp: dict, co: dict, people: list[Person], buyer_p: Person | None,
           found: dict[str, tuple[dict | None, str | None]], notes: list[str], model: str | None, version: str | None,
           why: str | None = None, *, linkedin: bool = False) -> dict[str, Any]:
    """`found`: each contact's address and ReachHunt reason (addresses()); the buyer's decides contact_pending."""
    oid = str(opp["id"])
    email, lookup = found.get(person_key(buyer_p.name), (None, None)) if buyer_p else (None, None)
    pending = not (email and usable(email))
    queued = 0
    with ctx.db.tx() as c:
        ids: dict[str, str] = {}
        for p in people:
            row = c.execute(
                "INSERT INTO engine_contacts(company_id, full_name, name_key, role, anchor, evidence, profile_url, verified_on, is_mock) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,current_date,%s) ON CONFLICT (company_id, name_key) DO UPDATE SET role=EXCLUDED.role, "
                "anchor=EXCLUDED.anchor, evidence=EXCLUDED.evidence, profile_url=COALESCE(EXCLUDED.profile_url, engine_contacts.profile_url), "
                "verified_on=current_date, updated_at=now() RETURNING id",
                (co["id"], p.name, person_key(p.name), p.role, p.anchor, J(p.evidence), p.profile_url, co["is_mock"])).fetchone()
            ids[person_key(p.name)] = str(row["id"])
            c.execute("INSERT INTO engine_opportunity_contacts(opportunity_id, contact_id, fit, relevance, is_buyer, task_id, closeness) "
                      "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (opportunity_id, contact_id) DO UPDATE SET fit=EXCLUDED.fit, "
                      "relevance=EXCLUDED.relevance, task_id=EXCLUDED.task_id, closeness=EXCLUDED.closeness",
                      (oid, row["id"], p.fit, p.relevance, False, ctx.task["id"], p.closeness))
        for key, (em, reason) in found.items():
            if em:
                c.execute("INSERT INTO engine_contact_emails(contact_id, email, status, source, provider, checked_at, note) "
                          "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (contact_id, email) DO UPDATE SET status=EXCLUDED.status, "
                          "provider=EXCLUDED.provider, checked_at=EXCLUDED.checked_at, note=EXCLUDED.note",
                          (ids[key], em["email"], em["status"], em["source"], em["provider"],
                           dt.datetime.now(dt.timezone.utc) if em["provider"] else None, em["note"]))
            # D-104: ReachHunt (paid) looks only for the person contacted, and only when their email is needed. With
            # LinkedIn in use that is after LinkedIn had its 24 hours (linkedin_send) or chose email (linkedin.run_checks).
            if reason and not (em and usable(em)) and not linkedin and buyer_p and key == person_key(buyer_p.name):
                queued += queue_lookup(c, ids[key], oid, reason)
        if buyer_p:
            bid = ids[person_key(buyer_p.name)]
            c.execute("UPDATE engine_opportunity_contacts SET is_buyer = (contact_id=%s), "
                      "selection_reason = CASE WHEN contact_id=%s THEN %s ELSE NULL END WHERE opportunity_id=%s",
                      (bid, bid, why, oid))
            if linkedin:
                queue_linkedin(c, oid, bid)
        c.execute("UPDATE engine_opportunities SET contact_pending=%s, updated_at=now() WHERE id=%s", (pending, oid))
        audit(c, "engine:buyers", "engine:buyer_found" if buyer_p else "engine:buyer_not_found", "engine_opportunity", oid,
              {"people": len(people), "buyer": buyer_p.name if buyer_p else None, "why": why,
               "email_status": email["status"] if email else None, "reachhunt_queued": bool(lookup and pending), "reachhunt_lookups": queued,
               "linkedin_check_queued": bool(buyer_p and linkedin),
               "notes": notes[-10:], "model": model, "prompt_version": version})
    ctx.save_partial(recorded=True)
    return {"people": len(people), "buyer": f"{buyer_p.name} ({buyer_p.role})" if buyer_p else None,
            "email": email["status"] if email else None, "contact_pending": pending,
            "reachhunt": bool(lookup and pending), "linkedin_check": bool(buyer_p and linkedin), "notes": notes}
