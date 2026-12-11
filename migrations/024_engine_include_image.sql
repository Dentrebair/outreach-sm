-- The operator decides per email whether the workflow image goes with it (operator, 2026-12-10): a tick box on the
-- draft. Unticked, the email carries no image and no image link, and neither is part of the approved content (hash).
-- New drafts start unticked and no image is made until the box is ticked. Drafts that already carry an image start
-- ticked, so their approved content is unchanged; the operator can untick them. `image_waived` (D-058) is no longer
-- used: unticking replaces "send without an image".

ALTER TABLE engine_drafts ADD COLUMN include_image boolean NOT NULL DEFAULT false;
UPDATE engine_drafts SET include_image = (image_sha256 IS NOT NULL);
ALTER TABLE engine_draft_versions ADD COLUMN include_image boolean NOT NULL DEFAULT false;
UPDATE engine_draft_versions SET include_image = (image_sha256 IS NOT NULL);
