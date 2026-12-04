# Wallet API

Start the local wallet from this directory with Docker and Compose installed.

```powershell
docker compose up --build
```

Compose creates a development certificate authority and random database credentials, migrates PostgreSQL, and exposes the API at `https://localhost:8443`. To trust the local gateway and provision an account-owner token, run these commands in a second shell.

```powershell
docker compose cp gateway:/run/wallet/gateway/ca.crt ../wallet-local-ca.crt
docker compose run --rm migrate python -m WalletAPI.admin issue-token
```

The command prints the token once, along with its principal and key IDs. Store the token outside the checkout and set `WALLET_TOKEN` in the shell environment. Use the public CA file with clients that support an explicit CA bundle.

```powershell
curl.exe --cacert ../wallet-local-ca.crt -H "Authorization: Bearer $env:WALLET_TOKEN" -X POST https://localhost:8443/accounts
```

For trusted funding jobs, the database operator can add `--funding` when issuing a token. Funding authority permits crediting any assigned account and belongs only to a service that confirms receipt of funds. `issue-token --principal <principal_id>` issues another credential for the same owner. Revoke a token with `docker compose run --rm migrate python -m WalletAPI.admin revoke-token <key_id>`.

## API

Every wallet endpoint takes an `Authorization: Bearer <token>` header.

| Request | Input | Success |
| --- | --- | --- |
| `POST /accounts` | Empty body | `201` with a new owned `account_id` and zero `balance_paise` |
| `POST /idempotency-keys` | An authenticated request with `operation` | `201` with the server-issued key, operation, and UTC expiry |
| `GET /accounts/{id}/balance` | Owned account | `200` with the current balance |
| `GET /accounts/{id}/availability` | Owned account | `200` with `balance_paise`, `held_paise`, and `available_paise` |
| `POST /accounts/{id}/holds` | Owned account, `amount_paise`, and `Idempotency-Key` | `201` with `hold_id`, `account_id`, `amount_paise`, and `status: held` |
| `POST /accounts/{id}/holds/{hold_id}/release` | Owned account and hold, empty body | `200` with `hold_id`, `account_id`, `amount_paise`, and `status: released`. Repeated releases return the same result. |
| `POST /transactions` | `type=deposit`, `account_id`, and `amount_paise`. Requires a funding token. | `200` with a `transaction_id` and deposit account. Balance is included for the account owner. |
| `POST /transactions` | `type=transfer`, `from_account_id`, `to_account_id`, and `amount_paise`. The caller must own the source. | `200` with a `transaction_id`, both account IDs, and the new source balance. The destination balance is included when the caller also owns it. |
| `GET /transactions/{id}` | Transaction ID | `200` with the movement for an account owner involved or the principal that posted it |
| `GET /accounts/{id}/transactions` | Owned account, optional `limit` from 1 to 100 and `before` from `next_before` | `200` with a page of movements and a cursor for the next page |
| `POST /transactions/{id}/reversals` | Accountant credential, verified `case_id`, and `Idempotency-Key` | `201` with the reversal transaction ID, or `409` with a failed status or a business refusal |
| `GET /reversal-notifications` | Sender's wallet credential | `200` with up to 50 notices for that sender's original transfers |

Amounts are positive JSON integers in paise, capped at 9,007,199,254,740,991. The API rejects fractional, zero, and negative amounts, duplicate JSON fields, and self-transfers. It returns `401` for missing or revoked credentials, `403` for unauthorized funding, and `404` for wallets or movements the caller cannot access. Refusals and database timeouts leave all balances unchanged. Request bodies are capped at 16 KiB by the API and gateway.

### Spending limits and holds

The database operator can set a daily outbound transfer limit on an owned account. Use an integer number of paise, `0` to block all outgoing transfers, or `unlimited` to clear a cap. New wallets start unlimited.

```powershell
docker compose run --rm migrate python -m WalletAPI.admin set-spending-limit <account_id> 50000
```

Posted outbound transfers count toward the current UTC day, including those made before a cap was set. A transfer that exceeds the cap returns `409 spending_limit_exceeded`. Incoming transfers, deposits, and holds leave the counter unchanged. The database samples the posting time after taking the account locks. An idempotent replay returns the original outcome. After a refusal, send a fresh key only when you intend a new attempt.

A hold reserves part of the booked balance until the account owner explicitly releases it. Transfers and new holds draw from available funds, which equal booked balance minus active holds and reversal reservations. The daily cap is checked separately when a transfer posts. Hold creation and release keep booked balances unchanged and stay in PostgreSQL with the account state. Persist the returned hold ID in the client workflow. The replay window applies to the creation response even though the hold itself has no expiry.

### Transfer reversals

An operator reviews the grievance or customer request in the approved case system before registering its internal reference. The operator issues the accountant credential separately. Use opaque case references and keep evidence and customer contact details in the case system.

```powershell
docker compose run --rm migrate python -m WalletAPI.admin issue-token --accountant
docker compose run --rm migrate python -m WalletAPI.admin verify-reversal-case <transaction_id> grievance <reference>
```

An accountant submits the returned case ID. The original transfer fixes the amount and parties, and each transfer can be reversed successfully once. A successful reversal posts a separate movement linked to the original. It leaves daily customer spending counters unchanged. The recipient's available balance must cover the full original amount.

An insufficient-funds failure is final for that verified case and leaves both balances unchanged. Later credits or hold releases reserve installments on the recipient account, oldest open reversal first, within the transaction that makes funds available. Once fully reserved, the original sender sees a private wallet notice and needs a new verified case before an accountant can post the reversal. Reserved funds are unavailable to ordinary transfers. An operator can end a reservation with `python -m WalletAPI.admin release-reversal-reservation <reservation_id>`.

## Storage and ledger

PostgreSQL stores balances as `BIGINT` paise. A constraint enforces the balance range. A transfer locks both rows in account-ID order, checks ownership and funds, and commits the debit, credit, and ledger movement together. Deposits write their balance update and movement in one transaction. A stable transaction ID links successful requests, history, and telemetry.

The source account lock also protects the daily counter and reserved balance. A hold and its reservation update commit together. The database constrains the reserved total to the range from zero through the booked balance. Hold records stay in the database. The S3 worker archives posted money movements.

The application database role can insert and read ledger movements. It has no permission to update, delete, or truncate them, and a PostgreSQL trigger also rejects ordinary mutation statements. Balance histories for older accounts start with an opening balance because the previous schema did not record individual movements. The named `wallet_data` volume persists through `docker compose down` and startup with the same project name. `docker compose down --volumes` removes the database and local development certificates.

### Reconciliation

Run the read-only operator check against the wallet database.

```powershell
docker compose run --rm migrate python -m WalletAPI.admin reconcile
```

One PostgreSQL snapshot compares booked balances with net posted movements and reserved balances with active holds and reversal reservations. The JSON result reports `wallets_checked`, `booked_mismatches`, and `hold_mismatches` without account identifiers or amounts. Exit code `0` means the counts agree. Code `1` means there is a discrepancy. Code `2` with `reconciliation_unavailable` means the check could not complete. The query has a five-second statement timeout. Full scans read the accumulated ledger and reservation records. Investigate discrepancies through operator access before making any correction.

## Retry behavior and timeouts

Request a key with `POST /idempotency-keys` and an `operation` of `create_account`, `deposit`, `transfer`, `create_hold`, `release_hold`, or `reverse_transfer`. Send the returned `idempotency_key` in the `Idempotency-Key` header. The key is signed for the authenticated principal and operation and expires 30 days after issuance.

Save the key before sending a write. Reusing it with the same normalized input replays the recorded result, including a business refusal. Different input returns `409 idempotency_conflict`. An expired key with a known signature returns `409 idempotency_key_expired` even after its record has been removed. When its verification key has been retired, it is rejected as invalid. Reconcile an unresolved outcome against transaction history before creating another operation.

### Legacy cutover and pruning

Deploy the upgraded database and API, verify key issuance, and migrate clients to issued keys. Before activation, existing clients can continue their previous write behavior. Once all API tasks and supported rollback images recognize the cutover, the operator can enable it. The database records the activation time and the command is safe to rerun.

```powershell
docker compose run --rm migrate python -m WalletAPI.admin enable-idempotency-cutover
```

After activation every client write requires a key. A known opaque key can replay its original response through its existing deadline. Unknown opaque keys return `409 legacy_idempotency_key`. Deploy with `WALLET_REQUIRE_IDEMPOTENCY_CUTOVER=1` after activation so a restore from before the cutover stays offline until the operator reapplies it.

The usual prune command deletes expired signed records and clears the bodies of expired legacy records, up to 1,000 rows per invocation. Keep legacy reservations until every serving and supported rollback image enforces the cutover. Then retire them in batches using the explicit operator command. Unexpired legacy rows keep their original deadline.

```powershell
docker compose run --rm migrate python -m WalletAPI.admin prune-expired
docker compose run --rm migrate python -m WalletAPI.admin retire-legacy-idempotency-keys
```

| Environment variable | Default | Limit |
| --- | --- | --- |
| `WALLET_DB_POOL_TIMEOUT_SECONDS` | 1 second | Wait for a pooled connection |
| `WALLET_DB_LOCK_TIMEOUT_MS` | 1,000 ms | Wait for one lock |
| `WALLET_DB_STATEMENT_TIMEOUT_MS` | 3,000 ms | Run a SQL statement |

Lock, statement, and pool timeouts and database deadlocks return `503 database_busy`. Retry a write with its original key. When the transaction rolls back, the new key claim rolls back with it.

## Encryption and deployment

The gateway requires HTTPS. PostgreSQL rejects plaintext TCP connections, uses SCRAM password authentication, and the application and migration clients use `verify-full`. The gateway-to-Waitress connection uses HTTP in the private Compose network. Only the HTTPS gateway port is published. The application receives a separate, restricted database credential and never mounts the database operator credential or private server keys. [PostgreSQL TLS](https://www.postgresql.org/docs/17/libpq-ssl.html)

For an existing named volume, stop the previous API before migration. Rotate its `wallet` PostgreSQL password using `psql` and `\password wallet`, then provide the same value as `WALLET_DB_PASSWORD` on the first secure startup. Verify the backup before upgrading. Assign each legacy account to a provisioned principal with `docker compose run --rm migrate python -m WalletAPI.admin assign-legacy-account <account_id> <principal_id>`. The prior global idempotency keys remain reserved and return `409 legacy_idempotency_key`, since their original owners cannot be inferred. For an older anonymous volume, restore its database backup into the new volume before migrating.

For deployment, provision encrypted storage with your infrastructure provider, set `WALLET_ENCRYPTED_VOLUME` to its existing Docker volume name, and include `compose.storage.yaml`. The overlay attaches the specified volume. Verify encryption with the storage provider before adding real data. The default named volume uses the host's storage settings. Use deployment certificates and key management appropriate to the environment.

## Encrypted backup and recovery

Make one archive for balances, ledger movements, credentials, and retry records so they can be restored to the same point in time. Stream it through `age` to an approved recipient key and store the encrypted archive and its checksum off-host. In Bash with `age` installed and `WALLET_BACKUP_RECIPIENT` set to the backup public key:

```bash
set -o pipefail
docker compose exec -T db sh -ec 'PGPASSWORD="$(cat /run/wallet/db/postgres-password)" pg_dump -U wallet -d wallet -Fc' \
  | age --encrypt --recipient "$WALLET_BACKUP_RECIPIENT" --output ../wallet.dump.age
```

Retrieve the encrypted archive and check its checksum. Decrypt into `pg_restore` targeting an empty rehearsal database with a verified TLS connection. Keep the private decryption key separate from the archive. Run the operator migration afterward to recreate the restricted database role and grants for the rehearsal environment.

```bash
age --decrypt --identity "$WALLET_BACKUP_IDENTITY" ../wallet.dump.age \
  | pg_restore --exit-on-error --single-transaction --no-owner --no-privileges --dbname=wallet_rehearsal
```

Restore and compare account balances, active holds, daily counters, and ledger totals. Replay successful and refused requests from the same snapshot and confirm expired keys remain blocked. [PostgreSQL backup](https://www.postgresql.org/docs/17/app-pgdump.html) · [age](https://github.com/FiloSottile/age)

## Logs and traces

The API emits a JSON event for each request it handles. Events contain the route template, status, error code where available, elapsed time, request ID, trace ID, and transaction ID where available. They omit authorization headers, idempotency keys, account IDs, amounts, and request bodies. OpenTelemetry records HTTP, authentication, and database-operation spans and exports them when an OTLP endpoint is configured.

```powershell
docker compose -f compose.yaml -f compose.observability.yaml up --build
docker compose -f compose.yaml -f compose.observability.yaml logs -f logstash
```

The optional stack has Logstash reading rotated JSON logs and Jaeger receiving OpenTelemetry traces. Jaeger's local UI is at `http://127.0.0.1:16686` and uses in-memory trace storage. Add `-f compose.elastic.yaml` with `WALLET_ELASTICSEARCH_URL` and `WALLET_ELASTICSEARCH_API_KEY` from your secret store to ship logs to Elasticsearch over verified TLS. Use the transaction ID to find committed money movements in PostgreSQL and the request or trace ID to investigate timing and failures. [Logstash](https://www.elastic.co/docs/reference/logstash/how-logstash-works) · [OpenTelemetry](https://opentelemetry.io/docs/concepts/signals/traces/)

## Tests and throughput

```powershell
docker compose run --rm migrate python -m unittest discover -s WalletAPI/tests -v
```

Tests use a temporary PostgreSQL schema and the operator connection to prepare fixtures. They cover balance invariants, duplicate and competing transfers, cap enforcement and UTC rollover, hold ownership and release retries, credit rollback, timeouts, ledger integrity, and log redaction.

Run load checks only against a disposable stack because the benchmark creates accounts and movements. Set `WALLET_BENCH_TOKEN` to a test funding credential in the shell environment. The command runs inside the API container over loopback.

```powershell
docker compose exec -e WALLET_BENCH_TOKEN api python -m WalletAPI.benchmark --seconds 30
```

Add `--server-issued-keys` when testing the cutover configuration. The benchmark obtains the transfer keys before the timed window.

The benchmark tests 100 TPS across accounts and 10 TPS on one shared source. The native 30-second run used TLS 1.3, local authentication, and in-memory tracing. It measured 99.90 TPS at 38.46 ms p95 across accounts and 10.00 TPS at 37.65 ms p95 on one source. All 3,300 transfers committed, funds reconciled within the workload, and the sampler saw no lock waits. The staged ingress, Cognito, and remote telemetry still need measurement. See [ToDo.md](ToDo.md).

## GitHub Actions security scans

The [security workflow](.github/workflows/security-scans.yml) builds the local and AWS wallet targets and scans their OS and Python packages. It scans the Terraform source using the same pinned Trivy release. HIGH and CRITICAL findings or scan errors fail the job. The workflow runs on pull requests, pushes to `main`, and manual dispatch. JSON reports from completed scans are retained for seven days and available from the workflow run.

After the first hosted run succeeds, configure `Scan wallet images and Terraform` as a required check on the protected release branch. The hosted run needs a Docker runner and normal access to the source registries and advisory databases. Staging acceptance also includes a scan of the actual deployment plan and the deployed images. [Protected branches](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)

## AWS staging

The [AWS deployment files](aws/README.md) describe short-lived Cognito client credentials, the Fargate API and archive worker, private RDS, and the encrypted S3 archive. Use the [recovery runbook](aws/disaster-recovery.md) to verify disaster recovery before client exposure. Local Compose continues to use its operator-issued development tokens.
