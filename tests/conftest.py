from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestServer

from bartimaeus.ha.catalog import Catalog, RawHAData, build_catalog
from bartimaeus.ha.client import HAClient
from tests.fake_ha import TOKEN, FakeHomeAssistant, entity_details

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def casa() -> dict[str, Any]:
    return json.loads((FIXTURES / "casa.json").read_text(encoding="utf-8"))


def raw_from(data: dict[str, Any], *, exposure: str = "assist") -> RawHAData:
    exposed = (
        {eid for eid, assistants in data["exposed"].items() if assistants.get("conversation")}
        if exposure == "assist"
        else None
    )
    return RawHAData(
        floors=data["floors"],
        areas=data["areas"],
        devices=data["devices"],
        entity_registry=data["entity_registry"],
        entity_details={
            e["entity_id"]: entity_details(data, e["entity_id"]) for e in data["entity_registry"]
        },
        states=data["states"],
        services=data["services"],
        exposed=exposed,
    )


@pytest.fixture
def catalog(casa: dict[str, Any]) -> Catalog:
    return build_catalog(raw_from(casa))


@pytest.fixture
async def fake_ha(casa: dict[str, Any]) -> AsyncIterator[FakeHomeAssistant]:
    fake = FakeHomeAssistant(casa)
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
