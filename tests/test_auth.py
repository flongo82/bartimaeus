"""Signing in to Home Assistant: the code, the refresh token, the renewed access tokens."""

from urllib.parse import parse_qs, urlsplit

import pytest

from bartimaeus.ha.auth import (
    RefreshToken,
    StaticToken,
    authorize_url,
    exchange_code,
    same_origin,
)
from bartimaeus.ha.client import HAAuthError, HAClient, HAConnectionError
from tests.fake_ha import TOKEN, FakeHomeAssistant

CLIENT_ID = "http://127.0.0.1:8766/"
REDIRECT = "http://127.0.0.1:8766/auth/callback"


def test_the_login_page_says_who_asks_and_where_to_come_back() -> None:
    url = authorize_url("http://ha.local:8123/", CLIENT_ID, REDIRECT, "xyz")
    parts = urlsplit(url)
    assert (parts.netloc, parts.path) == ("ha.local:8123", "/auth/authorize")
    assert parse_qs(parts.query) == {
        "response_type": ["code"],
        "client_id": [CLIENT_ID],
        "redirect_uri": [REDIRECT],
        "state": ["xyz"],
    }


def test_the_code_comes_back_only_to_the_same_host_and_port() -> None:
    assert same_origin(CLIENT_ID, REDIRECT)
    assert not same_origin(CLIENT_ID, "http://127.0.0.1:9999/auth/callback")
    assert not same_origin(CLIENT_ID, "https://127.0.0.1:8766/auth/callback")


async def test_a_code_becomes_a_refresh_token(fake_ha: FakeHomeAssistant) -> None:
    fake_ha.auth_codes["code-1"] = CLIENT_ID
    tokens = await exchange_code(fake_ha.base_url, CLIENT_ID, "code-1")
    assert tokens.access_token == TOKEN
    assert fake_ha.refresh_tokens[tokens.refresh_token] == CLIENT_ID
    # A code is good once.
    with pytest.raises(HAAuthError, match="Invalid code"):
        await exchange_code(fake_ha.base_url, CLIENT_ID, "code-1")


async def test_the_refresh_token_gives_access_tokens(fake_ha: FakeHomeAssistant) -> None:
    fake_ha.refresh_tokens["r1"] = CLIENT_ID
    now = [0.0]
    source = RefreshToken(fake_ha.base_url, CLIENT_ID, "r1", clock=lambda: now[0])
    async with HAClient(fake_ha.url, source, command_timeout=2) as client:
        assert client.connected
    assert await source.access_token() == TOKEN
    # Still valid: no new request.
    assert len(fake_ha.token_requests) == 1
    # A minute before it expires, it is renewed.
    now[0] = 1800 - 59
    await source.access_token()
    assert len(fake_ha.token_requests) == 2
    assert fake_ha.token_requests[-1] == {
        "grant_type": "refresh_token",
        "refresh_token": "r1",
        "client_id": CLIENT_ID,
    }


async def test_a_revoked_sign_in_says_to_sign_in_again(fake_ha: FakeHomeAssistant) -> None:
    source = RefreshToken(fake_ha.base_url, CLIENT_ID, "revoked")
    with pytest.raises(HAAuthError, match="bartimaeus setup"):
        await source.access_token()
    with pytest.raises(HAAuthError):
        await HAClient(fake_ha.url, source).connect()


async def test_home_assistant_unreachable() -> None:
    source = RefreshToken("http://127.0.0.1:9", CLIENT_ID, "r1")
    with pytest.raises(HAConnectionError):
        await source.access_token()


async def test_a_static_token_is_itself() -> None:
    assert await StaticToken("abc").access_token() == "abc"
