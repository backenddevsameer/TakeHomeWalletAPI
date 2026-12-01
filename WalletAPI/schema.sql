CREATE TABLE IF NOT EXISTS accounts (
    account_id UUID PRIMARY KEY,
    balance_paise BIGINT NOT NULL DEFAULT 0,
    CONSTRAINT account_balance_in_range CHECK (balance_paise BETWEEN 0 AND 9007199254740991)
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    route TEXT NOT NULL,
    request_key TEXT NOT NULL,
    request_body JSONB NOT NULL,
    response_body JSONB,
    response_status SMALLINT,
    PRIMARY KEY (route, request_key)
);
