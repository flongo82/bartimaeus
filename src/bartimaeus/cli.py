"""Comandi da terminale per lo sviluppo."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable

from bartimaeus.config import ConfigError, Settings, load_settings
from bartimaeus.ha.catalog import Catalog, Entity, diff_catalogs
from bartimaeus.ha.client import HAClient, HAError
from bartimaeus.ha.loader import CatalogManager, load_catalog


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bartimaeus", description="Bartimaeus, assistente vocale per Home Assistant."
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="mostra i log di debug")
    commands = parser.add_subparsers(dest="comando", required=True)
    commands.add_parser("catalogo", help="mostra il catalogo come lo vedrà l'agente")
    search = commands.add_parser("cerca", help="cerca entità nel catalogo")
    search.add_argument("testo", nargs="?", default="", help="es. 'tapparelle'")
    search.add_argument("--area", help="stanza o piano, es. 'soggiorno' o 'primo piano'")
    search.add_argument("--dominio", help="dominio HA, es. 'cover' o 'light'")
    commands.add_parser("osserva", help="mostra in tempo reale le modifiche al catalogo")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    handlers: dict[str, Callable[[Settings, argparse.Namespace], Awaitable[int]]] = {
        "catalogo": _catalogo,
        "cerca": _cerca,
        "osserva": _osserva,
    }
    try:
        settings = load_settings()
        return asyncio.run(handlers[args.comando](settings, args))
    except (ConfigError, HAError) as err:
        print(f"Errore: {err}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


async def _catalogo(settings: Settings, args: argparse.Namespace) -> int:
    async with HAClient(settings.ha_websocket_url, settings.ha_token) as client:
        catalog = await load_catalog(client, settings.exposure)
        print(_summary(catalog, client.ha_version, settings), end="\n\n")
        print(catalog.render_compact(), end="")
    return 0


async def _cerca(settings: Settings, args: argparse.Namespace) -> int:
    async with HAClient(settings.ha_websocket_url, settings.ha_token) as client:
        catalog = await load_catalog(client, settings.exposure)
    if args.area and not catalog.resolve_area(args.area):
        print(f"Nessuna stanza o piano corrisponde a {args.area!r}.")
        return 1
    results = catalog.search(args.testo, area=args.area, domain=args.dominio)
    if not results:
        print("Nessuna entità trovata.")
        return 1
    for entity in results:
        print(_describe(catalog, entity))
    return 0


async def _osserva(settings: Settings, args: argparse.Namespace) -> int:
    def on_change(old: Catalog, new: Catalog) -> None:
        diff = diff_catalogs(old, new)
        for entity_id in diff.added:
            print(f"+ nuova: {_describe(new, new.entities[entity_id])}")
        for entity_id in diff.removed:
            print(f"- rimossa: {entity_id}")
        for entity_id in diff.changed:
            print(f"~ modificata: {_describe(new, new.entities[entity_id])}")

    async with HAClient(settings.ha_websocket_url, settings.ha_token) as client:
        manager = CatalogManager(client, settings.exposure, on_change=on_change)
        await manager.start()
        print(_summary(manager.catalog, client.ha_version, settings))
        print("In ascolto delle modifiche in Home Assistant (Ctrl+C per uscire)...")
        try:
            await client.wait_closed()
        finally:
            await manager.stop()
    print("Connessione con Home Assistant chiusa.", file=sys.stderr)
    return 1


def _summary(catalog: Catalog, ha_version: str | None, settings: Settings) -> str:
    visibility = (
        "esposte ad Assist" if settings.exposure == "assist" else "tutte le entità visibili"
    )
    return (
        f"Home Assistant {ha_version or '?'}: {len(catalog.entities)} entità ({visibility}), "
        f"{len(catalog.areas)} stanze, {len(catalog.floors)} piani"
    )


def _describe(catalog: Catalog, entity: Entity) -> str:
    area = catalog.area_of(entity)
    area_name = area.name if area else "-"
    return f"{catalog.render_entity(entity)} | stanza: {area_name} | stato: {entity.state}"
