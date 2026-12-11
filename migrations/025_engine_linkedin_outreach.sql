-- D-063 (L1): LinkedIn first, email only when LinkedIn gets no answer. After the buyer is chosen, ReachHunt's free
-- people search looks for exactly one LinkedIn member on the company's domain whose name matches, and a second free
-- search with ReachHunt's "posted on LinkedIn recently" filter says whether they are active. Active and confirmed by
-- full name: the LinkedIn route ('planned'). Anything else: the email route, as today ('email_only' or 'failed').
-- One row per buyer and opportunity; the later phases (L3, L4) move it through the sending states.

CREATE TABLE engine_linkedin_outreach (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    opportunity_id  uuid NOT NULL REFERENCES engine_opportunities(id) ON DELETE CASCADE,
    contact_id      uuid NOT NULL REFERENCES engine_contacts(id) ON DELETE CASCADE,
    state           text NOT NULL DEFAULT 'queued'
                    CHECK (state IN ('queued', 'adding', 'email_only', 'failed',
                                     'planned', 'invited', 'accepted', 'messaged', 'replied', 'emailed', 'withdrawn')),
    route           text CHECK (route IN ('linkedin', 'email')),   -- null until the check decides
    reason          text,                          -- why this route, in words the operator reads
    member_id       text,                          -- the LinkedIn member the search matched
    recent_activity boolean,                       -- passed ReachHunt's "posted recently" filter
    lead_id         text,                          -- the ReachHunt lead, once added (1,000 credits for a new one)
    profile_url     text,
    credits         integer NOT NULL DEFAULT 0,    -- ReachHunt credits this check used
    started_at      timestamptz,                   -- left the queue (counts against the daily limit)
    decided_at      timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (opportunity_id, contact_id)
);
CREATE INDEX engine_linkedin_outreach_open ON engine_linkedin_outreach(state) WHERE state IN ('queued', 'adding');
