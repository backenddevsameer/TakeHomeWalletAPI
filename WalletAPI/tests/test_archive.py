import unittest
from datetime import datetime, timezone
from unittest.mock import Mock
from uuid import UUID

import boto3
from botocore.stub import Stubber

from WalletAPI.archive import ArchiveIntegrityError, S3Archive, archive_object


class S3ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.client = boto3.client(
            "s3", region_name="us-east-1", aws_access_key_id="test-only", aws_secret_access_key="test-only",
        )
        self.stub = Stubber(self.client)
        self.addCleanup(self.stub.assert_no_pending_responses)
        self.enterContext(self.stub)
        self.archive = S3Archive(self.client, "fixture-archive", "000000000000", "fixture-key")
        self.key = "ledger/v1/2026-01-01/fixture.json"
        self.checksum = "LPJNul+wow4m6DsqxbninhsWHlwfp0JecwQzYpOLmCQ="
        self.params = {"Bucket": "fixture-archive", "Key": self.key, "ExpectedBucketOwner": "000000000000"}
        self.put = {**self.params, "Body": b"hello", "ContentType": "application/json", "IfNoneMatch": "*",
                    "ChecksumSHA256": self.checksum, "ServerSideEncryption": "aws:kms", "SSEKMSKeyId": "fixture-key"}

    def test_put_requires_conditional_write_and_kms(self):
        self.stub.add_response("put_object", {}, self.put)
        self.archive.write(self.key, b"hello")

    def test_repeat_upload_checks_the_stored_checksum(self):
        self.stub.add_client_error("put_object", service_error_code="PreconditionFailed", http_status_code=412,
                                   expected_params=self.put)
        self.stub.add_response("head_object", {"ChecksumSHA256": self.checksum, "SSEKMSKeyId": "fixture-key"},
                               {**self.params, "ChecksumMode": "ENABLED"})
        self.archive.write(self.key, b"hello")

    def test_conflicting_object_is_not_acknowledged(self):
        self.stub.add_client_error("put_object", service_error_code="PreconditionFailed", http_status_code=412,
                                   expected_params=self.put)
        self.stub.add_response("head_object", {"ChecksumSHA256": "different", "SSEKMSKeyId": "fixture-key"},
                               {**self.params, "ChecksumMode": "ENABLED"})
        with self.assertRaises(ArchiveIntegrityError):
            self.archive.write(self.key, b"hello")

    def test_object_body_excludes_internal_state_and_identifies_movement(self):
        movement = {
            "transaction_id": UUID(int=1), "kind": "deposit", "source_id": None, "destination_id": UUID(int=2),
            "amount_paise": 100, "recorded_at": datetime(2026, 1, 1, tzinfo=timezone.utc), "attempts": 3,
            "actor_id": UUID(int=3),
        }
        key, payload = archive_object(movement)
        self.assertTrue(key.startswith("ledger/v1/2026-01-01/"))
        self.assertIn(b'"amount_paise":100', payload)
        self.assertNotIn(b"attempts", payload)
        self.assertNotIn(b"actor_id", payload)
