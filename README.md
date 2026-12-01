# Wallet API

Run `docker compose up --build` from this directory with Docker and Compose installed. The API listens at `http://127.0.0.1:8080`. Compose applies the schema before starting the API. PostgreSQL has no published host port. The Compose default is a public demo password for local use. Supply `WALLET_DB_PASSWORD` through the environment to override it on first startup.

## Storage

PostgreSQL stores balances as `BIGINT` values in paise and enforces a nonnegative balance with a database constraint. A transfer locks both accounts before checking funds and commits the debit and credit in one transaction. PostgreSQL also stores keyed requests and their original responses in the same transaction as the write.

## API

| Request | Input | Success |
| --- | --- | --- |
| `POST /accounts` | Empty body | `201` with `account_id` and `balance_paise` of zero |
| `POST /transactions` | JSON with `type` set to `deposit`, plus `account_id` and `amount_paise` | `200` with `account_id` and `balance_paise` |
| `POST /transactions` | JSON with `type` set to `transfer`, plus `from_account_id`, `to_account_id`, and `amount_paise` | `200` with both account IDs, `from_balance_paise`, and `to_balance_paise` |
| `GET /accounts/{account_id}/balance` | Account ID in the path | `200` with `account_id` and `balance_paise` |

An amount must be a positive JSON integer. Amounts and balances are capped at 9,007,199,254,740,991 paise. The API returns `400` for invalid inputs, including zero or negative amounts, fractional amounts, and transfers to the same account. It returns `404` for unknown accounts and `409` for insufficient funds or a balance limit conflict. A refused transfer leaves both balances unchanged.

## Safe retries

Send an `Idempotency-Key` header with account creation, deposits, or transfers. A key can contain 1–128 visible ASCII characters, excluding commas. Use a new key for each intended operation and reuse it for retries. The same key and input on the same endpoint return the original status and response body, including business refusals such as insufficient funds. Use a new key to try again after funding the source account. Reusing a key on the same endpoint with different input returns `409 idempotency_conflict`. Requests without a key run independently.

## Restart and upgrade

The Compose project's `wallet_data` volume retains account balances and idempotency records across `docker compose restart` and `docker compose down` followed by `docker compose up --build`. Use the same Compose project name. `docker compose down --volumes` deletes this data.

If you have data in the previous version's anonymous volume, back it up before starting the updated stack. Run these commands while the previous database container is available. The backup is saved outside the checkout.

```sh
docker compose stop api
docker compose exec -T db pg_dump -U wallet -d wallet -Fc -f /tmp/wallet-before-persistence.dump
docker compose cp db:/tmp/wallet-before-persistence.dump ../wallet-before-persistence.dump
```

With the updated Compose file, start only PostgreSQL on the fresh named volume and restore the backup before starting the API.

```sh
docker compose up -d --wait db
docker compose cp ../wallet-before-persistence.dump db:/tmp/wallet-before-persistence.dump
docker compose exec -T db pg_restore -U wallet -d wallet --exit-on-error --single-transaction /tmp/wallet-before-persistence.dump
docker compose up --build
```

## Tests

With the stack running, run `docker compose exec api python -m unittest discover -s WalletAPI/tests -v`. The integration tests use a separate schema in PostgreSQL and cover successful and refused transfers, replayed results, key conflicts, and concurrent duplicate requests.

## Known limitations

- The API is a local demo and has no authentication.
- Requests without an idempotency key execute independently. Saved keys and responses have no expiration, so storage grows with the number of keyed requests.
- The Compose volume handles routine restarts. Recovery from host or volume loss requires an off-host backup, which the stack does not create.
- Transfers involving the same account can queue for row locks. The targets of 100 TPS across many accounts and 10 TPS on one account remain unbenchmarked.

## Proposed follow-up changes

1. **Test competing transfers and partial failures.** The insufficient-funds test exits before either balance is written. Add one PostgreSQL test for concurrent transfers with different keys that verifies exactly one debit succeeds when funds are limited and the total stays constant. Add another that forces the credit to fail after the debit executes and verifies both original balances.
2. **Bound database waits and measure contention.** Set pool checkout, lock, and statement timeouts. Return a documented `503` for known transient failures after rollback. Measure committed throughput, p95 latency, and lock waits at both throughput targets. [PostgreSQL timeout settings](https://www.postgresql.org/docs/17/runtime-config-client.html)
3. **Define a retry window before pruning idempotency records.** Keep enough information to reject expired keys, since deleting a record could let a late retry apply the write again.
4. **Back up balances and retry records together.** Schedule off-host PostgreSQL backups and rehearse restoring both tables from the same backup.
