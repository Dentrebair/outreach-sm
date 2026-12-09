-- Post-smoke-test intelligence improvements (D-056). Records only: no stage, state or budget rule changes here.

-- 1. One row per model attempt made by an engine task. No prompt or response text and no credentials: what was asked
--    for, what was used, what it cost and whether the output validated.
CREATE TABLE engine_model_calls (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    campaign_id        uuid REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    company_id         uuid REFERENCES engine_companies(id) ON DELETE CASCADE,
    task_id            uuid REFERENCES engine_research_tasks(id) ON DELETE SET NULL,
    stage              text NOT NULL,
    worker             text NOT NULL,
    provider           text NOT NULL,                       -- openrouter, scripted
    model_requested    text NOT NULL,
    model_used         text,                                -- as the provider reported it
    prompt_version     text NOT NULL,
    schema_name        text NOT NULL,
    schema_sha256      text NOT NULL,                       -- of the schema as sent (after relax_schema)
    format_requested   text NOT NULL CHECK (format_requested IN ('json_schema','none')),
    format_used        text NOT NULL CHECK (format_used IN ('json_schema','none')),
    fallback           boolean NOT NULL DEFAULT false,
    fallback_reason    text,
    attempt            integer NOT NULL CHECK (attempt >= 1),   -- within the call: retries and escalations count
    escalation_level   integer NOT NULL DEFAULT 0,               -- index of the model in the tier list
    outcome            text NOT NULL CHECK (outcome IN ('valid','invalid_output','provider_error')),
    validation_errors  jsonb NOT NULL DEFAULT '[]',              -- error messages only, truncated
    error              text,                                     -- provider error, truncated
    finish_reason      text,
    prompt_tokens      integer,
    completion_tokens  integer,
    cost_usd           numeric(12,7),
    latency_ms         integer,
    created_at         timestamptz NOT NULL DEFAULT now(),
    CHECK (NOT fallback OR fallback_reason IS NOT NULL)
);
CREATE INDEX engine_model_calls_task_idx ON engine_model_calls(task_id, created_at);
CREATE INDEX engine_model_calls_campaign_idx ON engine_model_calls(campaign_id, created_at);

-- 3, 5. Why an opportunity was chosen, and why the others were not: at playbook routing, at verification and at
--    reassessment after verification.
CREATE TABLE engine_opportunity_selections (
    id                       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    campaign_id              uuid NOT NULL REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    company_id               uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    step                     text NOT NULL CHECK (step IN ('playbook_routing','verification','reassessment')),
    selected_opportunity_id  uuid REFERENCES engine_opportunities(id) ON DELETE SET NULL,
    rationale                text NOT NULL,
    candidates               jsonb NOT NULL DEFAULT '[]',   -- [{opportunity_id, title, score, coverage, evidence, modules, verdict, status, reason}]
    task_id                  uuid REFERENCES engine_research_tasks(id) ON DELETE SET NULL,
    created_at               timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX engine_opportunity_selections_company_idx ON engine_opportunity_selections(company_id, campaign_id, created_at);

-- 4. Playbook effectiveness: information found is not the same as a gap resolved.
ALTER TABLE engine_playbook_runs
    ADD COLUMN selection_reason   text,
    ADD COLUMN unresolved_reason  text CHECK (unresolved_reason IN ('not_public','official_source_silent','wrong_playbook',
                                             'question_mismatch','insufficient_findings','needs_private_info','unstated')),
    ADD COLUMN unresolved_note    text,
    ADD COLUMN score_before       numeric(5,1),
    ADD COLUMN score_after        numeric(5,1),
    ADD COLUMN rescored           jsonb NOT NULL DEFAULT '[]';   -- [{dimension, before, after, claims, rationale}]

-- 7. Why this person is the buyer for this opportunity.
ALTER TABLE engine_opportunity_contacts
    ADD COLUMN closeness         smallint CHECK (closeness BETWEEN 1 AND 5),
    ADD COLUMN selection_reason  text;
