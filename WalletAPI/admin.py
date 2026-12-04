import argparse
import json
import os
import re
from pathlib import Path
from secrets import token_urlsafe
from uuid import UUID, uuid4

import psycopg
from psycopg import sql

from .client_auth import configured_credentials
from .wallet import MAX_BALANCE_PAISE, Wallet, token_digest


def set_role_password(conn, role, password):
    if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone() is None:
        conn.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
    conn.execute(sql.SQL("""
        ALTER ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD {}
    """).format(sql.Identifier(role), sql.Literal(password)))


def migrate(conn, application_password, archive_password=None, reconciliation_password=None):
    schema = Path(__file__).with_name("schema.sql")
    conn.execute(schema.read_text(encoding="utf-8"))
    conn.execute("SET LOCAL password_encryption TO 'scram-sha-256'")
    set_role_password(conn, "wallet_api", application_password)
    conn.execute("""
        REVOKE CREATE ON SCHEMA public FROM PUBLIC;
        REVOKE ALL ON accounts, wallet_holds, wallet_movements, idempotency_keys, wallet_api_keys,
            wallet_reversal_cases, wallet_reversals, wallet_reversal_reservations, wallet_idempotency_policy FROM wallet_api;
        REVOKE EXECUTE ON FUNCTION prune_expired_idempotency_responses(integer) FROM PUBLIC;
        GRANT USAGE ON SCHEMA public TO wallet_api;
        GRANT SELECT ON accounts, wallet_holds, wallet_movements, idempotency_keys TO wallet_api;
        GRANT SELECT ON wallet_idempotency_policy TO wallet_api;
        GRANT INSERT (account_id, owner_id) ON accounts TO wallet_api;
        GRANT INSERT (hold_id, account_id, amount_paise), UPDATE (released_at) ON wallet_holds TO wallet_api;
        GRANT INSERT (transaction_id, kind, source_id, destination_id, actor_id, amount_paise, recorded_at,
            reverses_transaction_id)
            ON wallet_movements TO wallet_api;
        GRANT SELECT (case_id, original_transaction_id) ON wallet_reversal_cases TO wallet_api;
        GRANT SELECT (case_id, reversal_transaction_id, failure_code) ON wallet_reversals TO wallet_api;
        GRANT INSERT (case_id, actor_id, reversal_transaction_id, failure_code) ON wallet_reversals TO wallet_api;
        GRANT SELECT ON wallet_reversal_reservations TO wallet_api;
        GRANT INSERT (reservation_id, original_transaction_id, recipient_account_id, sender_principal_id, target_paise)
            ON wallet_reversal_reservations TO wallet_api;
        GRANT UPDATE (reserved_paise, ready_at, closed_reason) ON wallet_reversal_reservations TO wallet_api;
        GRANT INSERT (principal_id, route, request_key, request_body, expires_at, server_issued)
            ON idempotency_keys TO wallet_api;
        GRANT UPDATE (balance_paise, held_paise, spend_day, daily_spent_paise) ON accounts TO wallet_api;
        GRANT UPDATE (response_status, response_body) ON idempotency_keys TO wallet_api;
        GRANT SELECT (transaction_id), INSERT (transaction_id) ON wallet_archive_outbox TO wallet_api;
        GRANT SELECT (token_digest, principal_id, can_fund, can_reverse) ON wallet_api_keys TO wallet_api;
        GRANT USAGE ON SEQUENCE wallet_movements_position_seq TO wallet_api;
    """)
    if archive_password:
        set_role_password(conn, "wallet_archive", archive_password)
        conn.execute("""
            GRANT USAGE ON SCHEMA public TO wallet_archive;
            GRANT SELECT ON wallet_movements, wallet_archive_outbox TO wallet_archive;
            GRANT UPDATE (available_at, attempts, lease_id, archived_at, object_key, last_error)
                ON wallet_archive_outbox TO wallet_archive;
        """)
    if reconciliation_password:
        set_role_password(conn, "wallet_reconcile", reconciliation_password)
        conn.execute("""
            ALTER ROLE wallet_reconcile SET default_transaction_read_only TO on;
            GRANT USAGE ON SCHEMA public TO wallet_reconcile;
            GRANT SELECT (account_id, balance_paise, held_paise) ON accounts TO wallet_reconcile;
            GRANT SELECT (destination_id, source_id, amount_paise) ON wallet_movements TO wallet_reconcile;
            GRANT SELECT (account_id, amount_paise, released_at) ON wallet_holds TO wallet_reconcile;
            GRANT SELECT (recipient_account_id, reserved_paise, closed_reason)
                ON wallet_reversal_reservations TO wallet_reconcile;
        """)


def issue_token(conn, principal_id, can_fund, *, can_reverse=False):
    key_id, token = uuid4(), token_urlsafe(32)
    conn.execute("""
        INSERT INTO wallet_api_keys (key_id, principal_id, token_digest, can_fund, can_reverse)
        VALUES (%s, %s, %s, %s, %s)
    """, (key_id, principal_id, token_digest(token), can_fund, can_reverse))
    return {"principal_id": str(principal_id), "key_id": str(key_id), "token": token}


def verify_reversal_case(conn, original_id, evidence_type, evidence_reference):
    row = conn.execute("""
        INSERT INTO wallet_reversal_cases (case_id, original_transaction_id, evidence_type, evidence_reference)
        SELECT %s, transaction_id, %s, %s FROM wallet_movements
        WHERE transaction_id = %s AND kind = 'transfer'
        ON CONFLICT (evidence_type, evidence_reference) DO NOTHING
        RETURNING case_id
    """, (uuid4(), evidence_type, evidence_reference, original_id)).fetchone()
    return row[0] if row is not None else None


def case_reference(value):
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value):
        return value
    raise argparse.ArgumentTypeError("use a short internal case reference")


def parse_daily_limit(value):
    if value == "unlimited":
        return None
    if value.isascii() and value.isdigit() and len(value) <= 16:
        amount = int(value)
        if amount <= MAX_BALANCE_PAISE:
            return amount
    raise argparse.ArgumentTypeError(f"use an integer from 0 to {MAX_BALANCE_PAISE}, or unlimited")


def set_spending_limit(conn, account_id, limit):
    return conn.execute("""
        UPDATE accounts SET daily_limit_paise = %s WHERE account_id = %s AND owner_id IS NOT NULL
    """, (limit, account_id)).rowcount == 1


def reconcile(*, monitor=False):
    try:
        with psycopg.connect(connect_timeout=5) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL statement_timeout TO '5s'")
            # A single query sees the accounts and their supporting records in the same snapshot.
            wallets, booked, held = conn.execute("""
                WITH postings AS (
                    SELECT destination_id AS account_id, amount_paise FROM wallet_movements
                    UNION ALL
                    SELECT source_id, -amount_paise FROM wallet_movements WHERE source_id IS NOT NULL
                ), ledger AS (
                    SELECT account_id, SUM(amount_paise) AS total FROM postings GROUP BY account_id
                ), active_holds AS (
                    SELECT account_id, SUM(amount_paise) AS total FROM (
                        SELECT account_id, amount_paise FROM wallet_holds WHERE released_at IS NULL
                        UNION ALL
                        SELECT recipient_account_id, reserved_paise FROM wallet_reversal_reservations
                        WHERE closed_reason IS NULL
                    ) AS reservations GROUP BY account_id
                )
                SELECT COUNT(*),
                       COUNT(*) FILTER (WHERE accounts.balance_paise <> COALESCE(ledger.total, 0)),
                       COUNT(*) FILTER (WHERE accounts.held_paise <> COALESCE(active_holds.total, 0))
                FROM accounts
                LEFT JOIN ledger USING (account_id)
                LEFT JOIN active_holds USING (account_id)
            """).fetchone()
    except psycopg.Error:
        report, status = {"error": "reconciliation_unavailable"}, 2
    else:
        report = {"wallets_checked": wallets, "booked_mismatches": booked, "hold_mismatches": held}
        status = 1 if booked or held else 0
    if monitor:
        report.update(event="wallet_reconciliation_result", check_failed=int(status != 0))
    print(json.dumps(report))
    return status


def enable_idempotency_cutover(conn):
    conn.execute("LOCK TABLE wallet_idempotency_policy IN ACCESS EXCLUSIVE MODE")
    conn.execute("""
        UPDATE wallet_idempotency_policy SET signed_only_since = clock_timestamp()
        WHERE signed_only_since IS NULL
    """)
    return conn.execute("SELECT signed_only_since FROM wallet_idempotency_policy").fetchone()[0]


def retire_legacy_keys(conn):
    if not Wallet.signed_keys_required(conn):
        return None
    return conn.execute("""
        WITH expired AS (
            SELECT principal_id, route, request_key FROM idempotency_keys
            WHERE NOT server_issued AND expires_at <= statement_timestamp()
            ORDER BY expires_at LIMIT 1000 FOR UPDATE SKIP LOCKED
        )
        DELETE FROM idempotency_keys AS keys USING expired
        WHERE keys.principal_id = expired.principal_id
          AND keys.route = expired.route AND keys.request_key = expired.request_key
    """).rowcount


def main():
    parser = argparse.ArgumentParser(description="Wallet database operator commands")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate")
    commands.add_parser("prune-expired")
    commands.add_parser("enable-idempotency-cutover")
    commands.add_parser("retire-legacy-idempotency-keys")
    reconcile_command = commands.add_parser("reconcile")
    reconcile_command.add_argument("--monitor", action="store_true", help="include CloudWatch metric fields")
    issue = commands.add_parser("issue-token")
    issue.add_argument("--principal", type=UUID)
    issue.add_argument("--funding", action="store_true")
    issue.add_argument("--accountant", action="store_true")
    verify = commands.add_parser("verify-reversal-case")
    verify.add_argument("transaction_id", type=UUID)
    verify.add_argument("evidence_type", choices=("grievance", "customer_request"))
    verify.add_argument("evidence_reference", type=case_reference)
    release = commands.add_parser("release-reversal-reservation")
    release.add_argument("reservation_id", type=UUID)
    revoke = commands.add_parser("revoke-token")
    revoke.add_argument("key_id", type=UUID)
    assign = commands.add_parser("assign-legacy-account")
    assign.add_argument("account_id", type=UUID)
    assign.add_argument("principal", type=UUID)
    limit = commands.add_parser("set-spending-limit")
    limit.add_argument("account_id", type=UUID)
    limit.add_argument("daily_limit_paise", type=parse_daily_limit)
    args = parser.parse_args()

    if args.command == "reconcile":
        return reconcile(monitor=args.monitor)

    result = None
    with psycopg.connect() as conn:
        if args.command == "migrate":
            secret = os.environ.get("WALLET_API_DB_PASSWORD")
            if not secret:
                secret = Path(os.environ["WALLET_API_DB_PASSWORD_FILE"]).read_text(encoding="utf-8")
            migrate(conn, secret, os.environ.get("WALLET_ARCHIVE_DB_PASSWORD"),
                    os.environ.get("WALLET_RECONCILE_DB_PASSWORD"))
        elif args.command == "issue-token":
            if os.environ.get("WALLET_AUTH_MODE") == "cognito":
                parser.error("use the configured Cognito client credentials in Cognito mode")
            result = issue_token(conn, args.principal or uuid4(), args.funding, can_reverse=args.accountant)
        elif args.command == "verify-reversal-case":
            case_id = verify_reversal_case(conn, args.transaction_id, args.evidence_type, args.evidence_reference)
            if case_id is None:
                parser.error("transfer not found or evidence reference already registered")
            result = {"case_id": str(case_id)}
        elif args.command == "release-reversal-reservation":
            if not Wallet.release_reversal_reservation(conn, args.reservation_id):
                parser.error("open reversal reservation not found")
        elif args.command == "revoke-token":
            if not conn.execute("DELETE FROM wallet_api_keys WHERE key_id = %s", (args.key_id,)).rowcount:
                parser.error("unknown credential ID")
        elif args.command == "prune-expired":
            result = {"pruned": conn.execute("SELECT prune_expired_idempotency_responses()").fetchone()[0]}
        elif args.command == "enable-idempotency-cutover":
            result = {"signed_only_since": enable_idempotency_cutover(conn).isoformat()}
        elif args.command == "retire-legacy-idempotency-keys":
            retired = retire_legacy_keys(conn)
            if retired is None:
                parser.error("activate the idempotency cutover before retiring legacy keys")
            result = {"retired": retired}
        elif args.command == "set-spending-limit":
            if not set_spending_limit(conn, args.account_id, args.daily_limit_paise):
                parser.error("active account not found")
        else:
            credentials = configured_credentials()
            approved = any(client.id == args.principal for client in credentials.clients.values()) if credentials else False
            if not conn.execute("""
                UPDATE accounts SET owner_id = %s WHERE account_id = %s AND owner_id IS NULL
                  AND (%s OR EXISTS (SELECT 1 FROM wallet_api_keys WHERE principal_id = %s))
            """, (args.principal, args.account_id, approved, args.principal)).rowcount:
                parser.error("account is already assigned or the account or principal does not exist")
    if result is not None:
        print(json.dumps(result))


if __name__ == "__main__":
    raise SystemExit(main())
