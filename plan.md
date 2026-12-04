# Wallet API implementation plan

The wallet uses **Python with Flask, Waitress, and PostgreSQL**. The API is stateless and uses PostgreSQL to enforce money rules across requests and instances. The current version adds an append-only ledger, authenticated ownership, verified PostgreSQL TLS, and correlated logs and traces. The original local benchmark was 99.93 TPS across 32 pairs and 10.00 TPS through one account. Deployment work and remaining validation are tracked in [ToDo.md](ToDo.md).

## Implementation status

- [x] Create accounts, deposit funds, transfer funds, and read balances. Accept positive amounts and store nonnegative balances in integer paise.
- [x] Lock both account rows before checking funds and commit the debit and credit together. Enforce the balance bounds in PostgreSQL.
- [x] Support optional `Idempotency-Key` headers on both write routes. Scope replay to an authenticated principal, replay for 30 days, and preserve expired key identities when pruning their bodies.
- [x] Configure a named PostgreSQL volume and a schema migration that can run again on an existing database. Configure `docker compose up --build` to apply the schema before starting the API.
- [x] Bound pool checkout, lock, and statement waits and return `503 database_busy` for known transient database failures.
- [x] Write append-only movement records in the money-write transaction. Serve transaction lookup and paginated wallet history to authorized callers.
- [x] Require owner credentials for wallet access and funding credentials for deposits. Configure HTTPS, TLS-only PostgreSQL access, and separate application and operator roles.
- [x] Emit structured request logs and OpenTelemetry spans with correlation IDs. Supply optional Logstash, Elasticsearch, and Jaeger configuration.
- [x] Document startup, safe retries, testing, benchmarks, and backup and recovery in `README.md`.

## Verification status

- [x] All 29 Python tests passed with temporary native PostgreSQL and stubbed S3. Coverage includes 15-minute JWT validation, rollback and error correlation, archival leases and retries, and checksum validation.
- [x] A fresh local PostgreSQL cluster restored balances, replay results, and the archive queue from synthetic data. The worker resumed only the pending movement.
- [x] The AWS deployment passed Terraform validation and two mocked plans. No real AWS account, client credentials, or data were used. The dependency rescan reported no known advisories.
- [x] Native nginx accepted HTTPS with the configured CA, PostgreSQL rejected plaintext and hostname mismatches, and the restricted runtime role could not alter credentials, ownership, or ledger records.
- [x] An encrypted archive restored balances, ledger records, and replay responses into a fresh local PostgreSQL cluster. The resolved Python dependency scan reported no known advisories after the cryptography upgrade.
- [x] A real PostgreSQL and Waitress restart preserved balances and replayed the original HTTP responses. The earlier direct API verification also covered deposit replays after a restart.
- [x] The retention migration preserved legacy balances and an existing replay. The Compose configuration passed validation.
- [x] A fresh PostgreSQL cluster restored one checksummed dump with the source stopped. Balances, successful and refused replays, and expired keys matched the source snapshot.
- [x] Ran both 30-second benchmark profiles. The distributed run measured 99.93 TPS and 30.07 ms p95. The shared-source run measured 10.00 TPS and 36.27 ms p95. Both conserved funds, with no request failures or sampled lock waits.
- [ ] Verify `docker compose up --build` and a `down` followed by `up` on a host with a Docker daemon.
- [ ] Verify transfer and retrieval of the backup through an approved off-host destination.
- [ ] Run the AWS deployment and client security checks in a real staging account. The [AWS runbook](aws/README.md) and [recovery rehearsal](aws/disaster-recovery.md) use placeholders until an account is selected.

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

- [ ] Repeat the benchmark on the target hardware with representative traffic and a p95 objective. The local distributed run had two responses arrive after the measurement window.
- [ ] Set the backup schedule and define how much data loss and recovery time the deployment can tolerate.

Full double-entry accounting, additional wallet operations, automatic retries, CI, and hosted deployment remain deferred. See [ToDo.md](ToDo.md) for severity and acceptance checks.

## Endpoints

| Endpoint | Input | Success output |
| --- | --- | --- |
| `POST /accounts` | Empty body and an optional `Idempotency-Key` header | `201` with `account_id` and `balance_paise` of zero |
| `POST /transactions` | Optional `Idempotency-Key` header. `type` is `deposit` with `account_id` and `amount_paise`, or `transfer` with `from_account_id`, `to_account_id`, and `amount_paise` | `200` with the account ID and updated balance for each affected account |
| `GET /accounts/{account_id}/balance` | Account ID in the path | `200` with `account_id` and `balance_paise` |
| `GET /accounts/{account_id}/transactions` | Owned account ID, optional `limit` and `before` | `200` with a page of ledger movements |
| `GET /transactions/{transaction_id}` | A transaction the caller posted or an account they own participated in | `200` with the ledger movement |

Errors have a stable code and a short message. The API uses `400` for invalid requests, `404` for unknown accounts, `409` for declined transfers and key conflicts or expiry, and `503` when PostgreSQL aborts a request on a known transient failure or the connection pool is busy.

## File layout

| Path | Purpose |
| --- | --- |
| `WalletAPI/app.py` | Flask routes, connection pool, request validation, and error mapping |
| `WalletAPI/wallet.py` | PostgreSQL wallet operations and replay transactions |
| `WalletAPI/schema.sql` | Account and idempotency tables, balance constraint, and key pruning |
| `WalletAPI/tests/test_wallet_api.py` | Integration tests against an isolated PostgreSQL schema |
| `WalletAPI/benchmark.py` | Paced HTTP throughput, latency, and lock-wait measurements |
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
- A deposit represents funds already received. Funding tokens are issued separately by an operator. External payment settlement and withdrawals remain out of scope for the local deployment.
- The two throughput numbers describe separate benchmark workloads on one PostgreSQL primary. The public Git repository destination will be decided later.

## Open questions for later

- If throughput is a formal acceptance criterion, which hardware and p95 latency threshold should the benchmark use?
- Which Git host and account should own the public repository?

## Spending controls and security evaluation

- [x] Enforce an operator-set UTC daily transfer cap in the source account transaction.
- [x] Reserve available funds and support explicit release. Verify retries, owner access, and restart persistence.
- [x] Restrict edge access to readiness and validate the Terraform rules with mocked plans.
- [ ] Verify live client security controls and build scans in staging.
- [x] Verify the read-only reconciliation command with clean data, committed mismatches, and unavailable database tables.
- [x] Add the GitHub Actions workflow for OS and dependency image scans and Terraform source checks.
- [ ] Run the workflow on a hosted test pull request and require it before release.
- [x] Configure an hourly private reconciliation task and generic SNS alarms.
- [ ] Verify live reconciliation alarm delivery, decide operational lag thresholds, and complete the remaining staging checks. See [ToDo.md](ToDo.md).
- [x] Verify 30-day signed idempotency, legacy replay-only cutover, pruning, and recovery behavior locally.
- [ ] Rehearse legacy cutover and signing-ring rotation on staging before retiring production reservations.
