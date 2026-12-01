import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from WalletAPI.app import create_app
from WalletAPI.wallet import MAX_BALANCE_PAISE


class WalletAPITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        schema = sql.Identifier(f"wallet_test_{uuid4().hex}")
        schema_path = Path(__file__).resolve().parents[1] / "schema.sql"
        with psycopg.connect() as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
            conn.execute(sql.SQL("SET LOCAL search_path TO {}").format(schema))
            conn.execute(schema_path.read_text(encoding="utf-8"))
        cls.addClassCleanup(cls.drop_schema, schema)

        conninfo = make_conninfo(options=f"-csearch_path={schema.as_string()}")
        app = create_app(conninfo)
        cls.addClassCleanup(app.extensions["wallet_pool"].close)
        app.testing = True
        cls.app = app
        cls.client = app.test_client()

    @staticmethod
    def drop_schema(schema):
        with psycopg.connect() as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

    def create_account(self):
        response = self.client.post("/accounts")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["balance_paise"], 0)
        return response.json["account_id"]

    def deposit(self, account_id, amount_paise):
        response = self.client.post(
            "/transactions",
            json={"type": "deposit", "account_id": account_id, "amount_paise": amount_paise},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, {"account_id": account_id, "balance_paise": amount_paise})

    def transfer(self, source, destination, amount_paise):
        return self.client.post(
            "/transactions",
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

    def test_successful_transfer_updates_both_balances(self):
        source = self.create_account()
        destination = self.create_account()
        self.deposit(source, 1_000)

        response = self.transfer(source, destination, 400)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json,
            {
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
        headers = {"Idempotency-Key": uuid4().hex}
        body = {
            "type": "transfer",
            "from_account_id": source,
            "to_account_id": destination,
            "amount_paise": 400,
        }
        start = Barrier(2, timeout=5)

        def send_transfer():
            client = self.app.test_client()
            start.wait()
            return client.post("/transactions", json=body, headers=headers)

        with ThreadPoolExecutor(max_workers=2) as workers:
            pending = [workers.submit(send_transfer) for _ in range(2)]
            first, replay = [task.result(timeout=10) for task in pending]

        self.assertEqual(first.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json, first.json)
        self.assert_balance(source, 600)
        self.assert_balance(destination, 400)
