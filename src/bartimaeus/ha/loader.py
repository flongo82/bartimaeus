"""Caricamento del catalogo da Home Assistant e aggiornamento in tempo reale."""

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

# Eventi che cambiano la struttura della casa: tutti consentiti anche a un
# utente HA non amministratore.
REGISTRY_EVENTS = (
    "floor_registry_updated",
    "area_registry_updated",
    "device_registry_updated",
    "entity_registry_updated",
    "service_registered",
    "service_removed",
)

# Nome dell'assistente "Assist" nella lista delle entità esposte di HA.
ASSIST = "conversation"


class ExposureUnavailableError(HAError):
    """La lista delle entità esposte ad Assist non è leggibile con questo token."""


async def load_catalog(client: HAClient, exposure: Exposure) -> Catalog:
    """Scarica da HA tutto ciò che serve e costruisce il catalogo."""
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
    """La casa di prova: un'istantanea di HA con piani, stanze e dispositivi tipici."""
    text = files("bartimaeus").joinpath("data/casa_di_prova.json").read_text(encoding="utf-8")
    return json.loads(text)


def raw_from_snapshot(data: Mapping[str, Any], exposure: Exposure) -> RawHAData:
    """Dati grezzi da un'istantanea salvata, con le stesse chiavi delle risposte di HA.

    Chiavi: floors, areas, devices, entity_registry, entity_details (alias e
    device_class per entity_id), states, services, exposed (come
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
                "Per sapere quali entità sono esposte ad Assist serve un utente "
                "amministratore di Home Assistant. Usa il token di un amministratore "
                "oppure imposta BARTIMAEUS_EXPOSURE=all."
            ) from err
        raise
    return {
        entity_id
        for entity_id, assistants in result["exposed_entities"].items()
        if assistants.get(ASSIST)
    }


class CatalogManager:
    """Tiene il catalogo allineato con Home Assistant.

    Le modifiche ai registri (nuovi dispositivi, stanze, alias, servizi)
    provocano una ricostruzione completa; gli eventi ravvicinati vengono
    raggruppati. I cambi di stato aggiornano solo l'entità interessata.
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
            raise RuntimeError("Catalogo non ancora caricato: chiama start()")
        return self._catalog

    async def start(self) -> None:
        # Prima le sottoscrizioni, poi il caricamento: nessuna modifica va persa.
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
            # Entità rimossa.
            if entity_id in self._catalog.entities:
                self._schedule_refresh()
        elif not self._catalog.update_state(entity_id, new_state) and data.get("old_state") is None:
            # Entità nuova senza voce nel registro (es. definita in YAML).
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
            _LOGGER.exception("Aggiornamento del catalogo non riuscito")
