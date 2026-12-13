-- D-090: deleting companies from an uploaded list keeps each email that really went out, detached from its deleted
-- draft, so bounces and opt-outs (matched by recipient) still reach the suppression list.
ALTER TABLE outbox DROP CONSTRAINT IF EXISTS outbox_one_source;
ALTER TABLE outbox ADD CONSTRAINT outbox_one_source CHECK (num_nonnulls(message_id, engine_draft_id) <= 1);
