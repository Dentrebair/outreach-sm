-- D-124: Send now on the Follow-ups page. The operator's click asks the AI to write the next follow-up at once (not on
-- its day) and the app sends it as soon as it is written; `send_now` marks those, `requested_by` is who clicked.
ALTER TABLE engine_followups ADD COLUMN IF NOT EXISTS send_now boolean NOT NULL DEFAULT false;
ALTER TABLE engine_followups ADD COLUMN IF NOT EXISTS requested_by text;
