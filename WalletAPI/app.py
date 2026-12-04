import json
import os
import re
from collections.abc import Callable
from uuid import UUID

from flask import Flask, g, request
from psycopg import Connection
from psycopg.errors import DeadlockDetected, LockNotAvailable, QueryCanceled
from psycopg_pool import ConnectionPool, PoolTimeout
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge

from .client_auth import configured_credentials
from .idempotency import VERSIONED_PREFIX, configured_signer
from .observability import configure_observability, database_span, operation_span
from .wallet import Wallet, WalletError, WriteResponse, validate_amount


KEY_OPERATIONS = frozenset({
    "create_account", "deposit", "transfer", "create_hold", "release_hold", "reverse_transfer",
})


def create_app(conninfo: str = "") -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 16_384
    credentials = configured_credentials()
    signer = configured_signer()
    cutover_setting = os.environ.get("WALLET_REQUIRE_IDEMPOTENCY_CUTOVER", "0")
    if cutover_setting not in ("0", "1"):
        raise ValueError("WALLET_REQUIRE_IDEMPOTENCY_CUTOVER must be 0 or 1.")
    require_cutover = cutover_setting == "1"
    if require_cutover and signer is None:
        raise ValueError("Configure signing keys before requiring the idempotency cutover.")
    tracer = configure_observability(app)
    pool_timeout = timeout_setting("WALLET_DB_POOL_TIMEOUT_SECONDS", 1)
    lock_timeout = timeout_setting("WALLET_DB_LOCK_TIMEOUT_MS", 1_000)
    statement_timeout = timeout_setting("WALLET_DB_STATEMENT_TIMEOUT_MS", 3_000)
    if lock_timeout >= statement_timeout:
        raise ValueError("The database lock timeout must be shorter than the statement timeout.")

    def configure_connection(conn: Connection) -> None:
        conn.execute(
            """
            SELECT set_config('lock_timeout', %s, false),
                   set_config('statement_timeout', %s, false)
            """,
            (f"{lock_timeout}ms", f"{statement_timeout}ms"),
        )

    connection_options = {"autocommit": True, "application_name": "wallet-api"}
    if credentials is not None:
        connection_options["sslmode"] = "verify-full"
    pool = ConnectionPool(
        conninfo,
        min_size=1,
        max_size=8,
        timeout=pool_timeout,
        kwargs=connection_options,
        configure=configure_connection,
        open=False,
    )
    pool.open(wait=True)
    app.extensions["wallet_pool"] = pool
    wallet = Wallet(pool)
    if require_cutover:
        with pool.connection() as conn, conn.transaction():
            active = wallet.signed_keys_required(conn)
        if not active:
            pool.close()
            app.extensions["wallet_tracer_provider"].shutdown()
            raise ValueError("Activate the database idempotency cutover before starting this API.")

    @app.before_request
    def authenticate():
        if request.url_rule is None or request.endpoint == "health":
            return None
        header = request.headers.get("Authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() == "bearer":
            if credentials is not None:
                with operation_span(tracer, "wallet.verify_client"):
                    g.principal = credentials.authenticate(token)
            elif re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
                with database_span(tracer, "wallet.authenticate"):
                    g.principal = wallet.authenticate(token)
            if getattr(g, "principal", None) is not None:
                return None
        g.wallet_error_code = "unauthorized"
        return {"error": "unauthorized", "message": "A valid wallet credential is required."}, 401, {
            "WWW-Authenticate": 'Bearer realm="wallet"',
        }

    @app.errorhandler(WalletError)
    def wallet_error(error: WalletError):
        g.wallet_error_code = error.code
        return error.response()

    @app.errorhandler(PoolTimeout)
    @app.errorhandler(LockNotAvailable)
    @app.errorhandler(QueryCanceled)
    @app.errorhandler(DeadlockDetected)
    def database_busy(_error):
        g.wallet_error_code = "database_busy"
        return {"error": "database_busy", "message": "The database could not complete the request in time."}, 503

    @app.errorhandler(RequestEntityTooLarge)
    def body_too_large(_error):
        g.wallet_error_code = "body_too_large"
        return {"error": "body_too_large", "message": "Request exceeds 16 KiB."}, 413

    @app.errorhandler(Exception)
    def unexpected_error(error):
        if isinstance(error, HTTPException):
            response = error.get_response()
            g.wallet_error_code = error.name.lower().replace(" ", "_")
            response.set_data(app.json.dumps({"error": g.wallet_error_code, "message": error.name}))
            response.content_type = "application/json"
            return response
        if app.testing:
            raise error
        g.wallet_error_code = type(error).__name__
        return {"error": "internal_error", "message": "The request could not be completed."}, 500

    def submit_write(
        route: str,
        request_body: dict[str, str | int],
        write: Callable[[Connection | None], WriteResponse],
        *,
        require_key: bool = False,
    ) -> WriteResponse:
        key = request.headers.get("Idempotency-Key")
        if (require_key or require_cutover) and key is None:
            raise WalletError("idempotency_key_required", "Send an Idempotency-Key header.", 400)
        if key is not None and (re.fullmatch(r"[!-~]{1,128}", key) is None or "," in key):
            raise WalletError(
                "invalid_idempotency_key",
                "Use 1 to 128 visible ASCII characters without commas in Idempotency-Key.",
                400,
            )
        with database_span(tracer, "wallet.write"):
            if key is None:
                result = wallet.unkeyed_write(write)
            else:
                operation = request_body.get("type") if request.endpoint == "transact" else request.endpoint
                signed_expiry = signer.verify(key, g.principal.id, operation) if signer else None
                result = wallet.idempotent_write(
                    g.principal, route, key, request_body, write, signed_expiry=signed_expiry,
                    versioned=bool(VERSIONED_PREFIX.match(key)), replay_only=require_cutover,
                )
        g.wallet_transaction_id = result[0].get("transaction_id")
        g.wallet_error_code = result[0].get("error")
        return result

    @app.get("/healthz")
    def health():
        with database_span(tracer, "wallet.readiness"), pool.connection() as conn:
            conn.execute("""
                SELECT archive.transaction_id, hold.hold_id, account.held_paise, account.daily_limit_paise
                FROM wallet_archive_outbox AS archive, wallet_holds AS hold, accounts AS account,
                     wallet_reversal_reservations
                LIMIT 0
            """)
            active = conn.execute("SELECT signed_only_since IS NOT NULL FROM wallet_idempotency_policy").fetchone()[0]
            if (active and signer is None) or (require_cutover and not active):
                raise WalletError("idempotency_unavailable", "The idempotency configuration is unavailable.", 503)
        return {"status": "ok"}

    @app.post("/idempotency-keys")
    def issue_idempotency_key():
        body = read_json_object()
        operation = body.get("operation")
        if body.keys() != {"operation"} or not isinstance(operation, str) or operation not in KEY_OPERATIONS:
            raise WalletError("invalid_request", "Supply a supported operation.", 400)
        if signer is None:
            raise WalletError("idempotency_unavailable", "Key issuance is unavailable.", 503)
        with database_span(tracer, "wallet.issue_idempotency_key"):
            key, expiry = signer.issue(g.principal.id, operation, wallet.key_issuance_epoch())
        return {"idempotency_key": key, "operation": operation, "expires_at": expiry.isoformat()}, 201

    @app.post("/accounts")
    def create_account():
        def write(conn: Connection | None) -> WriteResponse:
            account_id = wallet.create_account(g.principal, connection=conn)
            return {"account_id": str(account_id), "balance_paise": 0}, 201

        return submit_write("/accounts", {}, write)

    @app.get("/accounts/<account_id>/balance")
    def read_balance(account_id: str):
        account = parse_account_id(account_id, "account_id")
        with database_span(tracer, "wallet.read_balance"):
            return {"account_id": str(account), "balance_paise": wallet.read_balance(g.principal, account)}

    @app.get("/accounts/<account_id>/availability")
    def read_availability(account_id: str):
        account = parse_account_id(account_id, "account_id")
        with database_span(tracer, "wallet.read_availability"):
            balance, held = wallet.read_availability(g.principal, account)
        return {
            "account_id": str(account),
            "balance_paise": balance,
            "held_paise": held,
            "available_paise": balance - held,
        }

    @app.post("/accounts/<account_id>/holds")
    def create_hold(account_id: str):
        account = parse_account_id(account_id, "account_id")
        amount = read_json_object().get("amount_paise")
        validate_amount(amount)

        def write(conn: Connection | None) -> WriteResponse:
            hold_id = wallet.create_hold(g.principal, account, amount, connection=conn)
            return {"hold_id": str(hold_id), "account_id": str(account), "amount_paise": amount, "status": "held"}, 201

        return submit_write(
            "/accounts/{account_id}/holds", {"account_id": str(account), "amount_paise": amount}, write,
            require_key=True,
        )

    @app.post("/accounts/<account_id>/holds/<uuid:hold_id>/release")
    def release_hold(account_id: str, hold_id: UUID):
        account = parse_account_id(account_id, "account_id")
        if request.get_data():
            raise WalletError("invalid_request", "Send an empty body to release a hold.", 400)

        def write(conn: Connection | None) -> WriteResponse:
            amount = wallet.release_hold(g.principal, account, hold_id, connection=conn)
            return {"hold_id": str(hold_id), "account_id": str(account), "amount_paise": amount, "status": "released"}, 200

        return submit_write(
            "/accounts/{account_id}/holds/{hold_id}/release",
            {"account_id": str(account), "hold_id": str(hold_id)},
            write,
        )

    @app.get("/transactions/<transaction_id>")
    def read_transaction(transaction_id: str):
        movement = parse_account_id(transaction_id, "transaction_id")
        with database_span(tracer, "wallet.read_transaction"):
            result = wallet.read_transaction(g.principal, movement)
        g.wallet_transaction_id = result["transaction_id"]
        return result

    @app.post("/transactions/<uuid:transaction_id>/reversals")
    def reverse_transfer(transaction_id: UUID):
        if not g.principal.can_reverse:
            raise WalletError("accountant_required", "An accountant credential is required.", 403)
        body = read_json_object()
        if body.keys() != {"case_id"}:
            raise WalletError("invalid_request", "Supply only the verified case ID.", 400)
        case_id = parse_account_id(body["case_id"], "case_id")

        def write(conn: Connection | None) -> WriteResponse:
            return wallet.reverse_transfer(g.principal, transaction_id, case_id, connection=conn)

        return submit_write(
            "/transactions/{transaction_id}/reversals",
            {"transaction_id": str(transaction_id), "case_id": str(case_id)},
            write,
            require_key=True,
        )

    @app.get("/reversal-notifications")
    def reversal_notifications():
        with database_span(tracer, "wallet.reversal_notifications"):
            return {"notifications": wallet.reversal_notifications(g.principal)}

    @app.get("/accounts/<account_id>/transactions")
    def account_history(account_id: str):
        account = parse_account_id(account_id, "account_id")
        requested_limit = request.args.get("limit", "50")
        if re.fullmatch(r"(?:[1-9][0-9]?|100)", requested_limit) is None:
            raise WalletError("invalid_limit", "limit must be between 1 and 100.", 400)
        before_id = request.args.get("before")
        before = parse_account_id(before_id, "before") if before_id is not None else None
        with database_span(tracer, "wallet.history"):
            return wallet.history(g.principal, account, before, int(requested_limit))

    @app.post("/transactions")
    def transact():
        body = read_json_object()
        kind = body.get("type")
        if kind not in ("deposit", "transfer"):
            raise WalletError("invalid_request", "type must be deposit or transfer.", 400)
        amount = body.get("amount_paise")
        validate_amount(amount)

        if kind == "deposit":
            if not g.principal.can_fund:
                raise WalletError("funding_forbidden", "A funding credential is required.", 403)
            account = parse_account_id(body.get("account_id"), "account_id")

            def deposit(conn: Connection | None) -> WriteResponse:
                balance, transaction_id = wallet.deposit(g.principal, account, amount, connection=conn)
                result = {"account_id": str(account), "transaction_id": str(transaction_id)}
                if balance is not None:
                    result["balance_paise"] = balance
                return result, 200

            return submit_write(
                "/transactions",
                {"type": kind, "account_id": str(account), "amount_paise": amount},
                deposit,
            )

        source = parse_account_id(body.get("from_account_id"), "from_account_id")
        destination = parse_account_id(body.get("to_account_id"), "to_account_id")

        def transfer(conn: Connection | None) -> WriteResponse:
            source_balance, destination_balance, transaction_id = wallet.transfer(
                g.principal, source, destination, amount, connection=conn
            )
            result = {
                "transaction_id": str(transaction_id),
                "from_account_id": str(source),
                "from_balance_paise": source_balance,
                "to_account_id": str(destination),
            }
            if destination_balance is not None:
                result["to_balance_paise"] = destination_balance
            return result, 200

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


def read_json_object() -> dict:
    if not request.is_json:
        raise WalletError("invalid_request", "Send a JSON object.", 400)
    try:
        body = json.loads(
            request.get_data(),
            parse_float=reject_non_integer,
            parse_constant=reject_non_integer,
            object_pairs_hook=unique_json_fields,
        )
    except (ValueError, RecursionError) as error:
        raise WalletError("invalid_request", "Use valid JSON with whole paise.", 400) from error
    if not isinstance(body, dict):
        raise WalletError("invalid_request", "Send a JSON object.", 400)
    return body


def parse_account_id(value: object, field: str) -> UUID:
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError as error:
            raise WalletError("invalid_account_id", f"{field} must be a UUID.", 400) from error
    raise WalletError("invalid_account_id", f"{field} must be a UUID.", 400)


def reject_non_integer(_number: str):
    raise ValueError("JSON numbers must be integers.")


def unique_json_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON fields are invalid.")
    return fields


def timeout_setting(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        value = 0
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return value
