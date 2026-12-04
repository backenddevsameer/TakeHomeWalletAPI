# Wallet API capabilities

Use the same capability ID, title, status, and severity in this catalog and [ToDo.md](ToDo.md). Record a new idea in both files as `TBD`. Update both files when its status changes. When a capability reaches `Done`, keep it here and remove its open row from `ToDo.md`. Record what passed evaluation and link the relevant tests or runbook. Discuss design tradeoffs and get confirmation before implementing a proposal.

| Status | Meaning |
| --- | --- |
| `TBD` | To Be Developed. Proposed, awaiting a decision, or ready to start. |
| `IP` | In Progress. Approved implementation is underway. |
| `QE` | Quality Evaluation. Implementation exists and functional or deployment checks remain. |
| `SE` | Security Evaluation. Security review or acceptance checks are underway. |
| `Done` | Implemented and evaluated for the stated scope. Pending deployment checks have their own IDs. |

## Completed capabilities

| ID | Status | Capability | Delivered scope |
| --- | --- | --- | --- |
| CAP-001 | Done | Account creation and balance reads | Server-generated accounts start at zero. Owners can read balances in integer paise. |
| CAP-002 | Done | Funding-authorized deposits | Funding credentials can credit assigned accounts. The balance update and movement commit together. |
| CAP-003 | Done | Atomic transfers and money validation | Ordered row locks, funds checks, integer amounts, balance bounds, and rollback cover success, refusal, and competing transfers. |
| CAP-004 | Done | Append-only ledger and wallet history | Stable transaction IDs, transaction lookup, and paginated history for authorized callers. |
| CAP-005 | Done | Local authentication and ownership | Operator-issued bearer tokens are stored as digests, revocable, and scoped by principal and funding authority. |
| CAP-006 | Done | Scoped idempotency and replay | Repeat matching writes within their replay window. Reject changed input or expired keys. CAP-030 adds signed issuance and legacy retirement. |
| CAP-007 | Done | Legacy-data migration and ownership assignment | Schema can be reapplied, old funded accounts receive opening entries, and operator assignment protects legacy wallets. Global pre-upgrade keys remain reserved. |
| CAP-008 | Done | Local PostgreSQL restart persistence | Named volume and startup migration are configured. Native restarts preserved balances and replay records. Compose lifecycle verification is CAP-022. |
| CAP-009 | Done | Bounded database waits | Pool, lock, and statement timeouts return `503` on known transient errors. Integration tests cover rollback and safe retries. |
| CAP-010 | Done | Development TLS and database roles | Local HTTPS, certificate-verified PostgreSQL TLS, SCRAM authentication, and separate application and operator roles. |
| CAP-011 | Done | Request and response hardening | Size limits, duplicate JSON field rejection, cache-control headers, configured gateway throttling, and hidden counterparty balances. |
| CAP-012 | Done | Structured request logging | Correlation IDs, timing, status, and errors are recorded with an allowlist that excludes credentials and raw payloads. |
| CAP-013 | Done | OpenTelemetry trace export | Native HTTP, authentication, and database spans were exported and matched with a logged transaction. Target-stack delivery is CAP-026. |
| CAP-014 | Done | Encrypted backup and local restore | One encrypted archive restored balances, ledger records, and replay responses to a fresh PostgreSQL cluster. Remote recovery is CAP-023. |
| CAP-015 | Done | Integration and local security checks | All 18 tests passed. Native checks covered TLS, database permissions, secrets in logs, and resolved Python dependency advisories. |
| CAP-016 | Done | Throughput benchmark harness | Paced load checks report committed TPS, p95, failures, sampled lock waits, and funds conservation. The earlier native baseline is recorded. |
| CAP-017 | Done | Temporary tool and cleanup ledgers | Tool needs, stages, versions, and approval-gated cleanup are documented in `prerequisites.md` and `cleanup.md`. |
| CAP-018 | Done | Wallet spending limits | Operator-set outbound caps in paise reset on the UTC day. Tests cover concurrency, refusal and rollback, migrated counters, and runtime permissions. |
| CAP-019 | Done | Holds and releases | Account owners can reserve available funds and release explicitly. Tests cover competing debits, authorization, release retries, and restart persistence. |
| CAP-020 | Done | Transfer reversals | Accountants can post one full reversal using a verified case. Tests cover final failures, installments, private notices, operator release, and ledger reconciliation. Live identity and archive checks are CAP-024 and CAP-033. |
| CAP-030 | Done | Bounded idempotency retention | Signed principal- and operation-bound keys expire after 30 days. Legacy cutover preserves replay deadlines and guards retirement. Tests cover physical prune, invalid claims, compatibility, and recovery defaults. Staging rollout is CAP-032. |
| CAP-038 | Done | Local verification of short-lived Cognito credentials | Synthetic RS256 access tokens verified the 15-minute maximum, issuer and client binding, expiry, and funding scopes. Live Cognito verification is CAP-024. |
| CAP-039 | Done | Client error propagation and correlation | API errors return safe messages and request and trace IDs. Tests verify that failed writes roll back and matching spans and logs omit database error details. |
| CAP-040 | Done | Transactional archive outbox and local recovery | Every committed ledger movement enqueues an archive job. A fresh PostgreSQL restore preserved balances, replay results, and pending work. Live S3 acceptance is CAP-033. |

## Open capabilities

| ID | Severity | Status | Capability | Current state |
| --- | --- | --- | --- | --- |
| CAP-021 | Medium | TBD | Status webhooks | Define signing, durable delivery, retry behavior, and consumer deduplication. |
| CAP-022 | High | QE | Full Docker deployment verification | Compose configuration passed validation. Cold start, upgrade, and volume recreation still need a Docker-enabled host. |
| CAP-023 | High | QE | Encrypted production storage and off-host recovery | RDS backup controls and the recovery runbook are ready. Rehearse AWS recovery and define cross-account and remote retention requirements. |
| CAP-024 | High | QE | Managed identity and secrets | Cognito M2M and AWS secret references are configured. Verify issued credentials, role separation, and rotation on staging. |
| CAP-025 | High | QE | Container image and dependency scanning in CI | GitHub Actions builds and scans both wallet targets and Terraform source. Hosted execution, report delivery, and required-check configuration remain open. |
| CAP-026 | Medium | QE | Logstash, Elasticsearch, and Jaeger delivery verification | The Compose overlays exist. End-to-end delivery, redaction, and sink recovery remain unverified. |
| CAP-027 | Medium | TBD | Internal transport and telemetry hardening | Decide how to secure gateway-to-app and OTLP traffic and dashboard access in the target environment. |
| CAP-028 | Medium | QE | Ledger reconciliation and operational alerts | The read-only job and generic SNS alarms are configured. Live scheduling, alert delivery, and operational thresholds remain open. |
| CAP-029 | Medium | QE | Secured throughput benchmark | Native HTTPS measured 99.90 and 10.00 TPS with no failed transfers. Staged ingress, Cognito, and remote telemetry still need measurement. |
| CAP-031 | High | SE | Client access and security acceptance | Local credential, isolation, and redaction tests passed. Public readiness is blocked in the gateway configuration and mocked AWS plans. Live TLS, WAF, rotation, alert delivery, and deployment scans remain open. |
| CAP-032 | High | QE | AWS deployment files | Terraform validation and two mocked plans passed. The real plan, deployment and signed-key cutover need an approved staging account. |
| CAP-033 | High | QE | S3 transaction archival service | Worker and backfill are implemented. S3 stubs confirm encrypted conditional uploads. Verify delivery, recovery, and retention in S3. |
| CAP-034 | Medium | TBD | Full double-entry accounting | Review a typed, append-only journal with balanced entries and a reconciled migration from the movement ledger. |
| CAP-035 | Medium | TBD | Withdrawals and external payment settlement | Define payment provider, lifecycle, reconciliation, and error handling. |
| CAP-036 | Low | TBD | Automatic same-key retries | Define which transient responses clients can retry, their backoff, and the replay-window boundary. |
| CAP-037 | Low | TBD | Public repository release | The local candidate passed path and credential-pattern checks. Choose the publication owner and review the exact release candidate before approval. |
| CAP-041 | Medium | TBD | Post-quantum cryptography migration | Current RSA usages are documented. Review hybrid key establishment and provider-supported changes for authentication signatures. |
