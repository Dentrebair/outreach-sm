-- D-114: the operator's own sends, follow-ups outside the thread, and finished companies moved to Contacts.

-- An email the operator sent themself, recorded with "Already sent": an outbox row so replies to it are matched and
-- follow-ups count it. Nothing is sent for it and it uses none of the app's daily limit.
ALTER TABLE outbox ADD COLUMN manual boolean NOT NULL DEFAULT false;

-- A LinkedIn message the operator sent themself: the app sends nothing on LinkedIn for that person and cannot see
-- their reply there (the operator marks it).
ALTER TABLE engine_linkedin_outreach ADD COLUMN sent_by_hand boolean NOT NULL DEFAULT false;

-- A follow-up to an email the app has no thread for goes as a new email: its subject, and the AI's suggestion.
ALTER TABLE engine_followups ADD COLUMN subject text, ADD COLUMN ai_subject text;

-- Finished companies moved off Ranked opportunities to Contacts. Their follow-ups, replies and LinkedIn steps go on.
ALTER TABLE engine_campaign_companies ADD COLUMN moved_at timestamptz, ADD COLUMN moved_by text;
CREATE INDEX engine_campaign_companies_moved ON engine_campaign_companies (moved_at) WHERE moved_at IS NOT NULL;
