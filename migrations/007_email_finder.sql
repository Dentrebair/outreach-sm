-- Email finding by pattern guessing (Reacher) and API-triggered ReachHunt email find.
ALTER TABLE contacts
    ADD COLUMN email_finder_at            timestamptz,   -- last pattern search; not repeated within contacts.finder_recheck_days
    ADD COLUMN email_finder_note          text,          -- what was tried and why it stopped
    ADD COLUMN reachhunt_find_requested_at timestamptz;  -- when the agent asked ReachHunt to find this lead's email
