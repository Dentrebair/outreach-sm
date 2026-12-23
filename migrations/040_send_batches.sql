-- D-135: Send selected runs as a batch the worker finishes. The click approves what was on the operator's screen; the
-- worker sends each part, first finding an email address where there is none, and the list page shows a progress ring.
CREATE TABLE IF NOT EXISTS engine_send_batches (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    campaign_id  uuid NOT NULL REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    channels     text[] NOT NULL,
    created_by   text NOT NULL,
    dismissed_at timestamptz,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS engine_send_batches_campaign ON engine_send_batches (campaign_id, created_at DESC);

-- One row per company and channel. `outcome` is set by the worker (email) or the click (a refusal): sent, dry_run,
-- unconfirmed, queued (waits for LinkedIn per the wait setting), refused, no_address. LinkedIn rows read their state
-- from engine_linkedin_outreach.
CREATE TABLE IF NOT EXISTS engine_send_batch_items (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    batch_id        uuid NOT NULL REFERENCES engine_send_batches(id) ON DELETE CASCADE,
    opportunity_id  uuid NOT NULL REFERENCES engine_opportunities(id) ON DELETE CASCADE,
    draft_id        uuid NOT NULL REFERENCES engine_drafts(id) ON DELETE CASCADE,
    company_name    text NOT NULL,
    channel         text NOT NULL CHECK (channel IN ('linkedin', 'email')),
    outcome         text CHECK (outcome IN ('sent', 'dry_run', 'unconfirmed', 'queued', 'refused', 'no_address')),
    detail          text,
    lookups         smallint NOT NULL DEFAULT 0,   -- address searches the worker started for this email (at most 2)
    updated_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (batch_id, opportunity_id, channel)
);
CREATE INDEX IF NOT EXISTS engine_send_batch_items_open ON engine_send_batch_items (channel) WHERE outcome IS NULL;
