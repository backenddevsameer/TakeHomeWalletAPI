# Disaster recovery rehearsal

The AWS configuration enables encrypted Multi-AZ RDS, automated backups, 14 days of point-in-time recovery by default, deletion protection, and a final snapshot on deliberate deletion. The S3 archive is encrypted and versioned. These settings need a staging recovery drill before client release. Record the agreed recovery point and recovery time objectives, then measure them in the drill.

## Database unavailable or data integrity uncertain

1. Stop new money writes and pause the archive worker. One way is to set `enable_services = false` and review the Terraform plan. Record the incident cutoff, last healthy time, and latest restorable time outside the repository.
2. Restore RDS to a **new isolated instance** at the approved recovery point. Use private subnet and database security groups, the approved parameter group with `rds.force_ssl=1`, and an operator credential in Secrets Manager. Leave the original instance intact while evaluating the restore. [RDS point-in-time restore](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PIT.html)
3. Set `recovery_db_host` and `recovery_admin_secret_arn` only after confirming the restored instance identity and certificate. Review the resulting task definitions. Run the operator migration against the restored database so the app, archive-worker, and reconciliation roles use the configured passwords.
4. Reconcile account balances, active holds, daily spend counters, ledger IDs, idempotency records, access mappings, and queue state against the approved recovery snapshot. Restore access to the signing ring and verify signed and legacy retries. If the recovered database predates an activated cutover, reapply cutover before enabling writes and keep the required-cutover setting enabled. Exercise authentication, a refused transfer, a safe replay, and a hold release before reopening client traffic. Compare the recovered ledger to the S3 archive. Some objects may be newer than the recovery point. Escalate those discrepancies for reconciliation and get sign-off before any financial correction.
5. Resume the archive worker and controlled client traffic only after approval. Verify restored pending jobs complete without changing existing S3 objects. Record the measured recovery time, missing or divergent records, and follow-up actions. Establish a tested cutback or state-import plan before treating the new database as permanent.

## Archive unavailable

Wallet writes remain in PostgreSQL. Alert on the oldest pending job or missing worker heartbeat. Correct S3, KMS, or IAM conditions and watch the backlog drain. A conditional-write conflict is safe when the existing checksum and KMS key match. Investigate a mismatch before any change to the archive. The worker cannot delete archive objects.

## What staging still needs to prove

- Restore an actual RDS snapshot or point-in-time recovery to a new private instance with TLS enforced.
- Verify CloudWatch alerts reach the incident owner and that client request IDs correlate with application logs and X-Ray traces.
- Verify S3 readback, backlog recovery, and matching ledger/archive IDs with the production-style worker role.
- Set off-host backup retention and cross-account or cross-region needs according to the approved recovery objectives.
