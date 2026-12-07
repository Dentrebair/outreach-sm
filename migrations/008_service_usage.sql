-- Usage of every external service (for the usage dashboard and budget alerts).
CREATE TABLE service_usage (
    id          bigserial PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT now(),
    service     text NOT NULL,          -- exa | brave | openrouter | openrouter_image | reacher | reachhunt | hostinger
    operation   text NOT NULL,          -- tool or worker name
    units       numeric NOT NULL DEFAULT 1,   -- searches, tokens, addresses checked, emails sent ...
    cost_usd    numeric,
    credits     numeric,                -- provider credits (ReachHunt)
    ok          boolean NOT NULL DEFAULT true,
    campaign_id uuid REFERENCES campaigns(id) ON DELETE SET NULL,
    prospect_id uuid REFERENCES prospects(id) ON DELETE SET NULL,
    message_id  uuid REFERENCES messages(id) ON DELETE SET NULL,
    contact_id  uuid REFERENCES contacts(id) ON DELETE SET NULL,
    mailbox_id  uuid REFERENCES mailboxes(id) ON DELETE SET NULL,
    detail      text
);
CREATE INDEX service_usage_service_idx ON service_usage(service, at);
CREATE INDEX service_usage_prospect_idx ON service_usage(prospect_id);
CREATE INDEX service_usage_message_idx ON service_usage(message_id);

-- One row each time a service's usage crosses another alert step (10 %, 20 % ...).
CREATE TABLE usage_alerts (
    id              bigserial PRIMARY KEY,
    at              timestamptz NOT NULL DEFAULT now(),
    service         text NOT NULL,
    percent         integer NOT NULL,
    used            numeric,
    budget          numeric,
    unit            text,
    source          text,
    acknowledged_at timestamptz,
    acknowledged_by text
);
