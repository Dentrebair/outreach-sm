-- ReachHunt: email enrichment via a lead list (operator clicks "Enrich email"), and an
-- operator-approved lead list that the operator's own ReachHunt DM campaign targets.

ALTER TABLE contacts
    ADD COLUMN linkedin_handle         text,
    ADD COLUMN reachhunt_lead_id       text,
    ADD COLUMN linkedin_platform_id    text,
    ADD COLUMN enrichment_status       text NOT NULL DEFAULT 'NOT_REQUESTED'
        CHECK (enrichment_status IN ('NOT_REQUESTED','REQUESTED','FOUND','NOT_FOUND','NO_PROFILE')),
    ADD COLUMN enrichment_requested_at timestamptz,
    ADD COLUMN dm_list_added_at        timestamptz,
    ADD COLUMN reachhunt_removed_at    timestamptz;

CREATE INDEX contacts_linkedin_handle_idx ON contacts(lower(linkedin_handle));
