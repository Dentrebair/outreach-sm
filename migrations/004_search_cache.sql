-- Search results cached by provider + query, so retries and resumes do not pay for the same search twice.
CREATE TABLE search_cache (
    provider    text NOT NULL,
    query_hash  text NOT NULL,
    query       text NOT NULL,
    response    jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (provider, query_hash)
);
