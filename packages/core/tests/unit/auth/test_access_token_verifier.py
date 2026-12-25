"""The JWKS verifier in access token mode: only a token issued for this one server passes."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwt
from jose.backends.cryptography_backend import CryptographyRSAKey
from persona.auth import make_jwks_verifier
from persona.errors import AuthenticationError, SigningKeysUnavailableError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from persona.auth import AuthenticatedUser

_SERVER = "https://api.example.test/mcp"
_ISSUER = "https://clerk.example.test"
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PEM = _KEY.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
).decode()


async def _fetch() -> dict[str, Any]:
    key = CryptographyRSAKey(_KEY.public_key(), algorithm="RS256").to_dict()
    return {"keys": [{**key, "kid": "k"}]}


def _verifier(issuer: str | None = _ISSUER) -> Callable[[str], Awaitable[AuthenticatedUser]]:
    return make_jwks_verifier(
        jwks_url="https://clerk.example.test/.well-known/jwks.json",
        audience=_SERVER,
        algorithms=["RS256"],
        fetch_jwks=_fetch,
        access_token_issuer=issuer,
    )


def _token(*, typ: str = "at+jwt", drop: str = "", **changes: Any) -> str:  # noqa: ANN401
    claims: dict[str, Any] = {
        "sub": "u1",
        "iss": _ISSUER,
        "aud": _SERVER,
        "exp": int(time.time()) + 60,
        **changes,
    }
    claims.pop(drop, None)
    return jwt.encode(claims, _PEM, algorithm="RS256", headers={"kid": "k", "typ": typ})


@pytest.mark.parametrize("aud", [_SERVER, [_SERVER]])
def test_a_token_for_this_server_passes(aud: object) -> None:
    assert asyncio.run(_verifier()(_token(aud=aud))).id == "u1"


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(_token(typ="JWT"), id="a session token"),
        pytest.param(_token(drop="aud"), id="no audience"),
        pytest.param(_token(aud="https://api.example.test"), id="another audience"),
        pytest.param(_token(aud=_SERVER + "/"), id="almost this address"),
        pytest.param(_token(aud=[_SERVER, "https://other.test"]), id="also for another server"),
        pytest.param(_token(iss=_ISSUER + "/"), id="another issuer"),
        pytest.param(_token(drop="iss"), id="no issuer"),
        pytest.param(_token(exp=int(time.time()) - 60), id="expired"),
        pytest.param(_token(drop="exp"), id="no expiry"),
        pytest.param(_token(drop="sub"), id="no user"),
        pytest.param(_token()[:-8] + "AAAAAAAA", id="a broken signature"),
    ],
)
def test_anything_else_is_refused(token: str) -> None:
    with pytest.raises(AuthenticationError):
        asyncio.run(_verifier()(token))


def test_the_ordinary_jwks_verifier_refuses_an_access_token() -> None:
    verify = _verifier(issuer=None)
    with pytest.raises(AuthenticationError, match="token type not allowed"):
        asyncio.run(verify(_token()))
    with pytest.raises(AuthenticationError, match="token type not allowed"):
        asyncio.run(verify(_token(drop="aud")))
    assert asyncio.run(verify(_token(typ="JWT"))).id == "u1"


def test_keys_that_cannot_be_fetched_are_told_apart_from_a_bad_token() -> None:
    async def down() -> dict[str, Any]:
        raise OSError("down")

    verify = make_jwks_verifier(
        jwks_url="x", audience=_SERVER, algorithms=["RS256"], fetch_jwks=down
    )
    with pytest.raises(SigningKeysUnavailableError, match="failed to fetch JWKS"):
        asyncio.run(verify(_token(typ="JWT")))
    assert issubclass(SigningKeysUnavailableError, AuthenticationError)


def test_an_access_token_verifier_needs_an_audience() -> None:
    with pytest.raises(ValueError, match="issuer and an audience"):
        make_jwks_verifier(
            jwks_url="x",
            audience=None,
            algorithms=["RS256"],
            fetch_jwks=_fetch,
            access_token_issuer=_ISSUER,
        )
