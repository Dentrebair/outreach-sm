-- Every source examined for a prospect, including ones that yielded no evidence, so a resumed
-- or repeated investigation never fetches and extracts the same page twice.
CREATE TABLE prospect_sources (
    prospect_id  uuid NOT NULL REFERENCES prospects(id) ON DELETE CASCADE,
    url_hash     text NOT NULL,
    url          text NOT NULL,
    outcome      text NOT NULL,   -- EVIDENCE, NOT_ABOUT_COMPANY, TOO_SHORT, EXTRACTION_FAILED, NO_ITEMS
    examined_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (prospect_id, url_hash)
);
