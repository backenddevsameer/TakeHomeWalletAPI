# Temporary tool cleanup

Run this checklist only when the user explicitly requests cleanup or clearly pauses the work to continue later, such as saying “we’ll continue tomorrow.” Leave recorded temporary files in place between ordinary tasks. This file records the procedure and does not authorize cleanup by itself.

Use the current resolved locations from [prerequisites.md](prerequisites.md). Entries marked `Removed` are historical. For a new installation, record its exact location and mark it active in both files. The AWS verification stage uses the dedicated system temp folder `safe-wallet-aws-mx83ckby`.

## Matching removal inventory

| ID | Tool or runtime | Version used | Remove when cleanup is authorized | Status |
| --- | --- | --- | --- | --- |
| T01 | uv | 0.13.8 | Portable executable, download archive, and task-specific uv cache. | Retained |
| T02 | Portable CPython | 3.12.16 | Interpreter files and task-owned aliases. Remove any Windows junction itself after verifying its path and target. | Retained |
| T03 | Wallet test virtual environment and dependencies | Flask 3.1.3, Psycopg and Psycopg Binary 3.3.9, Psycopg Pool 3.3.3, Waitress 3.0.2 | The temporary environment and its packages after the test API processes stop. | Retained |
| T04 | PyYAML | 6.0.4 | The package in T03. Removing that environment removes PyYAML. | Removed |
| T05 | Portable PostgreSQL | 17.12 | Stop the test clusters, then remove the binaries, archive, logs, and test database directories. | Retained |
| T06 | Standalone Docker Compose CLI | 5.7.0 | The temporary standalone executable. | Removed |
| T07 | Python cryptography package | 49.0.0, upgraded to 50.0.2 | The package in T03 and any cached wheels under T01. | Retained |
| T08 | OpenTelemetry SDK and OTLP HTTP exporter | 1.45.3 | The packages in T03, the temporary collector process if running, and exported test telemetry. | Retained |
| T09 | Security audit virtual environment with pip-audit and pip | pip-audit 2.10.1, pip 26.3 | The audit environment, advisory cache, and generated audit reports. | Retained |
| T10 | Portable age and age-keygen | 1.2.1 | The binaries, download archive, disposable recipient keys, and temporary encrypted backup archives. | Removed |
| T11 | Portable nginx | 1.30.8 | Stop the test gateway, then remove the binaries, download archive, generated configurations, and test logs. | Removed |
| T12 | PyJWT with cryptography support | 2.15.1 | Remove with the temporary wallet virtual environment and its test credentials. | Retained |
| T13 | Boto3 and Botocore | 1.44.18 | Remove with the temporary wallet virtual environment. | Retained |
| T14 | Portable Terraform | 1.17.3 | Remove the portable binary, download, working copy, and temporary plan or provider metadata if any. | Retained |
| T15 | Terraform AWS provider plugin | 6.75.0 | Remove the temporary plugin cache and Terraform data directory. | Retained |
| T16 | Portable actionlint | 1.7.12 | Remove the `actionlint-1.7.12` folder and archive under the retained stage 8 temp folder. | Retained |
| T17 | Trivy | 0.76.2 | The GitHub-hosted runner discards the binary, cache, images, and scratch reports. Published workflow artifacts expire after seven days. | Planned on hosted runner |

Stage 9 reused T03, T05, T14, and T15 in `%LOCALAPPDATA%/Temp/safe-wallet-aws-mx83ckby`. After approval, remove the stage 9 access and smoke logs and synthetic fixture with that folder. The local PostgreSQL instance was stopped after verification.

Stage 10 reused T03 and T05 in the same folder. After approval, remove the reconciliation access log and the workflow smoke fixtures with the retained tools. The local PostgreSQL instance was stopped after the suite.

Stage 11 reused that folder for the reversal and reconciliation tests and the native HTTPS benchmark with synthetic funds. Remove its logs, dependency audit output, synthetic database data, and Terraform work copy when cleanup is authorized.

Stage 12 reused the same location. Remove the cutover tests' output, synthetic PostgreSQL database, and `idempotency-cutover-tls` directory with the retained folder after cleanup approval.

## Authorized cleanup sequence

1. Stop only the API, database, gateway, or collector processes started for the task. Close any open file handles. Check the temporary database PID files before removing their data directories.
2. Verify the resolved absolute paths against the ledger. On Windows, keep removal in one shell and use literal paths. Handle task-owned links without following them into other directories. Stop if a target cannot be verified or contains user data.
3. Remove the recorded temporary tools, archives, virtual environments, package caches, databases, test dumps, certificates and credentials, logs, and scratch test scripts. Keep source files, checked-in tests, project dependencies, user data, and pre-existing system tools. If a temporary plugin or durable permission was added, remove only the specific ledgered addition through its supported settings. Command-scoped elevations expire with the command.
4. Verify the paths are absent and the task processes stopped. Record the date, the items removed, and any failures in both ledgers. If cleanup is blocked, retain the entry with its exact location and blocker.
