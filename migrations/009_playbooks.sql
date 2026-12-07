-- Operator playbooks: instructions added to the scope, email and image prompts. One is chosen per company.
CREATE TABLE playbooks (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name            text NOT NULL UNIQUE,
    status          text NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','PAUSED','ARCHIVED')),
    created_by      text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

-- Every edit is a new row; emails keep a link to the exact text that shaped them.
CREATE TABLE playbook_versions (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    playbook_id     uuid NOT NULL REFERENCES playbooks(id) ON DELETE CASCADE,
    version         integer NOT NULL,
    when_to_use     text NOT NULL,
    scope_instructions text NOT NULL DEFAULT '',
    email_instructions text NOT NULL DEFAULT '',
    image_instructions text NOT NULL DEFAULT '',
    sha256          text NOT NULL,
    created_by      text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (playbook_id, version)
);

ALTER TABLE prospects ADD COLUMN playbook_version_id uuid REFERENCES playbook_versions(id);
ALTER TABLE opportunities ADD COLUMN playbook_version_id uuid REFERENCES playbook_versions(id);
ALTER TABLE opportunities ADD COLUMN design_variant text NOT NULL DEFAULT 'primary';

-- Try-outs of a playbook on an already-researched company. Nothing here is sent or becomes an opportunity.
CREATE TABLE playbook_previews (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    playbook_version_id uuid NOT NULL REFERENCES playbook_versions(id) ON DELETE CASCADE,
    prospect_id     uuid NOT NULL REFERENCES prospects(id) ON DELETE CASCADE,
    status          text NOT NULL CHECK (status IN ('RUNNING','DONE','FAILED')),
    result          jsonb,
    error           text,
    cost_usd        numeric,
    created_by      text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz
);
CREATE INDEX playbook_previews_version_idx ON playbook_previews(playbook_version_id);
