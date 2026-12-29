-- D-150: a follow-up Send (Send now, Send to selected, Send all now) is remembered as a batch, so the Follow-ups page
-- shows a progress bar of how many went and how many failed. Each item's state is read from engine_followups.
CREATE TABLE IF NOT EXISTS engine_followup_batches (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    created_by   text NOT NULL,
    dismissed_at timestamptz,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS engine_followup_batches_recent ON engine_followup_batches (created_at DESC);

CREATE TABLE IF NOT EXISTS engine_followup_batch_items (
    batch_id   uuid NOT NULL REFERENCES engine_followup_batches(id) ON DELETE CASCADE,
    draft_id   uuid NOT NULL REFERENCES engine_drafts(id) ON DELETE CASCADE,
    step       smallint NOT NULL CHECK (step BETWEEN 1 AND 4),
    PRIMARY KEY (batch_id, draft_id, step)
);
