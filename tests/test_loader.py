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
    # Details (aliases, device_class) requested only for the visible entities.
    [request] = fake_ha.commands("config/entity_registry/get_entries")
    assert set(request["entity_ids"]) == ASSIST_ENTITIES


async def test_assist_exposure_needs_an_admin(client: HAClient, fake_ha: FakeHomeAssistant) -> None:
    fake_ha.admin = False
    with pytest.raises(ExposureUnavailableError, match="BARTIMAEUS_EXPOSURE=all"):
        await load_catalog(client, "assist")

    catalog = await load_catalog(client, "all")
    assert "lock.porta_ingresso" in catalog.entities


class Changes:
    """Collects CatalogManager's notifications."""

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
    manager: CatalogManager, changes: Changes, fake_ha: FakeHomeAssistant, house: dict[str, Any]
) -> None:
    house["entity_registry"].append(
        {
            "entity_id": "light.bagno",
            "device_id": None,
            "area_id": "bagno",
            "disabled_by": None,
            "hidden_by": None,
            "entity_category": None,
        }
    )
    house["states"].append(
        {"entity_id": "light.bagno", "state": "off", "attributes": {"friendly_name": "Luce bagno"}}
    )
    house["exposed"]["light.bagno"] = {"conversation": True}
    loads_before = len(fake_ha.commands("get_states"))

    # A burst of events causes a single reload.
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
            "entity_id": "input_boolean.new",
            "old_state": None,
            "new_state": {"state": "off", "attributes": {}},
        },
    )
    await changes.next()
    assert len(fake_ha.commands("get_states")) == loads_before + 1


LIGHT = "light.cucina"


def light_state(state: str, last_updated: str | None = None) -> dict[str, Any]:
    times = {"last_changed": last_updated, "last_updated": last_updated} if last_updated else {}
    return {
        "entity_id": LIGHT,
        "state": state,
        "attributes": {"friendly_name": "Luce cucina"},
        **times,
    }


def light_turned(state: str, last_updated: str | None = None) -> dict[str, Any]:
    """The data of a state_changed event of the kitchen light."""
    old = "off" if state == "on" else "on"
    return {
        "entity_id": LIGHT,
        "old_state": light_state(old),
        "new_state": light_state(state, last_updated),
    }


def snapshot_light(house: dict[str, Any]) -> dict[str, Any]:
    return next(s for s in house["states"] if s["entity_id"] == LIGHT)


def send_after_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    client: HAClient,
    fake_ha: FakeHomeAssistant,
    *events: dict[str, Any],
) -> None:
    """At the next get_states, HA sends these state_changed events once the snapshot is taken.

    The client handles them before the loader gets the snapshot: a change
    that happens after the snapshot and before the new catalog is installed.
    """
    command = client.command
    pending = list(events)

    async def command_then_events(command_type: str, **payload: Any) -> Any:
        result = await command(command_type, **payload)
        if command_type == "get_states" and pending:
            for data in pending:
                await fake_ha.send_event("state_changed", data)
            pending.clear()
            # Its answer comes after the events: by then the client has handled them.
            await command("get_config")
        return result

    monkeypatch.setattr(client, "command", command_then_events)


async def test_manager_keeps_state_changes_during_the_first_load(
    monkeypatch: pytest.MonkeyPatch,
    client: HAClient,
    fake_ha: FakeHomeAssistant,
    house: dict[str, Any],
) -> None:
    assert snapshot_light(house)["state"] == "off"
    send_after_snapshot(monkeypatch, client, fake_ha, light_turned("on"))
    manager = CatalogManager(client, "assist")
    try:
        await manager.start()
        assert manager.catalog.entities[LIGHT].state == "on"
    finally:
        await manager.stop()


async def test_manager_keeps_state_changes_during_a_refresh(
    manager: CatalogManager,
    changes: Changes,
    monkeypatch: pytest.MonkeyPatch,
    client: HAClient,
    fake_ha: FakeHomeAssistant,
    house: dict[str, Any],
) -> None:
    assert manager.catalog.entities[LIGHT].state == "off"
    snapshot_light(house)["last_updated"] = "2026-12-08T10:00:00+00:00"
    send_after_snapshot(
        monkeypatch, client, fake_ha, light_turned("on", "2026-12-08T10:00:01+00:00")
    )

    await fake_ha.send_event("entity_registry_updated", {"action": "update", "entity_id": LIGHT})

    old, new = await changes.next()
    # The event reached the old catalog while the new one was loading...
    assert old.entities[LIGHT].state == "on"
    # ...and the new one has it too.
    assert new.entities[LIGHT].state == "on"
    assert manager.catalog is new


async def test_manager_ignores_events_older_than_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    client: HAClient,
    fake_ha: FakeHomeAssistant,
    house: dict[str, Any],
) -> None:
    snapshot_light(house).update(state="on", last_updated="2026-12-08T10:00:05+00:00")
    # A change from before the snapshot, delivered after it.
    send_after_snapshot(
        monkeypatch, client, fake_ha, light_turned("off", "2026-12-08T10:00:00+00:00")
    )
    manager = CatalogManager(client, "assist")
    try:
        await manager.start()
        assert manager.catalog.entities[LIGHT].state == "on"
    finally:
        await manager.stop()
