-- The page a workflow image opens (D-060): a page, case study or guide on dentrebair.com closest to the prospect's
-- problem, chosen from the registry when the image is planned. The link is part of the approved content, like the
-- image itself: changing it voids an approval.

ALTER TABLE engine_draft_images ADD COLUMN link_url text;      -- the page this attempt's plan chose
ALTER TABLE engine_drafts ADD COLUMN image_link text;          -- the page the draft's image opens (may be changed by the operator)
ALTER TABLE engine_draft_versions ADD COLUMN image_link text;
