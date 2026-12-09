-- Phase 5: sales assessment, readiness, ranking, buyers, drafts, approval and export (FR-07, FR-08, FR-10, FR-11,
-- CR-001 §10 and §13, D-052). Contacts and drafts are engine tables: the legacy contacts and messages tables point at
-- the legacy companies and opportunities. The global `suppressions` table is shared (matched on email and domain).

-- Desire, Urgency and Trust are three fields on the opportunity (D-042); readiness L1-L3 and contact-pending are
-- attributes, not states (plan §4). All are set by code.
ALTER TABLE engine_opportunities
    ADD COLUMN desire          jsonb,
    ADD COLUMN urgency         jsonb,
    ADD COLUMN trust           jsonb,
    ADD COLUMN readiness       text CHECK (readiness IN ('L1','L2','L3')),
    ADD COLUMN readiness_notes jsonb NOT NULL DEFAULT '[]',
    ADD COLUMN contact_pending boolean NOT NULL DEFAULT false;

ALTER TABLE engine_opportunities DROP CONSTRAINT engine_opportunities_termination_check;
ALTER TABLE engine_opportunities ADD CONSTRAINT engine_opportunities_termination_check CHECK (termination_reason IS NULL OR
    termination_reason IN ('contradicted','adequate_solution','insufficient_evidence','no_change_needed','operator_rejected'));

-- A company page fetched for buyer discovery (team, about, contact): company-stated, keyed by URL like the homepage.
ALTER TABLE engine_evidence DROP CONSTRAINT engine_evidence_source_type_check;
ALTER TABLE engine_evidence ADD CONSTRAINT engine_evidence_source_type_check CHECK (source_type IN
    ('maps_listing','maps_review','owner_update','job_posting','homepage','google_review','trustpilot_review','search_result',
     'company_page'));

-- People tied to the company by a non-name anchor (D-038, AT-62): listed on the company's own site, a company-domain
-- email, or the company named as employer on a profile. Name-only matches are never stored (AT-42).
CREATE TABLE engine_contacts (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id       uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    full_name        text NOT NULL,
    name_key         text NOT NULL,
    role             text NOT NULL,
    anchor           text NOT NULL CHECK (anchor IN ('company_site','company_email','employer_on_profile')),
    evidence         jsonb NOT NULL,              -- [{evidence_id, url, quote}]: name and role verbatim in the source
    profile_url      text,
    verified_on      date NOT NULL,
    is_mock          boolean NOT NULL DEFAULT false,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (company_id, name_key)
);

-- Only an address a verifier accepted is VALID. A pattern guess that the mail server did not confirm, or any address on
-- a catch-all domain, never is (AT-41). NOT_VERIFIED: seen in a source, not yet checked.
CREATE TABLE engine_contact_emails (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    contact_id   uuid NOT NULL REFERENCES engine_contacts(id) ON DELETE CASCADE,
    email        text NOT NULL,
    status       text NOT NULL CHECK (status IN ('VALID','INVALID','ACCEPT_ALL','UNKNOWN','NOT_VERIFIED')),
    source       text NOT NULL CHECK (source IN ('published','pattern','operator')),
    provider     text,
    checked_at   timestamptz,
    note         text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (contact_id, email)
);

CREATE TABLE engine_opportunity_contacts (
    opportunity_id uuid NOT NULL REFERENCES engine_opportunities(id) ON DELETE CASCADE,
    contact_id     uuid NOT NULL REFERENCES engine_contacts(id) ON DELETE CASCADE,
    fit            text NOT NULL CHECK (fit IN ('owner_of_outcome','adjacent')),
    relevance      text NOT NULL,
    is_buyer       boolean NOT NULL DEFAULT false,
    task_id        uuid REFERENCES engine_research_tasks(id),
    created_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (opportunity_id, contact_id)
);
CREATE UNIQUE INDEX engine_one_buyer ON engine_opportunity_contacts(opportunity_id) WHERE is_buyer;

-- One draft per opportunity; edits are versions. The approval binds the SHA-256 of recipient, subject and body; any
-- edit makes a new version and voids it (AT-44).
CREATE TABLE engine_drafts (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    opportunity_id   uuid NOT NULL UNIQUE REFERENCES engine_opportunities(id) ON DELETE CASCADE,
    company_id       uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    campaign_id      uuid NOT NULL REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    task_id          uuid REFERENCES engine_research_tasks(id),
    contact_id       uuid REFERENCES engine_contacts(id),
    contact_email_id uuid REFERENCES engine_contact_emails(id),
    recipient        text,
    readiness        text NOT NULL CHECK (readiness IN ('L1','L2','L3')),
    subject          text NOT NULL,
    body             text NOT NULL,
    claims           jsonb NOT NULL,          -- [{claim_id, label, text, sources: [{url, quote}]}]: approved claims cited
    proof            jsonb NOT NULL DEFAULT '[]',
    arguments        jsonb NOT NULL,          -- desire, urgency, trust lines
    version          integer NOT NULL DEFAULT 1,
    content_hash     text NOT NULL,
    status           text NOT NULL CHECK (status IN ('ready','blocked','approved','rejected')),
    problems         jsonb NOT NULL DEFAULT '[]',
    model            text,
    prompt_version   text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX engine_drafts_campaign_idx ON engine_drafts(campaign_id, status);

CREATE TABLE engine_draft_versions (
    draft_id     uuid NOT NULL REFERENCES engine_drafts(id) ON DELETE CASCADE,
    version      integer NOT NULL,
    subject      text NOT NULL,
    body         text NOT NULL,
    recipient    text,
    content_hash text NOT NULL,
    edited_by    text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (draft_id, version)
);

CREATE TABLE engine_draft_approvals (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    draft_id           uuid NOT NULL REFERENCES engine_drafts(id) ON DELETE CASCADE,
    content_hash       text NOT NULL,
    approved_by        text NOT NULL,
    status             text NOT NULL DEFAULT 'active' CHECK (status IN ('active','invalidated')),
    invalidated_reason text,
    created_at         timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX engine_one_active_approval ON engine_draft_approvals(draft_id) WHERE status = 'active';
