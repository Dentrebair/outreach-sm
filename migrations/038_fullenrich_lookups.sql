-- D-120: FullEnrich finds a work email from a name and the company, for people ReachHunt could not find
-- (not on LinkedIn, or its email search came back empty). Its lookups share engine_email_lookups.
ALTER TABLE engine_email_lookups DROP CONSTRAINT engine_email_lookups_provider_check;
ALTER TABLE engine_email_lookups ADD CONSTRAINT engine_email_lookups_provider_check
    CHECK (provider IN ('reachhunt', 'fullenrich'));
ALTER TABLE engine_email_lookups ADD COLUMN IF NOT EXISTS job_id text;       -- FullEnrich's enrichment_id
ALTER TABLE engine_contact_emails DROP CONSTRAINT engine_contact_emails_source_check;
ALTER TABLE engine_contact_emails ADD CONSTRAINT engine_contact_emails_source_check
    CHECK (source IN ('published', 'pattern', 'operator', 'reachhunt', 'fullenrich'));
