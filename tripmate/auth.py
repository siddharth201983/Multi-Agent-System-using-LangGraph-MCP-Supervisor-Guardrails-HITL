"""Who is calling? (authentication)

* ``cognito`` (deployed): the browser signs in with Amazon Cognito (OAuth 2.0
  authorization code + PKCE, see ui/auth.js) and sends the access token as
  ``Authorization: Bearer ...``. We verify it here: signature against the
  user pool's public keys (JWKS), issuer, expiry, ``token_use == "access"``
  and ``client_id``. The ``sub`` claim becomes the run owner.
  In Plan B, API Gateway's JWT authorizer does this check before the Lambda.
* ``dev`` (local only, refused when APP_ENV=prod): no sign-in. Every request
  is "local-dev", or the ``X-Dev-User`` header, so you can try two users
  locally and watch the ownership check work.

Authorization (may this user touch this run?) is in runs.py.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("tripmate.auth")

DEV_USER = "local-dev"
_DEV_USER_PATTERN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_\-]{0,63}")


class AuthError(Exception):
    """Missing, invalid or expired credentials (HTTP 401)."""


@dataclass(frozen=True)
class Principal:
    sub: str
    username: str = ""


class CognitoVerifier:
    """Verifies Cognito access tokens. The JWKS keys are cached for an hour."""

    def __init__(self, *, issuer: str, client_id: str, jwks_client: Any = None) -> None:
        self.issuer = issuer
        self.client_id = client_id
        if jwks_client is None:
            import jwt

            jwks_client = jwt.PyJWKClient(f"{issuer}/.well-known/jwks.json", cache_keys=True, lifespan=3600)
        self._jwks = jwks_client

    def verify(self, token: str) -> Principal:
        import jwt

        try:
            signing_key = self._jwks.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256"],
                issuer=self.issuer,
                options={"require": ["exp", "iat", "iss", "sub", "token_use", "client_id"], "verify_aud": False},
                leeway=30,
            )
        except Exception as exc:  # PyJWTError, key lookup errors, malformed input
            raise AuthError(f"invalid token: {type(exc).__name__}") from exc
        # Cognito access tokens carry client_id instead of aud, and an ID token
        # must not be accepted where an access token is expected.
        if claims.get("token_use") != "access":
            raise AuthError("not an access token")
        if claims.get("client_id") != self.client_id:
            raise AuthError("token was issued to another app client")
        return Principal(sub=str(claims["sub"]), username=str(claims.get("username", "")))


def bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise AuthError("missing Authorization header")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthError("expected a Bearer token")
    return token.strip()


def dev_principal(header_value: str | None) -> Principal:
    if header_value and _DEV_USER_PATTERN.fullmatch(header_value):
        return Principal(sub=f"dev-{header_value}", username=header_value)
    return Principal(sub=DEV_USER, username=DEV_USER)
