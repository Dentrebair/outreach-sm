-- D-102: the operator's sheet can carry the outreach itself: an email subject and body, a LinkedIn connection note and
-- a first LinkedIn message, per company or per contact. The draft step uses them word for word instead of a model.
-- `contact_key` is the person_key of the contact named on the same row (NULL: for whoever is chosen).

CREATE TABLE engine_sheet_drafts (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    campaign_id       uuid NOT NULL REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    company_id        uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    upload_id         uuid NOT NULL REFERENCES engine_uploads(id) ON DELETE CASCADE,
    seq               integer NOT NULL,
    line              integer NOT NULL,
    contact_key       text,
    subject           text,
    body              text,
    linkedin_note     text,
    linkedin_message  text,
    created_at        timestamptz NOT NULL DEFAULT now(),
    UNIQUE (campaign_id, company_id, seq),
    CHECK (num_nonnulls(subject, body, linkedin_note, linkedin_message) > 0)
);

-- Which parts of a draft are the operator's sheet text: its checks warn instead of blocking (operator, 2026-12-14),
-- except a connection note over LinkedIn's limit. A full model regeneration of a part clears its flag.
ALTER TABLE engine_drafts ADD COLUMN sheet_email boolean NOT NULL DEFAULT false;
ALTER TABLE engine_drafts ADD COLUMN sheet_linkedin boolean NOT NULL DEFAULT false;
