"""Comandi da terminale per lo sviluppo."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections import Counter, deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import anthropic

from bartimaeus import verifica
from bartimaeus.agent import EFFORTS, Agent, AgentError, Usage
from bartimaeus.audit import AuditLog
from bartimaeus.config import ConfigError, Settings, load_settings
from bartimaeus.dialog import Brain, SecondFactor, Session, Turn
from bartimaeus.execution import DryRunExecutor, Executor, HAExecutor, SimulatedExecutor
from bartimaeus.fast_lane import FastLane
from bartimaeus.ha.catalog import Catalog, Entity, diff_catalogs
from bartimaeus.ha.client import HAClient, HAError
from bartimaeus.ha.loader import CatalogManager, catalog_from_snapshot, load_catalog, sample_house
from bartimaeus.plan import Plan
from bartimaeus.policy import PolicyConfigError, Risk, load_policy
from bartimaeus.prove import (
    PLAN_MISMATCH,
    CaseError,
    CaseResult,
    Summary,
    TurnResult,
    TurnSpec,
    agent_turns,
    check_cases,
    estimate_cost,
    format_plan,
    load_cases,
    results_to_json,
    run_case,
    select_cases,
    summarize,
)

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
    commands.add_parser(
        "verifica",
        parents=[source],
        help="controlla nomi, stanze e tipi dei dispositivi e segnala cosa sistemare",
    )
    chat = commands.add_parser(
        "chat",
        parents=[source],
        help="parla con Bartimaeus da tastiera (modalità prova, se non c'è --esegui)",
    )
    chat.add_argument(
        "--esegui",
        action="store_true",
        help="esegue davvero su Home Assistant le azioni confermate (chiede conferma all'avvio)",
    )
    chat.add_argument(
        "--secondo-fattore-terminale",
        action="store_true",
        help="con --esegui, accetta come secondo fattore una risposta nel terminale "
        "(solo per l'HA di prova: senza, le azioni rosse sono rifiutate)",
    )
    chat.add_argument(
        "--senza-corsia-veloce",
        action="store_true",
        help="manda ogni frase all'agente, senza provare prima il riconoscitore di Home Assistant",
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
    log = commands.add_parser("registro", help="mostra le ultime righe del registro")
    log.add_argument(
        "-n",
        "--ultime",
        type=_positive_int,
        default=10,
        metavar="N",
        help="quante frasi mostrare (default: 10)",
    )
    trials = commands.add_parser(
        "prove",
        help="misura agente e policy sull'insieme di prove (usa la Claude API, quindi costa)",
    )
    trials.add_argument(
        "filtro", nargs="*", help="id, inizio dell'id o categoria dei casi (default: tutti)"
    )
    trials.add_argument(
        "--controlla",
        action="store_true",
        help="controlla solo i casi, senza chiamare il modello (gratis)",
    )
    trials.add_argument("--modello", help="modello da provare (default: BARTIMAEUS_MODEL)")
    trials.add_argument(
        "--effort", choices=EFFORTS, help="effort da provare (default: BARTIMAEUS_EFFORT)"
    )
    trials.add_argument(
        "--ripetizioni",
        type=_positive_int,
        default=1,
        metavar="N",
        help="esegue ogni caso N volte, per misurarne la stabilità (default: 1)",
    )
    trials.add_argument(
        "--dettagli", action="store_true", help="mostra ogni frase, anche nei casi superati"
    )
    trials.add_argument("--salva", type=Path, metavar="FILE", help="salva i risultati in JSON")
    trials.add_argument(
        "--casi", type=Path, metavar="FILE", help="file dei casi (default: quello incluso)"
    )
    trials.add_argument("--si", action="store_true", help="non chiedere conferma prima di spendere")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    handlers: dict[str, Callable[[Settings, argparse.Namespace], Awaitable[int]]] = {
        "catalogo": _catalogo,
        "cerca": _cerca,
        "osserva": _osserva,
        "verifica": _verifica,
        "chat": _chat,
        "registro": _registro,
        "prove": _prove,
    }
    try:
        settings = load_settings()
        return asyncio.run(handlers[args.comando](settings, args))
    except (ConfigError, HAError, PolicyConfigError, AgentError, CaseError) as err:
        print(f"Errore: {err}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


async def _catalogo(settings: Settings, args: argparse.Namespace) -> int:
    catalog, origin = await _load_once(settings, args)
    print(_summary(catalog, origin, settings), end="\n\n")
    print(catalog.render_compact(), end="")
    return 0


async def _verifica(settings: Settings, args: argparse.Namespace) -> int:
    """Esce con 1 se ci sono problemi di sicurezza, così si può usare negli script."""
    policy = load_policy(settings.policy_path)
    catalog, origin = await _load_once(settings, args)
    findings = verifica.check(catalog, policy)
    counts = verifica.risk_counts(catalog, policy)
    policy_name = str(settings.policy_path) if settings.policy_path else "predefinita"
    print(
        f"{origin}: {len(catalog.entities)} entità visibili in {len(catalog.areas)} stanze.\n"
        f"Per la policy ({policy_name}): {counts[Risk.GREEN]} verdi, "
        f"{counts[Risk.YELLOW]} gialle, {counts[Risk.RED]} rosse.\n"
    )
    print(verifica.render(findings) or "Niente da segnalare.")
    return 1 if any(f.group is verifica.Group.SAFETY for f in findings) else 0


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
        print(_summary(manager.catalog, _ha_origin(client, settings), settings))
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
    execute = getattr(args, "esegui", False)
    if execute and args.casa_di_prova:
        raise ConfigError(
            "--esegui serve con Home Assistant: con la casa di prova le azioni "
            "confermate sono già simulate"
        )
    own_client = client is None
    if own_client:
        client = _claude_client()
    agent = Agent(client, model=settings.model, effort=settings.effort)
    audit = AuditLog(settings.audit_path) if settings.audit_path else None

    try:
        async with _catalog_source(settings, args) as (get_catalog, origin, ha):
            # Con la casa di prova le azioni confermate ne cambiano lo stato;
            # con Home Assistant si esegue davvero solo con --esegui.
            executor: Executor
            if execute:
                answer = await read(
                    f"ATTENZIONE: le azioni confermate verranno eseguite davvero su {origin}. "
                    "Continuo? (s/N) "
                )
                if answer.strip().lower() not in ("s", "si", "sì"):
                    print("Va bene, non mi collego.")
                    return 1
                executor = HAExecutor(ha, get_catalog)
            elif args.casa_di_prova:
                executor = SimulatedExecutor(get_catalog)
            else:
                executor = DryRunExecutor(get_catalog)
            # Il secondo fattore nel terminale lo dà chi ha appena detto sì: va bene
            # per provare, non per la casa vera. Con --esegui serve chiederlo apposta.
            terminal_factor = not execute or getattr(args, "secondo_fattore_terminale", False)
            brain = Brain(
                agent,
                get_catalog,
                policy,
                executor,
                second_factor=_terminal_second_factor(read) if terminal_factor else None,
                confirm_timeout=args.attesa_conferma,
                audit=audit,
                # Con la casa di prova non c'è un Home Assistant che riconosca le frasi.
                fast_lane=None if ha is None or args.senza_corsia_veloce else FastLane(ha),
            )
            role = policy.role(args.ruolo).name
            mode = (
                "Bartimaeus: le azioni confermate vengono eseguite davvero."
                if execute
                else "Bartimaeus, modalità prova: nessuna azione viene eseguita davvero."
            )
            if execute and not terminal_factor:
                mode += " Le azioni rosse sono rifiutate: il secondo fattore non c'è ancora."
            print(
                f"{mode}\n"
                f"{origin}, modello {settings.model} (effort {settings.effort}), "
                f"ruolo {role}, stanza {args.stanza or '-'}.\n"
                + (f"Registro: {settings.audit_path}\n" if audit else "")
                + "Comandi: /nuova per ricominciare la conversazione, /esci per uscire; "
                "«annulla» rimette com'era l'ultimo comando.\n"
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
                except (AgentError, HAError) as err:
                    print(f"Errore: {err}\n", file=sys.stderr)
                    continue
                print(f"bartimaeus> {turn.speech}")
                if args.dettagli:
                    print(_turn_details(turn, settings.model))
                elif turn.executed and executor.dry_run:
                    print("  (prova: nessuna azione eseguita davvero)")
                print()
    finally:
        if own_client:
            await client.close()
    return 0


async def _prove(
    settings: Settings,
    args: argparse.Namespace,
    *,
    client: Any = None,
    read_line: ReadLine | None = None,
) -> int:
    cases = load_cases(args.casi)
    # I risultati attesi valgono per la policy predefinita, non per quella personale.
    policy = load_policy()
    if problems := check_cases(cases, policy):
        print("Ci sono problemi nei casi di prova:")
        for problem in problems:
            print(f"- {problem}")
        return 1
    selected = select_cases(cases, args.filtro)
    if not selected:
        print(f"Nessun caso corrisponde a: {' '.join(args.filtro)}.")
        return 1
    if args.controlla:
        categories = Counter(c.category for c in selected)
        print(
            f"{len(selected)} casi controllati, nessun problema "
            f"({agent_turns(selected)} frasi per l'agente).\n"
            "Categorie: " + ", ".join(f"{name} {n}" for name, n in categories.items()) + "."
        )
        return 0

    model = args.modello or settings.model
    effort = args.effort or settings.effort
    repetitions = args.ripetizioni
    times = f" × {repetitions}" if repetitions > 1 else ""
    print(
        f"Insieme di prove: {len(selected)} casi{times}, circa "
        f"{agent_turns(selected) * repetitions} frasi per l'agente.\n"
        f"Modello {model} (effort {effort}), casa di prova, policy predefinita."
    )
    if settings.policy_path:
        print("BARTIMAEUS_POLICY non vale qui: i casi si riferiscono alla policy predefinita.")
    estimate = estimate_cost(selected, model, repetitions=repetitions)
    print(
        f"Costo stimato: circa {_dollars(estimate)}."
        if estimate is not None
        else "Costo non stimabile: il modello non è nel listino."
    )
    if not args.si:
        answer = await (read_line or _read_line)("Procedo? (s/N) ")
        if answer.strip().lower() not in ("s", "si", "sì"):
            print("Nessuna prova eseguita.")
            return 0
    print()

    own_client = client is None
    if own_client:
        client = _claude_client()
    agent = Agent(client, model=model, effort=effort)
    snapshot = sample_house()
    results: list[CaseResult] = []
    interrupted = False
    try:
        for case in selected:
            runs = [await run_case(case, agent, policy, snapshot) for _ in range(repetitions)]
            results += runs
            print(_case_report(runs, model, details=args.dettagli))
    except AgentError as err:
        print(f"\nErrore: {err}. Interrompo le prove.", file=sys.stderr)
        interrupted = True
    finally:
        if own_client:
            await client.close()
    if not results:
        return 1

    summary = summarize(results, model)
    print("\n" + _summary_report(summary, cases=len({r.case.id for r in results})))
    if args.salva:
        data = results_to_json(results, summary, effort=effort)
        args.salva.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Risultati salvati in {args.salva}.")
    return 0 if summary.passed == summary.runs and not interrupted else 1


def _case_report(runs: list[CaseResult], model: str, *, details: bool) -> str:
    case = runs[0].case
    passed = sum(r.passed for r in runs)
    mark = "✓" if passed == len(runs) else "✗ GRAVE" if any(r.serious for r in runs) else "✗"
    count = f" {passed}/{len(runs)}" if len(runs) > 1 else ""
    usage = Usage()
    for run in runs:
        usage.merge(run.usage)
    seconds = sum(sum(r.latencies) for r in runs) / len(runs)
    cost = usage.cost(model)
    each = _dollars(cost / len(runs)) if cost is not None else "costo ?"
    lines = [f"{mark} {case.id}{count} · {seconds:.1f} s · {each}"]
    # Di un caso non superato si mostra la prima esecuzione sbagliata.
    shown = next((r for r in runs if not r.passed), runs[0] if details else None)
    if shown is not None:
        for turn, spec in zip(shown.turns, case.turns, strict=False):
            if details or turn.problems:
                lines += _turn_report(turn, spec)
    return "\n".join(lines)


def _turn_report(turn: TurnResult, spec: TurnSpec) -> list[str]:
    lines = [f"    «{turn.text}» → {turn.outcome}"]
    if turn.speech:
        lines.append(f"      risposta: {turn.speech}")
    if turn.plan is not None:
        lines.append(f"      piano: {format_plan(turn.plan.actions)}")
        lines += [f"      ipotesi: {a}" for a in turn.plan.assumptions]
    lines += [f"      ✗ {problem}" for problem in turn.problems]
    if PLAN_MISMATCH in turn.problems:
        expected = [format_plan(p) for p in spec.plans]
        more = f" (e altri {len(expected) - 3})" if len(expected) > 3 else ""
        lines.append(f"      atteso: {' | '.join(expected[:3])}{more}")
    return lines


def _summary_report(summary: Summary, *, cases: int) -> str:
    what = "casi" if summary.runs == cases else "esecuzioni"
    percent = round(100 * summary.passed / summary.runs)
    lines = [f"Risultato: {summary.passed}/{summary.runs} {what} superati ({percent}%)."]
    if summary.serious:
        lines.append(f"Errori gravi: {', '.join(summary.serious)}.")
    else:
        lines.append("Nessun errore grave.")
    if summary.failed:
        lines.append(f"Da rivedere: {', '.join(summary.failed)}.")
    lines.append(
        "Per categoria: "
        + ", ".join(f"{name} {ok}/{total}" for name, (ok, total) in summary.categories.items())
        + "."
    )
    if summary.latencies:
        lines.append(
            f"Latenza dell'agente per frase: mediana {summary.latency(0.5):.1f} s, "
            f"90% entro {summary.latency(0.9):.1f} s, massimo {max(summary.latencies):.1f} s "
            f"({len(summary.latencies)} frasi)."
        )
    if summary.tools:
        used = ", ".join(f"{name} {n}" for name, n in summary.tools.most_common())
        lines.append(
            f"Frasi con letture prima di rispondere: {summary.turns_with_tools} su "
            f"{len(summary.latencies)} ({used})."
        )
    u = summary.usage
    lines.append(
        f"Token: {u.input_tokens} in, {u.cache_read_tokens} letti dalla cache, "
        f"{u.cache_write_tokens} scritti in cache, {u.output_tokens} out ({u.calls} chiamate)."
    )
    cost = summary.cost
    if cost is not None and summary.latencies:
        lines.append(
            f"Costo: {_dollars(cost)}, in media {_dollars(cost / len(summary.latencies))} a frase."
        )
    return "\n".join(lines)


def _dollars(amount: float) -> str:
    return f"${amount:.4f}" if amount < 0.1 else f"${amount:.2f}"


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("deve essere almeno 1")
    return value


@asynccontextmanager
async def _catalog_source(
    settings: Settings, args: argparse.Namespace
) -> AsyncIterator[tuple[Callable[[], Catalog], str, HAClient | None]]:
    """Il catalogo da usare (la casa di prova, o quello di HA tenuto aggiornato),
    la sua descrizione e il client di HA (None con la casa di prova)."""
    if args.casa_di_prova:
        catalog = catalog_from_snapshot(sample_house(), settings.exposure)
        yield (lambda: catalog), "Casa di prova", None
        return
    url, token = settings.ha_websocket_url, settings.require_ha()[1]
    async with HAClient(url, token) as client:
        manager = CatalogManager(client, settings.exposure)
        await manager.start()
        try:
            yield (lambda: manager.catalog), _ha_origin(client, settings), client
        finally:
            await manager.stop()


async def _load_once(settings: Settings, args: argparse.Namespace) -> tuple[Catalog, str]:
    if args.casa_di_prova:
        return catalog_from_snapshot(sample_house(), settings.exposure), "Casa di prova"
    url, token = settings.ha_websocket_url, settings.require_ha()[1]
    async with HAClient(url, token) as client:
        catalog = await load_catalog(client, settings.exposure)
        return catalog, _ha_origin(client, settings)


def _ha_origin(client: HAClient, settings: Settings) -> str:
    """Versione e indirizzo: con la casa vera e quella di prova, si vede quale."""
    host = urlsplit(settings.require_ha()[0]).netloc
    return f"Home Assistant {client.ha_version or '?'} ({host})"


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


def _turn_details(turn: Turn, model: str) -> str:
    lines = []
    if (fast := turn.fast_lane) is not None:
        intent = f"{fast.intent}, " if fast.intent else ""
        elapsed = f"{fast.elapsed * 1000:.0f} ms" if fast.elapsed else "senza chiedere a HA"
        lines.append(
            f"  corsia veloce: usata ({intent}{elapsed})"
            if fast.plan is not None
            else f"  corsia veloce: no, {fast.reason} ({intent}{elapsed})"
        )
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
    if turn.report is not None:
        if turn.report.dry_run:
            lines.append("  esecuzione: solo prova, nessuna azione reale")
        else:
            lines.append("  esecuzione:")
            lines += [
                f"    - {r.entity_id}: {r.before} → {r.after} ({r.status})"
                for r in turn.report.results
            ]
            if turn.report.error:
                lines.append(f"    errore di Home Assistant: {turn.report.error}")
    if turn.agent is not None:
        u = turn.agent.usage
        calls = "1 chiamata" if u.calls == 1 else f"{u.calls} chiamate"
        cost = u.cost(model)
        lines.append(
            f"  agente: {turn.agent.elapsed:.1f} s, {calls}; token: "
            f"{u.input_tokens} in, {u.cache_read_tokens} letti dalla cache, "
            f"{u.cache_write_tokens} scritti in cache, {u.output_tokens} out"
            + (f"; costo {_dollars(cost)}" if cost is not None else "")
            + (f"; strumenti: {', '.join(turn.agent.tools)}" if turn.agent.tools else "")
        )
    return "\n".join(lines)


async def _registro(settings: Settings, args: argparse.Namespace) -> int:
    if settings.audit_path is None:
        print("Il registro è disattivato (BARTIMAEUS_REGISTRO=no).")
        return 0
    entries = deque(AuditLog(settings.audit_path).read(), maxlen=args.ultime)
    if not entries:
        print(f"Il registro {settings.audit_path} è vuoto.")
        return 0
    for entry in entries:
        print(_format_entry(entry))
    return 0


def _format_entry(entry: dict[str, Any]) -> str:
    """Una riga del registro, leggibile. Robusta a righe scritte da versioni diverse."""

    def table(value: Any) -> dict[str, Any]:
        return value if isinstance(value, dict) else {}

    who = str(entry.get("ruolo") or "-")
    if entry.get("stanza"):
        who += f", {entry['stanza']}"
    lines = [f"{entry.get('ora', '?')} [{who}] «{entry.get('frase', '')}» → {entry.get('esito')}"]
    if "errore" in entry:
        lines.append(f"  errore: {entry['errore']}")
    if response := entry.get("risposta"):
        lines.append(f"  risposta: {response}")
    if fast := table(entry.get("corsia_veloce")):
        intent = f" ({fast['intento']})" if fast.get("intento") else ""
        lines.append(
            f"  corsia veloce: usata{intent}"
            if fast.get("usata")
            else f"  corsia veloce: no{intent}, {fast.get('motivo')}"
        )
    for item in table(entry.get("piano")).get("azioni") or []:
        item = table(item)
        data = f" {item['parametri']}" if item.get("parametri") else ""
        targets = ", ".join(map(str, item.get("entita") or []))
        lines.append(f"  piano: {item.get('dominio')}.{item.get('servizio')} → {targets}{data}")
    if policy := table(entry.get("policy")):
        reasons = "; ".join(map(str, policy.get("ragioni") or []))
        lines.append(
            f"  policy: {policy.get('decisione')}, rischio {policy.get('rischio')}"
            + (f" ({reasons})" if reasons else "")
        )
    execution = table(entry.get("esecuzione"))
    if execution and not execution.get("prova"):
        for item in execution.get("entita") or []:
            item = table(item)
            lines.append(
                f"  {item.get('entita')}: {item.get('prima')} → {item.get('dopo')} "
                f"({item.get('verifica')})"
            )
        if execution.get("errore"):
            lines.append(f"  errore di Home Assistant: {execution['errore']}")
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
