CREATE TABLE IF NOT EXISTS accounts (
    account_id UUID PRIMARY KEY,
    balance_paise BIGINT NOT NULL DEFAULT 0,
    CONSTRAINT account_balance_in_range CHECK (balance_paise BETWEEN 0 AND 9007199254740991)
);

ALTER TABLE accounts ADD COLUMN IF NOT EXISTS owner_id UUID;

ALTER TABLE accounts
    ADD COLUMN IF NOT EXISTS daily_limit_paise BIGINT CHECK (daily_limit_paise BETWEEN 0 AND 9007199254740991),
    ADD COLUMN IF NOT EXISTS spend_day DATE,
    ADD COLUMN IF NOT EXISTS daily_spent_paise BIGINT NOT NULL DEFAULT 0
        CHECK (daily_spent_paise BETWEEN 0 AND 9007199254740991),
    ADD COLUMN IF NOT EXISTS held_paise BIGINT NOT NULL DEFAULT 0 CHECK (held_paise BETWEEN 0 AND balance_paise);

CREATE TABLE IF NOT EXISTS wallet_holds (
    hold_id UUID PRIMARY KEY,
    account_id UUID NOT NULL REFERENCES accounts (account_id),
    amount_paise BIGINT NOT NULL CHECK (amount_paise BETWEEN 1 AND 9007199254740991),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    released_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS wallet_api_keys (
    key_id UUID PRIMARY KEY,
    principal_id UUID NOT NULL CHECK (principal_id <> '00000000-0000-0000-0000-000000000000'),
    token_digest BYTEA NOT NULL UNIQUE CHECK (length(token_digest) = 32),
    can_fund BOOLEAN NOT NULL DEFAULT false
);

ALTER TABLE wallet_api_keys ADD COLUMN IF NOT EXISTS can_reverse BOOLEAN NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS wallet_movements (
    transaction_id UUID PRIMARY KEY,
    position BIGINT GENERATED ALWAYS AS IDENTITY UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('opening_balance', 'deposit', 'transfer')),
    source_id UUID REFERENCES accounts (account_id),
    destination_id UUID NOT NULL REFERENCES accounts (account_id),
    actor_id UUID,
    amount_paise BIGINT NOT NULL CHECK (amount_paise BETWEEN 1 AND 9007199254740991),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK ((kind = 'transfer') = (source_id IS NOT NULL)),
    CHECK ((kind = 'opening_balance') = (actor_id IS NULL)),
    CHECK (source_id IS NULL OR source_id <> destination_id)
);

ALTER TABLE wallet_movements ADD COLUMN IF NOT EXISTS reverses_transaction_id UUID REFERENCES wallet_movements;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conrelid = 'wallet_movements'::regclass
          AND conname = 'wallet_movement_kind_and_reversal'
    ) THEN
        ALTER TABLE wallet_movements
            DROP CONSTRAINT IF EXISTS wallet_movements_kind_check,
            DROP CONSTRAINT IF EXISTS wallet_movements_check,
            ADD CONSTRAINT wallet_movement_kind_and_reversal CHECK (
                kind IN ('opening_balance', 'deposit', 'transfer', 'reversal')
                AND (kind = 'reversal') = (reverses_transaction_id IS NOT NULL)
            ),
            ADD CONSTRAINT wallet_movement_source_matches_kind CHECK (
                (kind IN ('transfer', 'reversal')) = (source_id IS NOT NULL)
            );
    END IF;
END;
$$;

CREATE UNIQUE INDEX IF NOT EXISTS wallet_one_reversal_per_transfer
    ON wallet_movements (reverses_transaction_id) WHERE reverses_transaction_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS wallet_reversal_cases (
    case_id UUID PRIMARY KEY,
    original_transaction_id UUID NOT NULL REFERENCES wallet_movements,
    evidence_type TEXT NOT NULL CHECK (evidence_type IN ('grievance', 'customer_request')),
    evidence_reference TEXT NOT NULL CHECK (evidence_reference ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$'),
    verified_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (evidence_type, evidence_reference)
);

CREATE TABLE IF NOT EXISTS wallet_reversals (
    case_id UUID PRIMARY KEY REFERENCES wallet_reversal_cases,
    actor_id UUID NOT NULL,
    reversal_transaction_id UUID UNIQUE REFERENCES wallet_movements,
    failure_code TEXT CHECK (failure_code IN ('insufficient_funds', 'balance_limit_exceeded')),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK ((failure_code IS NULL) <> (reversal_transaction_id IS NULL))
);

CREATE TABLE IF NOT EXISTS wallet_reversal_reservations (
    reservation_id UUID PRIMARY KEY,
    original_transaction_id UUID NOT NULL REFERENCES wallet_movements,
    recipient_account_id UUID NOT NULL REFERENCES accounts,
    sender_principal_id UUID NOT NULL,
    target_paise BIGINT NOT NULL CHECK (target_paise BETWEEN 1 AND 9007199254740991),
    reserved_paise BIGINT NOT NULL DEFAULT 0 CHECK (reserved_paise BETWEEN 0 AND target_paise),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    ready_at TIMESTAMPTZ,
    closed_reason TEXT CHECK (closed_reason IN ('operator_released', 'reversal_posted')),
    CHECK ((ready_at IS NOT NULL) = (reserved_paise = target_paise))
);

CREATE UNIQUE INDEX IF NOT EXISTS wallet_one_open_reversal_reservation
    ON wallet_reversal_reservations (original_transaction_id) WHERE closed_reason IS NULL;
CREATE INDEX IF NOT EXISTS wallet_reversal_reservation_queue
    ON wallet_reversal_reservations (recipient_account_id, created_at, reservation_id)
    WHERE closed_reason IS NULL AND ready_at IS NULL;
CREATE INDEX IF NOT EXISTS wallet_reversal_notifications
    ON wallet_reversal_reservations (sender_principal_id, ready_at DESC, reservation_id DESC)
    WHERE ready_at IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS wallet_one_opening_balance
    ON wallet_movements (destination_id) WHERE kind = 'opening_balance';
CREATE INDEX IF NOT EXISTS wallet_movement_incoming ON wallet_movements (destination_id, position DESC);
CREATE INDEX IF NOT EXISTS wallet_movement_outgoing ON wallet_movements (source_id, position DESC);

-- Initialize counters for accounts that spent before this migration.
WITH utc_day AS (
    SELECT date_trunc('day', statement_timestamp() AT TIME ZONE 'UTC') AS starts_at
), spent AS (
    SELECT source_id, LEAST(SUM(amount_paise), 9007199254740991)::BIGINT AS total
    FROM wallet_movements CROSS JOIN utc_day
    WHERE kind = 'transfer'
      AND recorded_at >= starts_at AT TIME ZONE 'UTC'
      AND recorded_at < (starts_at + INTERVAL '1 day') AT TIME ZONE 'UTC'
    GROUP BY source_id
)
UPDATE accounts
SET daily_spent_paise = spent.total, spend_day = utc_day.starts_at::DATE
FROM spent CROSS JOIN utc_day
WHERE accounts.account_id = spent.source_id AND accounts.spend_day IS NULL;

INSERT INTO wallet_movements (transaction_id, kind, destination_id, amount_paise)
SELECT gen_random_uuid(), 'opening_balance', account_id, balance_paise
FROM accounts WHERE owner_id IS NULL AND balance_paise > 0
ON CONFLICT (destination_id) WHERE kind = 'opening_balance' DO NOTHING;

CREATE OR REPLACE FUNCTION reject_wallet_movement_mutation()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Wallet movements are append-only';
END;
$$;

CREATE OR REPLACE TRIGGER wallet_movements_append_only
BEFORE UPDATE OR DELETE OR TRUNCATE ON wallet_movements
FOR EACH STATEMENT EXECUTE FUNCTION reject_wallet_movement_mutation();

CREATE TABLE IF NOT EXISTS wallet_archive_outbox (
    transaction_id UUID PRIMARY KEY REFERENCES wallet_movements (transaction_id),
    enqueued_at TIMESTAMPTZ NOT NULL DEFAULT statement_timestamp(),
    available_at TIMESTAMPTZ NOT NULL DEFAULT statement_timestamp(),
    attempts INTEGER NOT NULL DEFAULT 0,
    lease_id UUID,
    archived_at TIMESTAMPTZ,
    object_key TEXT,
    last_error TEXT
);

CREATE INDEX IF NOT EXISTS wallet_archive_pending
    ON wallet_archive_outbox (available_at, transaction_id) WHERE archived_at IS NULL;
CREATE INDEX IF NOT EXISTS wallet_archive_oldest
    ON wallet_archive_outbox (enqueued_at) WHERE archived_at IS NULL;

CREATE OR REPLACE FUNCTION enqueue_wallet_archive()
RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    EXECUTE format('INSERT INTO %I.wallet_archive_outbox (transaction_id) VALUES ($1)', TG_TABLE_SCHEMA)
        USING NEW.transaction_id;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER wallet_movement_archive
AFTER INSERT ON wallet_movements
FOR EACH ROW EXECUTE FUNCTION enqueue_wallet_archive();

INSERT INTO wallet_archive_outbox (transaction_id)
SELECT transaction_id FROM wallet_movements AS movement
WHERE NOT EXISTS (SELECT 1 FROM wallet_archive_outbox AS job WHERE job.transaction_id = movement.transaction_id)
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS idempotency_keys (
    route TEXT NOT NULL,
    request_key TEXT NOT NULL,
    request_body JSONB NOT NULL,
    response_body JSONB,
    response_status SMALLINT,
    PRIMARY KEY (route, request_key)
);

ALTER TABLE idempotency_keys
    ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ NOT NULL
        DEFAULT (CURRENT_TIMESTAMP + INTERVAL '720 hours'),
    ADD COLUMN IF NOT EXISTS server_issued BOOLEAN NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS principal_id UUID NOT NULL
        DEFAULT '00000000-0000-0000-0000-000000000000',
    ALTER COLUMN request_body DROP NOT NULL;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'idempotency_keys'::regclass AND contype = 'p'
          AND pg_get_constraintdef(oid) = 'PRIMARY KEY (route, request_key)'
    ) THEN
        ALTER TABLE idempotency_keys DROP CONSTRAINT idempotency_keys_pkey;
        ALTER TABLE idempotency_keys ADD PRIMARY KEY (principal_id, route, request_key);
    END IF;
END;
$$;

ALTER TABLE idempotency_keys ALTER COLUMN principal_id DROP DEFAULT;

CREATE TABLE IF NOT EXISTS wallet_idempotency_policy (
    singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK (singleton),
    signed_only_since TIMESTAMPTZ
);
INSERT INTO wallet_idempotency_policy DEFAULT VALUES ON CONFLICT DO NOTHING;

CREATE OR REPLACE FUNCTION guard_legacy_idempotency_insert()
RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
DECLARE
    cutover TIMESTAMPTZ;
BEGIN
    IF NOT NEW.server_issued THEN
        EXECUTE format('LOCK TABLE %I.wallet_idempotency_policy IN ACCESS SHARE MODE', TG_TABLE_SCHEMA);
        EXECUTE format('SELECT signed_only_since FROM %I.wallet_idempotency_policy', TG_TABLE_SCHEMA) INTO cutover;
        IF cutover IS NOT NULL OR NEW.request_key ~ '^wk[0-9]+\.' THEN
            RAISE EXCEPTION 'Opaque idempotency keys are replay-only' USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER wallet_legacy_idempotency_insert
BEFORE INSERT ON idempotency_keys
FOR EACH ROW EXECUTE FUNCTION guard_legacy_idempotency_insert();

CREATE INDEX IF NOT EXISTS idempotency_keys_pending_prune
    ON idempotency_keys (expires_at) WHERE response_status IS NOT NULL;
CREATE INDEX IF NOT EXISTS idempotency_keys_legacy_expiry
    ON idempotency_keys (expires_at) WHERE NOT server_issued;

CREATE OR REPLACE FUNCTION prune_expired_idempotency_responses(batch_size INTEGER DEFAULT 1000)
RETURNS BIGINT
LANGUAGE SQL
AS $$
    WITH expired AS (
        SELECT principal_id, route, request_key, server_issued
        FROM idempotency_keys
        WHERE expires_at <= statement_timestamp() AND response_status IS NOT NULL
        ORDER BY expires_at
        LIMIT batch_size
        FOR UPDATE SKIP LOCKED
    ), pruned AS (
        UPDATE idempotency_keys AS keys
        SET request_body = NULL, response_body = NULL, response_status = NULL
        FROM expired
        WHERE NOT expired.server_issued AND keys.principal_id = expired.principal_id
          AND keys.route = expired.route AND keys.request_key = expired.request_key
        RETURNING 1
    ), deleted AS (
        DELETE FROM idempotency_keys AS keys USING expired
        WHERE expired.server_issued AND keys.principal_id = expired.principal_id
          AND keys.route = expired.route AND keys.request_key = expired.request_key
        RETURNING 1
    )
    SELECT (SELECT count(*) FROM pruned) + (SELECT count(*) FROM deleted);
$$;
