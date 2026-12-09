-- Phase 5b: sending approved engine drafts through the existing Hostinger path, reconciliation, replies and outcomes
-- (FR-11, FR-13, D-002, D-027, D-053). The legacy `outbox`, mailbox counters, suppressions and mailbox events are
-- shared, so the per-mailbox and global daily limits cover both pipelines and one monitor reads every reply.

-- One send ledger: a row is either a legacy message or an engine draft, never both.
ALTER TABLE outbox ALTER COLUMN message_id DROP NOT NULL;
ALTER TABLE outbox ADD COLUMN engine_draft_id uuid REFERENCES engine_drafts(id) ON DELETE RESTRICT;
ALTER TABLE outbox ADD CONSTRAINT outbox_one_source CHECK (num_nonnulls(message_id, engine_draft_id) = 1);
CREATE INDEX outbox_engine_draft_idx ON outbox(engine_draft_id) WHERE engine_draft_id IS NOT NULL;

-- A person keeps the mailbox that first wrote to them; new people rotate across the authorised mailboxes.
ALTER TABLE engine_contacts ADD COLUMN mailbox_id uuid REFERENCES mailboxes(id);

-- A confirmed send consumes the approval; reconciliation that finds no copy re-activates it.
ALTER TABLE engine_draft_approvals DROP CONSTRAINT engine_draft_approvals_status_check;
ALTER TABLE engine_draft_approvals ADD CONSTRAINT engine_draft_approvals_status_check
    CHECK (status IN ('active','invalidated','consumed'));
DROP INDEX engine_one_active_approval;
CREATE UNIQUE INDEX engine_one_active_approval ON engine_draft_approvals(draft_id) WHERE status IN ('active','consumed');

-- `sent`: the provider accepted it (or the operator recorded sending it elsewhere). A sent draft never changes again.
ALTER TABLE engine_drafts DROP CONSTRAINT engine_drafts_status_check;
ALTER TABLE engine_drafts ADD CONSTRAINT engine_drafts_status_check
    CHECK (status IN ('ready','blocked','approved','rejected','sent'));
ALTER TABLE engine_drafts ADD COLUMN sent_at timestamptz,
                          ADD COLUMN sent_via text CHECK (sent_via IN ('hostinger','elsewhere'));

-- FR-13 outcomes. A reply or bounce may suggest one; only the operator records it. The first closes the opportunity;
-- later ones (a meeting, then a pilot) are added to the history.
CREATE TABLE engine_outcomes (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    opportunity_id   uuid NOT NULL REFERENCES engine_opportunities(id) ON DELETE CASCADE,
    outcome          text NOT NULL CHECK (outcome IN ('no_response','positive_response','problem_confirmed','problem_denied',
                     'already_solved','no_budget','wrong_contact','later_timing','meeting','pilot','closed_deal',
                     'opted_out','bounced')),
    note             text,
    mailbox_event_id uuid REFERENCES mailbox_events(id),
    recorded_by      text NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX engine_outcomes_opportunity_idx ON engine_outcomes(opportunity_id, created_at);
