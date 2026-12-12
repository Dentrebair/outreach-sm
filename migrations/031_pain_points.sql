-- D-074: research works from the operator's sheet instead of web searches. A company can have several pain points,
-- each with the page it was seen on and a quote copied from that page. Screening opens each linked page and checks
-- the quote is there; a found quote becomes evidence research can cite. LinkedIn posts cannot be opened, so a quote
-- pasted from one is stored as the operator's quote ('operator_quote', retrieval 'operator'), shown as unchecked.

CREATE TABLE engine_pain_points (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    campaign_id   uuid NOT NULL REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    company_id    uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    upload_id     uuid REFERENCES engine_uploads(id) ON DELETE CASCADE,
    seq           smallint NOT NULL CHECK (seq >= 1),           -- order in the sheet
    line          integer,                                      -- the sheet row it came from
    text          text NOT NULL,
    evidence_type text,                                         -- as the operator wrote it: job posting, LinkedIn post, news...
    url           text,
    quote         text,
    said_on       date,
    angle         text,                                         -- how we could help: a hint for the drafts, never a fact
    -- unchecked: not looked at yet; no_link / no_quote: a hint only; found: the quote is on the page (or, with no quote,
    -- the page names the company); not_found: the page does not hold the quote; unreadable: the page could not be opened;
    -- pasted: a LinkedIn quote from the sheet, stored as the operator's quote and not checked by the app.
    status        text NOT NULL DEFAULT 'unchecked' CHECK (status IN
                      ('unchecked','no_link','no_quote','found','not_found','unreadable','pasted')),
    status_note   text,
    evidence_id   uuid REFERENCES engine_evidence(id) ON DELETE SET NULL,
    checked_at    timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (campaign_id, company_id, seq)
);
CREATE INDEX engine_pain_points_company ON engine_pain_points(company_id);

-- Challenges uploaded before D-074 become each company's first pain point (screening has already looked at them).
INSERT INTO engine_pain_points(campaign_id, company_id, upload_id, seq, text, url, said_on, status, checked_at)
SELECT campaign_id, company_id, upload_id, 1, challenge, challenge_url, challenge_date,
       CASE WHEN challenge_url IS NULL THEN 'no_link' ELSE 'unchecked' END,
       CASE WHEN challenge_url IS NULL THEN now() END
FROM engine_company_notes WHERE challenge IS NOT NULL;

ALTER TABLE engine_evidence DROP CONSTRAINT engine_evidence_source_type_check;
ALTER TABLE engine_evidence ADD CONSTRAINT engine_evidence_source_type_check CHECK (source_type IN
    ('maps_listing','maps_review','owner_update','job_posting','homepage','google_review','trustpilot_review','search_result',
     'company_page','linked_page','operator_quote'));
ALTER TABLE engine_evidence DROP CONSTRAINT engine_evidence_retrieval_status_check;
ALTER TABLE engine_evidence ADD CONSTRAINT engine_evidence_retrieval_status_check
    CHECK (retrieval_status IN ('fetched','snippet','api','operator'));
