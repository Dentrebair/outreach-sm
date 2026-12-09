-- Phase 2 of the new pipeline: research and opportunities (FR-04, FR-05, D-029, D-038, D-041, D-042, D-047).

-- Evidence freshness and reuse. Web pages are keyed by a normalised URL so each page is stored once and the richest copy
-- kept (AT-63). Stale evidence that is collected again is superseded, never deleted (AT-20: history kept).
ALTER TABLE engine_evidence
    ADD COLUMN url_key        text,                 -- normalised URL, web pages only (homepage, search_result)
    ADD COLUMN fresh_until    date,                 -- D-029 by evidence type; NULL = dated history, never stale
    ADD COLUMN superseded_at  timestamptz;          -- set when a newer collection of the same type replaced it
CREATE UNIQUE INDEX engine_evidence_page_idx ON engine_evidence(company_id, url_key)
    WHERE url_key IS NOT NULL AND superseded_at IS NULL;
CREATE INDEX engine_evidence_current_idx ON engine_evidence(company_id) WHERE superseded_at IS NULL;

-- One row per research run on a company: lenses chosen, searches made, and the "nothing solid" outcome (AT-64).
CREATE TABLE engine_company_research (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id       uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    campaign_id      uuid NOT NULL REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    task_id          uuid REFERENCES engine_research_tasks(id) ON DELETE SET NULL,
    version          integer NOT NULL,
    priority_lenses  jsonb NOT NULL,
    queries          jsonb NOT NULL DEFAULT '[]',
    opportunities    integer NOT NULL,
    nothing_solid    jsonb,                          -- {closest_signal, reason} when no opportunity holds up
    notes            jsonb NOT NULL DEFAULT '[]',
    model            text,
    prompt_version   text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (company_id, version)
);

-- Claims about a company, each with one lens and one classification (FR-04, D-041). Evidence links carry the quoted
-- text that code checked against the stored excerpt, and whether the source supports or contradicts the claim.
CREATE TABLE engine_claims (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id         uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    research_id        uuid NOT NULL REFERENCES engine_company_research(id) ON DELETE CASCADE,
    text               text NOT NULL,
    lens               text NOT NULL CHECK (lens IN
                           ('money','information','work','decisions','customers','exceptions','capacity','compliance')),
    classification     text NOT NULL CHECK (classification IN
                           ('verified_fact','reported_claim','inference','hypothesis','estimate')),
    basis              text NOT NULL CHECK (basis IN
                           ('company_statement','customer_experience','advertised_hiring','third_party','industry_assumption','mixed')),
    contradicted       boolean NOT NULL DEFAULT false,
    outreach_eligible  boolean NOT NULL,             -- industry assumptions and contradicted claims never reach outreach (AT-14)
    created_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX engine_claims_company_idx ON engine_claims(company_id);

CREATE TABLE engine_claim_evidence (
    claim_id     uuid NOT NULL REFERENCES engine_claims(id) ON DELETE CASCADE,
    evidence_id  uuid NOT NULL REFERENCES engine_evidence(id) ON DELETE CASCADE,
    relation     text NOT NULL CHECK (relation IN ('supports','contradicts')),
    quote        text NOT NULL,
    PRIMARY KEY (claim_id, evidence_id, relation)
);

-- Opportunities, scored independently of the company (CR-001 §7). States per D-042; Phase 2 creates candidates.
CREATE TABLE engine_opportunities (
    id                       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id               uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    campaign_id              uuid NOT NULL REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    research_id              uuid NOT NULL REFERENCES engine_company_research(id) ON DELETE CASCADE,
    title                    text NOT NULL,
    category                 text NOT NULL CHECK (category IN (
                                 'problem_resolution','revenue_recovery','cost_optimization','capacity_expansion',
                                 'capability_unlock','risk_reduction','requirement_fulfilment','customer_experience',
                                 'decision_acceleration','investment_optimization')),
    process                  text NOT NULL,
    constraint_text          text NOT NULL,
    current_state            text NOT NULL,
    desired_state            text NOT NULL,
    gap                      text NOT NULL,
    awareness                text CHECK (awareness IN ('unaware','aware','seeking')),
    value_hypothesis         text NOT NULL,
    alternative_explanations jsonb NOT NULL DEFAULT '[]',
    existing_solutions       jsonb NOT NULL DEFAULT '[]',
    non_ai_alternatives      jsonb NOT NULL DEFAULT '[]',
    archetypes               jsonb NOT NULL DEFAULT '[]',
    dimensions               jsonb NOT NULL,
    score                    numeric(5,1),           -- null when no dimension is known
    coverage                 numeric(4,3) NOT NULL,
    enrichment_eligible      boolean NOT NULL,       -- score >= threshold with the required dimensions known
    merged_from              jsonb NOT NULL DEFAULT '[]',
    state                    text NOT NULL DEFAULT 'candidate' CHECK (state IN
                                 ('candidate','ready_for_review','approved','sent','closed','monitor','rejected')),
    termination_reason       text,
    created_at               timestamptz NOT NULL DEFAULT now(),
    updated_at               timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX engine_opportunities_company_idx ON engine_opportunities(company_id, state);

CREATE TABLE engine_opportunity_claims (
    opportunity_id  uuid NOT NULL REFERENCES engine_opportunities(id) ON DELETE CASCADE,
    claim_id        uuid NOT NULL REFERENCES engine_claims(id) ON DELETE CASCADE,
    role            text NOT NULL CHECK (role IN ('current_state','supporting')),
    PRIMARY KEY (opportunity_id, claim_id, role)
);

-- Missing information per opportunity, graded without external research (CR-001 §8, D-041).
CREATE TABLE engine_intelligence_gaps (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    opportunity_id  uuid NOT NULL REFERENCES engine_opportunities(id) ON DELETE CASCADE,
    item            text NOT NULL,
    severity        text NOT NULL CHECK (severity IN ('critical','material','optional','private')),
    reason          text NOT NULL
);
CREATE INDEX engine_intelligence_gaps_opp_idx ON engine_intelligence_gaps(opportunity_id);
