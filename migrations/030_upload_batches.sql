-- D-071: an uploaded list is worked on in batches, in the order the sheet or text gave the companies.
-- position: the company's place in its list (1, 2, ...). released_at: when its batch was let into the pipeline; NULL
-- means it waits for the companies before it to have their drafts ready (or be left out).
ALTER TABLE engine_company_notes ADD COLUMN position integer, ADD COLUMN released_at timestamptz;

UPDATE engine_company_notes n SET position = r.rn, released_at = n.created_at
FROM (SELECT campaign_id, company_id,
             row_number() OVER (PARTITION BY campaign_id ORDER BY created_at, company_id) AS rn
      FROM engine_company_notes) r
WHERE r.campaign_id = n.campaign_id AND r.company_id = n.company_id;          -- lists added before D-071 were released whole

ALTER TABLE engine_company_notes ALTER COLUMN position SET NOT NULL,
    ADD CONSTRAINT engine_company_notes_position_check CHECK (position >= 1);
CREATE INDEX engine_company_notes_waiting_idx ON engine_company_notes(campaign_id, position) WHERE released_at IS NULL;
