import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from bartimaeus.ha.catalog import Catalog, diff_catalogs
from bartimaeus.ha.client import HAClient
from bartimaeus.ha.loader import (
    REGISTRY_EVENTS,
    CatalogManager,
    ExposureUnavailableError,
    load_catalog,
)
from tests.fake_ha import FakeHomeAssistant
from tests.test_catalog import ASSIST_ENTITIES


async def test_load_catalog_with_assist_exposure(
    client: HAClient, fake_ha: FakeHomeAssistant
) -> None:
    catalog = await load_catalog(client, "assist")

    assert set(catalog.entities) == ASSIST_ENTITIES
    # Dettagli (alias, device_class) chiesti solo per le entità visibili.
    [request] = fake_ha.commands("config/entity_registry/get_entries")
    assert set(request["entity_ids"]) == ASSIST_ENTITIES


async def test_assist_exposure_needs_an_admin(client: HAClient, fake_ha: FakeHomeAssistant) -> None:
    fake_ha.admin = False
    with pytest.raises(ExposureUnavailableError, match="BARTIMAEUS_EXPOSURE=all"):
        await load_catalog(client, "assist")

    catalog = await load_catalog(client, "all")
    assert "lock.porta_ingresso" in catalog.entities


class Changes:
    """Raccoglie le notifiche di CatalogManager."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[tuple[Catalog, Catalog]] = asyncio.Queue()

    def __call__(self, old: Catalog, new: Catalog) -> None:
        self.queue.put_nowait((old, new))

    async def next(self) -> tuple[Catalog, Catalog]:
        return await asyncio.wait_for(self.queue.get(), 2)


@pytest.fixture
def changes() -> Changes:
    return Changes()


@pytest.fixture
async def manager(client: HAClient, changes: Changes) -> AsyncIterator[CatalogManager]:
    manager = CatalogManager(client, "assist", debounce=0.05, on_change=changes)
    await manager.start()
    yield manager
    await manager.stop()


async def test_manager_subscribes_before_loading(
    manager: CatalogManager, fake_ha: FakeHomeAssistant
) -> None:
    assert set(fake_ha.subscriptions.values()) == {*REGISTRY_EVENTS, "state_changed"}
    types = [m["type"] for m in fake_ha.received]
    assert types.index("get_states") > max(
        i for i, t in enumerate(types) if t == "subscribe_events"
    )
    assert set(manager.catalog.entities) == ASSIST_ENTITIES


async def test_manager_tracks_state_changes(
    manager: CatalogManager, fake_ha: FakeHomeAssistant
) -> None:
    await fake_ha.send_event(
        "state_changed",
        {
            "entity_id": "cover.tapparella_cucina",
            "old_state": {"state": "open"},
            "new_state": {"state": "closing", "attributes": {"friendly_name": "Tapparella cucina"}},
        },
    )
    async with asyncio.timeout(2):
        while manager.catalog.entities["cover.tapparella_cucina"].state != "closing":
            await asyncio.sleep(0.01)


async def test_manager_discovers_new_devices(
    manager: CatalogManager, changes: Changes, fake_ha: FakeHomeAssistant, casa: dict[str, Any]
) -> None:
    casa["entity_registry"].append(
        {
            "entity_id": "light.bagno",
            "device_id": None,
            "area_id": "bagno",
            "disabled_by": None,
            "hidden_by": None,
            "entity_category": None,
        }
    )
    casa["states"].append(
        {"entity_id": "light.bagno", "state": "off", "attributes": {"friendly_name": "Luce bagno"}}
    )
    casa["exposed"]["light.bagno"] = {"conversation": True}
    loads_before = len(fake_ha.commands("get_states"))

    # Una raffica di eventi produce un solo ricaricamento.
    for _ in range(3):
        await fake_ha.send_event(
            "entity_registry_updated", {"action": "create", "entity_id": "light.bagno"}
        )

    old, new = await changes.next()
    assert diff_catalogs(old, new).added == ("light.bagno",)
    assert manager.catalog.entities["light.bagno"].area_id == "bagno"
    assert len(fake_ha.commands("get_states")) == loads_before + 1


async def test_manager_reloads_for_new_entities_without_registry_entry(
    manager: CatalogManager, changes: Changes, fake_ha: FakeHomeAssistant
) -> None:
    loads_before = len(fake_ha.commands("get_states"))
    await fake_ha.send_event(
        "state_changed",
        {
            "entity_id": "input_boolean.nuovo",
            "old_state": None,
            "new_state": {"state": "off", "attributes": {}},
        },
    )
    await changes.next()
    assert len(fake_ha.commands("get_states")) == loads_before + 1
