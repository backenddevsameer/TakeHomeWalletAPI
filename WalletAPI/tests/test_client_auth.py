import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.exceptions import PyJWKClientConnectionError

from WalletAPI.client_auth import CognitoCredentials
from WalletAPI.wallet import WalletError


class CognitoCredentialsTest(unittest.TestCase):
    issuer = "https://issuer.example.invalid/test-pool"
    owner = "00000000-0000-4000-8000-000000000001"
    funder = "00000000-0000-4000-8000-000000000002"

    @classmethod
    def setUpClass(cls):
        cls.signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        self.jwks = Mock()
        self.jwks.get_jwk_set.return_value = SimpleNamespace(keys=[SimpleNamespace(
            key_id="test-key", public_key_use="sig", key=self.signing_key.public_key(),
        )])
        self.credentials = CognitoCredentials(self.issuer, {
            "test-client": {"principal_id": self.owner, "can_fund": False},
            "test-funder": {"principal_id": self.funder, "can_fund": True},
            "test-accountant": {"principal_id": self.owner, "can_fund": False, "can_reverse": True},
        }, jwks=self.jwks)
        now = int(time.time())
        self.claims = {"iss": self.issuer, "sub": "test-client", "client_id": "test-client",
                       "token_use": "access", "scope": "wallet-api/use", "iat": now - 1, "exp": now + 899}

    def sign(self, claims=None, key=None, kid="test-key"):
        return jwt.encode(claims or self.claims, key or self.signing_key, algorithm="RS256", headers={"kid": kid})

    def test_valid_credential_is_mapped_to_known_principal(self):
        principal = self.credentials.authenticate(self.sign())
        self.assertEqual(str(principal.id), self.owner)
        self.assertFalse(principal.can_fund)

    def test_funding_requires_both_the_approved_client_and_scope(self):
        scope = "wallet-api/use wallet-api/fund"
        self.assertFalse(self.credentials.authenticate(self.sign({**self.claims, "scope": scope})).can_fund)
        funder = {**self.claims, "sub": "test-funder", "client_id": "test-funder"}
        self.assertFalse(self.credentials.authenticate(self.sign(funder)).can_fund)
        self.assertTrue(self.credentials.authenticate(self.sign({**funder, "scope": scope})).can_fund)

    def test_reversals_require_both_the_accountant_mapping_and_scope(self):
        scope = "wallet-api/use wallet-api/reverse"
        self.assertFalse(self.credentials.authenticate(self.sign({**self.claims, "scope": scope})).can_reverse)
        accountant = {**self.claims, "sub": "test-accountant", "client_id": "test-accountant"}
        self.assertFalse(self.credentials.authenticate(self.sign(accountant)).can_reverse)
        self.assertTrue(self.credentials.authenticate(self.sign({**accountant, "scope": scope})).can_reverse)

    def test_rejects_expired_overlong_and_wrong_claims(self):
        now = int(time.time())
        for bad in (
            {"iat": now - 30, "exp": now - 1}, {"exp": now + 3600}, {"iat": now + 60, "exp": now + 61},
            {"iss": "https://other.example.invalid"}, {"token_use": "id"}, {"sub": "different-subject"},
            {"client_id": "unknown", "sub": "unknown"}, {"scope": "different-api/use"}, {"aud": "different-api"},
        ):
            with self.subTest(fields=list(bad)):
                self.assertIsNone(self.credentials.authenticate(self.sign({**self.claims, **bad})))
        self.assertIsNone(self.credentials.authenticate(self.sign({k: v for k, v in self.claims.items() if k != "exp"})))

    def test_rejects_wrong_signature_unknown_key_and_local_token(self):
        self.assertIsNone(self.credentials.authenticate(self.sign(key=self.other_key)))
        self.assertIsNone(self.credentials.authenticate(self.sign(kid="different-key")))
        self.assertIsNone(self.credentials.authenticate("x" * 43))

    def test_jwks_outage_is_a_service_error(self):
        self.jwks.get_jwk_set.side_effect = PyJWKClientConnectionError("Synthetic provider outage")
        with self.assertRaises(WalletError) as result:
            self.credentials.authenticate(self.sign())
        self.assertEqual((result.exception.status, result.exception.code), (503, "identity_unavailable"))
