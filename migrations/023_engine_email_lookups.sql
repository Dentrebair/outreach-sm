-- D-062: ReachHunt is the third way to find a buyer's email, used only after the first two failed: (1) an address
-- published on the company's own pages and (2) Reacher's check of the common address patterns with the mail server.
-- One row per buyer: what ReachHunt was asked, what it found and what it cost. ReachHunt work is asynchronous (an
-- import job, then an email search), so the row carries the state between runs of `dentrebair engine emails`.

ALTER TABLE engine_contact_emails DROP CONSTRAINT engine_contact_emails_source_check;
ALTER TABLE engine_contact_emails ADD CONSTRAINT engine_contact_emails_source_check
    CHECK (source IN ('published', 'pattern', 'operator', 'reachhunt'));

CREATE TABLE engine_email_lookups (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    contact_id      uuid NOT NULL REFERENCES engine_contacts(id) ON DELETE CASCADE,
    opportunity_id  uuid NOT NULL REFERENCES engine_opportunities(id) ON DELETE CASCADE,
    provider        text NOT NULL DEFAULT 'reachhunt' CHECK (provider IN ('reachhunt')),
    status          text NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued', 'adding', 'finding', 'found', 'not_found', 'failed')),
    reason          text NOT NULL,                 -- why the first two ways failed
    member_id       text,                          -- the LinkedIn member the people search matched
    lead_id         text,                          -- the ReachHunt lead, once added
    profile_url     text,
    email           text,
    email_status    text,
    credits         integer NOT NULL DEFAULT 0,    -- ReachHunt credits this lookup used
    detail          text,
    started_at      timestamptz,                   -- left the queue (counts against the daily limit)
    find_started_at timestamptz,
    finished_at     timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (contact_id, provider)
);
CREATE INDEX engine_email_lookups_open ON engine_email_lookups(status) WHERE status IN ('queued', 'adding', 'finding');
