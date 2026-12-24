-- D-140: Send selected reports what it did not redo, and one tick covers the countries whose cold-email rules the
-- operator checks.
--  * engine_send_batch_items.outcome gains 'earlier': that part was already sent, or is already on its way from an
--    earlier Send; the row says what happened and when, and nothing is redone.
--  * engine_draft_approvals.jurisdiction_ack keeps the operator's tick for a "review" country with the approval, so
--    an email sent later by the worker (Send selected, or after LinkedIn's turn) is checked against it.
ALTER TABLE engine_send_batch_items DROP CONSTRAINT IF EXISTS engine_send_batch_items_outcome_check;
ALTER TABLE engine_send_batch_items ADD CONSTRAINT engine_send_batch_items_outcome_check
    CHECK (outcome IN ('sent', 'dry_run', 'unconfirmed', 'queued', 'refused', 'no_address', 'earlier'));

ALTER TABLE engine_draft_approvals ADD COLUMN IF NOT EXISTS jurisdiction_ack boolean NOT NULL DEFAULT false;
