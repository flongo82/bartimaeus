"""Shared fixtures. The sample house is Italian, so most tests speak Italian."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from aiohttp.test_utils import TestServer

from bartimaeus.config import Exposure
from bartimaeus.ha.catalog import Catalog, RawHAData, build_catalog
from bartimaeus.ha.client import HAClient
from bartimaeus.ha.loader import raw_from_snapshot, sample_house
from tests.fake_ha import TOKEN, FakeHomeAssistant


@pytest.fixture
def house() -> dict[str, Any]:
    return sample_house()


def raw_from(data: dict[str, Any], *, exposure: Exposure = "assist") -> RawHAData:
    return raw_from_snapshot(data, exposure)


@pytest.fixture
def catalog(house: dict[str, Any]) -> Catalog:
    return build_catalog(raw_from(house))


@pytest.fixture
async def fake_ha(house: dict[str, Any]) -> AsyncIterator[FakeHomeAssistant]:
    fake = FakeHomeAssistant(house)
    server = TestServer(fake.app())
    await server.start_server()
    fake.base_url = str(server.make_url("")).rstrip("/")
    fake.url = str(server.make_url("/api/websocket"))
    yield fake
    await fake.disconnect_all()
    await server.close()


@pytest.fixture
async def client(fake_ha: FakeHomeAssistant) -> AsyncIterator[HAClient]:
    async with HAClient(fake_ha.url, TOKEN, command_timeout=2) as ha:
        yield ha
