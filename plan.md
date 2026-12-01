# Wallet API implementation plan

The core wallet and both follow-up features are implemented in **Python with Flask, Waitress, and PostgreSQL**. The API is stateless and uses PostgreSQL to enforce the money rules across requests and instances. The design targets **100 committed transfers per second across many accounts** and **10 committed transfers per second touching one account**. Both targets still need a load test.

## Implementation status

- [x] Create accounts, deposit funds, transfer funds, and read balances through three routes. Accept positive amounts and store nonnegative balances in integer paise.
- [x] Lock both account rows before checking funds and commit the debit and credit together. Enforce the balance bounds in PostgreSQL.
- [x] Support optional `Idempotency-Key` headers on both write routes. Store the input and original result in PostgreSQL with the operation. Replay the result for matching retries and reject changed input for a reused key.
- [x] Configure a named PostgreSQL volume and a schema migration that can run again on an existing database. Configure `docker compose up --build` to apply the schema before starting the API.
- [x] Document startup, safe retries, testing, and backup and restore for the previous anonymous volume in `README.md`.

## Verification status

- [x] All eight native PostgreSQL integration tests passed, including the deeply nested JSON regression, successful and refused transfers, idempotent replays and conflicts, and concurrent duplicate transfers.
- [x] HTTP smoke checks through Waitress verified that competing transfers with different keys conserved funds and that a failed credit rolled back the debit. The suite still needs permanent tests for these two cases.
- [x] A real PostgreSQL and Waitress restart preserved balances and replayed the original HTTP responses. The earlier direct API verification also covered deposit replays after a restart.
- [x] A legacy backup and restore followed by repeated schema migration preserved existing balances. The Compose configuration passed validation.
- [ ] Verify `docker compose up --build` and a `down` followed by `up` on a host with a Docker daemon.
- [ ] Measure 100 committed TPS on distributed accounts and 10 committed TPS on one shared account. Record p95 latency, failures, lock waits, and conservation of funds.

## Flask vs. Go

| Trade-off | Python with Flask, Waitress, and Psycopg | Go with `net/http` and `pgx` |
| --- | --- | --- |
| Implementation time | Concise route handlers and a built-in test client. Validate JSON types explicitly, including rejecting booleans as amounts. | Typed request structs and integer fields make the contract explicit. Standard-library handlers take more setup for JSON decoding, validation, and error responses. |
| Deployment and concurrency | Ship a Python runtime and dependencies. Waitress uses a bounded worker thread pool, and Psycopg manages database connections. | Ship a compiled API binary with its HTTP server built in. Handlers run concurrently, and `pgxpool` bounds database connections. |
| Money safety and throughput | Both stacks need the same PostgreSQL transaction, row locks, and constraints. | The Go runtime can reduce application overhead, but the throughput of one heavily used account still depends on how long each transaction holds its row lock. |

Flask was chosen for the one-hour build because its shorter HTTP and test setup left more time to verify the SQL. Either stack is a candidate for the throughput targets. Measure the same workload before making a performance-driven switch. [Flask testing](https://flask.palletsprojects.com/en/stable/testing/) · [Waitress](https://flask.palletsprojects.com/en/stable/deploying/waitress/) · [Psycopg pooling](https://www.psycopg.org/psycopg3/docs/advanced/pool.html) · [Go HTTP](https://pkg.go.dev/net/http) · [pgx pooling](https://pkg.go.dev/github.com/jackc/pgx/v5/pgxpool)

## Where a balance can go negative

Suppose A has 1,000 paise and B and C each have zero. Two requests each try to transfer 700 from A, one to B and one to C. If both read A before either debits it, both pass the funds check. The first subtraction leaves 300. A second subtraction based on the earlier approval leaves **−400** if the database allows it. If both write the precomputed balance of 300 instead, both recipients can still be credited 700, creating 700 paise despite every balance staying nonnegative.

**The balance check and both writes run in one PostgreSQL transaction.** The transfer locks both account rows in ascending account-ID order before checking the balances. It checks the source funds and destination limit against the locked values, then commits the debit and credit together. Once the first transfer commits, the second sees 300 and returns `409 insufficient_funds`. If either write fails, both updates roll back. Consistent lock ordering also reduces deadlocks when transfers run in opposite directions. [PostgreSQL row locking](https://www.postgresql.org/docs/current/explicit-locking.html) · [Psycopg transactions](https://www.psycopg.org/psycopg3/docs/basic/transactions.html)

The `accounts` table stores balances as `BIGINT` paise with a database check enforcing zero through the API’s maximum. Deposits use an atomic increment, reads use the primary, and short transactions and a bounded pool let requests touching unrelated accounts proceed independently. Compose exposes the API on loopback and keeps PostgreSQL on the private Compose network. [PostgreSQL constraints](https://www.postgresql.org/docs/current/ddl-constraints.html) · [Compose service readiness](https://docs.docker.com/compose/how-tos/startup-order/)

## Open follow-ups

- [ ] Add permanent PostgreSQL tests for competing transfers using different keys and a failed credit after the debit. The concurrent duplicate test covers two requests with the same key.
- [ ] Bound database wait times and run the throughput checks with funded fixtures. At 10 TPS, a shared account needs to release its lock for another transfer about every 100 ms on average, with headroom for queueing.
- [ ] Set an idempotency key retention policy that defines the safe retry window. Plan off-host backups and verify a restore for deployments that need recovery after host or volume loss.

The movement log, full accounting ledger, automatic retries, tracing, CI, and hosted deployment remain deferred.

## Three endpoints

| Endpoint | Input | Success output |
| --- | --- | --- |
| `POST /accounts` | Empty body and an optional `Idempotency-Key` header | `201` with `account_id` and `balance_paise` of zero |
| `POST /transactions` | Optional `Idempotency-Key` header. `type` is `deposit` with `account_id` and `amount_paise`, or `transfer` with `from_account_id`, `to_account_id`, and `amount_paise` | `200` with the account ID and updated balance for each affected account |
| `GET /accounts/{account_id}/balance` | Account ID in the path | `200` with `account_id` and `balance_paise` |

Errors have a stable code and a short message. The API uses `400` for invalid requests, `404` for unknown accounts, and `409` for insufficient funds, an out-of-range resulting balance, or a key reused for different input.

## File layout

| Path | Purpose |
| --- | --- |
| `WalletAPI/app.py` | Flask routes, connection pool, request validation, and error mapping |
| `WalletAPI/wallet.py` | PostgreSQL wallet operations and replay transactions |
| `WalletAPI/schema.sql` | Account and idempotency tables and balance constraint |
| `WalletAPI/tests/test_wallet_api.py` | Integration tests against an isolated PostgreSQL schema |
| `WalletAPI/requirements.txt`, `WalletAPI/Dockerfile` | App dependencies and container build |
| `compose.yaml`, `README.md`, `.gitignore` | Root startup command, run and test instructions, and exclusions |

## Original one-hour timebox

This was the initial schedule for the core build. The implementation and verification checklists reflect the work completed since then.

| Minutes | Work |
| --- | --- |
| 0–12 | Set up Compose, schema, and API startup |
| 12–30 | Implement and verify database operations, starting with transfers |
| 30–42 | Wire the three routes, validation, and errors |
| 42–55 | Run the three PostgreSQL integration tests |
| 55–60 | Verify one-command startup and finish the README |

## Assumptions

- Docker and Compose are prerequisites for the one-command startup path from a checkout.
- Accounts get server-generated IDs and start at zero. Amounts are positive whole paise in one currency. Reject self-transfers and cap amounts and balances at 2^53 − 1 paise for exact representation by common JSON clients.
- A deposit represents funds already received. Authentication, external payment settlement, and withdrawals are out of scope for the local demo.
- The two throughput numbers describe separate benchmark workloads on one PostgreSQL primary. The public Git repository destination will be decided later.

## Open questions for later

- If throughput is a formal acceptance criterion, which hardware and p95 latency threshold should the benchmark use?
- Which Git host and account should own the public repository?
