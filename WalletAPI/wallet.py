from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.errors import CheckViolation
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool


MAX_BALANCE_PAISE = 9_007_199_254_740_991
WriteResponse = tuple[dict[str, str | int], int]


class WalletError(Exception):
    def __init__(self, code: str, message: str, status: int):
        super().__init__(message)
        self.code = code
        self.status = status

    def response(self) -> WriteResponse:
        return {"error": self.code, "message": str(self)}, self.status


class Wallet:
    def __init__(self, pool: ConnectionPool):
        self.pool = pool

    def idempotent_write(
        self,
        route: str,
        request_key: str,
        request_body: dict[str, str | int],
        write: Callable[[Connection], WriteResponse],
    ) -> WriteResponse:
        with self.pool.connection() as conn, conn.transaction():
            claimed = conn.execute(
                """
                INSERT INTO idempotency_keys (route, request_key, request_body)
                VALUES (%s, %s, %s)
                ON CONFLICT (route, request_key) DO NOTHING
                RETURNING request_key
                """,
                (route, request_key, Jsonb(request_body)),
            ).fetchone()
            if claimed is None:
                # The conflicting insert has committed, so a new statement can read its result.
                matches, response_body, status = conn.execute(
                    """
                    SELECT request_body = %s, response_body, response_status
                    FROM idempotency_keys WHERE route = %s AND request_key = %s
                    """,
                    (Jsonb(request_body), route, request_key),
                ).fetchone()
                if not matches:
                    raise WalletError(
                        "idempotency_conflict", "Idempotency-Key was already used with different input.", 409
                    )
                return response_body, status

            try:
                response_body, status = write(conn)
            except WalletError as error:
                if error.status not in (404, 409):
                    raise
                response_body, status = error.response()

            conn.execute(
                """
                UPDATE idempotency_keys SET response_body = %s, response_status = %s
                WHERE route = %s AND request_key = %s
                """,
                (Jsonb(response_body), status, route, request_key),
            )

        return response_body, status

    @contextmanager
    def _connection(self, connection: Connection | None):
        if connection is None:
            with self.pool.connection() as conn:
                yield conn
        else:
            yield connection

    def create_account(self, *, connection: Connection | None = None) -> UUID:
        account_id = uuid4()
        with self._connection(connection) as conn:
            conn.execute("INSERT INTO accounts (account_id) VALUES (%s)", (account_id,))
        return account_id

    def read_balance(self, account_id: UUID) -> int:
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT balance_paise FROM accounts WHERE account_id = %s",
                (account_id,),
            ).fetchone()
        if row is None:
            raise WalletError("account_not_found", "Account not found.", 404)
        return row[0]

    def deposit(
        self, account_id: UUID, amount_paise: int, *, connection: Connection | None = None
    ) -> int:
        validate_amount(amount_paise)
        try:
            with self._connection(connection) as conn:
                # A savepoint lets the caller record a constraint refusal in the outer transaction.
                with conn.transaction() if connection is not None else nullcontext():
                    row = conn.execute(
                        """
                        UPDATE accounts
                        SET balance_paise = balance_paise + %s
                        WHERE account_id = %s
                        RETURNING balance_paise
                        """,
                        (amount_paise, account_id),
                    ).fetchone()
        except CheckViolation as error:
            if error.diag.constraint_name != "account_balance_in_range":
                raise
            raise WalletError(
                "balance_limit_exceeded", "Deposit would exceed the balance limit.", 409
            ) from error
        if row is None:
            raise WalletError("account_not_found", "Account not found.", 404)
        return row[0]

    def transfer(
        self,
        source_id: UUID,
        destination_id: UUID,
        amount_paise: int,
        *,
        connection: Connection | None = None,
    ) -> tuple[int, int]:
        validate_amount(amount_paise)
        if source_id == destination_id:
            raise WalletError("invalid_transfer", "Use two different accounts.", 400)

        with self._connection(connection) as conn, conn.transaction():
            # Take locks in the same order even when transfers go in opposite directions.
            rows = conn.execute(
                """
                SELECT account_id, balance_paise
                FROM accounts
                WHERE account_id IN (%s, %s)
                ORDER BY account_id
                FOR UPDATE
                """,
                (source_id, destination_id),
            ).fetchall()
            balances = dict(rows)
            if source_id not in balances or destination_id not in balances:
                raise WalletError("account_not_found", "Account not found.", 404)

            source_balance = balances[source_id]
            destination_balance = balances[destination_id]
            if source_balance < amount_paise:
                raise WalletError("insufficient_funds", "Insufficient funds.", 409)
            if destination_balance + amount_paise > MAX_BALANCE_PAISE:
                raise WalletError(
                    "balance_limit_exceeded",
                    "Transfer would exceed the destination balance limit.",
                    409,
                )

            new_source_balance = source_balance - amount_paise
            new_destination_balance = destination_balance + amount_paise
            conn.execute(
                "UPDATE accounts SET balance_paise = %s WHERE account_id = %s",
                (new_source_balance, source_id),
            )
            conn.execute(
                "UPDATE accounts SET balance_paise = %s WHERE account_id = %s",
                (new_destination_balance, destination_id),
            )

        return new_source_balance, new_destination_balance


def validate_amount(amount_paise: int) -> None:
    if type(amount_paise) is not int or not 0 < amount_paise <= MAX_BALANCE_PAISE:
        raise WalletError(
            "invalid_amount",
            f"amount_paise must be an integer from 1 to {MAX_BALANCE_PAISE}.",
            400,
        )
