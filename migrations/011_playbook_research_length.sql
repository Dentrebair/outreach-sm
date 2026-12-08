-- Playbooks also say what research should look for, and may set their own email length (checked by code).
ALTER TABLE playbook_versions ADD COLUMN research_focus text NOT NULL DEFAULT '';
ALTER TABLE playbook_versions ADD COLUMN email_min_words integer;
ALTER TABLE playbook_versions ADD COLUMN email_max_words integer;
ALTER TABLE playbook_versions ADD CONSTRAINT playbook_word_range CHECK (
    (email_min_words IS NULL AND email_max_words IS NULL)
    OR (email_min_words >= 40 AND email_max_words <= 160 AND email_max_words - email_min_words >= 10));
