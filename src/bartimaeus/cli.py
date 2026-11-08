"""Comandi da terminale per lo sviluppo."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import anthropic

from bartimaeus.agent import Agent, AgentError
from bartimaeus.config import ConfigError, Settings, load_settings
from bartimaeus.dialog import Brain, DryRunExecutor, SecondFactor, Session, Turn
from bartimaeus.ha.catalog import Catalog, Entity, diff_catalogs
from bartimaeus.ha.client import HAClient, HAError
from bartimaeus.ha.loader import CatalogManager, catalog_from_snapshot, load_catalog, sample_house
from bartimaeus.plan import Plan
from bartimaeus.policy import PolicyConfigError, load_policy

ReadLine = Callable[[str], Awaitable[str]]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bartimaeus", description="Bartimaeus, assistente vocale per Home Assistant."
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="mostra i log di debug")
    source = argparse.ArgumentParser(add_help=False)
    source.add_argument(
        "--casa-di-prova",
        action="store_true",
        help="usa la casa di prova inclusa invece di Home Assistant",
    )
    commands = parser.add_subparsers(dest="comando", required=True)
    commands.add_parser(
        "catalogo", parents=[source], help="mostra il catalogo come lo vedrà l'agente"
    )
    search = commands.add_parser("cerca", parents=[source], help="cerca entità nel catalogo")
    search.add_argument("testo", nargs="?", default="", help="es. 'tapparelle'")
    search.add_argument("--area", help="stanza o piano, es. 'soggiorno' o 'primo piano'")
    search.add_argument("--dominio", help="dominio HA, es. 'cover' o 'light'")
    commands.add_parser("osserva", help="mostra in tempo reale le modifiche al catalogo")
    chat = commands.add_parser(
        "chat", parents=[source], help="parla con Bartimaeus da tastiera (modalità prova)"
    )
    chat.add_argument("--ruolo", default="adulto", help="ruolo di chi parla (default: adulto)")
    chat.add_argument("--stanza", help="stanza da cui si parla, es. 'soggiorno'")
    chat.add_argument(
        "--dettagli", action="store_true", help="mostra piano, decisione della policy e tempi"
    )
    chat.add_argument(
        "--attesa-conferma",
        type=float,
        default=120.0,
        metavar="SECONDI",
        help="quanto aspettare il sì o il no prima di annullare (default: 120; a voce sarà 30)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    handlers: dict[str, Callable[[Settings, argparse.Namespace], Awaitable[int]]] = {
        "catalogo": _catalogo,
        "cerca": _cerca,
        "osserva": _osserva,
        "chat": _chat,
    }
    try:
        settings = load_settings()
        return asyncio.run(handlers[args.comando](settings, args))
    except (ConfigError, HAError, PolicyConfigError, AgentError) as err:
        print(f"Errore: {err}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


async def _catalogo(settings: Settings, args: argparse.Namespace) -> int:
    catalog, origin = await _load_once(settings, args)
    print(_summary(catalog, origin, settings), end="\n\n")
    print(catalog.render_compact(), end="")
    return 0


async def _cerca(settings: Settings, args: argparse.Namespace) -> int:
    catalog, _ = await _load_once(settings, args)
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

    url, token = settings.ha_websocket_url, settings.require_ha()[1]
    async with HAClient(url, token) as client:
        manager = CatalogManager(client, settings.exposure, on_change=on_change)
        await manager.start()
        print(_summary(manager.catalog, f"Home Assistant {client.ha_version or '?'}", settings))
        print("In ascolto delle modifiche in Home Assistant (Ctrl+C per uscire)...")
        try:
            await client.wait_closed()
        finally:
            await manager.stop()
    print("Connessione con Home Assistant chiusa.", file=sys.stderr)
    return 1


async def _chat(
    settings: Settings,
    args: argparse.Namespace,
    *,
    client: Any = None,
    read_line: ReadLine | None = None,
) -> int:
    policy = load_policy(settings.policy_path)
    read = read_line or _read_line
    own_client = client is None
    if own_client:
        client = _claude_client()
    agent = Agent(client, model=settings.model, effort=settings.effort)

    try:
        async with _catalog_source(settings, args) as (get_catalog, origin):
            brain = Brain(
                agent,
                get_catalog,
                policy,
                DryRunExecutor(),
                second_factor=_terminal_second_factor(read),
                confirm_timeout=args.attesa_conferma,
            )
            role = policy.role(args.ruolo).name
            print(
                f"Bartimaeus, modalità prova: nessuna azione viene eseguita davvero.\n"
                f"{origin}, modello {settings.model} (effort {settings.effort}), "
                f"ruolo {role}, stanza {args.stanza or '-'}.\n"
                "Comandi: /nuova per ricominciare la conversazione, /esci per uscire.\n"
            )
            session = Session(role=role, area=args.stanza)
            while True:
                try:
                    text = (await read("tu> ")).strip()
                except EOFError:
                    print()
                    break
                if not text:
                    continue
                if text in ("/esci", "/fine"):
                    break
                if text == "/nuova":
                    session = Session(role=role, area=args.stanza)
                    print("(nuova conversazione)\n")
                    continue
                try:
                    turn = await brain.handle(session, text)
                except AgentError as err:
                    print(f"Errore: {err}\n", file=sys.stderr)
                    continue
                print(f"bartimaeus> {turn.speech}")
                if args.dettagli:
                    print(_turn_details(turn))
                elif turn.executed:
                    print("  (prova: nessuna azione eseguita davvero)")
                print()
    finally:
        if own_client:
            await client.close()
    return 0


@asynccontextmanager
async def _catalog_source(
    settings: Settings, args: argparse.Namespace
) -> AsyncIterator[tuple[Callable[[], Catalog], str]]:
    """Il catalogo da usare: la casa di prova, o quello di HA tenuto aggiornato."""
    if args.casa_di_prova:
        catalog = catalog_from_snapshot(sample_house(), settings.exposure)
        yield (lambda: catalog), "Casa di prova"
        return
    url, token = settings.ha_websocket_url, settings.require_ha()[1]
    async with HAClient(url, token) as client:
        manager = CatalogManager(client, settings.exposure)
        await manager.start()
        try:
            yield (lambda: manager.catalog), f"Home Assistant {client.ha_version or '?'}"
        finally:
            await manager.stop()


async def _load_once(settings: Settings, args: argparse.Namespace) -> tuple[Catalog, str]:
    if args.casa_di_prova:
        return catalog_from_snapshot(sample_house(), settings.exposure), "Casa di prova"
    url, token = settings.ha_websocket_url, settings.require_ha()[1]
    async with HAClient(url, token) as client:
        catalog = await load_catalog(client, settings.exposure)
        return catalog, f"Home Assistant {client.ha_version or '?'}"


def _claude_client() -> anthropic.AsyncAnthropic:
    missing = ConfigError(
        "Claude API non configurata: imposta ANTHROPIC_API_KEY nel file .env "
        "(meglio una chiave dedicata a Bartimaeus, con un limite di spesa)."
    )
    try:
        client = anthropic.AsyncAnthropic()
    except anthropic.AnthropicError as err:
        raise missing from err
    # Senza credenziali l'SDK fallirebbe solo alla prima richiesta. Una chiave
    # vuota (ANTHROPIC_API_KEY= copiato da .env.example) conta come assente.
    if not client.api_key and not client.auth_token and client.credentials is None:
        raise missing
    return client


async def _read_line(prompt: str) -> str:
    return await asyncio.to_thread(input, prompt)


def _terminal_second_factor(read: ReadLine) -> SecondFactor:
    async def ask(plan: Plan, description: str) -> bool:
        answer = await read(
            f"[secondo fattore simulato] Un adulto approva dal telefono: «{description}»? (s/N) "
        )
        return answer.strip().lower() in ("s", "si", "sì")

    return ask


def _turn_details(turn: Turn) -> str:
    lines = []
    if turn.plan is not None:
        for action in turn.plan.actions:
            data = f" {dict(action.data)}" if action.data else ""
            lines.append(
                f"  piano: {action.domain}.{action.service} → {', '.join(action.entity_ids)}{data}"
            )
        lines += [f"  ipotesi: {a}" for a in turn.plan.assumptions]
    if turn.decision is not None:
        lines.append(f"  policy: {turn.decision.outcome.value}, rischio {turn.decision.risk.label}")
        lines += [f"    - {reason}" for reason in turn.decision.reasons]
    if turn.executed:
        lines.append("  esecuzione: solo prova, nessuna azione reale")
    if turn.agent is not None:
        u = turn.agent.usage
        calls = "1 chiamata" if u.calls == 1 else f"{u.calls} chiamate"
        lines.append(
            f"  agente: {turn.agent.elapsed:.1f} s, {calls}; token: "
            f"{u.input_tokens} in, {u.cache_read_tokens} letti dalla cache, "
            f"{u.cache_write_tokens} scritti in cache, {u.output_tokens} out"
        )
    return "\n".join(lines)


def _summary(catalog: Catalog, origin: str, settings: Settings) -> str:
    visibility = (
        "esposte ad Assist" if settings.exposure == "assist" else "tutte le entità visibili"
    )
    return (
        f"{origin}: {len(catalog.entities)} entità ({visibility}), "
        f"{len(catalog.areas)} stanze, {len(catalog.floors)} piani"
    )


def _describe(catalog: Catalog, entity: Entity) -> str:
    area = catalog.area_of(entity)
    area_name = area.name if area else "-"
    return f"{catalog.render_entity(entity)} | stanza: {area_name} | stato: {entity.state}"
