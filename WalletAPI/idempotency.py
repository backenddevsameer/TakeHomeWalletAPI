import base64
import hmac
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from secrets import token_urlsafe
from uuid import UUID


REPLAY_SECONDS = 30 * 24 * 60 * 60
KEY_ID_PATTERN = r"[A-Za-z0-9_-]{1,16}"
VERSIONED_PREFIX = re.compile(r"^wk[0-9]+\.")
KEY_PATTERN = re.compile(
    rf"wk1\.({KEY_ID_PATTERN})\.([1-9][0-9]{{0,10}})\.([A-Za-z0-9_-]{{22}})\.([A-Za-z0-9_-]{{43}})"
)


class IdempotencySigner:
    def __init__(self, active_key_id: str, keys: dict[str, bytes]):
        self.active_key_id = active_key_id
        self.keys = keys

    @staticmethod
    def _signature(secret: bytes, payload: str, principal_id: UUID, operation: str) -> str:
        message = f"{payload}:{principal_id.hex}:{operation}".encode("ascii")
        return base64.urlsafe_b64encode(hmac.digest(secret, message, "sha256")).decode("ascii").rstrip("=")

    def issue(self, principal_id: UUID, operation: str, db_epoch: int) -> tuple[str, datetime]:
        expires = db_epoch + REPLAY_SECONDS
        payload = f"wk1.{self.active_key_id}.{expires}.{token_urlsafe(16)}"
        signature = self._signature(self.keys[self.active_key_id], payload, principal_id, operation)
        return f"{payload}.{signature}", datetime.fromtimestamp(expires, timezone.utc)

    def verify(self, key: str, principal_id: UUID, operation: str) -> datetime | None:
        match = KEY_PATTERN.fullmatch(key)
        if match is None:
            return None
        key_id, expires, _, signature = match.groups()
        secret = self.keys.get(key_id)
        if secret is None or not hmac.compare_digest(
            signature, self._signature(secret, key.rsplit(".", 1)[0], principal_id, operation)
        ):
            return None
        return datetime.fromtimestamp(int(expires), timezone.utc)


def configured_signer() -> IdempotencySigner | None:
    raw = os.environ.get("WALLET_IDEMPOTENCY_SIGNING_KEYS")
    key_file = os.environ.get("WALLET_IDEMPOTENCY_SIGNING_KEYS_FILE")
    if raw is None and key_file is None:
        return None
    if raw is not None and key_file is not None:
        raise ValueError("Set only one idempotency signing key source.")
    try:
        config = json.loads(raw if raw is not None else Path(key_file).read_text(encoding="utf-8"))
        active = config["active_key_id"]
        keys = config["keys"]
        if not isinstance(active, str) or not isinstance(keys, dict) or active not in keys or not all(
            re.fullmatch(KEY_ID_PATTERN, key_id) and isinstance(secret, str)
            and re.fullmatch(r"[0-9a-fA-F]{64}", secret)
            for key_id, secret in keys.items()
        ):
            raise ValueError
        return IdempotencySigner(active, {key_id: bytes.fromhex(secret) for key_id, secret in keys.items()})
    except (OSError, ValueError, TypeError, KeyError):
        raise ValueError("Invalid idempotency signing key configuration.") from None
