"""Turn the sandbox HA into Bartimaeus's sample house.

Takes some of the Demo's devices and gives them the identifiers, names,
aliases, areas and floors of the sample house
(src/bartimaeus/data/sample_house.json). Exposes the same entities to Assist
and hides all the others, then brings the house to the initial state of the
tests. It can be run again: every time it realigns everything to the sample
house.

It only works on an HA on this computer with the Demo integration, never on a
real house. Address and token come from .env.sandbox, or from the file that
BARTIMAEUS_ENV points to.

Usage: .venv/bin/python dev/sandbox/prepare.py [--state-only]
  --state-only   only restore the initial state: lights, covers, thermostat...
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

# Sample house entity -> the Demo entity it comes from. Those missing here
# (bedroom cover, lock, TV, scenes, guest mode) are already created with the
# same name by configuration.yaml: the Demo's locks and TV have no stable
# identifier, and HA does not let them be renamed.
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
    """The HA is not the sandbox, or it is not as the script expects."""


def wanted_entities(house: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """For each sample house entity, the registry fields to set.

    Diagnostic entities are left out: Bartimaeus does not see them anyway.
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
            # None stands for "the entity's name": without it, Assist does not
            # recognize the entity by name, only by alias. As in HA, if the
            # sample house says nothing, the name alone applies.
            "aliases": list(detail.get("aliases") or [None]),
            "area_id": entry.get("area_id") or device.get("area_id"),
            "device_class": detail.get("original_device_class") or attrs.get("device_class"),
            "hidden_by": entry.get("hidden_by"),
        }
    return wanted


def exposed_entities(house: dict[str, Any]) -> set[str]:
    return {e for e, assistants in house["exposed"].items() if assistants.get("conversation")}


def initial_calls(house: dict[str, Any]) -> list[tuple[str, str, str, dict[str, Any]]]:
    """The actions that bring every device to the sample house's state."""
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
            f"HA_URL points to {host}: this script only works on the sandbox HA, on this "
            "computer, because it renames and hides entities"
        )


def language_note(ha_language: str | None, house: dict[str, Any]) -> str | None:
    """A warning if HA's language is not the sample house's, else None.

    Bartimaeus speaks the language set in HA: with another one it would talk
    about Italian names in that language. The script only reads the setting,
    it does not change it.
    """
    wanted = house.get("language")
    current = (ha_language or "").strip().replace("_", "-").split("-")[0].lower()
    if not wanted or current == wanted:
        return None
    return (
        f"Home Assistant's language is {ha_language or 'not set'}, the sample house's is "
        f"{wanted}. Set it in Settings → System → General, or put BARTIMAEUS_LANGUAGE={wanted} "
        "in .env.sandbox."
    )


async def check_demo(client: HAClient) -> dict[str, Any]:
    """HA's configuration, once it has started; an error if it is not the sandbox."""
    # Right after starting, HA answers before it has loaded all the integrations.
    for _ in range(90):
        config = await client.command("get_config")
        if config.get("state") == "RUNNING":
            break
        await asyncio.sleep(2)
    else:
        raise PrepareError("after 3 minutes HA has not finished starting yet")
    if "demo" not in config.get("components", []):
        raise PrepareError("this HA has no Demo integration: it does not look like the sandbox")
    return config


async def prepare_floors_and_areas(client: HAClient, house: dict[str, Any]) -> None:
    floors = {f["floor_id"] for f in await client.command("config/floor_registry/list")}
    for floor in house["floors"]:
        fields = {"name": floor["name"], "aliases": floor["aliases"], "level": floor["level"]}
        if floor["floor_id"] in floors:
            floor_id = floor["floor_id"]
            await client.command("config/floor_registry/update", floor_id=floor_id, **fields)
        else:
            await _create(client, "floor", floor["floor_id"], fields)
            print(f"Floor created: {floor['name']}")

    areas = {a["area_id"] for a in await client.command("config/area_registry/list")}
    wanted = {a["area_id"] for a in house["areas"]}
    for area in house["areas"]:
        fields = {"name": area["name"], "aliases": area["aliases"], "floor_id": area["floor_id"]}
        if area["area_id"] in areas:
            await client.command("config/area_registry/update", area_id=area["area_id"], **fields)
        else:
            await _create(client, "area", area["area_id"], fields)
            print(f"Area created: {area['name']}")
    # Extra areas (those from onboarding) would confuse the agent.
    for area_id in sorted(areas - wanted):
        await client.command("config/area_registry/delete", area_id=area_id)
        print(f"Area removed: {area_id}")


async def _create(client: HAClient, kind: str, expected_id: str, fields: dict[str, Any]) -> None:
    # On creation HA does not accept empty fields (the garage has no floor).
    fields = {k: v for k, v in fields.items() if v is not None}
    created = await client.command(f"config/{kind}_registry/create", **fields)
    if created[f"{kind}_id"] != expected_id:
        raise PrepareError(
            f"HA gave {fields['name']!r} the id {created[f'{kind}_id']} instead of {expected_id}"
        )


async def prepare_entities(client: HAClient, house: dict[str, Any]) -> None:
    registry = {e["entity_id"]: e for e in await client.command("config/entity_registry/list")}
    wanted = wanted_entities(house)
    # Sample house entities without a registry entry (guest mode) stay
    # visible, as they are there.
    keep = set(wanted) | {s["entity_id"] for s in house["states"]} | set(DEMO.values())
    for entity_id, fields in wanted.items():
        update = dict(fields)
        if entity_id not in registry:
            source = DEMO.get(entity_id)
            if source not in registry:
                raise PrepareError(
                    f"{entity_id} is missing (and so is its source in the Demo, {source}): run "
                    "'sandbox.sh install' again, restart HA and retry"
                )
            update["new_entity_id"] = entity_id
            print(f"{source} becomes {entity_id}")
            entity_id = source
        entry = registry[entity_id]
        if entry.get("device_id"):
            # For an entity with a device, HA builds the name as "device
            # entity": the right name goes to the device, and the entity is
            # left without one. Without a name of its own it cannot have an
            # area of its own either, so the area goes to the device too. The
            # Demo's entities are one per device.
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
        print(f"Hid {hidden} entities that are not in the sample house")

    # The name Bartimaeus sees is the one in the state: it must be the same.
    states = {s["entity_id"]: s for s in await client.command("get_states")}
    wrong = [
        f"{entity_id} is called {states[entity_id]['attributes'].get('friendly_name')!r}"
        for entity_id, fields in wanted.items()
        if entity_id in states
        and states[entity_id]["attributes"].get("friendly_name") != fields["name"]
    ]
    if wrong:
        raise PrepareError("names differ from the sample house: " + "; ".join(wrong))


async def prepare_exposure(client: HAClient, house: dict[str, Any]) -> None:
    exposed = exposed_entities(house)
    all_ids = {s["entity_id"] for s in await client.command("get_states")}
    missing = exposed - all_ids
    if missing:
        raise PrepareError(f"not found in HA: {', '.join(sorted(missing))}")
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
    print(f"Exposed to Assist: {len(exposed)} entities, as in the sample house")


async def reset_state(client: HAClient, house: dict[str, Any]) -> None:
    for entity_id, domain, service, data in initial_calls(house):
        await client.command(
            "call_service",
            domain=domain,
            service=service,
            service_data=data,
            target={"entity_id": entity_id},
        )
    print("Initial state restored: the Demo's covers take a few seconds")


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state-only", action="store_true", help="only restore the initial state")
    args = parser.parse_args(argv)

    os.environ.setdefault("BARTIMAEUS_ENV", str(ROOT / ".env.sandbox"))
    house = sample_house()
    try:
        settings = load_settings()
        url, token = settings.require_ha()
        check_local(url)
        async with HAClient(settings.ha_websocket_url, token) as client:
            config = await check_demo(client)
            if note := language_note(config.get("language"), house):
                print(f"Warning: {note}", file=sys.stderr)
            if not args.state_only:
                await prepare_floors_and_areas(client, house)
                await prepare_entities(client, house)
                await prepare_exposure(client, house)
            await reset_state(client, house)
    except (ConfigError, HAError, PrepareError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
