-- Phase 3 of the new pipeline: optional playbook (D-041, D-042, D-048, D-049).

-- Gap kinds route a gap to a playbook (D-048). Gaps stored before this migration keep kind NULL and are never routed.
ALTER TABLE engine_intelligence_gaps
    ADD COLUMN kind         text CHECK (kind IN ('problem_awareness','recent_change','deadline','root_cause',
                                'proof_of_capability','revenue_impact','economic_justification','current_process',
                                'company_evidence','existing_solutions','feasibility','buyer_role')),
    ADD COLUMN query        text,                    -- one public search that could close it (ignored when private)
    ADD COLUMN status       text NOT NULL DEFAULT 'open' CHECK (status IN ('open','resolved','validation_required')),
    ADD COLUMN resolved_by  uuid,                    -- the playbook run that closed it
    ADD COLUMN seq          bigint GENERATED ALWAYS AS IDENTITY;   -- insertion order, for stable gap labels
UPDATE engine_intelligence_gaps SET status = 'validation_required' WHERE severity = 'private';   -- AT-28

-- The model may recommend a playbook; only code activates one (AT-27). Exceptions below the enrichment threshold
-- carry their reason and who made them (D-048: operator, or the engine for a critical public gap).
ALTER TABLE engine_opportunities
    ADD COLUMN recommended_playbook text CHECK (recommended_playbook ~ '^PB-0[1-7]$'),
    ADD COLUMN exception_reason     text,
    ADD COLUMN exception_by         text;

-- Money kept back in each company's budget for verification and buyer discovery; the optional playbook stage
-- cannot spend it (AT-54). Existing campaigns keep no reserve.
ALTER TABLE engine_research_campaigns ADD COLUMN company_reserve_usd numeric(10,4) NOT NULL DEFAULT 0
    CHECK (company_reserve_usd >= 0);

-- One row per playbook activation. Cost and duration come from the application, never the model.
CREATE TABLE engine_playbook_runs (
    id                       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id               uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    campaign_id              uuid NOT NULL REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    opportunity_id           uuid NOT NULL REFERENCES engine_opportunities(id) ON DELETE CASCADE,
    task_id                  uuid REFERENCES engine_research_tasks(id) ON DELETE SET NULL,
    playbook_id              text NOT NULL CHECK (playbook_id ~ '^PB-0[1-7]$'),
    playbook_version         text NOT NULL,
    prompt_sha256            text NOT NULL,          -- guidance + prompt text actually used (AT-60)
    mode                     text NOT NULL CHECK (mode IN ('search','template')),
    research_question        text NOT NULL,
    gap_ids                  jsonb NOT NULL,
    queries                  jsonb NOT NULL DEFAULT '[]',
    status                   text NOT NULL CHECK (status IN ('completed','needs_private_info','rejected')),
    outcome                  text,                   -- resolved, partially_resolved, unresolved, needs_private_info
    findings                 jsonb NOT NULL DEFAULT '[]',   -- per finding: claim id, gaps addressed, confidence, reasoning
    resolved_gaps            jsonb NOT NULL DEFAULT '[]',
    remaining_gaps           jsonb NOT NULL DEFAULT '[]',
    alternative_explanations jsonb NOT NULL DEFAULT '[]',
    assumptions              jsonb NOT NULL DEFAULT '[]',
    next_actions             jsonb NOT NULL DEFAULT '[]',
    notes                    jsonb NOT NULL DEFAULT '[]',
    cost_usd                 numeric(12,6) NOT NULL DEFAULT 0,
    duration_ms              integer,
    model                    text,
    created_at               timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX engine_playbook_runs_opp_idx ON engine_playbook_runs(opportunity_id, playbook_id, created_at);
CREATE INDEX engine_playbook_runs_company_idx ON engine_playbook_runs(company_id, campaign_id);

-- Claims can come from research or from a playbook run.
ALTER TABLE engine_claims ALTER COLUMN research_id DROP NOT NULL,
    ADD COLUMN playbook_run_id uuid REFERENCES engine_playbook_runs(id) ON DELETE CASCADE,
    ADD CONSTRAINT engine_claims_source_check CHECK (research_id IS NOT NULL OR playbook_run_id IS NOT NULL);
ALTER TABLE engine_opportunity_claims DROP CONSTRAINT engine_opportunity_claims_role_check,
    ADD CONSTRAINT engine_opportunity_claims_role_check CHECK (role IN ('current_state','supporting','playbook'));

-- Signals a playbook found outside its question: kept for later, never added to the active task (AT-29).
CREATE TABLE engine_unrelated_signals (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id       uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    playbook_run_id  uuid REFERENCES engine_playbook_runs(id) ON DELETE CASCADE,
    signal           text NOT NULL,
    evidence_id      uuid REFERENCES engine_evidence(id) ON DELETE SET NULL,
    status           text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','dismissed','used')),
    created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX engine_unrelated_signals_company_idx ON engine_unrelated_signals(company_id, status);
