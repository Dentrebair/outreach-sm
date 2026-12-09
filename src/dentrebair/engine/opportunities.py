"""Research output schema, and the code that checks claims and opportunities before anything is stored (FR-04, FR-05).

The model proposes claims (each with one lens, a classification and verbatim quotes from numbered sources) and
opportunities built on those claims. Code then:
  * keeps a quote only if it appears in the cited source's stored text (works for any language, AT-21);
  * sets each claim's basis from the kind of source it cites and caps its classification:
      - only job postings: advertised hiring, never a verified fact (AT-15);
      - only reviews or third-party pages: at most a reported claim;
      - only the industry registry: an industry assumption, a hypothesis, never used in outreach (AT-14);
      - any contradicting source: contradicted, never a verified fact (AT-16);
  * drops an opportunity whose current state rests on no company evidence (no invented opportunity, AT-64);
  * nulls an opportunity dimension that cites no surviving claim, then scores it on its own (AT-17, AT-18);
  * merges opportunities with the same process, constraint and outcome (AT-19);
  * keeps an intelligence mapping (D-054) only when it cites surviving company evidence, or, without evidence, when
    the company's industry lists it as a priority (basis `industry_prior`); evidence-based mappings come first.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from pydantic import Field

from dentrebair.engine.base import StrictModel
from dentrebair.engine.config import OPPORTUNITY_DIMENSIONS, ResearchConfig
from dentrebair.engine.enums import (Basis, Classification, GapKind, GapSeverity, Intervention, Lens, OpportunityCategory,
                                     OutcomeCategory, PlaybookId)
from dentrebair.engine.identity import canonical_domain
from dentrebair.engine.intelligence import Taxonomy, load_taxonomy
from dentrebair.engine.scoring import weighted


# ---------------------------------------------------------------- model-facing schemas
class PlannedQuery(StrictModel):
    lens: Lens
    question: str = Field(max_length=240)
    query: str = Field(min_length=3, max_length=160)
    site_only: bool


class ResearchPlan(StrictModel):
    priority_lenses: list[Lens] = Field(min_length=1, max_length=4)
    evidence_sufficient: bool
    reason: str = Field(max_length=500)
    queries: list[PlannedQuery] = Field(default_factory=list, max_length=2)


class EvidenceRef(StrictModel):
    source: str = Field(pattern=r"^[ER]\d+$")
    quote: str = Field(min_length=3, max_length=400)
    relation: Literal["supports", "contradicts"]


class ClaimOut(StrictModel):
    key: str = Field(pattern=r"^C\d+$")
    text: str = Field(min_length=5, max_length=400)
    lens: Lens
    classification: Classification
    evidence: list[EvidenceRef] = Field(min_length=1, max_length=6)


class OppDimension(StrictModel):
    score: int | None = Field(ge=0, le=10)
    rationale: str = Field(max_length=600)
    claims: list[str] = Field(default_factory=list, max_length=15)


class OppDimensions(StrictModel):
    evidence_quality: OppDimension
    commercial_value: OppDimension
    awareness_intent: OppDimension
    technical_feasibility: OppDimension
    urgency: OppDimension
    trust_potential: OppDimension
    delivery_economics: OppDimension
    reusable_potential: OppDimension


class GapOut(StrictModel):
    item: str = Field(min_length=3, max_length=200)
    severity: GapSeverity
    reason: str = Field(max_length=300)
    kind: GapKind | None = None                     # D-048: code routes the kind to a playbook; None is never routed
    query: str | None = Field(default=None, max_length=160)   # one public search that could close it


class DiscoveryOut(StrictModel):
    """How the opportunity was found (D-054): explicit problem, trigger or diagnosis, with the claims that show it."""
    playbook: Literal["PB-01", "PB-02", "PB-03"]
    claims: list[str] = Field(default_factory=list, max_length=6)
    reason: str = Field(max_length=200)


class MappingOut(StrictModel):
    """A diagnostic pattern, economic or urgency module that applies (D-054). Mapping never runs anything."""
    module: str = Field(pattern=r"^(DP|EM|UM)-\d\d$")
    claims: list[str] = Field(default_factory=list, max_length=6)
    reason: str = Field(max_length=200)


class InterventionOut(StrictModel):
    type: Intervention
    note: str = Field(max_length=300)


class OpportunityOut(StrictModel):
    key: str = Field(pattern=r"^O\d+$")
    title: str = Field(min_length=3, max_length=120)
    category: OpportunityCategory
    outcomes: list[OutcomeCategory] = Field(min_length=1, max_length=3)   # D-054
    process: str = Field(min_length=3, max_length=200)
    constraint: str = Field(min_length=3, max_length=300)
    current_state: str = Field(max_length=600)
    current_state_claims: list[str] = Field(min_length=1, max_length=15)
    desired_state: str = Field(max_length=400)
    gap: str = Field(max_length=400)
    awareness: Literal["unaware", "aware", "seeking"] | None
    value_hypothesis: str = Field(max_length=600)
    alternative_explanations: list[str] = Field(default_factory=list, max_length=5)
    existing_solutions: list[str] = Field(default_factory=list, max_length=5)
    non_ai_alternatives: list[str] = Field(default_factory=list, max_length=5)
    archetypes: list[str] = Field(default_factory=list, max_length=4)
    dimensions: OppDimensions
    gaps: list[GapOut] = Field(default_factory=list, max_length=11)
    recommended_playbook: PlaybookId | None = None  # stored only; code decides whether any playbook runs (AT-27)
    discovery: list[DiscoveryOut] = Field(default_factory=list, max_length=3)
    mappings: list[MappingOut] = Field(default_factory=list, max_length=12)
    intervention: InterventionOut | None = None


class NothingSolid(StrictModel):
    closest_signal: str = Field(max_length=400)
    reason: str = Field(max_length=400)


class ResearchOutput(StrictModel):
    claims: list[ClaimOut] = Field(default_factory=list, max_length=40)
    opportunities: list[OpportunityOut] = Field(default_factory=list, max_length=6)
    nothing_solid: NothingSolid | None


# ---------------------------------------------------------------- claims
COMPANY_SOURCES = {"homepage": Basis.COMPANY_STATEMENT, "company_page": Basis.COMPANY_STATEMENT, "maps_listing": Basis.COMPANY_STATEMENT,
                   "owner_update": Basis.COMPANY_STATEMENT, "job_posting": Basis.ADVERTISED_HIRING,
                   "maps_review": Basis.CUSTOMER_EXPERIENCE, "google_review": Basis.CUSTOMER_EXPERIENCE,
                   "trustpilot_review": Basis.CUSTOMER_EXPERIENCE}
FACTUAL = (Classification.VERIFIED_FACT, Classification.REPORTED_CLAIM)


def normalise(text: str) -> str:
    t = unicodedata.normalize("NFKC", text or "").casefold()
    t = re.sub(r"[‘’“”\"'`]", "", t)
    return " ".join(t.split()).strip(" .,;:-…")


def quote_found(quote: str, text: str) -> bool:
    q = normalise(quote)
    return len(q) >= 3 and q in normalise(text)


def source_basis(row: dict, company_domain: str | None) -> Basis:
    if row["source_type"] == "search_result":
        return Basis.COMPANY_STATEMENT if company_domain and canonical_domain(row["url"]) == company_domain else Basis.THIRD_PARTY
    return COMPANY_SOURCES[row["source_type"]]


@dataclass
class Ref:
    evidence_id: str | None          # None for registry (industry assumption) sources
    label: str
    quote: str
    relation: str


@dataclass
class GroundedClaim:
    key: str
    text: str
    lens: Lens
    classification: Classification
    basis: Basis
    contradicted: bool
    outreach_eligible: bool
    refs: list[Ref]

    @property
    def company_evidenced(self) -> bool:
        return self.basis != Basis.INDUSTRY_ASSUMPTION and not self.contradicted


def ground_claims(claims: Sequence[ClaimOut], *, sources: dict[str, dict], registry: dict[str, str],
                  company_domain: str | None) -> tuple[dict[str, GroundedClaim], list[str]]:
    """`sources`: E-label -> evidence row. `registry`: R-label -> industry assumption text.
    Used for research claims and for playbook findings alike."""
    kept: dict[str, GroundedClaim] = {}
    notes: list[str] = []
    for c in claims:
        if c.key in kept:
            notes.append(f"{c.key}: duplicate key ignored")
            continue
        refs: list[Ref] = []
        bases: set[Basis] = set()
        for r in c.evidence:
            if r.source in sources:
                row = sources[r.source]
                if not quote_found(r.quote, row["excerpt"]):
                    notes.append(f"{c.key}: quote not found in {r.source}, link dropped")
                    continue
                refs.append(Ref(str(row["id"]), r.source, r.quote, r.relation))
                if r.relation == "supports":
                    bases.add(source_basis(row, company_domain))
            elif r.source in registry:
                if not quote_found(r.quote, registry[r.source]):
                    notes.append(f"{c.key}: quote not found in {r.source}, link dropped")
                    continue
                refs.append(Ref(None, r.source, r.quote, r.relation))
            else:
                notes.append(f"{c.key}: cites {r.source}, which does not exist")
        supports = [r for r in refs if r.relation == "supports"]
        if not supports:
            notes.append(f"{c.key}: dropped, no supporting source survived the checks")
            continue
        contradicted = any(r.relation == "contradicts" and r.evidence_id for r in refs)
        cls = c.classification
        if not bases:                                     # only the registry supports it
            basis, cls = Basis.INDUSTRY_ASSUMPTION, Classification.HYPOTHESIS
            if c.classification != Classification.HYPOTHESIS:
                notes.append(f"{c.key}: rests only on industry assumptions, recorded as a hypothesis")
        else:
            basis = next(iter(bases)) if len(bases) == 1 else Basis.MIXED
            if cls == Classification.VERIFIED_FACT and (contradicted or Basis.COMPANY_STATEMENT not in bases):
                cls = Classification.REPORTED_CLAIM
                notes.append(f"{c.key}: not a verified fact ({'contradicted' if contradicted else basis.value}), "
                             "recorded as a reported claim")
        kept[c.key] = GroundedClaim(c.key, c.text, c.lens, cls, basis, contradicted,
                                    outreach_eligible=basis != Basis.INDUSTRY_ASSUMPTION and not contradicted, refs=refs)
    return kept, notes


# ---------------------------------------------------------------- opportunities
@dataclass
class GroundedOpportunity:
    out: OpportunityOut
    current_claims: list[str]
    supporting_claims: list[str]
    dimensions: dict[str, dict]
    archetypes: list[str]
    gaps: list[GapOut]
    merged_from: list[str] = field(default_factory=list)
    outcomes: list[str] = field(default_factory=list)
    discovery: list[dict] = field(default_factory=list)       # {playbook, claims (keys), reason}
    mappings: list[dict] = field(default_factory=list)        # {module, kind, basis, claims (keys), reason}
    intervention: dict | None = None                          # {type, note, status: proposed}
    score: Decimal | None = None
    coverage: Decimal = Decimal("0")
    eligible: bool = False


def _score(o: GroundedOpportunity, cfg: ResearchConfig) -> None:
    o.score, o.coverage = weighted(o.dimensions, cfg.weights)
    o.eligible = (o.score is not None and o.score >= cfg.enrichment_threshold
                  and all(o.dimensions[d]["score"] is not None for d in cfg.required))


def _evidenced(keys: list[str], claims: dict[str, GroundedClaim]) -> list[str]:
    return list(dict.fromkeys(k for k in keys if k in claims and claims[k].company_evidenced))


def ground_mapping(o: OpportunityOut, claims: dict[str, GroundedClaim], *, priors: set[str], taxonomy: Taxonomy,
                   case_studies: bool) -> tuple[list[dict], list[dict], dict | None, list[str]]:
    """D-054: discovery entries need company evidence; a module mapping needs company evidence or, failing that, the
    industry's priority list (then it is an industry prior, never a company fact). Evidence-based mappings first."""
    notes: list[str] = []
    discovery: dict[str, dict] = {}
    for d in o.discovery:
        cited = _evidenced(d.claims, claims)
        if not cited:
            notes.append(f"{o.key} discovery {d.playbook}: dropped, it cites no surviving company evidence")
        elif d.playbook not in discovery:
            discovery[d.playbook] = {"playbook": d.playbook, "claims": cited, "reason": d.reason}
    mapped: dict[str, dict] = {}
    for m in o.mappings:
        kind = taxonomy.kind(m.module)
        if kind is None:
            notes.append(f"{o.key} mapping {m.module}: dropped, not a module in the taxonomy")
            continue
        cited = _evidenced(m.claims, claims)
        if cited:
            entry = {"module": m.module, "kind": kind, "basis": "evidence", "claims": cited, "reason": m.reason}
        elif m.module in priors:
            entry = {"module": m.module, "kind": kind, "basis": "industry_prior", "claims": [], "reason": m.reason}
        else:
            notes.append(f"{o.key} mapping {m.module}: dropped, no company evidence and not an industry priority")
            continue
        if m.module not in mapped or (entry["basis"] == "evidence" and mapped[m.module]["basis"] != "evidence"):
            mapped[m.module] = entry
    mappings = sorted(mapped.values(), key=lambda x: x["basis"] != "evidence")
    intervention = None
    if o.intervention:
        if o.intervention.type == Intervention.CASE_STUDY and not case_studies:
            notes.append(f"{o.key} intervention: a case study was proposed but the registry has none; dropped")
        else:
            intervention = {"type": o.intervention.type.value, "note": o.intervention.note, "status": "proposed"}
    return list(discovery.values()), mappings, intervention, notes


def ground_opportunities(out: ResearchOutput, claims: dict[str, GroundedClaim], *, archetypes: set[str],
                         cfg: ResearchConfig, priors: set[str] = frozenset(), taxonomy: Taxonomy | None = None,
                         case_studies: bool = True) -> tuple[list[GroundedOpportunity], list[str]]:
    taxonomy = taxonomy or load_taxonomy()
    kept: list[GroundedOpportunity] = []
    notes: list[str] = []
    for o in out.opportunities:
        current = [k for k in o.current_state_claims if k in claims]
        if not any(claims[k].company_evidenced for k in current):
            notes.append(f"{o.key} '{o.title}': dropped, its current state rests on no company evidence")
            continue
        dims: dict[str, dict] = {}
        for name in OPPORTUNITY_DIMENSIONS:
            d: OppDimension = getattr(o.dimensions, name)
            cited = [k for k in d.claims if k in claims]
            score = d.score
            if score is not None and not cited:
                notes.append(f"{o.key} {name}: score {score} cited no surviving claim, recorded as unknown")
                score = None
            dims[name] = {"score": score, "rationale": d.rationale, "claims": cited}
        supporting = sorted({k for d in dims.values() for k in d["claims"]} - set(current))
        discovery, mappings, intervention, map_notes = ground_mapping(o, claims, priors=set(priors), taxonomy=taxonomy,
                                                                      case_studies=case_studies)
        notes += map_notes
        g = GroundedOpportunity(out=o, current_claims=current, supporting_claims=supporting, dimensions=dims,
                                archetypes=[a for a in o.archetypes if a in archetypes], gaps=list(o.gaps),
                                outcomes=[x.value for x in dict.fromkeys(o.outcomes)], discovery=discovery,
                                mappings=mappings, intervention=intervention)
        _score(g, cfg)
        kept.append(g)
    return merge(kept, cfg), notes


_STOP = {"the", "and", "for", "with", "from", "into", "that", "this", "their", "they", "are", "was", "were", "has", "have",
         "its", "via", "per", "not", "but", "than", "then", "when", "which", "who", "how", "all", "any", "more", "less"}


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", normalise(text)) if len(t) >= 3 and t not in _STOP}


def similarity(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    return len(ta & tb) / len(ta | tb) if ta and tb else 0.0


def same_opportunity(a: OpportunityOut, b: OpportunityOut, threshold: float) -> bool:
    """Same process, same underlying constraint and same outcome (FR-05; D-054: a shared commercial outcome counts)."""
    return (similarity(a.process, b.process) >= threshold and similarity(a.constraint, b.constraint) >= threshold
            and (a.category == b.category or bool(set(a.outcomes) & set(b.outcomes))
                 or similarity(a.desired_state, b.desired_state) >= threshold))


def merge(opps: list[GroundedOpportunity], cfg: ResearchConfig) -> list[GroundedOpportunity]:
    merged: list[GroundedOpportunity] = []
    for o in opps:
        target = next((m for m in merged if same_opportunity(m.out, o.out, float(cfg.merge_similarity))), None)
        if target is None:
            merged.append(o)
            continue
        target.merged_from.append(f"{o.out.key}: {o.out.title}")
        target.current_claims = list(dict.fromkeys(target.current_claims + o.current_claims))
        for name, d in o.dimensions.items():
            t = target.dimensions[name]
            if t["score"] is None or (d["score"] is not None and len(d["claims"]) > len(t["claims"])):
                target.dimensions[name] = d
        target.supporting_claims = sorted({k for d in target.dimensions.values() for k in d["claims"]} - set(target.current_claims))
        seen = {g.item.lower() for g in target.gaps}
        target.gaps += [g for g in o.gaps if g.item.lower() not in seen]
        target.archetypes = list(dict.fromkeys(target.archetypes + o.archetypes))
        target.outcomes = list(dict.fromkeys(target.outcomes + o.outcomes))
        have = {d["playbook"] for d in target.discovery}
        target.discovery += [d for d in o.discovery if d["playbook"] not in have]
        by_module = {m["module"]: m for m in target.mappings}
        for m in o.mappings:
            if m["module"] not in by_module or (m["basis"] == "evidence" and by_module[m["module"]]["basis"] != "evidence"):
                by_module[m["module"]] = m
        target.mappings = sorted(by_module.values(), key=lambda x: x["basis"] != "evidence")
        target.intervention = target.intervention or o.intervention
        _score(target, cfg)
    return merged
