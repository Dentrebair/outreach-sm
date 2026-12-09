-- Phase 1 of the new pipeline: source and screen (D-040, D-042, D-043, D-046).

-- Company record from Maps or CSV, and the identity check (AT-10: ambiguous matches go to manual review).
ALTER TABLE engine_companies
    ADD COLUMN website          text,
    ADD COLUMN phone            text,
    ADD COLUMN address          text,
    ADD COLUMN city             text,
    ADD COLUMN latitude         double precision,
    ADD COLUMN longitude        double precision,
    ADD COLUMN categories       jsonb NOT NULL DEFAULT '[]',
    ADD COLUMN industry         text,              -- registry key, an inference from Maps categories (labelled)
    ADD COLUMN archetypes       jsonb NOT NULL DEFAULT '[]',
    ADD COLUMN maps_record      jsonb,             -- the Place record from Maps (reviews without reviewer identities)
    ADD COLUMN search_term      text,              -- the Maps term that found it
    ADD COLUMN identity_status  text NOT NULL DEFAULT 'confirmed' CHECK (identity_status IN ('confirmed','needs_review')),
    ADD COLUMN identity_note    text;
CREATE INDEX engine_companies_identity_idx ON engine_companies(identity_status) WHERE identity_status <> 'confirmed';

-- Evidence: one row per stored source excerpt. Reviewer identities are never stored (D-040, AT-72).
CREATE TABLE engine_evidence (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id        uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    task_id           uuid REFERENCES engine_research_tasks(id) ON DELETE SET NULL,
    source_type       text NOT NULL CHECK (source_type IN (
                          'maps_listing','maps_review','owner_update','job_posting','homepage','google_review',
                          'trustpilot_review','search_result')),
    url               text NOT NULL,
    publisher         text,
    title             text,
    published_at      date,
    retrieved_at      timestamptz NOT NULL DEFAULT now(),
    retrieval_status  text NOT NULL CHECK (retrieval_status IN ('fetched','snippet','api')),
    excerpt           text NOT NULL,
    content_hash      text NOT NULL,
    is_mock           boolean NOT NULL DEFAULT false,
    UNIQUE (company_id, url, content_hash)
);
CREATE INDEX engine_evidence_company_idx ON engine_evidence(company_id, source_type);

-- Screening assessments, versioned per company (D-043). Scores come from the model per dimension; the weighted
-- score, coverage and route are computed by code.
CREATE TABLE engine_company_assessments (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id        uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    campaign_id       uuid NOT NULL REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    task_id           uuid REFERENCES engine_research_tasks(id) ON DELETE SET NULL,
    version           integer NOT NULL,
    dimensions        jsonb NOT NULL,
    score             numeric(5,1),                  -- null when no dimension was assessed (AT-02)
    coverage          numeric(4,3) NOT NULL,
    route             text NOT NULL CHECK (route IN
                          ('research','deprioritised','targeted_search','insufficient_evidence','monitor','inactive')),
    promising_signal  text,
    notes             jsonb NOT NULL DEFAULT '[]',
    model             text,
    prompt_version    text,
    created_at        timestamptz NOT NULL DEFAULT now(),
    UNIQUE (company_id, version)
);
