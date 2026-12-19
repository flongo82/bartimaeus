"""Signing in to Home Assistant: "Sign in with Home Assistant".

Home Assistant's own login, the one its official app uses (OAuth 2 with
IndieAuth client IDs): Bartimaeus sends the user to Home Assistant's login
page, the user signs in there with their own name and password, and Home
Assistant sends the browser back with a code. Bartimaeus exchanges the code
for a refresh token, which it keeps; nobody copies a token by hand.

A refresh token lasts as long as it is used. The access tokens it gives last
half an hour: `RefreshToken` renews them by itself, just before they expire.

The client ID is an address: Home Assistant accepts a local one (like
http://127.0.0.1:8766/) and sends the code back only to an address on the
same host and port.

https://developers.home-assistant.io/docs/auth_api
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit

import aiohttp

from bartimaeus.ha.client import HAAuthError, HAConnectionError, HAError, TokenSource

AUTHORIZE_PATH = "/auth/authorize"
TOKEN_PATH = "/auth/token"
# An access token closer than this to its end is renewed before use.
RENEW_MARGIN = 60.0
TIMEOUT = aiohttp.ClientTimeout(total=20)

__all__ = ["RefreshToken", "StaticToken", "TokenSource", "Tokens", "authorize_url"]


@dataclass(frozen=True)
class StaticToken:
    """A long-lived access token, created by hand in Home Assistant (developers)."""

    token: str

    async def access_token(self) -> str:
        return self.token


@dataclass(frozen=True)
class Tokens:
    """What Home Assistant gives for the code of a sign-in."""

    access_token: str
    refresh_token: str
    expires_in: float


def authorize_url(ha_url: str, client_id: str, redirect_uri: str, state: str) -> str:
    """Home Assistant's login page, which sends the code back to `redirect_uri`."""
    query = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
        }
    )
    return f"{ha_url.rstrip('/')}{AUTHORIZE_PATH}?{query}"


def same_origin(client_id: str, redirect_uri: str) -> bool:
    """Home Assistant sends the code only to an address on the client ID's host and port."""
    a, b = urlsplit(client_id), urlsplit(redirect_uri)
    return (a.scheme, a.netloc) == (b.scheme, b.netloc)


async def exchange_code(ha_url: str, client_id: str, code: str) -> Tokens:
    """The tokens for the code Home Assistant sent back after the sign-in."""
    data = await _token_request(
        ha_url, {"grant_type": "authorization_code", "code": code, "client_id": client_id}
    )
    try:
        return Tokens(
            access_token=str(data["access_token"]),
            refresh_token=str(data["refresh_token"]),
            expires_in=float(data.get("expires_in", 1800)),
        )
    except (KeyError, TypeError, ValueError) as err:
        raise HAError(f"Unexpected answer from Home Assistant's sign-in: {err}") from err


class RefreshToken:
    """Access tokens from a refresh token, renewed by themselves before they expire."""

    def __init__(
        self,
        ha_url: str,
        client_id: str,
        refresh_token: str,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ha_url = ha_url
        self.client_id = client_id
        self.refresh_token = refresh_token
        self._clock = clock
        self._token: str | None = None
        self._expires = 0.0
        self._lock = asyncio.Lock()

    def remember(self, access_token: str, expires_in: float) -> None:
        """Use an access token just received (for example with the refresh token)."""
        self._token = access_token
        self._expires = self._clock() + expires_in

    async def access_token(self) -> str:
        async with self._lock:
            if self._token is None or self._clock() > self._expires - RENEW_MARGIN:
                data = await _token_request(
                    self.ha_url,
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": self.refresh_token,
                        "client_id": self.client_id,
                    },
                )
                try:
                    self.remember(str(data["access_token"]), float(data.get("expires_in", 1800)))
                except (KeyError, TypeError, ValueError) as err:
                    raise HAError(f"Unexpected answer from Home Assistant: {err}") from err
            assert self._token is not None
            return self._token


async def _token_request(ha_url: str, form: dict[str, str]) -> dict[str, Any]:
    url = f"{ha_url.rstrip('/')}{TOKEN_PATH}"
    try:
        async with (
            aiohttp.ClientSession(timeout=TIMEOUT) as session,
            session.post(url, data=form) as response,
        ):
            try:
                data = await response.json(content_type=None)
            except ValueError:
                data = None
            if response.status in (400, 401, 403):
                detail = data.get("error_description") or data.get("error") if data else None
                # The sign-in was revoked in Home Assistant, or the user disabled.
                raise HAAuthError(
                    f"Home Assistant no longer accepts Bartimaeus's sign-in "
                    f"({detail or response.status}): sign in again with `bartimaeus setup`"
                )
            if response.status != 200 or not isinstance(data, dict):
                raise HAError(f"Home Assistant's sign-in answered {response.status}")
            return data
    except (aiohttp.ClientError, TimeoutError) as err:
        raise HAConnectionError(f"Cannot reach Home Assistant at {ha_url}: {err}") from err
