# Wallet API follow-ups

This table mirrors every capability whose status differs from `Done` in [capabilities.md](capabilities.md). High severity items are client release or money-safety requirements. Update the same ID in both files when its status changes.

| ID | Severity | Status | Capability | Acceptance check |
| --- | --- | --- | --- | --- |
| CAP-021 | Medium | TBD | Status webhooks | Confirm event scope and authentication. Verify durable delivery, signature checks, and retries after downtime. |
| CAP-022 | High | QE | Full Docker deployment verification | Start from a clean checkout and from an existing volume. Check HTTPS, TLS-only PostgreSQL, bootstrap permissions, and balances, ledger entries, and retry results after `down` and `up`. |
| CAP-023 | High | QE | Encrypted production storage and off-host recovery | Rehearse RDS point-in-time recovery and an approved off-host restore. Verify booked balances, active holds, spend counters, and retry records from the same snapshot. Set recovery objectives, backup retention, and key access. |
| CAP-024 | High | QE | Managed identity and secrets | Verify live Cognito tokens, auditable funding scopes, rotation, and rejection of expired or mis-scoped credentials in staging. |
| CAP-025 | High | QE | Container image and dependency scanning in CI | Run the GitHub Actions workflow on a test PR. Confirm clean and failing scan outcomes and seven-day report availability. Require the check on the release branch after acceptance. |
| CAP-026 | Medium | QE | Logstash, Elasticsearch, and Jaeger delivery verification | Correlate a transaction in Elastic and Jaeger. Verify redaction, retention, and delivery after a sink outage. |
| CAP-027 | Medium | TBD | Internal transport and telemetry hardening | Enforce the agreed internal TLS and dashboard access policies. Verify that gateway logs protect credentials. |
| CAP-028 | Medium | QE | Ledger reconciliation and operational alerts | Run the private hourly task on staging. Verify mismatches, failed or missing runs, generic SNS delivery, and approved backup and prune lag thresholds. |
| CAP-029 | Medium | QE | Secured throughput benchmark | Native HTTPS measured 99.90 TPS across wallets and 10.00 TPS on one wallet. Repeat with staged ingress, Cognito, and remote telemetry and record p95, failures, and lock waits. |
| CAP-030 | Medium | TBD | Bounded idempotency retention | Server-issued expiring keys are approved in principle. Confirm the replay window and the legacy cutover before allowing any reservation to be retired. |
| CAP-031 | High | SE | Client access and security acceptance | Verify the public readiness block and healthy private targets in staging. Check client isolation, WAF and rate limits, TLS, rotation, and alert delivery. Scan built images and the actual infrastructure plan before client exposure. |
| CAP-032 | High | QE | AWS deployment files | Run a real plan and staging deploy once an approved AWS account, certificate, domain and client CIDRs are available. Live Cognito, CloudWatch, and X-Ray delivery remain staging gates. |
| CAP-033 | High | QE | S3 transaction archival service | Verify the live worker's least-privilege role, backlog recovery, conditional writes, and matching object checksums in S3. Approve retention and off-host or cross-region requirements. |
| CAP-034 | Medium | TBD | Full double-entry accounting | Review wallet liability and settlement control accounts, database-enforced balanced postings, immutable corrections, and migration reconciliation. |
| CAP-035 | Medium | TBD | Withdrawals and external payment settlement | Agree on the provider, supported states, settlement reconciliation, and idempotency. |
| CAP-036 | Low | TBD | Automatic same-key retries | Verify bounded backoff and define which transient errors support safe automatic retries within the replay window. |
| CAP-037 | Low | TBD | Public repository release | Candidate path and credential-pattern checks passed locally. Confirm the publication owner and review the exact release tree and history before approving publication. |
| CAP-041 | Medium | TBD | Post-quantum cryptography migration | Review hybrid ML-KEM at AWS ingress and test client compatibility and negotiated groups. Inventory certificate and Cognito signing dependencies and confirm supported migration paths. |

## Deployment gates and pending decisions

- **Client deployment and archive.** Staging requires an approved account and region, API domain and ACM certificate, client allowlist, archive retention, and recovery objectives.

### Proposed order for TBD work

1. **CAP-028, reconciliation.** The on-demand check and private hourly AWS task compare booked balances to ledger totals and reserved funds to open holds and reversal reservations. Confirm hosted alarm delivery and decide any additional lag thresholds.
2. **CAP-025 and CAP-027, deployment controls.** The image and Terraform scan workflow is ready for its first hosted run. For internal transport, choose managed TLS and private dashboard access in staging. A service mesh adds automated identity and certificate rotation with more operational overhead.
3. **CAP-030 and CAP-036, retry lifecycle.** Propose 30 days from issuance for the new signed, principal- and operation-bound keys. Continue replaying existing opaque keys through their original deadlines while rejecting new writes with opaque keys after cutover. Delete legacy reservations only after every write path and supported rollback reject opaque keys permanently. Define bounded backoff for timeouts, `429`, and safe transient `503` responses using the original key.
4. **CAP-034, double-entry accounting.** Review the chart of accounts, enforce balanced postings in one database transaction, and reconcile the journal against wallet balances and external settlement records before cutover.
5. **CAP-021 and CAP-035, integrations.** Start webhooks with signed settlement events, stable event IDs, and a durable retry queue. Plan withdrawals after the posting and reversal model is agreed. The provider and settlement rules determine when funds are reserved, posted, or released.
6. **CAP-037, release.** Confirm the host and owner, review the exact release tree and history, and obtain explicit approval before publishing.
7. **CAP-041, post-quantum migration.** Prioritize long-lived confidential traffic and confirm provider support separately for signatures. Hybrid key agreement can be evaluated on staging without changing the wallet storage cipher.

## Review findings addressed

- **High.** Unauthenticated account access and funding. Authenticated owner checks now protect balances, source debits, and history. Funding requires an explicitly issued credential.
- **High.** Plaintext public entry point and shared privileged database login. The deployment now exposes HTTPS, verifies PostgreSQL TLS, and separates application and operator credentials.
- **High.** Replay keys previously shared a namespace across callers. Requests now scope keys by principal and endpoint. Legacy global keys remain reserved during upgrade.
- **Medium.** Counterparty balances and request data could flow into consumers without a caller boundary. Responses restrict balance visibility and telemetry uses an allowlist of correlation fields.
- **Medium.** Unbounded input and ambiguous duplicate JSON fields. The gateway and API bound body size and the decoder rejects duplicate fields.
- **Medium.** Database-backed readiness was publicly reachable. The local gateway and AWS listener configurations block public probes. Direct health checks remain configured, and the mocked AWS plan verifies rule precedence.
- **Advisory.** The Python audit flagged `cryptography` 49.0.0 for CVE-2026-69247. The dependency minimum is now 50.0.0, and a rerun with 50.0.2 reported no known advisories across the resolved Python dependencies. [Upstream advisory](https://github.com/pyca/cryptography/security/advisories/GHSA-g6cj-pr64-35w5)
