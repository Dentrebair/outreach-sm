-- Workflow images for engine drafts (D-058; D-016 stage 1, superseding D-041's deferral of images).
-- Every generation is kept with its brief and its independent vision review, passed or not. The image attached to a
-- draft is part of the approved content: its SHA-256 enters the draft's content hash, so changing the image voids an
-- approval exactly as an edit does.

CREATE TABLE engine_draft_images (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    draft_id       uuid NOT NULL REFERENCES engine_drafts(id) ON DELETE CASCADE,
    task_id        uuid REFERENCES engine_research_tasks(id) ON DELETE SET NULL,
    attempt        integer NOT NULL CHECK (attempt >= 1),
    sha256         text NOT NULL,
    media_type     text NOT NULL,
    bytes          bytea NOT NULL,
    width          integer NOT NULL,
    height         integer NOT NULL,
    alt_text       text NOT NULL,
    brief          jsonb NOT NULL,                      -- the exact strings the image may show, and what to draw
    prompt_sha256  text NOT NULL,
    prompt_version text,
    image_model    text,
    cost_usd       numeric(12, 6),
    review         jsonb NOT NULL,                      -- the vision model's transcription and findings
    problems       jsonb NOT NULL DEFAULT '[]'::jsonb,  -- why the review failed it (empty when passed)
    passed         boolean NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX engine_draft_images_draft_idx ON engine_draft_images (draft_id, created_at);

-- The image shown with the draft (null: none yet), and the operator's choice to send without one.
ALTER TABLE engine_drafts
    ADD COLUMN image_id     uuid REFERENCES engine_draft_images(id),
    ADD COLUMN image_sha256 text,
    ADD COLUMN image_waived boolean NOT NULL DEFAULT false;

ALTER TABLE engine_draft_versions ADD COLUMN image_sha256 text;
