"""Checks Cognito access tokens, as Node's aws-jwt-verify does (config/cognito.js).

A token is accepted only when all of these hold: one of the pool's keys
signed it (RS256), the pool issued it (`iss`), it is an access token
(`token_use`), it was issued to the app's client (`client_id`), and it hasn't
expired. ID tokens, and tokens for another client of the pool, are refused.
"""

import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx2
import jwt

KEYS_FETCHED_AT_MOST_EVERY = 10.0
"""Seconds. A token naming a key not seen yet makes the pool's keys be
fetched again, but no more often than this (aws-jwt-verify's wait in Node),
so a run of forged key ids can't make the server hammer Cognito."""


class KeysUnavailable(Exception):
    """The pool's keys couldn't be fetched. The server's problem, not the
    token's, so it surfaces as a 500, never as a 401 that would sign someone
    out (as in Node's middleware/auth.js)."""


@dataclass(frozen=True)
class AccessToken:
    sub: str
    """Who the person is to Cognito, in every token."""
    username: str
    """What Cognito's admin calls take."""
    auth_time: datetime
    """When the person signed in. A token refreshed from that sign-in keeps it."""


class AccessTokens:
    """The pool's public keys sit behind a caching Proxy (GoF): they're fetched
    on the first token and kept, and fetched again only for a key id not seen
    yet (Cognito rotates its keys rarely)."""

    def __init__(self, *, pool_id: str, client_id: str, http: httpx2.AsyncClient) -> None:
        region = pool_id.split("_")[0]
        self.issuer = f"https://cognito-idp.{region}.amazonaws.com/{pool_id}"
        self._client_id = client_id
        self._http = http
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched_at = -math.inf

    async def verify(self, token: str) -> AccessToken | None:
        """The token's sign-in, or None when it isn't one this server accepts."""
        try:
            kid = jwt.get_unverified_header(token).get("kid")
        except jwt.InvalidTokenError:
            return None
        if not isinstance(kid, str):
            return None
        key = await self._key(kid)
        if key is None:
            return None
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key=key.key,
                algorithms=["RS256"],
                issuer=self.issuer,
                options={"require": ["exp", "iss", "sub", "token_use", "client_id", "username", "auth_time"]},
            )
        except jwt.InvalidTokenError:
            return None
        is_access = claims["token_use"] == "access"  # noqa: S105 - a kind of token, not a password
        if not is_access or claims["client_id"] != self._client_id:
            return None
        return AccessToken(
            sub=str(claims["sub"]),
            username=str(claims["username"]),
            auth_time=datetime.fromtimestamp(int(claims["auth_time"]), UTC),
        )

    async def _key(self, kid: str) -> jwt.PyJWK | None:
        if kid not in self._keys and time.monotonic() - self._fetched_at >= KEYS_FETCHED_AT_MOST_EVERY:
            await self._fetch_keys()
        return self._keys.get(kid)

    async def _fetch_keys(self) -> None:
        try:
            answer = await self._http.get(f"{self.issuer}/.well-known/jwks.json")
            answer.raise_for_status()
            keys = jwt.PyJWKSet.from_dict(answer.json()).keys
        except (httpx2.HTTPError, ValueError, jwt.PyJWKSetError) as error:
            raise KeysUnavailable(f"Could not fetch the pool's keys from {self.issuer}") from error
        self._keys = {key.key_id: key for key in keys if key.key_id}
        self._fetched_at = time.monotonic()
