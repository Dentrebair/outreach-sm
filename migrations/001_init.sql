-- Dentrebair agent: initial schema. PostgreSQL is the authoritative runtime store.

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ---------------------------------------------------------------- campaigns
CREATE TABLE campaigns (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name            text NOT NULL,
    params          jsonb NOT NULL,
    status          text NOT NULL DEFAULT 'DRAFT'
                    CHECK (status IN ('DRAFT','RUNNING','PAUSED','STOPPED','COMPLETED')),
    mode            text NOT NULL DEFAULT 'APPROVAL_REQUIRED'
                    CHECK (mode IN ('DRY_RUN','APPROVAL_REQUIRED','AUTO_SEND')),
    daily_send_limit integer NOT NULL DEFAULT 60 CHECK (daily_send_limit >= 0),
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------- companies (global, deduplicated)
CREATE TABLE companies (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name            text NOT NULL,
    domain          text,                 -- normalised registrable domain, dedupe key
    name_key        text NOT NULL,        -- normalised name for fuzzy dedupe
    website         text,
    linkedin_url    text,
    country         text,
    geography       text,
    industry        text,
    size_estimate   text,
    identity_verified boolean NOT NULL DEFAULT false,
    identity        jsonb NOT NULL DEFAULT '{}',
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX companies_domain_uq ON companies(domain) WHERE domain IS NOT NULL;
CREATE INDEX companies_name_key_idx ON companies(name_key);

-- A company's participation in a campaign; carries the workflow state.
CREATE TABLE prospects (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    campaign_id     uuid NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    company_id      uuid NOT NULL REFERENCES companies(id),
    state           text NOT NULL,
    previous_state  text,
    growth_signals  jsonb NOT NULL DEFAULT '[]',
    priority        numeric,
    status_reason   text,
    lease_owner     text,
    lease_expires_at timestamptz,
    source          text NOT NULL DEFAULT 'discovery',  -- discovery | excel_import
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (campaign_id, company_id)
);
CREATE INDEX prospects_state_idx ON prospects(campaign_id, state);

CREATE TABLE workflow_events (
    id              bigserial PRIMARY KEY,
    prospect_id     uuid NOT NULL REFERENCES prospects(id) ON DELETE CASCADE,
    from_state      text,
    to_state        text NOT NULL,
    reason          text,
    actor           text NOT NULL,
    at              timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE workflow_runs (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    campaign_id     uuid REFERENCES campaigns(id) ON DELETE CASCADE,
    prospect_id     uuid REFERENCES prospects(id) ON DELETE CASCADE,
    stage           text NOT NULL,
    status          text NOT NULL CHECK (status IN ('RUNNING','SUCCEEDED','FAILED','BUDGET_EXHAUSTED','ABORTED')),
    attempt         integer NOT NULL DEFAULT 1,
    trace_id        text,
    error           text,
    started_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz
);

-- ---------------------------------------------------------------- research sources & evidence
CREATE TABLE sources (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    url             text NOT NULL,
    url_hash        text NOT NULL UNIQUE,
    title           text,
    source_type     text,                -- website, review, job_post, news, registry, forum, social_snippet, ...
    published_at    date,
    fetched_at      timestamptz NOT NULL DEFAULT now(),
    content_text    text,
    content_hash    text,
    fetch_status    text NOT NULL,       -- OK, BLOCKED_ROBOTS, BLOCKED_DOMAIN, ERROR, SNIPPET_ONLY, FIXTURE
    injection_flags jsonb NOT NULL DEFAULT '[]'
);

CREATE TABLE evidence (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    prospect_id     uuid NOT NULL REFERENCES prospects(id) ON DELETE CASCADE,
    source_id       uuid NOT NULL REFERENCES sources(id),
    ref             text NOT NULL,       -- short handle used in prompts, e.g. E7
    claim           text NOT NULL,
    excerpt         text NOT NULL,
    classification  text NOT NULL CHECK (classification IN
                    ('VERIFIED_FACT','REPORTED_EXPERIENCE','SUPPORTED_INFERENCE','HYPOTHESIS','UNKNOWN')),
    temporal_status text NOT NULL CHECK (temporal_status IN ('CURRENT','HISTORICAL','RESOLVED','UNKNOWN')),
    topic           text,
    observed_date   date,
    confidence      numeric NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    excerpt_verified boolean NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (prospect_id, ref)
);

-- Versioned structured artifacts (investigation, process model, solution, qualification, ...)
CREATE TABLE artifacts (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    prospect_id     uuid REFERENCES prospects(id) ON DELETE CASCADE,
    kind            text NOT NULL,
    version         integer NOT NULL,
    payload         jsonb NOT NULL,
    model           text,
    prompt_version  text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (prospect_id, kind, version)
);

-- Lineage: child artifact/claim depends on parent artifact/evidence. Used for failure attribution.
CREATE TABLE artifact_links (
    child_type      text NOT NULL,
    child_id        text NOT NULL,
    parent_type     text NOT NULL,
    parent_id       text NOT NULL,
    PRIMARY KEY (child_type, child_id, parent_type, parent_id)
);

CREATE TABLE opportunities (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    prospect_id     uuid NOT NULL REFERENCES prospects(id) ON DELETE CASCADE,
    challenge_ref   text NOT NULL,
    challenge       text NOT NULL,
    decision        text NOT NULL CHECK (decision IN ('QUALIFIED','ALGORITHM_ONLY','REVIEW_REQUIRED','REJECT')),
    decision_reasons jsonb NOT NULL,
    gates           jsonb NOT NULL,
    scope_central   numeric,
    scope_conservative numeric,
    scope_optimistic numeric,
    algorithm_qualifies boolean NOT NULL DEFAULT false,
    priority        numeric,
    process_artifact_id uuid REFERENCES artifacts(id),
    solution_artifact_id uuid REFERENCES artifacts(id),
    qualification_artifact_id uuid REFERENCES artifacts(id),
    invalidated     boolean NOT NULL DEFAULT false,
    invalidated_reason text,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX opportunities_prospect_idx ON opportunities(prospect_id);

-- ---------------------------------------------------------------- contacts
CREATE TABLE contacts (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id      uuid NOT NULL REFERENCES companies(id),
    full_name       text NOT NULL,
    name_key        text NOT NULL,
    role            text,
    seniority       text,                -- FOUNDER_CEO, FUNCTIONAL_DECISION_MAKER, ONE_LEVEL_BELOW, OPERATIONAL_CHAMPION
    relevance       text,
    linkedin_url    text,
    country         text,
    employment_status text NOT NULL DEFAULT 'UNVERIFIED', -- VERIFIED, UNVERIFIED, UNKNOWN
    employment_evidence jsonb NOT NULL DEFAULT '[]',
    activity        jsonb NOT NULL DEFAULT '{"d7":"UNKNOWN","d30":"UNKNOWN","d90":"UNKNOWN","posts":[]}',
    source_urls     jsonb NOT NULL DEFAULT '[]',
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (company_id, name_key)
);

CREATE TABLE contact_emails (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    contact_id      uuid NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
    email           text NOT NULL,
    verification_status text NOT NULL, -- VALID, INVALID, ACCEPT_ALL, UNKNOWN, ERROR, NOT_VERIFIED
    verified_at     timestamptz,
    provider        text NOT NULL,      -- reachout | mock | operator
    provider_ref    text,
    contact_source  text NOT NULL,
    confidence      numeric,
    failure_reason  text,
    is_mock         boolean NOT NULL DEFAULT false,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (contact_id, email)
);

-- Global suppression across all mailboxes and channels.
CREATE TABLE suppressions (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email           text,
    domain          text,
    linkedin_url    text,
    contact_id      uuid REFERENCES contacts(id),
    reason          text NOT NULL,       -- OPT_OUT, HARD_BOUNCE, OPERATOR, COMPLAINT
    source          text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    CHECK (email IS NOT NULL OR domain IS NOT NULL OR linkedin_url IS NOT NULL OR contact_id IS NOT NULL)
);
CREATE INDEX suppressions_email_idx ON suppressions(lower(email));
CREATE INDEX suppressions_domain_idx ON suppressions(lower(domain));
CREATE INDEX suppressions_contact_idx ON suppressions(contact_id);

-- ---------------------------------------------------------------- mailboxes & sending
CREATE TABLE mailboxes (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    key             text NOT NULL UNIQUE,
    address         text NOT NULL UNIQUE,
    display_name    text,
    provider_ref    text,                -- Hostinger mailboxResourceId
    authorised      boolean NOT NULL DEFAULT false,
    authorised_by   text,
    authorised_at   timestamptz,
    status          text NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','PAUSED','SUSPENDED')),
    status_reason   text,
    daily_limit     integer NOT NULL DEFAULT 20 CHECK (daily_limit BETWEEN 0 AND 20),
    health          jsonb NOT NULL DEFAULT '{}',
    last_health_check_at timestamptz,
    last_assigned_at timestamptz,
    signature       text NOT NULL DEFAULT ''
);

CREATE TABLE mailbox_daily_counters (
    mailbox_id      uuid NOT NULL REFERENCES mailboxes(id),
    day             date NOT NULL,
    dry_run         boolean NOT NULL,
    sent_count      integer NOT NULL DEFAULT 0 CHECK (sent_count >= 0),
    PRIMARY KEY (mailbox_id, day, dry_run)
);

CREATE TABLE campaign_daily_counters (
    campaign_id     uuid NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    day             date NOT NULL,
    dry_run         boolean NOT NULL,
    sent_count      integer NOT NULL DEFAULT 0 CHECK (sent_count >= 0),
    PRIMARY KEY (campaign_id, day, dry_run)
);

-- One conversation per contact per mailbox. Follow-ups stay in the same mailbox/thread.
CREATE TABLE threads (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    contact_id      uuid NOT NULL REFERENCES contacts(id),
    mailbox_id      uuid NOT NULL REFERENCES mailboxes(id),
    channel         text NOT NULL DEFAULT 'email',
    status          text NOT NULL DEFAULT 'OPEN', -- OPEN, REPLIED, CLOSED, SUPPRESSED
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (contact_id, channel)
);

CREATE TABLE messages (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    opportunity_id  uuid NOT NULL REFERENCES opportunities(id),
    contact_id      uuid NOT NULL REFERENCES contacts(id),
    contact_email_id uuid REFERENCES contact_emails(id),
    thread_id       uuid NOT NULL REFERENCES threads(id),
    mailbox_id      uuid NOT NULL REFERENCES mailboxes(id),
    sequence_step   integer NOT NULL DEFAULT 0,
    version         integer NOT NULL DEFAULT 1,
    recipient       text NOT NULL,
    subject         text NOT NULL,
    body            text NOT NULL,
    signature       text NOT NULL,
    footer          text NOT NULL,
    content_hash    text NOT NULL,
    status          text NOT NULL,       -- DRAFT, EVALUATION_FAILED, NEEDS_OPERATOR, APPROVAL_REQUIRED, APPROVED, REJECTED, QUEUED, SENT, CANCELLED, RESEARCH_REQUESTED
    evaluation      jsonb,
    evaluation_hash text,                -- content_hash the evaluation applies to
    evaluation_passed boolean NOT NULL DEFAULT false,
    revision_count  integer NOT NULL DEFAULT 0,
    claims          jsonb NOT NULL DEFAULT '[]',
    created_by      text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX messages_status_idx ON messages(status);

CREATE TABLE message_versions (
    message_id      uuid NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    version         integer NOT NULL,
    subject         text NOT NULL,
    body            text NOT NULL,
    content_hash    text NOT NULL,
    edited_by       text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (message_id, version)
);

CREATE TABLE message_approvals (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    message_id      uuid NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    content_hash    text NOT NULL,
    approved_by     text NOT NULL,
    approval_kind   text NOT NULL CHECK (approval_kind IN ('OPERATOR','AUTO_SEND')),
    jurisdiction_ack boolean NOT NULL DEFAULT false,
    status          text NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','INVALIDATED','CONSUMED')),
    invalidated_reason text,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX one_active_approval ON message_approvals(message_id) WHERE status = 'ACTIVE';

-- Transactional outbox + idempotency ledger. One row per logical send.
CREATE TABLE outbox (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    message_id      uuid NOT NULL REFERENCES messages(id),
    idempotency_key text NOT NULL UNIQUE,
    content_hash    text NOT NULL,
    mailbox_id      uuid NOT NULL REFERENCES mailboxes(id),
    recipient       text NOT NULL,
    dry_run         boolean NOT NULL,
    counter_day     date NOT NULL,
    status          text NOT NULL CHECK (status IN
                    ('RESERVED','SENDING','ACCEPTED','UNCERTAIN','FAILED','BOUNCED','DRY_RUN_RECORDED','CANCELLED')),
    attempts        integer NOT NULL DEFAULT 0,
    last_attempt_at timestamptz,
    accepted_at     timestamptz,
    provider_sent_uid bigint,            -- UID of the copy in INBOX.Sent (found by reconciliation)
    provider_message_id text,            -- RFC Message-ID of the sent copy
    last_error      text,
    payload         jsonb NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX outbox_status_idx ON outbox(status);
CREATE INDEX outbox_recipient_idx ON outbox(lower(recipient));

CREATE TABLE mailbox_events (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    mailbox_id      uuid NOT NULL REFERENCES mailboxes(id),
    folder          text NOT NULL,
    provider_uid    bigint NOT NULL,
    kind            text NOT NULL,       -- REPLY, BOUNCE, OPT_OUT, AUTO_REPLY, UNMATCHED
    from_address    text,
    subject         text,
    in_reply_to     text,
    outbox_id       uuid REFERENCES outbox(id),
    contact_id      uuid REFERENCES contacts(id),
    classification  text,                -- POSITIVE, NEGATIVE, NEUTRAL, QUESTION, OPT_OUT, UNCLASSIFIED
    details         jsonb NOT NULL DEFAULT '{}',
    received_at     timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (mailbox_id, folder, provider_uid)
);

CREATE TABLE mailbox_poll_state (
    mailbox_id      uuid NOT NULL REFERENCES mailboxes(id),
    folder          text NOT NULL,
    last_uid        bigint NOT NULL DEFAULT 0,
    polled_at       timestamptz,
    PRIMARY KEY (mailbox_id, folder)
);

-- ---------------------------------------------------------------- budgets
CREATE TABLE budget_ledger (
    id              bigserial PRIMARY KEY,
    campaign_id     uuid REFERENCES campaigns(id) ON DELETE CASCADE,
    prospect_id     uuid REFERENCES prospects(id) ON DELETE CASCADE,
    scope           text NOT NULL,       -- discovery | prospect
    kind            text NOT NULL,       -- search_queries, sources, model_calls, tokens, cost_usd
    amount          numeric NOT NULL,
    detail          text,
    at              timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX budget_ledger_campaign_idx ON budget_ledger(campaign_id, kind);
CREATE INDEX budget_ledger_prospect_idx ON budget_ledger(prospect_id, kind);

-- ---------------------------------------------------------------- learning & evaluation
CREATE TABLE feedback (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    target_type     text NOT NULL,       -- message, opportunity, evidence, contact, prospect
    target_id       text NOT NULL,
    category        text NOT NULL,
    label           text,
    comment         text,
    actor           text NOT NULL,
    human_validated boolean NOT NULL DEFAULT true,
    attributed_stage text,
    attribution     jsonb,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE knowledge_items (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind            text NOT NULL,       -- industry_process, challenge, root_cause, algorithm, automation_pattern, research_strategy, source_type, operator_preference, model_performance
    industry        text,
    title           text NOT NULL,
    body            jsonb NOT NULL,
    validated       boolean NOT NULL DEFAULT false,
    validated_by    text,
    evidence_refs   jsonb NOT NULL DEFAULT '[]',
    uses            integer NOT NULL DEFAULT 0,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX knowledge_items_lookup ON knowledge_items(kind, industry);

CREATE TABLE prompt_versions (
    worker          text NOT NULL,
    version         text NOT NULL,
    content         text NOT NULL,
    sha256          text NOT NULL,
    status          text NOT NULL CHECK (status IN ('CANDIDATE','ACTIVE','RETIRED','REJECTED')),
    created_by      text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (worker, version)
);
CREATE UNIQUE INDEX one_active_prompt ON prompt_versions(worker) WHERE status = 'ACTIVE';

CREATE TABLE improvement_proposals (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    target_type     text NOT NULL,       -- PROMPT, RESEARCH_STRATEGY, SOURCE_PRIORITY, MODEL_ROUTING, CONFIG
    target_key      text NOT NULL,
    proposed_change jsonb NOT NULL,
    rationale       text NOT NULL,
    failure_feedback_ids jsonb NOT NULL DEFAULT '[]',
    status          text NOT NULL CHECK (status IN
                    ('PROPOSED','BLOCKED_PROTECTED','EVALUATED','EVAL_FAILED','APPROVED','REJECTED','DEPLOYED')),
    eval_run_id     uuid,
    decided_by      text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE eval_runs (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind            text NOT NULL,       -- benchmark, regression, controls_attestation, proposal_eval
    config          jsonb NOT NULL,
    summary         jsonb NOT NULL,
    passed          boolean,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE eval_results (
    id              bigserial PRIMARY KEY,
    eval_run_id     uuid NOT NULL REFERENCES eval_runs(id) ON DELETE CASCADE,
    case_id         text NOT NULL,
    variant         text NOT NULL,       -- model/prompt/strategy label
    dataset         text NOT NULL,       -- dev | heldout
    scores          jsonb NOT NULL,
    passed          boolean NOT NULL,
    latency_ms      integer,
    cost_usd        numeric,
    error           text
);

-- ---------------------------------------------------------------- controls & audit
CREATE TABLE system_controls (
    key             text PRIMARY KEY,    -- emergency_stop, auto_send_activation, controls_attestation
    value           jsonb NOT NULL,
    updated_by      text NOT NULL,
    updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE audit_log (
    id              bigserial PRIMARY KEY,
    actor           text NOT NULL,
    action          text NOT NULL,
    target_type     text,
    target_id       text,
    details         jsonb NOT NULL DEFAULT '{}',
    at              timestamptz NOT NULL DEFAULT now()
);
