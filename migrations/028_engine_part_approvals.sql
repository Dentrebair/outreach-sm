-- D-063 (operator, 2026-12-11): the LinkedIn DM and the email are approved and rejected separately. An approval row now
-- belongs to one part: 'email' (subject, body, image when ticked, recipient when bound; the hash drafts had before
-- LinkedIn texts existed) or 'linkedin' (the connection note and first message). The connection request and first
-- message need the LinkedIn approval; the email needs the email approval. Rejecting one part records the operator's
-- reason, voids that part's approval and blocks it until a new version of that part (edited or regenerated, the
-- reason given to the model); rejecting the whole prospect is the existing draft rejection.

ALTER TABLE engine_draft_approvals ADD COLUMN part text NOT NULL DEFAULT 'email' CHECK (part IN ('email', 'linkedin'));
DROP INDEX engine_one_active_approval;
CREATE UNIQUE INDEX engine_one_active_approval ON engine_draft_approvals(draft_id, part) WHERE status IN ('active', 'consumed');

ALTER TABLE engine_drafts
    ADD COLUMN email_rejected_reason    text,    -- the operator rejected this email text; cleared by a new email version
    ADD COLUMN linkedin_rejected_reason text;    -- the same for the LinkedIn note and first message
