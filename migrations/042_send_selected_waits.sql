-- D-143: Send selected on a company that has no drafts yet starts it (as Run selected does) and remembers the click
-- here. The worker sends its LinkedIn DM and email, the normal way, as soon as its drafts are written; the click is the
-- approval of the drafts as first written. A row closes as 'handed' (its messages are then batch items) or 'refused'
-- (nobody to contact, a step stopped, moved to Contacts, or not drafted within a day), with the reason in detail.
CREATE TABLE IF NOT EXISTS engine_send_batch_waits (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    batch_id          uuid NOT NULL REFERENCES engine_send_batches(id) ON DELETE CASCADE,
    company_id        uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    company_name      text NOT NULL,
    jurisdiction_ack  boolean NOT NULL DEFAULT false,
    outcome           text CHECK (outcome IN ('handed', 'refused')),
    detail            text,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    UNIQUE (batch_id, company_id)
);
CREATE INDEX IF NOT EXISTS engine_send_batch_waits_open ON engine_send_batch_waits (created_at) WHERE outcome IS NULL;
