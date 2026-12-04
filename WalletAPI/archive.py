import base64
import json
import os
import signal
import time
from datetime import timezone
from hashlib import sha256
from threading import Event
from uuid import uuid4

import boto3
import psycopg
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from psycopg.rows import dict_row


class ArchiveIntegrityError(Exception):
    pass


def log_event(event, **fields):
    print(json.dumps({"event": event, **fields}, separators=(",", ":")), flush=True)


def lease_movement(conn, lease_id):
    return conn.execute("""
        WITH pending AS (
            SELECT transaction_id FROM wallet_archive_outbox
            WHERE archived_at IS NULL AND available_at <= statement_timestamp()
            ORDER BY available_at, transaction_id
            LIMIT 1 FOR UPDATE SKIP LOCKED
        ), leased AS (
            UPDATE wallet_archive_outbox AS queue
            SET lease_id = %s, attempts = attempts + 1,
                available_at = statement_timestamp() + INTERVAL '60 seconds'
            FROM pending WHERE queue.transaction_id = pending.transaction_id
            RETURNING queue.transaction_id, queue.attempts
        )
        SELECT movement.transaction_id, movement.kind, movement.source_id, movement.destination_id,
               movement.amount_paise, movement.recorded_at, movement.reverses_transaction_id, leased.attempts
        FROM leased JOIN wallet_movements AS movement USING (transaction_id)
    """, (lease_id,)).fetchone()


def archive_object(movement):
    timestamp = movement["recorded_at"].astimezone(timezone.utc)
    transaction_id = str(movement["transaction_id"])
    source = movement["source_id"]
    content = {
        "schema_version": 1, "transaction_id": transaction_id, "type": movement["kind"],
        "from_account_id": str(source) if source is not None else None,
        "to_account_id": str(movement["destination_id"]), "amount_paise": movement["amount_paise"],
        "recorded_at": timestamp.isoformat(),
    }
    if movement.get("reverses_transaction_id") is not None:
        content["reverses_transaction_id"] = str(movement["reverses_transaction_id"])
    key = f"ledger/v1/{timestamp.date().isoformat()}/{transaction_id}.json"
    payload = json.dumps(content, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return key, payload


class S3Archive:
    def __init__(self, s3, bucket, owner, kms_key):
        self.s3 = s3
        self.bucket = bucket
        self.owner = owner
        self.kms_key = kms_key

    def write(self, key, body):
        checksum = base64.b64encode(sha256(body).digest()).decode("ascii")
        parameters = {"Bucket": self.bucket, "Key": key, "ExpectedBucketOwner": self.owner}
        try:
            self.s3.put_object(
                **parameters, Body=body, ContentType="application/json", IfNoneMatch="*",
                ChecksumSHA256=checksum, ServerSideEncryption="aws:kms", SSEKMSKeyId=self.kms_key,
            )
        except ClientError as error:
            if error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
                raise
            existing = self.s3.head_object(**parameters, ChecksumMode="ENABLED")
            if existing.get("ChecksumSHA256") != checksum or existing.get("SSEKMSKeyId") != self.kms_key:
                raise ArchiveIntegrityError("Existing archive has different content or key.") from error


def process_one(conn, archive):
    lease_id = uuid4()
    movement = lease_movement(conn, lease_id)
    if movement is None:
        return False
    transaction_id = movement["transaction_id"]
    key, body = archive_object(movement)
    try:
        archive.write(key, body)
    except (BotoCoreError, ClientError, ArchiveIntegrityError) as error:
        retry_after = min(300, 2 ** min(movement["attempts"], 9))
        error_type = type(error).__name__
        log_event("archive_failure", transaction_id=str(transaction_id), error_type=error_type)
        conn.execute("""
            UPDATE wallet_archive_outbox
            SET last_error = %s, lease_id = NULL,
                available_at = statement_timestamp() + %s * INTERVAL '1 second'
            WHERE transaction_id = %s AND lease_id = %s
        """, (error_type, retry_after, transaction_id, lease_id))
    else:
        result = conn.execute("""
            UPDATE wallet_archive_outbox
            SET archived_at = statement_timestamp(), object_key = %s, last_error = NULL, lease_id = NULL
            WHERE transaction_id = %s AND lease_id = %s
        """, (key, transaction_id, lease_id))
        if result.rowcount:
            log_event("archive_committed", transaction_id=str(transaction_id))
    return True


def main():
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_args: stop.set())
    signal.signal(signal.SIGINT, lambda *_args: stop.set())
    s3 = boto3.client("s3", config=Config(connect_timeout=4, read_timeout=10, retries={"total_max_attempts": 2}))
    archive = S3Archive(s3, os.environ["WALLET_ARCHIVE_BUCKET"], os.environ["WALLET_AWS_ACCOUNT_ID"],
                        os.environ["WALLET_ARCHIVE_KMS_KEY"])
    next_health = 0
    while not stop.is_set():
        try:
            with psycopg.connect(autocommit=True, sslmode="verify-full", connect_timeout=5, row_factory=dict_row,
                                 options="-c lock_timeout=1000 -c statement_timeout=3000") as conn:
                while not stop.is_set():
                    if time.monotonic() >= next_health:
                        health = conn.execute("""
                            SELECT extract(epoch FROM statement_timestamp() - enqueued_at)::bigint AS oldest_seconds
                            FROM wallet_archive_outbox WHERE archived_at IS NULL
                            ORDER BY enqueued_at LIMIT 1
                        """).fetchone()
                        health = health or {"oldest_seconds": 0}
                        log_event("archive_backlog", **health)
                        next_health = time.monotonic() + 60
                    if not process_one(conn, archive):
                        stop.wait(1)
        except psycopg.Error as error:
            log_event("archive_database_failure", error_type=type(error).__name__)
            stop.wait(5)


if __name__ == "__main__":
    main()
