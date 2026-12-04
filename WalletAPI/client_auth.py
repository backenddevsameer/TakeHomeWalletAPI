import json
import os
from threading import Lock
from urllib.parse import urlsplit
from uuid import UUID

import jwt
from jwt.exceptions import InvalidTokenError, PyJWKClientError, PyJWKError

from .wallet import Principal, WalletError


class CognitoCredentials:
    def __init__(self, issuer, clients, resource="wallet-api", audience=None, jwks=None):
        address = urlsplit(issuer)
        if (address.scheme != "https" or not address.hostname or address.username or address.password
                or address.query or address.fragment or issuer.endswith("/")):
            raise ValueError("Configure an HTTPS Cognito issuer without a trailing slash.")
        self.issuer = issuer
        self.resource = resource
        self.audience = audience
        self.clients = {}
        for client_id, settings in clients.items():
            principal = UUID(settings["principal_id"])
            can_fund = settings["can_fund"]
            can_reverse = settings.get("can_reverse", False)
            if not client_id or principal.int == 0 or type(can_fund) is not bool or type(can_reverse) is not bool:
                raise ValueError("Invalid Cognito wallet client mapping.")
            self.clients[client_id] = Principal(principal, can_fund, can_reverse)
        if not self.clients:
            raise ValueError("Configure at least one wallet client.")
        self.jwks = jwks or jwt.PyJWKClient(f"{issuer}/.well-known/jwks.json", timeout=2, lifespan=300)
        self.lock = Lock()

    def authenticate(self, token):
        if len(token) > 8192:
            return None
        try:
            header = jwt.get_unverified_header(token)
            kid = header.get("kid")
            if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
                return None
            # Do not refresh the provider cache for every unrecognized key ID.
            with self.lock:
                keys = self.jwks.get_jwk_set().keys
            signing_key = next((key for key in keys if key.key_id == kid and key.public_key_use in (None, "sig")), None)
            if signing_key is None:
                return None
            claims = jwt.decode(
                token, signing_key.key, algorithms=["RS256"], issuer=self.issuer,
                audience=self.audience,
                options={"require": ["iss", "sub", "client_id", "exp", "iat", "token_use", "scope"],
                         "verify_aud": self.audience is not None},
            )
        except (PyJWKClientError, PyJWKError) as error:
            raise WalletError("identity_unavailable", "Credential verification is temporarily unavailable.", 503) from error
        except (InvalidTokenError, TypeError):
            return None

        client_id = claims["client_id"]
        if (not isinstance(client_id, str) or claims["token_use"] != "access"
                or claims["sub"] != client_id or type(claims["iat"]) is not int or type(claims["exp"]) is not int
                or not 0 < claims["exp"] - claims["iat"] <= 900 or not isinstance(claims["scope"], str)):
            return None
        if self.audience is None and "aud" in claims:
            return None
        principal = self.clients.get(client_id)
        scopes = claims["scope"].split()
        if principal is None or f"{self.resource}/use" not in scopes:
            return None
        return Principal(
            principal.id,
            principal.can_fund and f"{self.resource}/fund" in scopes,
            principal.can_reverse and f"{self.resource}/reverse" in scopes,
        )


def configured_credentials():
    mode = os.environ.get("WALLET_AUTH_MODE", "local")
    if mode == "local":
        return None
    if mode != "cognito":
        raise ValueError("WALLET_AUTH_MODE must be local or cognito.")
    return CognitoCredentials(
        os.environ["WALLET_OIDC_ISSUER"], json.loads(os.environ["WALLET_OIDC_CLIENTS"]),
        audience=os.environ.get("WALLET_OIDC_AUDIENCE") or None,
    )
