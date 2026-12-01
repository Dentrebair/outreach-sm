-- Where a contact came from: agent research or the operator's import file.
ALTER TABLE contacts ADD COLUMN origin text NOT NULL DEFAULT 'research' CHECK (origin IN ('research','operator_import'));
