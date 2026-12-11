-- D-063 (L2): the LinkedIn connection note and the first LinkedIn message, written for buyers who take the LinkedIn
-- route and approved together with the email (one approval, one hash). Plain text, no image, no link. A draft
-- without them keeps the hash it had before (the texts join the hash only when present).

ALTER TABLE engine_drafts
    ADD COLUMN linkedin_note    text,                              -- the connection request note (at most 300 characters)
    ADD COLUMN linkedin_message text,                              -- the first message, sent once the request is accepted
    ADD COLUMN linkedin_claims  jsonb NOT NULL DEFAULT '[]';      -- the approved claims the two texts cite

ALTER TABLE engine_draft_versions
    ADD COLUMN linkedin_note    text,
    ADD COLUMN linkedin_message text;
