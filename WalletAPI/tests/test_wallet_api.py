import io
import json
import logging
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from secrets import token_hex
from threading import Barrier
from unittest.mock import patch
from unittest.mock import Mock
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.errors import CheckViolation, RaiseException
from psycopg.rows import dict_row
from botocore.exceptions import EndpointConnectionError
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from WalletAPI.admin import enable_idempotency_cutover, issue_token, retire_legacy_keys, set_spending_limit, verify_reversal_case
from WalletAPI.app import create_app
from WalletAPI.archive import process_one
from WalletAPI.idempotency import REPLAY_SECONDS
from WalletAPI.wallet import MAX_BALANCE_PAISE, Wallet


class WalletAPITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        schema = sql.Identifier(f"wallet_test_{uuid4().hex}")
        schema_path = Path(__file__).resolve().parents[1] / "schema.sql"
        with psycopg.connect() as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
            conn.execute(sql.SQL("SET LOCAL search_path TO {}").format(schema))
            conn.execute(schema_path.read_text(encoding="utf-8"))
            cls.credential = issue_token(conn, uuid4(), True)
        cls.addClassCleanup(cls.drop_schema, schema)

        cls.conninfo = make_conninfo(options=f"-csearch_path={schema.as_string()}")
        with patch.dict(os.environ, {
            "WALLET_IDEMPOTENCY_SIGNING_KEYS": json.dumps({"active_key_id": "fixture", "keys": {"fixture": token_hex(32)}}),
            "WALLET_REQUIRE_IDEMPOTENCY_CUTOVER": "0",
        }):
            os.environ.pop("WALLET_IDEMPOTENCY_SIGNING_KEYS_FILE", None)
            app = create_app(cls.conninfo)
        cls.addClassCleanup(app.extensions["wallet_tracer_provider"].shutdown)
        cls.addClassCleanup(app.extensions["wallet_pool"].close)
        app.testing = True
        cls.app = app
        cls.client = cls.authorized_client(app)

    @staticmethod
    def drop_schema(schema):
        with psycopg.connect() as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

    @classmethod
    def authorized_client(cls, app=None, token=None):
        api = (app or cls.app).test_client()
        api.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token or cls.credential['token']}"
        return api

    def new_client(self, *, funding=False, accountant=False):
        with psycopg.connect(self.conninfo) as conn:
            credential = issue_token(conn, uuid4(), funding, can_reverse=accountant)
        return self.authorized_client(token=credential["token"]), credential

    def create_account(self, api=None):
        response = (api or self.client).post("/accounts")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["balance_paise"], 0)
        return response.json["account_id"]

    def deposit(self, account_id, amount_paise):
        response = self.client.post(
            "/transactions",
            json={"type": "deposit", "account_id": account_id, "amount_paise": amount_paise},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["account_id"], account_id)
        self.assertEqual(response.json["balance_paise"], amount_paise)
        return str(UUID(response.json["transaction_id"]))

    def transfer(self, source, destination, amount_paise, *, key=None, client=None):
        api = self.client if client is None else client
        return api.post(
            "/transactions",
            headers={"Idempotency-Key": key} if key is not None else {},
            json={
                "type": "transfer",
                "from_account_id": source,
                "to_account_id": destination,
                "amount_paise": amount_paise,
            },
        )

    def assert_balance(self, account_id, amount_paise):
        response = self.client.get(f"/accounts/{account_id}/balance")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, {"account_id": account_id, "balance_paise": amount_paise})

    def issue_idempotency_key(self, operation):
        response = self.client.post("/idempotency-keys", json={"operation": operation})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return response.json

    def test_signed_transfer_key_binds_principal_operation_and_replay_payload(self):
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 1_000)
        other, _ = self.new_client()
        with psycopg.connect(self.conninfo) as conn:
            before = conn.execute("SELECT floor(extract(epoch FROM clock_timestamp()))::BIGINT").fetchone()[0]
        issued = self.issue_idempotency_key("transfer")
        key = issued["idempotency_key"]
        expires = datetime.fromisoformat(issued["expires_at"])
        with psycopg.connect(self.conninfo) as conn:
            after = conn.execute("SELECT floor(extract(epoch FROM clock_timestamp()))::BIGINT").fetchone()[0]
        self.assertLessEqual(before, expires.timestamp() - REPLAY_SECONDS)
        self.assertLessEqual(expires.timestamp() - REPLAY_SECONDS, after)

        self.assertEqual(
            self.transfer(source, destination, 200, key=key, client=other).json["error"], "invalid_idempotency_key",
        )
        wrong_purpose = self.client.post(
            "/transactions", headers={"Idempotency-Key": key},
            json={"type": "deposit", "account_id": source, "amount_paise": 200},
        )
        self.assertEqual(wrong_purpose.json["error"], "invalid_idempotency_key")
        changed_signature = key[:-1] + ("A" if key[-1] != "A" else "B")
        self.assertEqual(self.transfer(source, destination, 200, key=changed_signature).status_code, 400)
        self.assert_balance(source, 1_000)

        first, replay = self.concurrent_transfers(source, 200, (destination, key), (destination, key))
        self.assertEqual((first.status_code, replay.status_code), (200, 200))
        self.assertEqual(first.json, replay.json)
        self.assertEqual(self.transfer(source, destination, 201, key=key).json["error"], "idempotency_conflict")
        self.assert_balance(source, 800)
        self.assert_balance(destination, 200)
        with psycopg.connect(self.conninfo) as conn:
            self.assertEqual(conn.execute(
                "SELECT expires_at, server_issued FROM idempotency_keys WHERE request_key = %s", (key,),
            ).fetchone(), (expires, True))

    def test_expired_signed_key_cannot_claim_a_new_write_after_physical_prune(self):
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 500)
        with psycopg.connect(self.conninfo) as conn:
            expired_epoch = conn.execute("SELECT floor(extract(epoch FROM clock_timestamp()))::BIGINT").fetchone()[0]
        with patch.object(Wallet, "key_issuance_epoch", return_value=expired_epoch - REPLAY_SECONDS - 60):
            issued = self.issue_idempotency_key("transfer")
        key = issued["idempotency_key"]
        self.assertEqual(self.transfer(source, destination, 50, key=key).json["error"], "idempotency_key_expired")

        with psycopg.connect(self.conninfo) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM idempotency_keys WHERE request_key = %s", (key,)).fetchone())
            conn.execute("""
                INSERT INTO idempotency_keys
                    (principal_id, route, request_key, request_body, expires_at, server_issued, response_status)
                VALUES (%s, '/transactions', %s, '{}', %s, true, 200)
            """, (self.credential["principal_id"], key, issued["expires_at"]))
        self.assertEqual(self.transfer(source, destination, 50, key=key).json["error"], "idempotency_key_expired")
        with psycopg.connect(self.conninfo) as conn:
            conn.execute("SELECT prune_expired_idempotency_responses()")
            self.assertIsNone(conn.execute("SELECT 1 FROM idempotency_keys WHERE request_key = %s", (key,)).fetchone())
        self.assertEqual(self.transfer(source, destination, 50, key=key).json["error"], "idempotency_key_expired")
        self.assert_balance(source, 500)
        self.assert_balance(destination, 0)

    def test_cutover_replays_only_existing_legacy_keys_and_guards_retirement(self):
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 500)
        legacy_key = uuid4().hex
        legacy = self.transfer(source, destination, 50, key=legacy_key)
        self.assertEqual(legacy.status_code, 200)
        live_key = self.issue_idempotency_key("transfer")["idempotency_key"]
        with psycopg.connect(self.conninfo) as conn:
            self.assertIsNone(retire_legacy_keys(conn))
            cutover = enable_idempotency_cutover(conn)
            self.assertEqual(enable_idempotency_cutover(conn), cutover)
        try:
            self.assertEqual(self.transfer(source, destination, 50, key=legacy_key).json, legacy.json)
            self.assertEqual(self.transfer(source, destination, 51, key=legacy_key).json["error"], "idempotency_conflict")
            self.assertEqual(self.transfer(source, destination, 50, key=uuid4().hex).json["error"], "legacy_idempotency_key")
            self.assertEqual(self.transfer(source, destination, 50).json["error"], "idempotency_key_required")
            self.assertEqual(self.client.post("/accounts").status_code, 400)
            self.assertEqual(self.transfer(source, destination, 50, key=live_key).status_code, 200)
            with psycopg.connect(self.conninfo) as conn:
                retire_legacy_keys(conn)
                self.assertIsNotNone(conn.execute(
                    "SELECT 1 FROM idempotency_keys WHERE request_key = %s", (legacy_key,),
                ).fetchone())
                conn.execute("""
                    UPDATE idempotency_keys SET expires_at = statement_timestamp() - INTERVAL '1 minute'
                    WHERE request_key = %s
                """, (legacy_key,))
                self.assertGreaterEqual(retire_legacy_keys(conn), 1)
                self.assertIsNone(conn.execute(
                    "SELECT 1 FROM idempotency_keys WHERE request_key = %s", (legacy_key,),
                ).fetchone())
            with self.assertRaises(CheckViolation), psycopg.connect(self.conninfo) as conn:
                conn.execute("""
                    INSERT INTO idempotency_keys (principal_id, route, request_key, request_body)
                    VALUES (%s, '/transactions', %s, '{}')
                """, (self.credential["principal_id"], legacy_key))
            self.assertEqual(self.transfer(source, destination, 50, key=legacy_key).json["error"], "legacy_idempotency_key")
            self.assert_balance(source, 400)
            self.assert_balance(destination, 100)
        finally:
            with psycopg.connect(self.conninfo) as conn:
                conn.execute("UPDATE wallet_idempotency_policy SET signed_only_since = NULL")

    def test_old_version_shaped_opaque_key_replays_without_creating_new_ones(self):
        key = "wk1." + uuid4().hex
        account_id = str(uuid4())
        with psycopg.connect(self.conninfo) as conn:
            conn.execute("ALTER TABLE idempotency_keys DISABLE TRIGGER wallet_legacy_idempotency_insert")
            conn.execute("""
                INSERT INTO idempotency_keys (principal_id, route, request_key, request_body, response_body, response_status)
                VALUES (%s, '/accounts', %s, '{}', %s::jsonb, 201)
            """, (self.credential["principal_id"], key, json.dumps({"account_id": account_id, "balance_paise": 0})))
            conn.execute("ALTER TABLE idempotency_keys ENABLE TRIGGER wallet_legacy_idempotency_insert")
        self.assertEqual(self.client.post("/accounts", headers={"Idempotency-Key": key}).json["account_id"], account_id)
        fresh = self.client.post("/accounts", headers={"Idempotency-Key": "wk1." + uuid4().hex})
        self.assertEqual((fresh.status_code, fresh.json["error"]), (400, "invalid_idempotency_key"))

    def test_require_cutover_prevents_starting_against_a_pre_cutover_snapshot(self):
        with patch.dict(os.environ, {
            "WALLET_IDEMPOTENCY_SIGNING_KEYS": json.dumps({"active_key_id": "fixture", "keys": {"fixture": token_hex(32)}}),
            "WALLET_REQUIRE_IDEMPOTENCY_CUTOVER": "1",
        }):
            os.environ.pop("WALLET_IDEMPOTENCY_SIGNING_KEYS_FILE", None)
            with self.assertRaisesRegex(ValueError, "Activate the database idempotency cutover"):
                create_app(self.conninfo)

    def test_successful_transfer_updates_both_balances(self):
        source = self.create_account()
        destination = self.create_account()
        self.deposit(source, 1_000)

        response = self.transfer(source, destination, 400)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json,
            {
                "transaction_id": str(UUID(response.json["transaction_id"])),
                "from_account_id": source,
                "from_balance_paise": 600,
                "to_account_id": destination,
                "to_balance_paise": 400,
            },
        )
        self.assert_balance(source, 600)
        self.assert_balance(destination, 400)

    def test_refused_transfer_leaves_both_balances_unchanged(self):
        source = self.create_account()
        destination = self.create_account()
        self.deposit(source, 300)
        self.deposit(destination, 100)

        response = self.transfer(source, destination, 400)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["error"], "insufficient_funds")
        self.assert_balance(source, 300)
        self.assert_balance(destination, 100)

    def test_deeply_nested_transaction_json_is_rejected(self):
        body = '{"nested":' + "[" * 2_000 + "0" + "]" * 2_000 + "}"

        response = self.client.post("/transactions", data=body, content_type="application/json")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json["error"], "invalid_request")

    def test_idempotent_account_creation_is_scoped_to_route(self):
        headers = {"Idempotency-Key": uuid4().hex}
        first = self.client.post("/accounts", headers=headers)
        self.assertEqual(first.status_code, 201)
        account = first.json["account_id"]

        deposit = self.client.post(
            "/transactions",
            json={"type": "deposit", "account_id": account, "amount_paise": 10},
            headers=headers,
        )
        self.assertEqual(deposit.status_code, 200)

        replay = self.client.post("/accounts", headers=headers)
        self.assertEqual(replay.status_code, 201)
        self.assertEqual(replay.json, first.json)
        self.assert_balance(account, 10)

    def test_idempotent_deposit_replays_original_balance_and_rejects_changed_input(self):
        account = self.create_account()
        headers = {"Idempotency-Key": uuid4().hex}
        body = {"type": "deposit", "account_id": account, "amount_paise": 100}
        first = self.client.post("/transactions", json=body, headers=headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json["balance_paise"], 100)
        later = self.client.post("/transactions", json=body)
        self.assertEqual(later.status_code, 200)

        replay = self.client.post(
            "/transactions", json={**body, "account_id": account.upper()}, headers=headers
        )
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json, first.json)
        conflict = self.client.post(
            "/transactions", json={**body, "amount_paise": 200}, headers=headers
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json["error"], "idempotency_conflict")
        self.assert_balance(account, 200)

    def test_idempotent_transfer_replays_insufficient_funds_after_funding(self):
        source = self.create_account()
        destination = self.create_account()
        headers = {"Idempotency-Key": uuid4().hex}
        body = {
            "type": "transfer",
            "from_account_id": source,
            "to_account_id": destination,
            "amount_paise": 100,
        }
        first = self.client.post("/transactions", json=body, headers=headers)
        self.assertEqual(first.status_code, 409)
        self.assertEqual(first.json["error"], "insufficient_funds")
        self.deposit(source, 100)

        replay = self.client.post("/transactions", json=body, headers=headers)
        self.assertEqual(replay.status_code, 409)
        self.assertEqual(replay.json, first.json)
        self.assert_balance(source, 100)
        self.assert_balance(destination, 0)
        fresh = self.client.post("/transactions", json=body, headers={"Idempotency-Key": uuid4().hex})
        self.assertEqual(fresh.status_code, 200)

    def test_idempotent_deposit_records_balance_constraint_refusal(self):
        source = self.create_account()
        destination = self.create_account()
        self.deposit(source, MAX_BALANCE_PAISE)
        headers = {"Idempotency-Key": uuid4().hex}
        body = {"type": "deposit", "account_id": source, "amount_paise": 1}

        first = self.client.post("/transactions", json=body, headers=headers)
        self.assertEqual(first.status_code, 409)
        self.assertEqual(first.json["error"], "balance_limit_exceeded")
        self.assertEqual(self.transfer(source, destination, 1).status_code, 200)
        replay = self.client.post("/transactions", json=body, headers=headers)

        self.assertEqual(replay.status_code, 409)
        self.assertEqual(replay.json, first.json)
        self.assert_balance(source, MAX_BALANCE_PAISE - 1)

    def test_concurrent_transfer_retries_apply_one_transfer(self):
        source = self.create_account()
        destination = self.create_account()
        self.deposit(source, 1_000)
        key = uuid4().hex
        first, replay = self.concurrent_transfers(source, 400, (destination, key), (destination, key))

        self.assertEqual(first.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json, first.json)
        self.assert_balance(source, 600)
        self.assert_balance(destination, 400)

    def concurrent_transfers(self, source, amount, *requests):
        return self.concurrent_requests(
            *(lambda api, dest=destination, token=key: self.transfer(source, dest, amount, key=token, client=api)
              for destination, key in requests),
        )

    def concurrent_requests(self, *requests):
        start = Barrier(len(requests), timeout=5)

        def send(request):
            api = self.authorized_client()
            start.wait()
            return request(api)

        with ThreadPoolExecutor(max_workers=len(requests)) as workers:
            pending = [workers.submit(send, request) for request in requests]
            return [task.result(timeout=10) for task in pending]

    def test_competing_transfers_with_different_keys_conserve_funds(self):
        source = self.create_account()
        destinations = [self.create_account(), self.create_account()]
        self.deposit(source, 1_000)

        replies = self.concurrent_transfers(source, 700, *((dest, uuid4().hex) for dest in destinations))

        self.assertEqual(sorted(reply.status_code for reply in replies), [200, 409])
        for destination, reply in zip(destinations, replies):
            if reply.status_code == 409:
                self.assertEqual(reply.json["error"], "insufficient_funds")
            self.assert_balance(destination, 700 if reply.status_code == 200 else 0)
        self.assert_balance(source, 300)

    def test_concurrent_transfers_cannot_exceed_daily_limit(self):
        source = self.create_account()
        destinations = [self.create_account(), self.create_account()]
        self.deposit(source, 1_000)
        with psycopg.connect(self.conninfo) as conn:
            self.assertTrue(set_spending_limit(conn, source, 400))

        replies = self.concurrent_transfers(source, 400, *((dest, uuid4().hex) for dest in destinations))

        self.assertEqual(sorted(reply.status_code for reply in replies), [200, 409])
        for destination, reply in zip(destinations, replies):
            if reply.status_code == 409:
                self.assertEqual(reply.json["error"], "spending_limit_exceeded")
            self.assert_balance(destination, 400 if reply.status_code == 200 else 0)
        self.assert_balance(source, 600)
        with psycopg.connect(self.conninfo) as conn:
            self.assertEqual(conn.execute(
                "SELECT daily_spent_paise FROM accounts WHERE account_id = %s", (source,),
            ).fetchone()[0], 400)
            movements = conn.execute("""
                SELECT count(*) FROM wallet_movements JOIN wallet_archive_outbox USING (transaction_id)
                WHERE source_id = %s
            """, (source,)).fetchone()[0]
            self.assertEqual(movements, 1)

    def test_spending_limit_counts_earlier_transfers_and_resets_on_utc_day(self):
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 1_000)
        self.assertEqual(self.transfer(source, destination, 400).status_code, 200)
        self.assertEqual(self.transfer(destination, source, 100).status_code, 200)
        with psycopg.connect(self.conninfo) as conn:
            self.assertTrue(set_spending_limit(conn, source, 400))

        key = uuid4().hex
        refused = self.transfer(source, destination, 1, key=key)
        self.assertEqual(refused.json["error"], "spending_limit_exceeded")
        self.assert_balance(source, 700)

        with psycopg.connect(self.conninfo) as conn:
            conn.execute("""
                UPDATE accounts SET spend_day = (clock_timestamp() AT TIME ZONE 'UTC')::DATE - 1
                WHERE account_id = %s
            """, (source,))
        self.assertEqual(self.transfer(source, destination, 1, key=key).json, refused.json)
        self.assertEqual(self.transfer(source, destination, 400).status_code, 200)
        self.assert_balance(source, 300)

    def hold(self, account, amount, key=None, client=None):
        return (client or self.client).post(
            f"/accounts/{account}/holds",
            headers={"Idempotency-Key": key} if key is not None else {},
            json={"amount_paise": amount},
        )

    def test_hold_replay_and_release_only_change_available_balance(self):
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 1_000)
        self.assertEqual(self.hold(source, 600).json["error"], "idempotency_key_required")
        key = uuid4().hex
        first = self.hold(source, 600, key)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(self.hold(source, 600, key).json, first.json)
        self.assertEqual(self.hold(source, 601, key).json["error"], "idempotency_conflict")
        hold_id = first.json["hold_id"]
        availability = f"/accounts/{source}/availability"
        release = f"/accounts/{source}/holds/{hold_id}/release"
        self.assertEqual(self.client.get(availability).json, {
            "account_id": source, "balance_paise": 1_000, "held_paise": 600, "available_paise": 400,
        })
        self.assertEqual(self.transfer(source, destination, 401).json["error"], "insufficient_funds")
        self.assert_balance(source, 1_000)
        self.assert_balance(destination, 0)
        other, _ = self.new_client()
        self.assertEqual(other.get(availability).status_code, 404)
        self.assertEqual(other.post(release).status_code, 404)
        self.assertEqual(self.hold(source, 100, uuid4().hex, other).status_code, 404)
        self.assertEqual(self.client.post(f"/accounts/{destination}/holds/{hold_id}/release").status_code, 404)

        first_release, repeated_release = self.concurrent_requests(
            lambda api: api.post(release), lambda api: api.post(release),
        )
        self.assertEqual(first_release.status_code, 200)
        self.assertEqual(repeated_release.status_code, 200)
        self.assertEqual(first_release.json["status"], "released")
        self.assertEqual(first_release.json, repeated_release.json)
        self.assertEqual(self.client.get(availability).json["available_paise"], 1_000)
        self.assertEqual(self.hold(source, 600, key).json, first.json)
        self.assertEqual(self.client.get(availability).json["held_paise"], 0)
        self.assertEqual(self.transfer(source, destination, 1_000).status_code, 200)

    def test_hold_and_transfer_compete_for_the_same_available_funds(self):
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 1_000)
        placed, transferred = self.concurrent_requests(
            lambda api: self.hold(source, 700, uuid4().hex, api),
            lambda api: self.transfer(source, destination, 700, key=uuid4().hex, client=api),
        )
        self.assertIn((placed.status_code, transferred.status_code), {(201, 409), (409, 200)})
        self.assertEqual(self.client.get(f"/accounts/{source}/availability").json["available_paise"], 300)
        self.assert_balance(destination, 700 if transferred.status_code == 200 else 0)

    def verified_case(self, transaction_id):
        with psycopg.connect(self.conninfo) as conn:
            return str(verify_reversal_case(conn, transaction_id, "grievance", uuid4().hex))

    def reverse(self, api, transaction_id, case_id, *, key=None):
        return api.post(
            f"/transactions/{transaction_id}/reversals",
            headers={"Idempotency-Key": key or uuid4().hex},
            json={"case_id": case_id},
        )

    def test_accountant_posts_only_one_full_reversal_for_verified_transfer(self):
        accountant, _ = self.new_client(accountant=True)
        sender, recipient = self.create_account(), self.create_account()
        self.deposit(sender, 1_000)
        original = self.transfer(sender, recipient, 400).json["transaction_id"]
        case = self.verified_case(original)
        self.assertEqual(self.reverse(self.client, original, case).status_code, 403)
        self.assertEqual(self.reverse(accountant, original, str(uuid4())).status_code, 404)
        self.assertEqual(self.reverse(accountant, str(uuid4()), case).status_code, 404)
        refused = accountant.post(
            f"/transactions/{original}/reversals",
            json={"case_id": case, "amount_paise": 10}, headers={"Idempotency-Key": uuid4().hex},
        )
        self.assertEqual(refused.status_code, 400)

        key = uuid4().hex
        reversed_transfer = self.reverse(accountant, original, case, key=key)
        self.assertEqual(reversed_transfer.status_code, 201)
        self.assertEqual(self.reverse(accountant, original, case, key=key).json, reversed_transfer.json)
        self.assertEqual(self.reverse(accountant, original, self.verified_case(original)).json["error"], "transfer_already_reversed")
        movement = self.client.get(f"/transactions/{reversed_transfer.json['transaction_id']}").json
        self.assertEqual((movement["type"], movement["amount_paise"], movement["reverses_transaction_id"]),
                         ("reversal", 400, original))
        self.assert_balance(sender, 1_000)
        self.assert_balance(recipient, 0)
        self.assertEqual(self.run_reconciliation()[0], 0)

    def test_failed_reversal_reserves_installments_notifies_sender_and_needs_new_case(self):
        accountant, _ = self.new_client(accountant=True)
        outsider, _ = self.new_client()
        sender, recipient, other = self.create_account(), self.create_account(), self.create_account()
        self.deposit(sender, 500)
        original = self.transfer(sender, recipient, 500).json["transaction_id"]
        self.assertEqual(self.transfer(recipient, other, 500).status_code, 200)
        case = self.verified_case(original)
        failed = self.reverse(accountant, original, case)
        self.assertEqual((failed.status_code, failed.json["status"], failed.json["error"]), (409, "failed", "insufficient_funds"))
        self.assert_balance(sender, 0)
        self.assert_balance(recipient, 0)

        self.deposit(recipient, 200)
        available = f"/accounts/{recipient}/availability"
        self.assertEqual(self.client.get(available).json["held_paise"], 200)
        self.assertEqual(self.transfer(recipient, other, 1).json["error"], "insufficient_funds")
        notice_path = "/reversal-notifications"
        self.assertEqual(self.client.get(notice_path).json["notifications"], [])
        self.assertEqual(self.transfer(other, recipient, 300).status_code, 200)
        self.assertEqual(self.client.get(available).json["held_paise"], 500)
        notices = self.client.get(notice_path).json["notifications"]
        self.assertEqual([(item["original_transaction_id"], item["status"]) for item in notices if item["original_transaction_id"] == original],
                         [(original, "funds_reserved")])
        self.assertEqual(outsider.get(notice_path).json["notifications"], [])
        self.assertEqual(self.reverse(accountant, original, case).json, failed.json)
        self.assertEqual(self.run_reconciliation()[0], 0)

        self.assertEqual(self.reverse(accountant, original, self.verified_case(original)).status_code, 201)
        self.assert_balance(sender, 500)
        self.assert_balance(recipient, 0)
        self.assertEqual(self.client.get(available).json["held_paise"], 0)
        self.assertEqual(self.run_reconciliation()[0], 0)

    def test_operator_can_release_partial_reversal_reservation_once(self):
        accountant, _ = self.new_client(accountant=True)
        sender, recipient, other = self.create_account(), self.create_account(), self.create_account()
        self.deposit(sender, 500)
        original = self.transfer(sender, recipient, 500).json["transaction_id"]
        self.assertEqual(self.transfer(recipient, other, 500).status_code, 200)
        self.assertEqual(self.reverse(accountant, original, self.verified_case(original)).status_code, 409)
        self.deposit(recipient, 200)
        with psycopg.connect(self.conninfo) as conn:
            reservation = conn.execute("""
                SELECT reservation_id FROM wallet_reversal_reservations WHERE original_transaction_id = %s
            """, (original,)).fetchone()[0]
            self.assertTrue(Wallet.release_reversal_reservation(conn, reservation))
            self.assertFalse(Wallet.release_reversal_reservation(conn, reservation))
        self.assertEqual(self.client.get(f"/accounts/{recipient}/availability").json["available_paise"], 200)
        self.assertEqual(self.transfer(recipient, other, 1).status_code, 200)
        self.assertEqual(self.run_reconciliation()[0], 0)

    def run_reconciliation(self, options=None, *, monitor=False):
        if options is None:
            options = conninfo_to_dict(self.conninfo)["options"]
        run = subprocess.run(
            [sys.executable, "-m", "WalletAPI.admin", "reconcile", *(["--monitor"] if monitor else [])],
            env={**os.environ, "PGOPTIONS": options},
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(run.stderr, "")
        return run.returncode, json.loads(run.stdout)

    def test_reconciliation_detects_committed_booked_and_hold_drift(self):
        source, destination = self.create_account(), self.create_account()
        self.create_account()
        self.deposit(source, 1_000)
        self.assertEqual(self.transfer(source, destination, 400).status_code, 200)
        first = self.hold(source, 100, uuid4().hex)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(self.client.post(f"/accounts/{source}/holds/{first.json['hold_id']}/release").status_code, 200)
        self.assertEqual(self.hold(destination, 200, uuid4().hex).status_code, 201)

        with psycopg.connect(self.conninfo) as conn:
            wallets = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
            expected = {"wallets_checked": wallets, "booked_mismatches": 0, "hold_mismatches": 0}
            self.assertEqual(self.run_reconciliation(), (0, expected))
            conn.execute("UPDATE accounts SET balance_paise = 601 WHERE account_id = %s", (source,))
            conn.execute("UPDATE accounts SET held_paise = 199 WHERE account_id = %s", (destination,))
            self.assertEqual(self.run_reconciliation(), (0, expected))

        try:
            self.assertEqual(self.run_reconciliation(), (1, {**expected, "booked_mismatches": 1, "hold_mismatches": 1}))
            self.assertEqual(self.run_reconciliation(monitor=True), (1, {
                **expected, "booked_mismatches": 1, "hold_mismatches": 1,
                "event": "wallet_reconciliation_result", "check_failed": 1,
            }))
            self.assert_balance(source, 601)
            availability = self.client.get(f"/accounts/{destination}/availability")
            self.assertEqual(availability.json["held_paise"], 199)
        finally:
            with psycopg.connect(self.conninfo) as conn:
                conn.execute("UPDATE accounts SET balance_paise = 600 WHERE account_id = %s", (source,))
                conn.execute("UPDATE accounts SET held_paise = 200 WHERE account_id = %s", (destination,))

    def test_reconciliation_reports_database_errors_without_details(self):
        self.assertEqual(
            self.run_reconciliation("-csearch_path=pg_catalog"),
            (2, {"error": "reconciliation_unavailable"}),
        )

    @contextmanager
    def credit_trigger(self, destination, function_body):
        with psycopg.connect(self.conninfo) as conn:
            conn.execute(sql.SQL("""
                CREATE FUNCTION test_wallet_credit() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN {} END;
                $$
            """).format(sql.SQL(function_body)))
            conn.execute(sql.SQL("""
                CREATE TRIGGER test_wallet_credit BEFORE UPDATE ON accounts FOR EACH ROW
                WHEN (OLD.account_id = {}) EXECUTE FUNCTION test_wallet_credit()
            """).format(sql.Literal(destination)))
        try:
            yield
        finally:
            with psycopg.connect(self.conninfo) as conn:
                conn.execute("DROP TRIGGER test_wallet_credit ON accounts")
                conn.execute("DROP FUNCTION test_wallet_credit()")

    def test_failed_credit_rolls_back_debit_and_allows_same_key_retry(self):
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 1_000)
        self.deposit(destination, 100)
        key = uuid4().hex
        with psycopg.connect(self.conninfo) as conn:
            self.assertTrue(set_spending_limit(conn, source, 400))

        with self.credit_trigger(destination, "RAISE EXCEPTION 'credit failed in test';"):
            with self.assertRaises(RaiseException):
                self.transfer(source, destination, 400, key=key)
            self.assert_balance(source, 1_000)
            self.assert_balance(destination, 100)
            history = self.client.get(f"/accounts/{source}/transactions").json["transactions"]
            self.assertEqual([entry["type"] for entry in history], ["deposit"])

        self.assertEqual(self.transfer(source, destination, 400, key=key).status_code, 200)
        self.assert_balance(source, 600)
        self.assert_balance(destination, 500)

    def short_timeout_client(self):
        with patch.dict(os.environ, {
            "WALLET_DB_LOCK_TIMEOUT_MS": "100",
            "WALLET_DB_STATEMENT_TIMEOUT_MS": "500",
        }):
            app = create_app(self.conninfo)
        self.addCleanup(app.extensions["wallet_tracer_provider"].shutdown)
        self.addCleanup(app.extensions["wallet_pool"].close)
        app.testing = True
        return self.authorized_client(app)

    def assert_transfer_timeout(self, response, source, destination):
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json["error"], "database_busy")
        self.assert_balance(source, 1_000)
        self.assert_balance(destination, 0)

    def test_lock_timeout_refuses_write_and_preserves_key_for_retry(self):
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 1_000)
        key = uuid4().hex
        api = self.short_timeout_client()

        with psycopg.connect(self.conninfo) as blocker:
            blocker.execute("SELECT 1 FROM accounts WHERE account_id = %s FOR UPDATE", (destination,))
            response = self.transfer(source, destination, 400, key=key, client=api)

        self.assert_transfer_timeout(response, source, destination)
        self.assertEqual(self.transfer(source, destination, 400, key=key).status_code, 200)

    def test_statement_timeout_during_credit_rolls_back_debit(self):
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 1_000)
        key = uuid4().hex
        api = self.short_timeout_client()

        with self.credit_trigger(destination, "PERFORM pg_sleep(2); RETURN NEW;"):
            response = self.transfer(source, destination, 400, key=key, client=api)

        self.assert_transfer_timeout(response, source, destination)
        self.assertEqual(self.transfer(source, destination, 400, key=key).status_code, 200)

    def test_expired_key_cannot_reapply_a_transfer_before_or_after_pruning(self):
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 1_000)
        key = uuid4().hex
        self.assertEqual(self.transfer(source, destination, 400, key=key).status_code, 200)
        with psycopg.connect(self.conninfo) as conn:
            conn.execute(
                "UPDATE idempotency_keys SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 hour' WHERE request_key = %s",
                (key,),
            )

        expired = self.transfer(source, destination, 400, key=key)
        self.assertEqual(expired.status_code, 409)
        self.assertEqual(expired.json["error"], "idempotency_key_expired")
        with psycopg.connect(self.conninfo) as conn:
            self.assertEqual(conn.execute("SELECT prune_expired_idempotency_responses()").fetchone(), (1,))
            cleared = conn.execute(
                "SELECT request_body, response_body, response_status FROM idempotency_keys WHERE request_key = %s",
                (key,),
            ).fetchone()
            self.assertEqual(cleared, (None, None, None))
            self.assertEqual(conn.execute("SELECT prune_expired_idempotency_responses()").fetchone(), (0,))

        pruned = self.transfer(source, destination, 500, key=key)
        self.assertEqual(pruned.status_code, 409)
        self.assertEqual(pruned.json, expired.json)
        self.assert_balance(source, 600)
        self.assert_balance(destination, 400)

    def test_missing_and_revoked_credentials_are_rejected(self):
        self.assertEqual(self.app.test_client().post("/accounts").status_code, 401)
        client, credential = self.new_client()
        self.assertEqual(client.post("/accounts").status_code, 201)
        with psycopg.connect(self.conninfo) as conn:
            conn.execute("DELETE FROM wallet_api_keys WHERE key_id = %s", (credential["key_id"],))
        self.assertEqual(client.post("/accounts").status_code, 401)

    def test_ownership_applies_to_balances_debits_ledger_and_replay(self):
        other, _ = self.new_client()
        third_party, _ = self.new_client()
        target = self.create_account(other)
        source = self.create_account()
        self.deposit(source, 1_000)
        self.assertEqual(other.get(f"/accounts/{source}/balance").status_code, 404)
        self.assertEqual(other.get(f"/accounts/{source}/transactions").status_code, 404)
        self.assertEqual(self.transfer(source, target, 100, client=other).status_code, 404)
        denied = other.post("/transactions", json={"type": "deposit", "account_id": target, "amount_paise": 100})
        self.assertEqual(denied.status_code, 403)

        key = uuid4().hex
        known = self.transfer(source, target, 100, key=key)
        self.assertEqual(known.status_code, 200)
        self.assertNotIn("to_balance_paise", known.json)
        transaction_id = known.json["transaction_id"]
        self.assertEqual(self.transfer(source, target, 100, key=key).json, known.json)
        self.assertEqual(self.transfer(source, target, 100, key=key, client=other).status_code, 404)
        status_route = f"/transactions/{transaction_id}"
        self.assertEqual(other.get(status_route).json["amount_paise"], 100)
        self.assertEqual(third_party.get(status_route).status_code, 404)
        self.assert_balance(source, 900)
        self.assertEqual(other.get(f"/accounts/{target}/balance").json["balance_paise"], 100)

    def test_ledger_history_is_paged_and_protects_committed_entries(self):
        source = self.create_account()
        destination = self.create_account()
        deposit_id = self.deposit(source, 200)
        movement = self.transfer(source, destination, 40).json["transaction_id"]
        route = f"/accounts/{source}/transactions"
        newest = self.client.get(route, query_string={"limit": 1}).json
        self.assertEqual(newest["next_before"], movement)
        self.assertEqual(newest["transactions"][0]["amount_paise"], 40)
        earlier = self.client.get(route, query_string={"limit": 1, "before": movement}).json
        self.assertEqual(earlier["transactions"][0]["transaction_id"], deposit_id)
        self.assertIsNone(earlier["next_before"])
        with self.assertRaises(RaiseException), psycopg.connect(self.conninfo) as conn:
            conn.execute("UPDATE wallet_movements SET amount_paise = 1 WHERE transaction_id = %s", (movement,))
        self.assertEqual(self.client.get(f"/transactions/{movement}").json["amount_paise"], 40)

    def test_payload_size_and_duplicate_keys_are_rejected(self):
        oversized = self.client.post("/transactions", data=" " * 16_385, content_type="application/json")
        self.assertEqual(oversized.status_code, 413)
        duplicate = self.client.post(
            "/transactions", data='{"amount_paise":1,"amount_paise":2}', content_type="application/json",
        )
        self.assertEqual(duplicate.status_code, 400)

    def test_request_log_and_database_trace_correlate_without_credentials(self):
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 100)
        captured = io.StringIO()
        handler = logging.StreamHandler(captured)
        logger = self.app.extensions["wallet_access_logger"]
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        exporter = InMemorySpanExporter()
        provider = self.app.extensions["wallet_tracer_provider"]
        provider.add_span_processor(SimpleSpanProcessor(exporter))

        key = uuid4().hex
        result = self.transfer(source, destination, 5, key=key)

        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        event = json.loads(captured.getvalue())
        self.assertEqual(event["request_id"], result.headers["X-Request-ID"])
        self.assertEqual(event["transaction_id"], result.json["transaction_id"])
        self.assertNotIn(self.credential["token"], captured.getvalue())
        self.assertNotIn(key, captured.getvalue())
        self.assertNotIn(source, captured.getvalue())
        spans = {span.name: span for span in exporter.get_finished_spans()}
        self.assertIn("wallet.write", spans)
        self.assertIn("POST /transactions", spans)
        self.assertEqual(event["trace_id"], f'{spans["wallet.write"].context.trace_id:032x}')

    def test_client_gets_safe_correlated_response_when_credit_fails(self):
        source, target = self.create_account(), self.create_account()
        self.deposit(source, 100)
        output = io.StringIO()
        handler = logging.StreamHandler(output)
        logger = self.app.extensions["wallet_access_logger"]
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        exporter = InMemorySpanExporter()
        self.app.extensions["wallet_tracer_provider"].add_span_processor(SimpleSpanProcessor(exporter))

        with self.credit_trigger(target, "RAISE EXCEPTION 'internal database detail';"), patch.dict(self.app.config, {"TESTING": False}):
            result = self.transfer(source, target, 10, key=uuid4().hex)

        self.assertEqual(result.status_code, 500)
        self.assertEqual(result.json["error"], "internal_error")
        self.assertNotIn("internal database detail", result.get_data(as_text=True))
        event = json.loads(output.getvalue())
        self.assertEqual(event["request_id"], result.headers["X-Request-ID"])
        self.assertEqual(event["trace_id"], result.headers["X-Trace-ID"])
        self.assertNotIn("internal database detail", output.getvalue())
        spans = {span.name: span for span in exporter.get_finished_spans()}
        self.assertEqual(spans["wallet.write"].status.status_code.name, "ERROR")
        self.assertEqual(spans["POST /transactions"].status.status_code.name, "ERROR")
        self.assert_balance(source, 100)
        self.assert_balance(target, 0)

    def test_archive_outbox_tracks_commits_only_and_survives_retry(self):
        source, target = self.create_account(), self.create_account()
        self.deposit(source, 100)
        posted = self.transfer(source, target, 10, key=uuid4().hex)
        transaction_id = posted.json["transaction_id"]
        archive = Mock()
        with psycopg.connect(self.conninfo, autocommit=True, row_factory=dict_row) as conn:
            count = conn.execute("SELECT count(*) FROM wallet_archive_outbox").fetchone()["count"]
            self.assertEqual(self.transfer(source, target, 91).status_code, 409)
            self.assertEqual(conn.execute("SELECT count(*) FROM wallet_archive_outbox").fetchone()["count"], count)
            conn.execute("""
                UPDATE wallet_archive_outbox SET available_at = statement_timestamp() + INTERVAL '1 day'
                WHERE transaction_id <> %s
            """, (transaction_id,))
            archive.write.side_effect = EndpointConnectionError(endpoint_url="https://s3.example.invalid")
            self.assertTrue(process_one(conn, archive))
            job = conn.execute("""
                SELECT archived_at, attempts, last_error FROM wallet_archive_outbox WHERE transaction_id = %s
            """, (transaction_id,)).fetchone()
            self.assertEqual(job, {"archived_at": None, "attempts": 1, "last_error": "EndpointConnectionError"})
            self.assertFalse(process_one(conn, archive))
            conn.execute("UPDATE wallet_archive_outbox SET available_at = statement_timestamp() WHERE transaction_id = %s",
                         (transaction_id,))
            archive.write.side_effect = None
            self.assertTrue(process_one(conn, archive))
            job = conn.execute("""
                SELECT archived_at, attempts, object_key FROM wallet_archive_outbox WHERE transaction_id = %s
            """, (transaction_id,)).fetchone()
            self.assertIsNotNone(job["archived_at"])
            self.assertEqual(job["attempts"], 2)
            self.assertTrue(job["object_key"].endswith(f"/{transaction_id}.json"))
            self.assertEqual(archive.write.call_args_list[0], archive.write.call_args_list[1])
            self.assertFalse(process_one(conn, archive))
