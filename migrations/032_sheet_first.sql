-- D-088: an uploaded sheet goes straight from its own pain points (or its automation suggestions) to contacts and
-- drafts; the app no longer researches, verifies or searches for companies.

-- A company from a sheet may have no website: the company name is the only required value.
ALTER TABLE engine_companies DROP CONSTRAINT IF EXISTS engine_companies_check1;

-- Columns of the sheet the app has no field for, kept per company as the operator's context for the drafts.
ALTER TABLE engine_company_notes ADD COLUMN extra jsonb NOT NULL DEFAULT '{}'::jsonb;

-- A sheet row is either a pain point (with its link and quote) or an automation the operator suggests (with why it fits).
ALTER TABLE engine_pain_points ADD COLUMN kind text NOT NULL DEFAULT 'pain_point'
    CHECK (kind IN ('pain_point','automation'));

-- Which sheet row an opportunity was made from: an evidenced pain point, or an automation offer (no company fact).
ALTER TABLE engine_opportunities ADD COLUMN sheet_offer text CHECK (sheet_offer IN ('pain_point','automation'));
