-- Phase 0 of the new pipeline (D-042, D-044, D-045).
-- New tables carry the prefix `engine_`, so they never collide with the legacy pipeline's companies, evidence,
-- opportunities and contacts (deleted after the pilot). A prefix rather than a separate schema, so the benchmark's
-- search_path isolation (agents/evaluation/benchmark.py) can still apply every migration inside its own schema.
-- The rest of the plan's tables arrive with the phase that first writes them. budget_ledger and audit_log are reused.

-- ---------------------------------------------------------------- campaigns
-- Budgets are copied from config when the campaign is created, so a config change never alters a running campaign.
CREATE TABLE engine_research_campaigns (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name                  text NOT NULL,
    status                text NOT NULL DEFAULT 'draft'
                          CHECK (status IN ('draft','running','paused','stopped','completed')),
    pause_reason          text,
    budget_usd            numeric(10,4) NOT NULL CHECK (budget_usd >= 0),          -- research pool (every stage but sourcing)
    sourcing_budget_usd   numeric(10,4) NOT NULL CHECK (sourcing_budget_usd >= 0), -- sourcing pool (D-040)
    company_budget_usd    numeric(10,4) NOT NULL CHECK (company_budget_usd >= 0),
    company_search_limit  integer NOT NULL CHECK (company_search_limit >= 0),
    stage_search_ceilings jsonb NOT NULL,
    config                jsonb NOT NULL DEFAULT '{}',
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX engine_research_campaigns_status_idx ON engine_research_campaigns(status);

-- ---------------------------------------------------------------- companies
CREATE TABLE engine_companies (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name                text NOT NULL,
    legal_name          text,
    canonical_domain    text UNIQUE,
    place_id            text UNIQUE,
    country             text,
    employee_range      text,
    state               text NOT NULL DEFAULT 'new'
                        CHECK (state IN ('new','screened','researched','monitor','rejected')),
    termination_reason  text CHECK (termination_reason IN (
                            'deprioritised','insufficient_evidence','inactive','duplicate','excluded')),
    review_on           date,
    discovery_mode      text NOT NULL CHECK (discovery_mode IN ('maps','csv','manual')),
    is_mock             boolean NOT NULL DEFAULT false,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CHECK (state NOT IN ('rejected','monitor') OR termination_reason IS NOT NULL),
    CHECK (place_id IS NOT NULL OR canonical_domain IS NOT NULL)          -- identity record (D-042)
);
CREATE INDEX engine_companies_state_idx ON engine_companies(state);

CREATE TABLE engine_campaign_companies (
    campaign_id  uuid NOT NULL REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    company_id   uuid NOT NULL REFERENCES engine_companies(id) ON DELETE CASCADE,
    added_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (campaign_id, company_id)
);

-- ---------------------------------------------------------------- research tasks (durable jobs)
CREATE TABLE engine_research_tasks (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    campaign_id          uuid NOT NULL REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    company_id           uuid REFERENCES engine_companies(id) ON DELETE CASCADE,
    stage                text NOT NULL CHECK (stage IN ('sourcing','screening','research','playbook','verification','buyer')),
    kind                 text NOT NULL,
    objective            text NOT NULL,
    scope                jsonb NOT NULL DEFAULT '{}',
    limits               jsonb NOT NULL DEFAULT '{}',
    playbook_version_id  uuid,
    idempotency_key      text NOT NULL UNIQUE,
    status               text NOT NULL DEFAULT 'queued' CHECK (status IN (
                             'queued','running','completed','stopped_budget','stopped_no_progress',
                             'needs_private_info','failed','dead_letter','cancelled')),
    termination_reason   text CHECK (termination_reason IN (
                             'completed','company_budget_exhausted','campaign_budget_exhausted',
                             'sourcing_budget_exhausted','stage_search_ceiling','company_search_limit',
                             'campaign_not_running','no_progress','needs_private_info','provider_unavailable',
                             'invalid_model_output','max_attempts_exceeded','cancelled_by_operator')),
    attempts             integer NOT NULL DEFAULT 0,
    max_attempts         integer NOT NULL DEFAULT 3 CHECK (max_attempts BETWEEN 1 AND 10),
    lease_owner          text,
    lease_expires_at     timestamptz,
    result               jsonb,
    last_error           text,
    cost_usd             numeric(12,6) NOT NULL DEFAULT 0,
    created_at           timestamptz NOT NULL DEFAULT now(),
    started_at           timestamptz,
    finished_at          timestamptz,
    updated_at           timestamptz NOT NULL DEFAULT now(),
    CHECK (status IN ('queued','running') OR termination_reason IS NOT NULL),   -- every stop has a reason
    CHECK (stage = 'sourcing' OR company_id IS NOT NULL)
);
CREATE INDEX engine_research_tasks_status_idx ON engine_research_tasks(status, created_at);
CREATE INDEX engine_research_tasks_company_idx ON engine_research_tasks(company_id);
CREATE INDEX engine_research_tasks_campaign_idx ON engine_research_tasks(campaign_id, status);

-- One row per successful provider call: a task that restarts gets the stored response instead of paying again.
CREATE TABLE engine_provider_calls (
    id               bigserial PRIMARY KEY,
    idempotency_key  text NOT NULL UNIQUE,
    task_id          uuid REFERENCES engine_research_tasks(id) ON DELETE CASCADE,
    provider         text NOT NULL,
    operation        text NOT NULL,
    request          jsonb NOT NULL,
    response         jsonb NOT NULL,
    attempts         integer NOT NULL,
    cost_usd         numeric(12,6) NOT NULL DEFAULT 0,
    is_mock          boolean NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX engine_provider_calls_task_idx ON engine_provider_calls(task_id);

-- ---------------------------------------------------------------- budget ledger (existing table, D-044)
-- Engine rows have scope 'engine' and an entry type. A reservation is written before every paid call and
-- reconciled afterwards with a 'release' (minus the reservation) and an 'actual' (the real cost), so
-- SUM(amount) is always committed spend plus open reservations. Legacy rows keep entry NULL.
ALTER TABLE budget_ledger
    ADD COLUMN engine_campaign_id uuid REFERENCES engine_research_campaigns(id) ON DELETE CASCADE,
    ADD COLUMN engine_company_id  uuid REFERENCES engine_companies(id) ON DELETE CASCADE,
    ADD COLUMN engine_task_id     uuid REFERENCES engine_research_tasks(id) ON DELETE SET NULL,
    ADD COLUMN stage              text,
    ADD COLUMN entry              text CHECK (entry IN ('reserve','release','actual')),
    ADD COLUMN reservation_id     uuid;
CREATE INDEX budget_ledger_engine_campaign_idx ON budget_ledger(engine_campaign_id, kind, stage) WHERE engine_campaign_id IS NOT NULL;
CREATE INDEX budget_ledger_engine_company_idx ON budget_ledger(engine_company_id, kind, stage) WHERE engine_company_id IS NOT NULL;
CREATE INDEX budget_ledger_reservation_idx ON budget_ledger(reservation_id) WHERE reservation_id IS NOT NULL;
