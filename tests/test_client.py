import asyncio
import socket
from typing import Any

import pytest

from bartimaeus.ha.client import (
    HAAuthError,
    HAClient,
    HACommandError,
    HAConnectionError,
    HAError,
)
from tests.fake_ha import TOKEN, FakeHomeAssistant


async def wait_for_command(fake: FakeHomeAssistant, command_type: str) -> None:
    async with asyncio.timeout(2):
        while not fake.commands(command_type):
            await asyncio.sleep(0.01)


async def test_connects_and_reports_version(client: HAClient) -> None:
    assert client.connected
    assert client.ha_version == "2026.11.0"


async def test_command_returns_result(client: HAClient, house: dict[str, Any]) -> None:
    assert await client.command("config/floor_registry/list") == house["floors"]


async def test_invalid_token_raises_auth_error(fake_ha: FakeHomeAssistant) -> None:
    ha = HAClient(fake_ha.url, "wrong-token")
    with pytest.raises(HAAuthError):
        await ha.connect()
    assert not ha.connected


async def test_unreachable_server_raises_connection_error() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    ha = HAClient(f"ws://127.0.0.1:{port}/api/websocket", TOKEN)
    with pytest.raises(HAConnectionError):
        await ha.connect()


async def test_command_error_carries_code(client: HAClient) -> None:
    with pytest.raises(HACommandError) as excinfo:
        await client.command("nonexistent/command")
    assert excinfo.value.code == "unknown_command"


async def test_command_timeout(fake_ha: FakeHomeAssistant) -> None:
    fake_ha.silent_commands.add("get_states")
    async with HAClient(fake_ha.url, TOKEN, command_timeout=0.2) as ha:
        with pytest.raises(HAError) as excinfo:
            await ha.command("get_states")
    assert not isinstance(excinfo.value, HACommandError)


async def test_events_reach_the_subscriber(client: HAClient, fake_ha: FakeHomeAssistant) -> None:
    received: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    await client.subscribe_events("state_changed", received.put_nowait)

    await fake_ha.send_event("state_changed", {"entity_id": "light.cucina"})

    event = await asyncio.wait_for(received.get(), 2)
    assert event["data"] == {"entity_id": "light.cucina"}


async def test_unsubscribe_stops_events(client: HAClient, fake_ha: FakeHomeAssistant) -> None:
    received: list[dict[str, Any]] = []
    subscription = await client.subscribe_events("state_changed", received.append)
    await client.unsubscribe(subscription)

    await fake_ha.send_event("state_changed", {"entity_id": "light.cucina"})
    await client.command("get_states")  # lets one round of messages go through

    assert received == []
    assert fake_ha.subscriptions == {}


async def test_disconnect_fails_pending_commands(fake_ha: FakeHomeAssistant) -> None:
    fake_ha.silent_commands.add("get_states")
    async with HAClient(fake_ha.url, TOKEN) as ha:
        pending = asyncio.create_task(ha.command("get_states"))
        await wait_for_command(fake_ha, "get_states")

        await fake_ha.disconnect_all()

        with pytest.raises(HAConnectionError):
            await pending
        await asyncio.wait_for(ha.wait_closed(), 2)
        assert not ha.connected


async def test_reconnect_after_the_connection_closed(fake_ha: FakeHomeAssistant) -> None:
    async with HAClient(fake_ha.url, TOKEN, command_timeout=2) as ha:
        await ha.subscribe_events("state_changed", lambda event: None)
        await fake_ha.disconnect_all()
        await asyncio.wait_for(ha.wait_closed(), 2)

        await ha.reconnect()

        assert ha.connected
        assert isinstance(await ha.command("get_states"), list)
        # The old connection's subscriptions are gone: whoever needs them subscribes again.
        assert ha._subscriptions == {}
