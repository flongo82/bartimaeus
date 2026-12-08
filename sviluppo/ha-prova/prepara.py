"""Trasforma l'HA di prova nella casa dei test di Bartimaeus.

Prende alcuni dispositivi della Demo e dà loro gli identificativi, i nomi, gli
alias, le stanze e i piani della casa dei test
(src/bartimaeus/data/casa_di_prova.json). Espone ad Assist le stesse entità e
nasconde tutte le altre, poi porta la casa nello stato iniziale dei test. Si
può rilanciare: ogni volta riallinea tutto alla casa dei test.

Lavora solo su un HA in questo computer con l'integrazione Demo, mai su una
casa vera. Indirizzo e token vengono da .env.ha-prova, o dal file indicato da
BARTIMAEUS_ENV.

Uso: .venv/bin/python sviluppo/ha-prova/prepara.py [--solo-stato]
  --solo-stato   rimette solo lo stato iniziale: luci, tapparelle, termostato...
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from bartimaeus.config import ConfigError, load_settings
from bartimaeus.ha.client import HAClient, HAError
from bartimaeus.ha.loader import sample_house

ROOT = Path(__file__).resolve().parents[2]

# Entità della casa dei test -> entità della Demo da cui nasce. Quelle che
# mancano qui (tapparella della camera, serratura, TV, scene, modalità ospiti)
# le crea già con lo stesso nome configuration.yaml: le serrature e la TV della
# Demo non hanno un identificativo stabile, e HA non le lascia rinominare.
DEMO = {
    "light.plafoniera_soggiorno": "light.ceiling_lights",
    "light.cucina": "light.kitchen_lights",
    "light.comodino": "light.bed_light",
    "light.vecchia_lampada": "light.entrance_color_white_lights",
    "cover.tapparella_soggiorno": "cover.living_room_window",
    "cover.tapparella_cucina": "cover.hall_window",
    "cover.tapparella_cameretta": "cover.kitchen_window",
    "cover.basculante_garage": "cover.garage_door",
    "climate.termostato": "climate.heatpump",
    "sensor.temperatura_soggiorno": "sensor.outside_temperature",
    "switch.presa_caldaia": "switch.ac",
    "switch.helper_nascosto": "switch.decorative_lights",
}

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


class PrepareError(Exception):
    """L'HA non è quello di prova, o non è come se lo aspetta lo script."""


def wanted_entities(house: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Per ogni entità della casa dei test, i campi del registro da impostare.

    Restano fuori quelle di diagnostica: Bartimaeus non le vede comunque.
    """
    devices = {d["id"]: d for d in house["devices"]}
    attributes = {s["entity_id"]: s["attributes"] for s in house["states"]}
    details = house["entity_details"]
    wanted = {}
    for entry in house["entity_registry"]:
        if entry.get("entity_category"):
            continue
        entity_id = entry["entity_id"]
        detail = details.get(entity_id, {})
        device = devices.get(entry.get("device_id") or "", {})
        attrs = attributes.get(entity_id, {})
        wanted[entity_id] = {
            "name": entry.get("name") or attrs.get("friendly_name") or entry.get("original_name"),
            # None sta per "il nome dell'entità": senza, Assist non la
            # riconosce per nome ma solo per alias. Come in HA, se la casa dei
            # test non dice niente vale il solo nome.
            "aliases": list(detail.get("aliases") or [None]),
            "area_id": entry.get("area_id") or device.get("area_id"),
            "device_class": detail.get("original_device_class") or attrs.get("device_class"),
            "hidden_by": entry.get("hidden_by"),
        }
    return wanted


def exposed_entities(house: dict[str, Any]) -> set[str]:
    return {e for e, assistants in house["exposed"].items() if assistants.get("conversation")}


def initial_calls(house: dict[str, Any]) -> list[tuple[str, str, str, dict[str, Any]]]:
    """Le azioni che portano ogni dispositivo allo stato della casa dei test."""
    calls: list[tuple[str, str, str, dict[str, Any]]] = []
    for state in house["states"]:
        entity_id, value, attrs = state["entity_id"], state["state"], state["attributes"]
        domain = entity_id.split(".")[0]
        if domain == "light" and value == "on" and "brightness" in attrs:
            calls.append((entity_id, "light", "turn_on", {"brightness": attrs["brightness"]}))
        elif domain == "cover" and "current_position" in attrs:
            position = attrs["current_position"]
            calls.append((entity_id, "cover", "set_cover_position", {"position": position}))
        elif domain == "cover" and value in ("open", "closed"):
            service = "open_cover" if value == "open" else "close_cover"
            calls.append((entity_id, "cover", service, {}))
        elif domain == "lock" and value in ("locked", "unlocked"):
            calls.append((entity_id, "lock", "lock" if value == "locked" else "unlock", {}))
        elif domain == "climate":
            calls.append((entity_id, "climate", "set_hvac_mode", {"hvac_mode": value}))
            if "temperature" in attrs:
                temperature = {"temperature": attrs["temperature"]}
                calls.append((entity_id, "climate", "set_temperature", temperature))
        elif domain in ("light", "switch", "input_boolean", "media_player") and value in (
            "on",
            "off",
        ):
            calls.append((entity_id, domain, f"turn_{value}", {}))
    return calls


def check_local(url: str) -> None:
    host = urlsplit(url).hostname or ""
    if host not in LOCAL_HOSTS:
        raise PrepareError(
            f"HA_URL punta a {host}: questo script lavora solo sull'HA di prova, in questo "
            "computer, perché rinomina e nasconde le entità"
        )


async def check_demo(client: HAClient) -> None:
    # Appena acceso, HA risponde prima di aver caricato tutte le integrazioni.
    for _ in range(90):
        config = await client.command("get_config")
        if config.get("state") == "RUNNING":
            break
        await asyncio.sleep(2)
    else:
        raise PrepareError("dopo 3 minuti HA non ha ancora finito di avviarsi")
    if "demo" not in config.get("components", []):
        raise PrepareError("su questo HA non c'è l'integrazione Demo: non sembra l'HA di prova")


async def prepare_floors_and_areas(client: HAClient, house: dict[str, Any]) -> None:
    floors = {f["floor_id"] for f in await client.command("config/floor_registry/list")}
    for floor in house["floors"]:
        fields = {"name": floor["name"], "aliases": floor["aliases"], "level": floor["level"]}
        if floor["floor_id"] in floors:
            floor_id = floor["floor_id"]
            await client.command("config/floor_registry/update", floor_id=floor_id, **fields)
        else:
            await _create(client, "floor", floor["floor_id"], fields)
            print(f"Piano creato: {floor['name']}")

    areas = {a["area_id"] for a in await client.command("config/area_registry/list")}
    wanted = {a["area_id"] for a in house["areas"]}
    for area in house["areas"]:
        fields = {"name": area["name"], "aliases": area["aliases"], "floor_id": area["floor_id"]}
        if area["area_id"] in areas:
            await client.command("config/area_registry/update", area_id=area["area_id"], **fields)
        else:
            await _create(client, "area", area["area_id"], fields)
            print(f"Stanza creata: {area['name']}")
    # Le stanze in più (quelle dell'onboarding) confonderebbero l'agente.
    for area_id in sorted(areas - wanted):
        await client.command("config/area_registry/delete", area_id=area_id)
        print(f"Stanza tolta: {area_id}")


async def _create(client: HAClient, kind: str, expected_id: str, fields: dict[str, Any]) -> None:
    # Alla creazione HA non accetta i campi vuoti (il garage non ha piano).
    fields = {k: v for k, v in fields.items() if v is not None}
    created = await client.command(f"config/{kind}_registry/create", **fields)
    if created[f"{kind}_id"] != expected_id:
        raise PrepareError(
            f"HA ha chiamato {created[f'{kind}_id']} invece di {expected_id} "
            f"la voce {fields['name']!r}"
        )


async def prepare_entities(client: HAClient, house: dict[str, Any]) -> None:
    registry = {e["entity_id"]: e for e in await client.command("config/entity_registry/list")}
    wanted = wanted_entities(house)
    # Le entità della casa dei test senza voce nel registro (la modalità ospiti)
    # restano visibili come lì.
    keep = set(wanted) | {s["entity_id"] for s in house["states"]} | set(DEMO.values())
    for entity_id, fields in wanted.items():
        update = dict(fields)
        if entity_id not in registry:
            source = DEMO.get(entity_id)
            if source not in registry:
                raise PrepareError(
                    f"manca {entity_id} (e la sua fonte nella Demo, {source}): rilancia "
                    "'ha-prova.sh installa', riavvia HA e riprova"
                )
            update["new_entity_id"] = entity_id
            print(f"{source} diventa {entity_id}")
            entity_id = source
        entry = registry[entity_id]
        if entry.get("device_id"):
            # Per un'entità con un dispositivo HA compone il nome come
            # "dispositivo entità": il nome giusto va al dispositivo, e
            # l'entità resta senza. Senza nome proprio non può avere nemmeno
            # una stanza propria, quindi anche la stanza va al dispositivo. Le
            # entità della Demo sono una per dispositivo.
            await client.command(
                "config/device_registry/update",
                device_id=entry["device_id"],
                name_by_user=update["name"],
                area_id=update["area_id"],
            )
            update["name"] = None
            update["area_id"] = None
        await client.command("config/entity_registry/update", entity_id=entity_id, **update)

    hidden = 0
    for entity_id, entry in registry.items():
        if entity_id in keep or entry.get("hidden_by"):
            continue
        await client.command("config/entity_registry/update", entity_id=entity_id, hidden_by="user")
        hidden += 1
    if hidden:
        print(f"Nascoste {hidden} entità che nella casa dei test non ci sono")

    # Il nome che vede Bartimaeus è quello nello stato: deve essere lo stesso.
    states = {s["entity_id"]: s for s in await client.command("get_states")}
    wrong = [
        f"{entity_id} si chiama {states[entity_id]['attributes'].get('friendly_name')!r}"
        for entity_id, fields in wanted.items()
        if entity_id in states
        and states[entity_id]["attributes"].get("friendly_name") != fields["name"]
    ]
    if wrong:
        raise PrepareError("nomi diversi dalla casa dei test: " + "; ".join(wrong))


async def prepare_exposure(client: HAClient, house: dict[str, Any]) -> None:
    exposed = exposed_entities(house)
    all_ids = {s["entity_id"] for s in await client.command("get_states")}
    missing = exposed - all_ids
    if missing:
        raise PrepareError(f"non trovo in HA: {', '.join(sorted(missing))}")
    await client.command(
        "homeassistant/expose_new_entities/set", assistant="conversation", expose_new=False
    )
    for should_expose, ids in ((True, exposed), (False, all_ids - exposed)):
        await client.command(
            "homeassistant/expose_entity",
            assistants=["conversation"],
            entity_ids=sorted(ids),
            should_expose=should_expose,
        )
    print(f"Esposte ad Assist: {len(exposed)} entità, come nella casa dei test")


async def reset_state(client: HAClient, house: dict[str, Any]) -> None:
    for entity_id, domain, service, data in initial_calls(house):
        await client.command(
            "call_service",
            domain=domain,
            service=service,
            service_data=data,
            target={"entity_id": entity_id},
        )
    print("Stato iniziale ripristinato: le tapparelle della Demo ci mettono qualche secondo")


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--solo-stato", action="store_true", help="rimette solo lo stato iniziale")
    args = parser.parse_args(argv)

    os.environ.setdefault("BARTIMAEUS_ENV", str(ROOT / ".env.ha-prova"))
    house = sample_house()
    try:
        settings = load_settings()
        url, token = settings.require_ha()
        check_local(url)
        async with HAClient(settings.ha_websocket_url, token) as client:
            await check_demo(client)
            if not args.solo_stato:
                await prepare_floors_and_areas(client, house)
                await prepare_entities(client, house)
                await prepare_exposure(client, house)
            await reset_state(client, house)
    except (ConfigError, HAError, PrepareError) as err:
        print(f"Errore: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
