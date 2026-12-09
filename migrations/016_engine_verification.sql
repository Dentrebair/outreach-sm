-- Phase 4 of the new pipeline: independent verification, solution engineering, code-computed economics (D-050).

-- One opportunity per company is verified and taken towards outreach (D-031). The verdict is code's, never the model's.
CREATE TABLE engine_verifications (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id         uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    campaign_id        uuid NOT NULL REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    opportunity_id     uuid NOT NULL REFERENCES engine_opportunities(id) ON DELETE CASCADE,
    task_id            uuid REFERENCES engine_research_tasks(id) ON DELETE SET NULL,
    verdict            text NOT NULL CHECK (verdict IN ('supported','validation_first','insufficient_evidence','contradicted')),
    model_verdict      text NOT NULL CHECK (model_verdict IN ('supported','validation_first','insufficient_evidence','contradicted')),
    reasons            jsonb NOT NULL DEFAULT '[]',   -- why code set this verdict
    claim_checks       jsonb NOT NULL DEFAULT '[]',
    contradictions     jsonb NOT NULL DEFAULT '[]',   -- grounded only: evidence id and verbatim quote
    existing_solution  jsonb NOT NULL,
    better_explanation jsonb,
    non_ai_alternative jsonb NOT NULL,
    feasibility        jsonb NOT NULL,
    urgency            jsonb NOT NULL,
    economics          jsonb NOT NULL,
    queries            jsonb NOT NULL DEFAULT '[]',
    notes              jsonb NOT NULL DEFAULT '[]',
    model              text,
    prompt_version     text,
    created_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX engine_verifications_opp_idx ON engine_verifications(opportunity_id, created_at);

ALTER TABLE engine_opportunities
    ADD COLUMN verdict text CHECK (verdict IN ('supported','validation_first','insufficient_evidence','contradicted')),
    ADD CONSTRAINT engine_opportunities_termination_check CHECK (termination_reason IS NULL OR termination_reason IN
        ('contradicted','adequate_solution','insufficient_evidence','no_change_needed'));

-- The verifier's view of each claim. Unsupported, overstated or contradicted claims are never used in outreach.
ALTER TABLE engine_claims
    ADD COLUMN verification text CHECK (verification IN ('confirmed','overstated','unsupported','contradicted'));

CREATE TABLE engine_solutions (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id         uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    campaign_id        uuid NOT NULL REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    opportunity_id     uuid NOT NULL REFERENCES engine_opportunities(id) ON DELETE CASCADE,
    verification_id    uuid NOT NULL REFERENCES engine_verifications(id) ON DELETE CASCADE,
    task_id            uuid REFERENCES engine_research_tasks(id) ON DELETE SET NULL,
    current_process    text NOT NULL,
    proposed_process   text NOT NULL,
    outcome            text NOT NULL,
    steps              jsonb NOT NULL,                -- question, delete, simplify, accelerate, automate
    options            jsonb NOT NULL,                -- no change, redesign, existing software, conventional automation, AI
    recommended        text NOT NULL CHECK (recommended IN
                           ('no_change','process_redesign','existing_software','conventional_automation','ai')),
    capabilities       jsonb NOT NULL DEFAULT '[]',   -- registry keys only
    design             jsonb NOT NULL,                -- human judgement, integrations, data, exceptions, security, dependencies
    validation         jsonb NOT NULL DEFAULT '[]',   -- questions that would confirm it
    trust              jsonb NOT NULL DEFAULT '[]',   -- registry proof, or proposed artifacts labelled proposed
    economics          jsonb NOT NULL,                -- inputs with their basis and the scenarios code computed
    notes              jsonb NOT NULL DEFAULT '[]',
    model              text,
    prompt_version     text,
    created_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX engine_solutions_opp_idx ON engine_solutions(opportunity_id, created_at);
