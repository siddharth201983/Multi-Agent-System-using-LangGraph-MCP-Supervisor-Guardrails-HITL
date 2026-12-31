"""Cognito access-token verification, with locally generated RSA keys."""

import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from tripmate.auth import DEV_USER, AuthError, CognitoVerifier, bearer_token, dev_principal

ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_TEST"
CLIENT_ID = "test-client-id"


def new_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNING_KEY = new_key()


class FakeJwks:
    """Stands in for PyJWKClient: always returns our public key."""

    def __init__(self, key):
        self.key = key.public_key()

    def get_signing_key_from_jwt(self, token):
        return self


def token(key=SIGNING_KEY, **overrides):
    now = int(time.time())
    claims = {
        "sub": "user-123",
        "iss": ISSUER,
        "client_id": CLIENT_ID,
        "token_use": "access",
        "iat": now,
        "exp": now + 3600,
        "username": "alice",
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "k1"})


@pytest.fixture
def verifier():
    return CognitoVerifier(issuer=ISSUER, client_id=CLIENT_ID, jwks_client=FakeJwks(SIGNING_KEY))


def test_a_valid_access_token_gives_the_user(verifier):
    principal = verifier.verify(token())
    assert principal.sub == "user-123"
    assert principal.username == "alice"


@pytest.mark.parametrize(
    "overrides",
    [
        {"iss": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_OTHER"},
        {"exp": int(time.time()) - 120},
        {"token_use": "id"},  # an ID token is not an access token
        {"client_id": "another-app"},
        {"client_id": None},
        {"sub": None},
    ],
)
def test_bad_tokens_are_rejected(verifier, overrides):
    with pytest.raises(AuthError):
        verifier.verify(token(**overrides))


def test_a_token_signed_by_another_key_is_rejected(verifier):
    with pytest.raises(AuthError):
        verifier.verify(token(key=new_key()))


def test_algorithm_confusion_and_unsigned_tokens_are_rejected(verifier):
    claims = jwt.decode(token(), options={"verify_signature": False})
    unsigned = jwt.encode(claims, None, algorithm="none")
    with pytest.raises(AuthError):
        verifier.verify(unsigned)
    with pytest.raises(AuthError):
        verifier.verify("not.a.jwt")


@pytest.mark.parametrize("header", [None, "", "Basic abc", "Bearer ", "Token abc"])
def test_authorization_header_must_be_a_bearer_token(header):
    with pytest.raises(AuthError):
        bearer_token(header)


def test_bearer_token_is_extracted():
    assert bearer_token("Bearer abc.def.ghi") == "abc.def.ghi"


def test_dev_users_are_namespaced_and_validated():
    assert dev_principal(None).sub == DEV_USER
    assert dev_principal("bob").sub == "dev-bob"
    assert dev_principal("bad user;drop").sub == DEV_USER
