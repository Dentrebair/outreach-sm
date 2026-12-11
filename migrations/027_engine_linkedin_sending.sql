-- D-063 (L3): sending on the LinkedIn route. After the operator approves the note, the first message and the email
-- together, the app sends the connection request through a one-person ReachHunt campaign ('inviting', then 'invited'
-- once ReachHunt reports it sent). Accepted at any time before the 4-hour wait ends: the first message goes at once
-- ('accepted', then 'messaged'). A reply ends the email path ('replied'). No acceptance, or no reply to the message,
-- within its 4 hours: the address is found and the approved email sent ('emailing', then 'emailed' or 'no_address').

ALTER TABLE engine_linkedin_outreach DROP CONSTRAINT engine_linkedin_outreach_state_check;
ALTER TABLE engine_linkedin_outreach ADD CONSTRAINT engine_linkedin_outreach_state_check
    CHECK (state IN ('queued', 'adding', 'email_only', 'failed',
                     'planned', 'inviting', 'invited', 'accepted', 'messaged', 'replied',
                     'emailing', 'emailed', 'no_address', 'withdrawn'));

ALTER TABLE engine_linkedin_outreach
    ADD COLUMN rh_campaign_id     text,          -- the one-person ReachHunt campaign that sends the request
    ADD COLUMN invite_state       text,          -- ReachHunt's inviteState for the person, as last read
    ADD COLUMN inviting_at        timestamptz,   -- campaign started (counts against the daily request limit)
    ADD COLUMN invited_at         timestamptz,   -- ReachHunt sent the request
    ADD COLUMN accept_due_at      timestamptz,   -- invited_at + engine.linkedin.send.accept_wait_hours
    ADD COLUMN accepted_at        timestamptz,   -- when the app saw the acceptance
    ADD COLUMN conversation_id    text,
    ADD COLUMN message_attempt_at timestamptz,   -- the first message was handed to ReachHunt (guards against sending twice)
    ADD COLUMN message_id         text,
    ADD COLUMN messaged_at        timestamptz,
    ADD COLUMN reply_due_at       timestamptz,   -- messaged_at + engine.linkedin.send.reply_wait_hours
    ADD COLUMN replied_at         timestamptz,
    ADD COLUMN emailing_at        timestamptz,   -- LinkedIn got no answer in time: the email path started
    ADD COLUMN emailed_at         timestamptz,
    ADD COLUMN waiting_for        text;          -- what the next step waits for, in words the operator reads

DROP INDEX engine_linkedin_outreach_open;
CREATE INDEX engine_linkedin_outreach_open ON engine_linkedin_outreach(state)
    WHERE state IN ('queued', 'adding', 'planned', 'inviting', 'invited', 'accepted', 'messaged', 'emailing');

-- A LinkedIn-route draft may be approved before its address is known (D-063 step 6). The approval then binds the
-- texts but not the recipient: an address found later, rated valid and on the company's domain, is attached without a
-- new version. Any new version binds the recipient again; an address the operator types still needs a new approval.
ALTER TABLE engine_drafts ADD COLUMN recipient_bound boolean NOT NULL DEFAULT true;
