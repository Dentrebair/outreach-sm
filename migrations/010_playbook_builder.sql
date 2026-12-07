-- Playbooks are generated from one instruction the operator writes, then confirmed by the operator.
ALTER TABLE playbook_versions ADD COLUMN operator_instructions text;

-- A generated proposal awaiting the operator's confirmation. Confirming saves exactly what was shown.
CREATE TABLE playbook_drafts (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    playbook_id     uuid REFERENCES playbooks(id) ON DELETE CASCADE,     -- NULL: a new playbook
    instructions    text NOT NULL,
    proposal        jsonb NOT NULL,
    model           text,
    status          text NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','CONFIRMED','DISCARDED')),
    created_by      text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    decided_at      timestamptz
);
