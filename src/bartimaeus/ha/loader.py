"""Loading the catalog from Home Assistant and keeping it up to date in real time."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Mapping
from importlib.resources import files
from typing import Any

from bartimaeus.config import Exposure
from bartimaeus.ha.catalog import Catalog, RawHAData, build_catalog
from bartimaeus.ha.client import HAClient, HACommandError, HAError

_LOGGER = logging.getLogger(__name__)

# Events that change the structure of the house: all of them allowed even
# to a non-admin HA user.
REGISTRY_EVENTS = (
    "floor_registry_updated",
    "area_registry_updated",
    "device_registry_updated",
    "entity_registry_updated",
    "service_registered",
    "service_removed",
)

# Name of the "Assist" assistant in HA's list of exposed entities.
ASSIST = "conversation"


class ExposureUnavailableError(HAError):
    """The list of entities exposed to Assist cannot be read with this token."""


async def load_catalog(client: HAClient, exposure: Exposure) -> Catalog:
    """Download everything needed from HA and build the catalog."""
    floors, areas, devices, registry, states, services = await asyncio.gather(
        client.command("config/floor_registry/list"),
        client.command("config/area_registry/list"),
        client.command("config/device_registry/list"),
        client.command("config/entity_registry/list"),
        client.command("get_states"),
        client.command("get_services"),
    )
    exposed = await _fetch_exposed(client) if exposure == "assist" else None
    wanted = [e["entity_id"] for e in registry if exposed is None or e["entity_id"] in exposed]
    details = (
        await client.command("config/entity_registry/get_entries", entity_ids=wanted)
        if wanted
        else {}
    )
    return build_catalog(
        RawHAData(
            floors=floors,
            areas=areas,
            devices=devices,
            entity_registry=registry,
            entity_details=details,
            states=states,
            services=services,
            exposed=exposed,
        )
    )


def sample_house() -> dict[str, Any]:
    """The sample house: an HA snapshot with typical floors, rooms and devices.

    Its names are Italian, and its "language" key says so.
    """
    text = files("bartimaeus").joinpath("data/sample_house.json").read_text(encoding="utf-8")
    return json.loads(text)


async def ha_language(client: HAClient) -> str | None:
    """The language set in Home Assistant (e.g. "it", "en-GB"); None if it does not say."""
    config = await client.command("get_config")
    language = config.get("language") if isinstance(config, Mapping) else None
    return language if isinstance(language, str) and language.strip() else None


def raw_from_snapshot(data: Mapping[str, Any], exposure: Exposure) -> RawHAData:
    """Raw data from a saved snapshot, with the same keys as HA's answers.

    Keys: floors, areas, devices, entity_registry, entity_details (aliases and
    device_class by entity_id), states, services, exposed (like
    homeassistant/expose_entity/list).
    """
    details = data.get("entity_details", {})
    return RawHAData(
        floors=data["floors"],
        areas=data["areas"],
        devices=data["devices"],
        entity_registry=data["entity_registry"],
        entity_details={
            e["entity_id"]: {**e, **details.get(e["entity_id"], {})}
            for e in data["entity_registry"]
        },
        states=data["states"],
        services=data["services"],
        exposed=(
            {eid for eid, assistants in data["exposed"].items() if assistants.get(ASSIST)}
            if exposure == "assist"
            else None
        ),
    )


def catalog_from_snapshot(data: Mapping[str, Any], exposure: Exposure) -> Catalog:
    return build_catalog(raw_from_snapshot(data, exposure))


async def _fetch_exposed(client: HAClient) -> set[str]:
    try:
        result = await client.command("homeassistant/expose_entity/list")
    except HACommandError as err:
        if err.code == "unauthorized":
            raise ExposureUnavailableError(
                "Knowing which entities are exposed to Assist takes a Home Assistant "
                "administrator. Use an administrator's token or set "
                "BARTIMAEUS_EXPOSURE=all."
            ) from err
        raise
    return {
        entity_id
        for entity_id, assistants in result["exposed_entities"].items()
        if assistants.get(ASSIST)
    }


class CatalogManager:
    """Keeps the catalog in step with Home Assistant.

    Changes to the registries (new devices, areas, aliases, services) cause
    a full rebuild; events that come close together are grouped. State
    changes update only the entity concerned.
    """

    def __init__(
        self,
        client: HAClient,
        exposure: Exposure,
        *,
        debounce: float = 2.0,
        on_change: Callable[[Catalog, Catalog], None] | None = None,
    ) -> None:
        self._client = client
        self._exposure = exposure
        self._debounce = debounce
        self._on_change = on_change
        self._catalog: Catalog | None = None
        self._refresh_task: asyncio.Task[None] | None = None

    @property
    def catalog(self) -> Catalog:
        if self._catalog is None:
            raise RuntimeError("Catalog not loaded yet: call start()")
        return self._catalog

    async def start(self) -> None:
        # Subscriptions first, then the load: no change gets lost.
        for event_type in REGISTRY_EVENTS:
            await self._client.subscribe_events(event_type, self._on_registry_event)
        await self._client.subscribe_events("state_changed", self._on_state_changed)
        self._catalog = await load_catalog(self._client, self._exposure)

    async def stop(self) -> None:
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            await asyncio.gather(self._refresh_task, return_exceptions=True)

    async def refresh(self) -> None:
        new = await load_catalog(self._client, self._exposure)
        old, self._catalog = self._catalog, new
        if old is not None and self._on_change is not None:
            self._on_change(old, new)

    def _on_registry_event(self, event: dict[str, Any]) -> None:
        self._schedule_refresh()

    def _on_state_changed(self, event: dict[str, Any]) -> None:
        if self._catalog is None:
            return
        data = event.get("data", {})
        entity_id = data.get("entity_id")
        new_state = data.get("new_state")
        if new_state is None:
            # Entity removed.
            if entity_id in self._catalog.entities:
                self._schedule_refresh()
        elif not self._catalog.update_state(entity_id, new_state) and data.get("old_state") is None:
            # New entity without a registry entry (e.g. defined in YAML).
            self._schedule_refresh()

    def _schedule_refresh(self) -> None:
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
        self._refresh_task = asyncio.create_task(self._delayed_refresh())

    async def _delayed_refresh(self) -> None:
        await asyncio.sleep(self._debounce)
        try:
            await self.refresh()
        except HAError:
            _LOGGER.exception("Catalog refresh failed")
