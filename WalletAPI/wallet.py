from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.errors import CheckViolation
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool


MAX_BALANCE_PAISE = 9_007_199_254_740_991
WriteResponse = tuple[dict[str, str | int], int]


@dataclass(frozen=True)
class Principal:
    id: UUID
    can_fund: bool
    can_reverse: bool = False


def token_digest(token: str) -> bytes:
    return sha256(token.encode("ascii")).digest()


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
        principal: Principal,
        route: str,
        request_key: str,
        request_body: dict[str, str | int],
        write: Callable[[Connection], WriteResponse],
        *,
        signed_expiry: datetime | None = None,
        versioned: bool = False,
        replay_only: bool = False,
    ) -> WriteResponse:
        server_issued = signed_expiry is not None
        with self.pool.connection() as conn, conn.transaction():
            if not server_issued and (versioned or replay_only or self.signed_keys_required(conn)):
                return self.replay_write(conn, principal, route, request_key, request_body,
                                         server_issued=False, invalid_signed=versioned)

            claimed = conn.execute(
                """
                INSERT INTO idempotency_keys (principal_id, route, request_key, request_body, expires_at, server_issued)
                SELECT %s, %s, %s, %s, COALESCE(expiry.deadline, statement_timestamp() + INTERVAL '720 hours'), %s
                FROM (VALUES (%s::TIMESTAMPTZ)) AS expiry(deadline)
                WHERE (expiry.deadline IS NULL OR expiry.deadline > clock_timestamp())
                  AND NOT EXISTS (
                    SELECT 1 FROM idempotency_keys
                    WHERE principal_id = '00000000-0000-0000-0000-000000000000'
                      AND route = %s AND request_key = %s
                )
                ON CONFLICT (principal_id, route, request_key) DO NOTHING
                RETURNING request_key
                """,
                (principal.id, route, request_key, Jsonb(request_body), server_issued, signed_expiry, route, request_key),
            ).fetchone()
            # The claim can wait for a concurrent writer, so check the signed deadline after the claim.
            if server_issued and conn.execute("SELECT clock_timestamp() >= %s", (signed_expiry,)).fetchone()[0]:
                raise WalletError("idempotency_key_expired", "The replay window for this key has ended.", 409)
            if claimed is None:
                # The conflicting insert has committed, so a new statement can read its result.
                return self.replay_write(conn, principal, route, request_key, request_body, server_issued=server_issued)

            try:
                response_body, status = write(conn)
            except WalletError as error:
                if error.status not in (404, 409):
                    raise
                response_body, status = error.response()

            conn.execute(
                """
                UPDATE idempotency_keys SET response_body = %s, response_status = %s
                WHERE principal_id = %s AND route = %s AND request_key = %s
                """,
                (Jsonb(response_body), status, principal.id, route, request_key),
            )

        return response_body, status

    @staticmethod
    def replay_write(conn, principal, route, request_key, request_body, *, server_issued, invalid_signed=False):
        replay = conn.execute("""
            SELECT expires_at <= statement_timestamp() OR response_status IS NULL,
                   request_body = %s, response_body, response_status
            FROM idempotency_keys
            WHERE principal_id = %s AND route = %s AND request_key = %s AND server_issued = %s
        """, (Jsonb(request_body), principal.id, route, request_key, server_issued)).fetchone()
        if replay is None:
            if invalid_signed:
                raise WalletError("invalid_idempotency_key", "The issued key is invalid for this operation.", 400)
            raise WalletError("legacy_idempotency_key", "This key cannot start a new write.", 409)
        expired, matches, response_body, status = replay
        if expired:
            raise WalletError("idempotency_key_expired", "The replay window for this key has ended.", 409)
        if not matches:
            raise WalletError("idempotency_conflict", "Idempotency-Key was already used with different input.", 409)
        return response_body, status

    @staticmethod
    def signed_keys_required(conn):
        # This lock coordinates compatibility writes with the operator's exclusive cutover lock.
        conn.execute("LOCK TABLE wallet_idempotency_policy IN ACCESS SHARE MODE")
        return conn.execute("SELECT signed_only_since IS NOT NULL FROM wallet_idempotency_policy").fetchone()[0]

    def unkeyed_write(self, write):
        with self.pool.connection() as conn, conn.transaction():
            if self.signed_keys_required(conn):
                raise WalletError("idempotency_key_required", "Send a server-issued Idempotency-Key.", 400)
            return write(conn)

    def key_issuance_epoch(self):
        with self.pool.connection() as conn:
            return conn.execute("SELECT floor(extract(epoch FROM clock_timestamp()))::BIGINT").fetchone()[0]

    @contextmanager
    def _connection(self, connection: Connection | None):
        if connection is None:
            with self.pool.connection() as conn:
                yield conn
        else:
            yield connection

    def authenticate(self, token: str) -> Principal | None:
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT principal_id, can_fund, can_reverse FROM wallet_api_keys WHERE token_digest = %s",
                (token_digest(token),),
            ).fetchone()
        return Principal(*row) if row is not None else None

    def create_account(self, principal: Principal, *, connection: Connection | None = None) -> UUID:
        account_id = uuid4()
        with self._connection(connection) as conn:
            conn.execute(
                "INSERT INTO accounts (account_id, owner_id) VALUES (%s, %s)",
                (account_id, principal.id),
            )
        return account_id

    def read_balance(self, principal: Principal, account_id: UUID) -> int:
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT balance_paise FROM accounts WHERE account_id = %s AND owner_id = %s",
                (account_id, principal.id),
            ).fetchone()
        if row is None:
            raise WalletError("account_not_found", "Account not found.", 404)
        return row[0]

    def read_availability(self, principal: Principal, account_id: UUID) -> tuple[int, int]:
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT balance_paise, held_paise FROM accounts WHERE account_id = %s AND owner_id = %s",
                (account_id, principal.id),
            ).fetchone()
        if row is None:
            raise WalletError("account_not_found", "Account not found.", 404)
        return row

    @staticmethod
    def lock_owned_account(conn: Connection, principal: Principal, account_id: UUID) -> tuple[int, int]:
        row = conn.execute(
            """
            SELECT balance_paise, held_paise FROM accounts
            WHERE account_id = %s AND owner_id = %s FOR UPDATE
            """,
            (account_id, principal.id),
        ).fetchone()
        if row is None:
            raise WalletError("account_not_found", "Account not found.", 404)
        return row

    def create_hold(
        self, principal: Principal, account_id: UUID, amount_paise: int,
        *, connection: Connection | None = None,
    ) -> UUID:
        validate_amount(amount_paise)
        hold_id = uuid4()
        with self._connection(connection) as conn, conn.transaction():
            balance, held = self.lock_owned_account(conn, principal, account_id)
            if balance - held < amount_paise:
                raise WalletError("insufficient_funds", "Insufficient available funds.", 409)
            conn.execute(
                "INSERT INTO wallet_holds (hold_id, account_id, amount_paise) VALUES (%s, %s, %s)",
                (hold_id, account_id, amount_paise),
            )
            conn.execute(
                "UPDATE accounts SET held_paise = %s WHERE account_id = %s",
                (held + amount_paise, account_id),
            )
        return hold_id

    def release_hold(
        self, principal: Principal, account_id: UUID, hold_id: UUID,
        *, connection: Connection | None = None,
    ) -> int:
        with self._connection(connection) as conn, conn.transaction():
            _, held = self.lock_owned_account(conn, principal, account_id)
            row = conn.execute(
                """
                UPDATE wallet_holds SET released_at = clock_timestamp()
                WHERE account_id = %s AND hold_id = %s AND released_at IS NULL
                RETURNING amount_paise
                """,
                (account_id, hold_id),
            ).fetchone()
            if row is not None:
                amount = row[0]
                conn.execute(
                    "UPDATE accounts SET held_paise = %s WHERE account_id = %s",
                    (held - amount, account_id),
                )
                self.fund_reversal_reservations(conn, account_id)
                return amount

            released = conn.execute(
                "SELECT amount_paise FROM wallet_holds WHERE account_id = %s AND hold_id = %s",
                (account_id, hold_id),
            ).fetchone()
            if released is None:
                raise WalletError("hold_not_found", "Hold not found.", 404)
            return released[0]

    def deposit(
        self, principal: Principal, account_id: UUID, amount_paise: int,
        *, connection: Connection | None = None,
    ) -> tuple[int | None, UUID]:
        validate_amount(amount_paise)
        if not principal.can_fund:
            raise WalletError("funding_forbidden", "A funding credential is required.", 403)
        try:
            with self._connection(connection) as conn, conn.transaction():
                row = conn.execute(
                    """
                    UPDATE accounts SET balance_paise = balance_paise + %s
                    WHERE account_id = %s AND owner_id IS NOT NULL
                    RETURNING balance_paise, owner_id
                    """,
                    (amount_paise, account_id),
                ).fetchone()
                if row is None:
                    raise WalletError("account_not_found", "Account not found.", 404)
                balance, owner = row
                self.fund_reversal_reservations(conn, account_id)
                transaction_id = self.record_movement(conn, principal, "deposit", None, account_id, amount_paise)
        except CheckViolation as error:
            if error.diag.constraint_name != "account_balance_in_range":
                raise
            raise WalletError(
                "balance_limit_exceeded", "Deposit would exceed the balance limit.", 409
            ) from error
        return (balance if owner == principal.id else None), transaction_id

    def transfer(
        self,
        principal: Principal,
        source_id: UUID,
        destination_id: UUID,
        amount_paise: int,
        *,
        connection: Connection | None = None,
    ) -> tuple[int, int | None, UUID]:
        validate_amount(amount_paise)
        if source_id == destination_id:
            raise WalletError("invalid_transfer", "Use two different accounts.", 400)

        with self._connection(connection) as conn, conn.transaction():
            # Take locks in the same order even when transfers go in opposite directions.
            rows = conn.execute(
                """
                SELECT account_id, owner_id, balance_paise, held_paise, daily_limit_paise, spend_day, daily_spent_paise
                FROM accounts
                WHERE account_id IN (%s, %s) AND owner_id IS NOT NULL
                  AND EXISTS (SELECT 1 FROM accounts AS sender WHERE sender.account_id = %s AND sender.owner_id = %s)
                ORDER BY account_id
                FOR UPDATE
                """,
                (source_id, destination_id, source_id, principal.id),
            ).fetchall()
            accounts = {row[0]: row[1:] for row in rows}
            source = accounts.get(source_id)
            destination = accounts.get(destination_id)
            if source is None or source[0] != principal.id or destination is None:
                raise WalletError("account_not_found", "Account not found.", 404)

            _, source_balance, held, daily_limit, spend_day, spent = source
            destination_owner, destination_balance, *_ = destination
            if source_balance - held < amount_paise:
                raise WalletError("insufficient_funds", "Insufficient available funds.", 409)
            # Sample the database clock after taking the locks so queued transfers use the correct UTC day.
            recorded_at = conn.execute("SELECT clock_timestamp()").fetchone()[0]
            today = recorded_at.astimezone(timezone.utc).date()
            daily_total = (spent if spend_day == today else 0) + amount_paise
            if daily_limit is not None and daily_total > daily_limit:
                raise WalletError("spending_limit_exceeded", "Daily spending limit exceeded.", 409)
            if destination_balance + amount_paise > MAX_BALANCE_PAISE:
                raise WalletError(
                    "balance_limit_exceeded",
                    "Transfer would exceed the destination balance limit.",
                    409,
                )

            new_source_balance = source_balance - amount_paise
            new_destination_balance = destination_balance + amount_paise
            conn.execute(
                """
                UPDATE accounts SET balance_paise = %s, spend_day = %s, daily_spent_paise = %s
                WHERE account_id = %s
                """,
                (new_source_balance, today, min(daily_total, MAX_BALANCE_PAISE), source_id),
            )
            conn.execute(
                "UPDATE accounts SET balance_paise = %s WHERE account_id = %s",
                (new_destination_balance, destination_id),
            )
            self.fund_reversal_reservations(conn, destination_id)
            transaction_id = self.record_movement(
                conn, principal, "transfer", source_id, destination_id, amount_paise, recorded_at=recorded_at,
            )

        visible_destination = new_destination_balance if destination_owner == principal.id else None
        return new_source_balance, visible_destination, transaction_id

    @staticmethod
    def fund_reversal_reservations(conn, account_id):
        # Call while holding the recipient account lock. Each installment precedes competing withdrawals.
        conn.execute("""
            WITH pending AS (
                SELECT reservation_id, target_paise - reserved_paise AS remaining,
                       balance_paise - held_paise AS available,
                       COALESCE(SUM(target_paise - reserved_paise) OVER (
                           ORDER BY created_at, reservation_id ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                       ), 0) AS preceding
                FROM wallet_reversal_reservations JOIN accounts ON account_id = recipient_account_id
                WHERE recipient_account_id = %s AND closed_reason IS NULL AND ready_at IS NULL
            ), allocations AS (
                SELECT reservation_id, LEAST(remaining, available - preceding)::BIGINT AS installment
                FROM pending WHERE available > preceding
            ), funded AS (
                UPDATE wallet_reversal_reservations AS reservation
                SET reserved_paise = reserved_paise + installment,
                    ready_at = CASE WHEN reserved_paise + installment = target_paise THEN clock_timestamp() END
                FROM allocations WHERE reservation.reservation_id = allocations.reservation_id
                RETURNING installment
            )
            UPDATE accounts SET held_paise = held_paise + total
            FROM (SELECT SUM(installment)::BIGINT AS total FROM funded) AS funded_total
            WHERE account_id = %s AND total > 0
        """, (account_id, account_id))

    @staticmethod
    def release_reversal_reservation(conn, reservation_id):
        with conn.transaction():
            account = conn.execute("""
                SELECT account_id FROM accounts JOIN wallet_reversal_reservations ON account_id = recipient_account_id
                WHERE reservation_id = %s FOR UPDATE OF accounts
            """, (reservation_id,)).fetchone()
            if account is None:
                return False
            released = conn.execute("""
                UPDATE wallet_reversal_reservations SET closed_reason = 'operator_released'
                WHERE reservation_id = %s AND closed_reason IS NULL RETURNING reserved_paise
            """, (reservation_id,)).fetchone()
            if released is None:
                return False
            conn.execute(
                "UPDATE accounts SET held_paise = held_paise - %s WHERE account_id = %s", (released[0], account[0]),
            )
            if released[0]:
                Wallet.fund_reversal_reservations(conn, account[0])
            return True

    def reversal_notifications(self, principal):
        with self.pool.connection() as conn:
            records = conn.execute("""
                SELECT reservation_id, original_transaction_id, ready_at, closed_reason
                FROM wallet_reversal_reservations
                WHERE sender_principal_id = %s AND ready_at IS NOT NULL
                ORDER BY ready_at DESC, reservation_id DESC LIMIT 50
            """, (principal.id,)).fetchall()
        return [{
            "reservation_id": str(reservation_id), "original_transaction_id": str(original_id),
            "ready_at": ready_at.isoformat(), "status": closed_reason or "funds_reserved",
        } for reservation_id, original_id, ready_at, closed_reason in records]

    def reverse_transfer(self, principal, original_id, case_id, *, connection=None) -> WriteResponse:
        if not principal.can_reverse:
            raise WalletError("accountant_required", "An accountant credential is required.", 403)

        with self._connection(connection) as conn, conn.transaction():
            original = conn.execute("""
                SELECT source_id, destination_id, amount_paise
                FROM wallet_reversal_cases JOIN wallet_movements ON transaction_id = original_transaction_id
                WHERE case_id = %s AND transaction_id = %s AND kind = 'transfer'
            """, (case_id, original_id)).fetchone()
            if original is None:
                raise WalletError("verified_case_not_found", "A verified case for this transfer is required.", 404)
            sender, recipient, amount = original
            accounts = conn.execute("""
                SELECT account_id, balance_paise, held_paise, owner_id FROM accounts
                WHERE account_id IN (%s, %s) ORDER BY account_id FOR UPDATE
            """, (sender, recipient)).fetchall()
            balances = {account_id: (balance, held, owner) for account_id, balance, held, owner in accounts}

            prior = conn.execute("""
                SELECT reversal_transaction_id, failure_code FROM wallet_reversals WHERE case_id = %s
            """, (case_id,)).fetchone()
            if prior is not None:
                return self.reversal_response(original_id, case_id, *prior)
            if conn.execute("""
                SELECT 1 FROM wallet_movements WHERE reverses_transaction_id = %s
            """, (original_id,)).fetchone() is not None:
                raise WalletError("transfer_already_reversed", "This transfer was already reversed.", 409)

            sender_balance, _, sender_owner = balances[sender]
            recipient_balance, held, _ = balances[recipient]
            reservation = conn.execute("""
                SELECT reservation_id, reserved_paise FROM wallet_reversal_reservations
                WHERE original_transaction_id = %s AND closed_reason IS NULL
            """, (original_id,)).fetchone()
            reserved = 0
            if reservation is not None:
                _, reserved = reservation
                if reserved < amount:
                    raise WalletError("reversal_funds_pending", "The full amount is still being reserved.", 409)

            movement_id = failure = None
            if recipient_balance - held + reserved < amount:
                failure = "insufficient_funds"
                conn.execute("""
                    INSERT INTO wallet_reversal_reservations
                        (reservation_id, original_transaction_id, recipient_account_id, sender_principal_id, target_paise)
                    VALUES (%s, %s, %s, %s, %s)
                """, (uuid4(), original_id, recipient, sender_owner, amount))
            elif sender_balance + amount > MAX_BALANCE_PAISE:
                failure = "balance_limit_exceeded"
            else:
                if reservation is not None:
                    conn.execute("""
                        UPDATE wallet_reversal_reservations SET closed_reason = 'reversal_posted'
                        WHERE reservation_id = %s
                    """, (reservation[0],))
                conn.execute("""
                    UPDATE accounts SET balance_paise = %s, held_paise = %s WHERE account_id = %s
                """, (recipient_balance - amount, held - reserved, recipient))
                conn.execute(
                    "UPDATE accounts SET balance_paise = %s WHERE account_id = %s", (sender_balance + amount, sender),
                )
                self.fund_reversal_reservations(conn, sender)
                movement_id = self.record_movement(
                    conn, principal, "reversal", recipient, sender, amount, reverses=original_id,
                )

            conn.execute("""
                INSERT INTO wallet_reversals (case_id, actor_id, reversal_transaction_id, failure_code)
                VALUES (%s, %s, %s, %s)
            """, (case_id, principal.id, movement_id, failure))
        return self.reversal_response(original_id, case_id, movement_id, failure)

    @staticmethod
    def reversal_response(original_id, case_id, movement_id, failure):
        response = {"original_transaction_id": str(original_id), "case_id": str(case_id)}
        if failure is not None:
            return {**response, "status": "failed", "error": failure}, 409
        return {**response, "status": "posted", "transaction_id": str(movement_id)}, 201

    @staticmethod
    def record_movement(conn, principal, kind, source_id, destination_id, amount_paise, *, recorded_at=None, reverses=None) -> UUID:
        transaction_id = uuid4()
        conn.execute(
            """
            INSERT INTO wallet_movements
                (transaction_id, kind, source_id, destination_id, actor_id, amount_paise, recorded_at, reverses_transaction_id)
            VALUES (%s, %s, %s, %s, %s, %s, COALESCE(%s, clock_timestamp()), %s)
            """,
            (transaction_id, kind, source_id, destination_id, principal.id, amount_paise, recorded_at, reverses),
        )
        return transaction_id

    @staticmethod
    def movement_response(row):
        transaction_id, kind, source, destination, amount, recorded_at, reverses = row
        result = {
            "transaction_id": str(transaction_id), "type": kind,
            "from_account_id": str(source) if source is not None else None,
            "to_account_id": str(destination), "amount_paise": amount,
            "recorded_at": recorded_at.isoformat(),
        }
        if reverses is not None:
            result["reverses_transaction_id"] = str(reverses)
        return result

    def read_transaction(self, principal: Principal, transaction_id: UUID):
        with self.pool.connection() as conn:
            row = conn.execute(
                """
                SELECT m.transaction_id, m.kind, m.source_id, m.destination_id, m.amount_paise, m.recorded_at,
                       m.reverses_transaction_id
                FROM wallet_movements AS m
                JOIN accounts AS destination ON destination.account_id = m.destination_id
                LEFT JOIN accounts AS source ON source.account_id = m.source_id
                WHERE m.transaction_id = %s AND %s IN (source.owner_id, destination.owner_id, m.actor_id)
                """,
                (transaction_id, principal.id),
            ).fetchone()
        if row is None:
            raise WalletError("transaction_not_found", "Transaction not found.", 404)
        return self.movement_response(row)

    def history(self, principal: Principal, account_id: UUID, before: UUID | None, limit: int):
        self.read_balance(principal, account_id)
        with self.pool.connection() as conn:
            position = None
            if before is not None:
                cursor = conn.execute(
                    "SELECT position FROM wallet_movements WHERE transaction_id = %s AND %s IN (source_id, destination_id)",
                    (before, account_id),
                ).fetchone()
                if cursor is None:
                    raise WalletError("invalid_cursor", "Cursor does not belong to this account.", 400)
                position = cursor[0]
            rows = conn.execute(
                """
                SELECT transaction_id, kind, source_id, destination_id, amount_paise, recorded_at, reverses_transaction_id
                FROM wallet_movements WHERE %s IN (source_id, destination_id)
                  AND (%s::bigint IS NULL OR position < %s)
                ORDER BY position DESC LIMIT %s
                """,
                (account_id, position, position, limit + 1),
            ).fetchall()
        return {
            "transactions": [self.movement_response(row) for row in rows[:limit]],
            "next_before": str(rows[limit - 1][0]) if len(rows) > limit else None,
        }


def validate_amount(amount_paise: int) -> None:
    if type(amount_paise) is not int or not 0 < amount_paise <= MAX_BALANCE_PAISE:
        raise WalletError(
            "invalid_amount",
            f"amount_paise must be an integer from 1 to {MAX_BALANCE_PAISE}.",
            400,
        )
