-- D-068: the operator uploads companies with their challenges and up to four contacts each (.xlsx or .csv, one row per
-- contact). An upload makes its own campaign with a per-company budget (default $0.45). The challenge is the operator's
-- note: it steers research and is never stated as a fact; a linked page is stored as evidence only when it can be read
-- and names the company. Uploaded contacts are tied to the company by the operator ('operator_upload'), not by a source.

CREATE TABLE engine_uploads (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    campaign_id  uuid NOT NULL REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    filename     text NOT NULL,
    rows         integer NOT NULL,
    report       jsonb NOT NULL,                 -- {created, duplicate, needs_review, contacts, rejected: [[line, why]]}
    created_by   text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now()
);

-- What the operator said about one company in one campaign.
CREATE TABLE engine_company_notes (
    campaign_id     uuid NOT NULL REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    company_id      uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    upload_id       uuid NOT NULL REFERENCES engine_uploads(id) ON DELETE CASCADE,
    challenge       text,
    challenge_url   text,
    challenge_date  date,
    created_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (campaign_id, company_id)
);

-- The contacts an upload gave for a company, in the order the sheet listed them (position 1 to 4).
CREATE TABLE engine_upload_contacts (
    upload_id   uuid NOT NULL REFERENCES engine_uploads(id) ON DELETE CASCADE,
    company_id  uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    contact_id  uuid NOT NULL REFERENCES engine_contacts(id) ON DELETE CASCADE,
    position    smallint NOT NULL CHECK (position BETWEEN 1 AND 4),
    line        integer NOT NULL,
    PRIMARY KEY (upload_id, contact_id)
);
CREATE INDEX engine_upload_contacts_company ON engine_upload_contacts(company_id);

ALTER TABLE engine_contacts DROP CONSTRAINT engine_contacts_anchor_check;
ALTER TABLE engine_contacts ADD CONSTRAINT engine_contacts_anchor_check
    CHECK (anchor IN ('company_site','company_email','employer_on_profile','operator_upload'));
ALTER TABLE engine_contacts ADD COLUMN phone text;

-- The page the operator linked for a challenge, when it could be read and names the company.
ALTER TABLE engine_evidence DROP CONSTRAINT engine_evidence_source_type_check;
ALTER TABLE engine_evidence ADD CONSTRAINT engine_evidence_source_type_check CHECK (source_type IN
    ('maps_listing','maps_review','owner_update','job_posting','homepage','google_review','trustpilot_review','search_result',
     'company_page','linked_page'));
