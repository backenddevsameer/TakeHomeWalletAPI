# Wallet API prerequisites and temporary tool ledger

The application dependencies are listed in [WalletAPI/requirements.txt](WalletAPI/requirements.txt). Docker Engine and Compose are prerequisites for the container deployment. The chosen observability services are defined in the Compose overlays. These are separate from the temporary verification tools below.

## Working practice

1. Check whether existing tools can complete the current stage. Download or add a tool only when the stage needs it and the current environment lacks a suitable option.
2. Before adding a temporary tool, record its name, version, source, stage, purpose, and intended location. Prefer a portable binary or virtual environment in a task-specific directory under the system temp folder. Put downloads, caches, test data, generated credentials, and logs under that same directory where possible.
3. Record the actual resolved path and outcome after setup. Keep entries in first-use order and append each later download or reuse to the stage history. Add the same tool ID to [cleanup.md](cleanup.md). Record the ID and setup mechanism for any temporary plugin. Keep credentials out of both files.
4. Keep temporary items on disk until the user explicitly requests cleanup or clearly pauses the work to continue later, such as saying “we’ll continue tomorrow.” Finishing the current task by itself does not trigger cleanup. When cleanup is authorized, remove the recorded temporary items and record the outcome in both files.

## Temporary tools in first-use order

Earlier temporary installations are marked `Removed`. New temporary work stays in the recorded folder until cleanup is authorized. Terraform provider plugins are treated as temporary tools and recorded below.

| ID | Tool or runtime | Version used | First needed | Why it was needed | Status |
| --- | --- | --- | --- | --- | --- |
| T01 | uv | 0.13.8 | Core verification | Downloaded the portable interpreter, created isolated environments, and installed dependencies. | Retained |
| T02 | Portable CPython | 3.12.16 | Core verification | Ran the Flask app and test suite when a system Python runtime was unavailable. | Retained |
| T03 | Wallet test virtual environment and dependencies | Flask 3.1.3, Psycopg and Psycopg Binary 3.3.9, Psycopg Pool 3.3.3, Waitress 3.0.2 | Core verification | Ran the API, connected it to PostgreSQL, and later served HTTP during smoke tests and benchmarks. Transitive packages were isolated in this environment. | Retained |
| T04 | PyYAML | 6.0.4 | Core verification | Parsed the Compose YAML for a static configuration check when Docker was unavailable. | Removed |
| T05 | Portable PostgreSQL | 17.12 | Core verification | Ran real integration tests. The bundled `psql`, `pg_ctl`, `pg_dump`, and `pg_restore` also supported migrations, restart tests, and restore rehearsals. | Retained |
| T06 | Standalone Docker Compose CLI | 5.7.0 | Idempotency and persistence | Validated Compose manifests and checked whether a Docker daemon was available. | Removed |
| T07 | Python cryptography package | 49.0.0, upgraded to 50.0.2 | Security hardening | Generated development certificates and tested the patched dependency after the advisory scan. The temporary install lived in T03. | Retained |
| T08 | OpenTelemetry SDK and OTLP HTTP exporter | 1.45.3 | Security and observability | Exported native HTTP and database-operation traces to a disposable local collector. The temporary install lived in T03. | Retained |
| T09 | Security audit virtual environment with pip-audit and pip | pip-audit 2.10.1, pip 26.3 | Security hardening | Scanned resolved Python dependencies and reran the scan after the cryptography upgrade. Transitive packages were isolated in the audit environment. | Retained |
| T10 | Portable age and age-keygen | 1.2.1 | Encrypted backup verification | Generated a disposable backup recipient and exercised the encrypted dump and restore. | Removed |
| T11 | Portable nginx | 1.30.8 | HTTPS verification | Ran the gateway configuration locally and checked certificate verification and authenticated HTTPS writes. | Removed |
| T12 | PyJWT with cryptography support | 2.15.1 | Short-lived client credential verification | Signs synthetic test tokens and verifies Cognito RS256 access-token claims. Installed in T03. | Retained |
| T13 | Boto3 and Botocore | 1.44.18 | Archive implementation and verification | Provides the S3 client for encrypted conditional uploads and verifies the SDK operation model locally. Installed in T03. | Retained |
| T14 | Portable Terraform | 1.17.3 | AWS deployment file verification | Formats and validates AWS deployment files without applying cloud infrastructure. | Retained |
| T15 | Terraform AWS provider plugin | 6.75.0 | AWS deployment file verification | Supplies AWS resource schemas for local Terraform validation. Installed under the temporary Terraform data directory. | Retained |
| T16 | Portable actionlint | 1.7.12 | GitHub Actions workflow validation | Checked workflow structure and expressions using the checksum-verified Windows AMD64 binary from the [upstream release](https://github.com/rhysd/actionlint/releases/tag/v1.7.12). Archive SHA-256 is `6e7241b51e6817ea6a047693d8e6fed13b31819c9a0dd6c5a726e1592d22f6e9`. | Retained |
| T17 | Trivy | 0.76.2 | Hosted GitHub Actions scan | Scans both wallet images and Terraform source. The [upstream Linux AMD64 archive](https://github.com/aquasecurity/trivy/releases/tag/v0.76.2) is pinned by SHA-256 in the workflow. The runner stores the binary, cache, and reports under its job temp directory. | Planned on hosted runner |

Portable sources used were the official uv and Compose release archives, uv-managed CPython, PyPI for Python dependencies, the EDB Windows binary archive for PostgreSQL, the upstream age release, and nginx.org. For future entries, record the exact release or package source and checksum when available.

## Stage history

| Order | Stage | Tools provisioned or reused | Temporary location and outcome |
| --- | --- | --- | --- |
| 1 | Core API verification | Added T01–T05. | Used `safe-wallet-api-verification` and temporary PostgreSQL data directories. |
| 2 | Requested rerun and clean-shell startup check | Reused the existing T01–T05 setup. | Ran the two tests and checked the README startup command. Then removed the core verification tools and data after the requested cleanup. |
| 3 | Idempotency and persistence verification | Provisioned T01–T03, T05, and T06 again. | Used `safe-wallet-feature-verification-mx4kztoe` for the regression suite, native restart, and Compose config validation. Removed afterward. |
| 4 | Final code verification | Provisioned T01–T03, T05, and T06 again. | Used `safe-wallet-final-verification-mx4l7l07` for the eight-test suite and HTTP restart checks. Removed afterward. |
| 5 | Money-rules checklist | Provisioned T01–T03 and T05 again. | Used `safe-wallet-checklist-mx4lfy1k` for the test suite and targeted balance checks. Removed afterward. |
| 6 | Timeout, throughput, and recovery checks | Provisioned T01–T03, T05, and T06 again. | Used `safe-wallet-followups-mx7iywg6` for regression tests, load profiles, and a native backup restore. Removed afterward. |
| 7 | Ledger, security, and observability verification | Provisioned T01–T03 and T05–T06 again. Added T07–T11. | Used `safe-wallet-hardening-mx81vyze` for TLS, trace export, the advisory scan, and encrypted recovery. Removed afterward. |
| 8 | AWS, credential, error, and archival checks | Provisioned T01–T03, T05, and T07–T09 again. Added T12–T15 from PyPI, HashiCorp release archives, and the Terraform Registry. | `%LOCALAPPDATA%/Temp/safe-wallet-aws-mx83ckby` contains portable tools, synthetic PostgreSQL fixtures, and Terraform provider data. Test clusters are stopped. Retain the files until the user authorizes cleanup. |
| 9 | Spending limits, holds, and readiness security | Reused T03, T05, T14, and T15. | Used the stage 8 folder for PostgreSQL concurrency, permission, and restart tests and mocked Terraform plans. Retained the synthetic fixtures and logs. |
| 10 | Reconciliation and GitHub Actions | Reused T03 and T05. Added T16 locally and configured T17 for the hosted runner. | Used the stage 8 folder for the PostgreSQL test output, portable linter, and workflow fixtures. The PostgreSQL instance is stopped. |
| 11 | Reversals, secured benchmark, and reconciliation alarms | Reused T03, T05, T09, T14, and T15. | Retained the native PostgreSQL test and HTTPS benchmark logs, the dependency advisory check, and copied Terraform checks in the stage 8 folder. The PostgreSQL instance is stopped. |
| 12 | Signed idempotency cutover and restored workflow | Reused T03, T05, T14–T16. | Used the stage 8 folder for the regression output, isolated synthetic cutover database, local test key ring, and mocked Terraform plans. |
