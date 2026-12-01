-- Inline infographic per message. The image's SHA-256 is part of the message content hash, so a new or removed
-- image invalidates approval exactly like a text edit.
ALTER TABLE messages ADD COLUMN image_sha256 text;
-- true when the operator deliberately removed the infographic and chose to send text-only
ALTER TABLE messages ADD COLUMN image_waived boolean NOT NULL DEFAULT false;

CREATE TABLE message_assets (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    message_id    uuid NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    sha256        text NOT NULL,
    media_type    text NOT NULL,
    bytes         bytea NOT NULL,
    width         integer,
    height        integer,
    cid           text NOT NULL DEFAULT 'infographic',
    alt_text      text NOT NULL,
    brief         jsonb NOT NULL,
    prompt_sha256 text NOT NULL,
    model         text,
    cost_usd      numeric,
    evaluation    jsonb,
    passed        boolean NOT NULL DEFAULT false,
    status        text NOT NULL DEFAULT 'CANDIDATE' CHECK (status IN ('CANDIDATE','ACTIVE','REPLACED','REJECTED')),
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX message_assets_message_idx ON message_assets(message_id);
CREATE UNIQUE INDEX one_active_asset ON message_assets(message_id) WHERE status = 'ACTIVE';
