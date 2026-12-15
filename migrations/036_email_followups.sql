-- D-112: email follow-ups, up to four per sent email, written by the AI from the operator's prompts and sent on the
-- operator's Send. Each sent follow-up is its own outbox row on the same draft, numbered 1 to 4 (the first email keeps
-- NULL), sent as a reply in the first email's thread. The days and prompts are a system control ('email_followups').

ALTER TABLE outbox ADD COLUMN engine_followup_step smallint
    CHECK (engine_followup_step IS NULL OR engine_followup_step BETWEEN 1 AND 4);

CREATE INDEX outbox_engine_followups ON outbox (engine_draft_id, engine_followup_step) WHERE engine_draft_id IS NOT NULL;

-- One row per follow-up the AI was asked to write: writing -> ready -> sent, or skipped (they replied, or the operator
-- skipped it) or failed (the AI could not write it; Regenerate tries again).
CREATE TABLE engine_followups (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    draft_id     uuid NOT NULL REFERENCES engine_drafts(id) ON DELETE CASCADE,
    step         smallint NOT NULL CHECK (step BETWEEN 1 AND 4),
    due_at       timestamptz NOT NULL,
    status       text NOT NULL DEFAULT 'writing' CHECK (status IN ('writing','ready','sent','skipped','failed')),
    body         text,
    edited       boolean NOT NULL DEFAULT false,
    model        text,
    facts        text,                      -- what the AI was given: numbers in the text must come from here
    error        text,
    approved_by  text,
    approved_at  timestamptz,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (draft_id, step)
);

CREATE INDEX engine_followups_open ON engine_followups (status, due_at) WHERE status IN ('writing','ready','failed');
