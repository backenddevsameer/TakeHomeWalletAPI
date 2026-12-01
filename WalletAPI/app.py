import json
import re
from collections.abc import Callable
from uuid import UUID

from flask import Flask, request
from psycopg import Connection
from psycopg_pool import ConnectionPool

from .wallet import Wallet, WalletError, WriteResponse, validate_amount


def create_app(conninfo: str = "") -> Flask:
    app = Flask(__name__)
    pool = ConnectionPool(
        conninfo, min_size=1, max_size=8, kwargs={"autocommit": True}, open=False
    )
    pool.open(wait=True)
    app.extensions["wallet_pool"] = pool
    wallet = Wallet(pool)

    @app.errorhandler(WalletError)
    def wallet_error(error: WalletError):
        return error.response()

    def submit_write(
        route: str,
        request_body: dict[str, str | int],
        write: Callable[[Connection | None], WriteResponse],
    ) -> WriteResponse:
        key = request.headers.get("Idempotency-Key")
        if key is None:
            return write(None)
        if re.fullmatch(r"[!-~]{1,128}", key) is None or "," in key:
            raise WalletError(
                "invalid_idempotency_key",
                "Use 1 to 128 visible ASCII characters without commas in Idempotency-Key.",
                400,
            )
        return wallet.idempotent_write(route, key, request_body, write)

    @app.post("/accounts")
    def create_account():
        def write(conn: Connection | None) -> WriteResponse:
            account_id = wallet.create_account(connection=conn)
            return {"account_id": str(account_id), "balance_paise": 0}, 201

        return submit_write("/accounts", {}, write)

    @app.get("/accounts/<account_id>/balance")
    def read_balance(account_id: str):
        account = parse_account_id(account_id, "account_id")
        return {"account_id": str(account), "balance_paise": wallet.read_balance(account)}

    @app.post("/transactions")
    def transact():
        if not request.is_json:
            raise WalletError("invalid_request", "Send a JSON object.", 400)
        try:
            body = json.loads(
                request.get_data(),
                parse_float=reject_non_integer,
                parse_constant=reject_non_integer,
            )
        except (ValueError, RecursionError) as error:
            raise WalletError("invalid_request", "Use valid JSON with whole paise.", 400) from error
        if not isinstance(body, dict):
            raise WalletError("invalid_request", "Send a JSON object.", 400)

        kind = body.get("type")
        if kind not in ("deposit", "transfer"):
            raise WalletError("invalid_request", "type must be deposit or transfer.", 400)
        amount = body.get("amount_paise")
        validate_amount(amount)

        if kind == "deposit":
            account = parse_account_id(body.get("account_id"), "account_id")

            def deposit(conn: Connection | None) -> WriteResponse:
                balance = wallet.deposit(account, amount, connection=conn)
                return {"account_id": str(account), "balance_paise": balance}, 200

            return submit_write(
                "/transactions",
                {"type": kind, "account_id": str(account), "amount_paise": amount},
                deposit,
            )

        source = parse_account_id(body.get("from_account_id"), "from_account_id")
        destination = parse_account_id(body.get("to_account_id"), "to_account_id")

        def transfer(conn: Connection | None) -> WriteResponse:
            source_balance, destination_balance = wallet.transfer(
                source, destination, amount, connection=conn
            )
            return {
                "from_account_id": str(source),
                "from_balance_paise": source_balance,
                "to_account_id": str(destination),
                "to_balance_paise": destination_balance,
            }, 200

        return submit_write(
            "/transactions",
            {
                "type": kind,
                "from_account_id": str(source),
                "to_account_id": str(destination),
                "amount_paise": amount,
            },
            transfer,
        )

    return app


def parse_account_id(value: object, field: str) -> UUID:
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError as error:
            raise WalletError("invalid_account_id", f"{field} must be a UUID.", 400) from error
    raise WalletError("invalid_account_id", f"{field} must be a UUID.", 400)


def reject_non_integer(_number: str):
    raise ValueError("JSON numbers must be integers.")
