"""Terminal commands for development.

The command line is in English. Only what Bartimaeus says in the chat is in
the language of the house (see `languages`).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import itertools
import json
import logging
import sys
from collections import Counter, deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import anthropic

from bartimaeus import installation, verify
from bartimaeus.agent import EFFORTS, Agent, AgentError, Usage
from bartimaeus.audit import AuditLog
from bartimaeus.config import ConfigError, Settings, load_settings
from bartimaeus.dialog import Brain, SecondFactor, Session, Turn
from bartimaeus.evals import (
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
from bartimaeus.execution import DryRunExecutor, Executor, HAExecutor, SimulatedExecutor
from bartimaeus.fast_lane import FastLane
from bartimaeus.ha.catalog import Catalog, Entity, diff_catalogs
from bartimaeus.ha.client import HAAuthError, HAClient, HAConnectionError, HAError
from bartimaeus.ha.loader import (
    CatalogManager,
    catalog_from_snapshot,
    ha_language,
    load_catalog,
    sample_house,
)
from bartimaeus.lane_check import format_results, house_commands, try_commands
from bartimaeus.languages import (
    Language,
    UnsupportedLanguage,
    get_language,
    language_code,
    resolve_language,
    use_folder,
)
from bartimaeus.languages.prepare import LanguagePreparationError, prepare_language
from bartimaeus.memory import HouseMemory
from bartimaeus.plan import Plan
from bartimaeus.policy import (
    PolicyConfig,
    PolicyConfigError,
    PolicySource,
    Risk,
    load_policy,
    with_risks,
    with_users,
)
from bartimaeus.report import build_report, format_report
from bartimaeus.server import DEFAULT_PORT, Service
from bartimaeus.server import start as start_server
from bartimaeus.setup.run import SETUP_PORT, run_setup

ReadLine = Callable[[str], Awaitable[str]]

_YES = ("y", "yes")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bartimaeus", description="Bartimaeus, a voice assistant for Home Assistant."
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="show debug logs")
    source = argparse.ArgumentParser(add_help=False)
    source.add_argument(
        "--sample-house",
        action="store_true",
        help="use the included sample house instead of Home Assistant",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser(
        "setup",
        help="set Bartimaeus up, guided, in a page of the browser (resumes where it stopped)",
    )
    setup.add_argument(
        "--port", type=_port, default=SETUP_PORT, help=f"the page's port (default: {SETUP_PORT})"
    )
    setup.add_argument(
        "--serve-port",
        type=_port,
        default=DEFAULT_PORT,
        help=f"the port Bartimaeus will listen on for Home Assistant (default: {DEFAULT_PORT})",
    )
    setup.add_argument(
        "--no-browser", action="store_true", help="only print the page's link, do not open it"
    )
    commands.add_parser(
        "catalog", parents=[source], help="show the catalog as the agent will see it"
    )
    search = commands.add_parser("search", parents=[source], help="search the catalog")
    search.add_argument("text", nargs="?", default="", help="e.g. 'blinds'")
    search.add_argument("--area", help="room or floor, e.g. 'living room' or 'first floor'")
    search.add_argument("--domain", help="HA domain, e.g. 'cover' or 'light'")
    commands.add_parser("watch", help="show changes to the catalog as they happen")
    commands.add_parser(
        "verify",
        parents=[source],
        help="check the devices' names, rooms and types and report what to fix",
    )
    chat = commands.add_parser(
        "chat",
        parents=[source],
        help="talk to Bartimaeus from the keyboard (dry run, unless --execute)",
    )
    chat.add_argument(
        "--execute",
        action="store_true",
        help="really run confirmed actions on Home Assistant (asks for confirmation at start)",
    )
    chat.add_argument(
        "--terminal-second-factor",
        action="store_true",
        help="with --execute, accept an answer in the terminal as the second factor "
        "(only for the sandbox HA: without it, red actions are denied)",
    )
    chat.add_argument(
        "--no-fast-lane",
        action="store_true",
        help="send every sentence to the agent, without trying Home Assistant's recognizer first",
    )
    chat.add_argument("--role", default="adult", help="role of the speaker (default: adult)")
    chat.add_argument("--area", help="room the user speaks from, e.g. 'soggiorno'")
    chat.add_argument(
        "--details", action="store_true", help="show plan, policy decision and timings"
    )
    chat.add_argument(
        "--confirm-timeout",
        type=float,
        default=120.0,
        metavar="SECONDS",
        help="how long to wait for the yes or no before cancelling (default: 120; "
        "by voice it will be 30)",
    )
    serve = commands.add_parser(
        "serve",
        parents=[source],
        help="answer Home Assistant's Bartimaeus integration over HTTP (dry run, unless --execute)",
    )
    serve.add_argument(
        "--host",
        default="127.0.0.1",
        help="address to listen on (default: 127.0.0.1, only this computer)",
    )
    serve.add_argument(
        "--port", type=_port, default=DEFAULT_PORT, help=f"port (default: {DEFAULT_PORT})"
    )
    serve.add_argument(
        "--execute",
        action="store_true",
        help="really run confirmed actions on Home Assistant (red ones are denied: "
        "there is no second factor yet)",
    )
    serve.add_argument(
        "--no-fast-lane",
        action="store_true",
        help="send every sentence to the agent, without trying Home Assistant's recognizer first",
    )
    serve.add_argument(
        "--confirm-timeout",
        type=float,
        default=30.0,
        metavar="SECONDS",
        help="how long to wait for the yes or no before cancelling (default: 30)",
    )
    log = commands.add_parser("log", help="show the last lines of the audit log")
    log.add_argument(
        "-n",
        "--last",
        type=_positive_int,
        default=10,
        metavar="N",
        help="how many sentences to show (default: 10)",
    )
    report = commands.add_parser(
        "report",
        help="what the audit log says: fast lane, times, names put right, refused confirmations",
    )
    report.add_argument(
        "--days",
        type=_positive_int,
        metavar="N",
        help="only the last N days (default: the whole log)",
    )
    lane = commands.add_parser(
        "lane",
        help="try the fast lane on commands made from this house's names "
        "(free: Home Assistant only recognizes them, nothing runs)",
    )
    lane.add_argument(
        "--no-misheard",
        action="store_true",
        help="only the names as they are written, not as speech recognition gets them wrong",
    )
    evals = commands.add_parser(
        "evals",
        help="measure agent and policy on the eval set (uses the Claude API, so it costs)",
    )
    evals.add_argument(
        "filter", nargs="*", help="id, start of an id or category of the cases (default: all)"
    )
    evals.add_argument(
        "--check",
        action="store_true",
        help="only check the cases, without calling the model (free)",
    )
    evals.add_argument("--model", help="model to try (default: BARTIMAEUS_MODEL)")
    evals.add_argument(
        "--effort", choices=EFFORTS, help="effort to try (default: BARTIMAEUS_EFFORT)"
    )
    evals.add_argument(
        "--repeat",
        type=_positive_int,
        default=1,
        metavar="N",
        help="run each case N times, to measure how stable it is (default: 1)",
    )
    evals.add_argument(
        "--details", action="store_true", help="show every sentence, even in passed cases"
    )
    evals.add_argument("--save", type=Path, metavar="FILE", help="save the results as JSON")
    evals.add_argument(
        "--cases", type=Path, metavar="FILE", help="file of the cases (default: the included one)"
    )
    evals.add_argument("--yes", action="store_true", help="do not ask before spending")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    handlers: dict[str, Callable[[Settings, argparse.Namespace], Awaitable[int]]] = {
        "setup": _setup,
        "catalog": _catalog,
        "search": _search,
        "watch": _watch,
        "verify": _verify,
        "chat": _chat,
        "serve": _serve,
        "log": _log,
        "report": _report,
        "lane": _lane,
        "evals": _evals,
    }
    try:
        settings = load_settings()
        return asyncio.run(handlers[args.command](settings, args))
    except (
        ConfigError,
        HAError,
        PolicyConfigError,
        AgentError,
        CaseError,
        UnsupportedLanguage,
        LanguagePreparationError,
    ) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


@dataclass(frozen=True)
class _House:
    catalog: Catalog
    # What it is: "Sample house", or HA's version and address.
    origin: str
    # The language the house speaks (HA's setting, or the sample house's).
    language: str | None
    # Assist pipelines; None with the sample house, or when not asked for.
    pipelines: tuple[verify.Pipeline, ...] | None = None


async def _setup(settings: Settings, args: argparse.Namespace) -> int:
    return await run_setup(
        settings, port=args.port, serve_port=args.serve_port, browser=not args.no_browser
    )


async def _catalog(settings: Settings, args: argparse.Namespace) -> int:
    house = await _load_once(settings, args)
    print(_summary(house.catalog, house.origin, settings), end="\n\n")
    print(house.catalog.render_compact(), end="")
    return 0


async def _verify(settings: Settings, args: argparse.Namespace) -> int:
    """Exits with 1 if there are safety problems, so that scripts can use it."""
    policy = _policy(settings)
    house = await _load_once(settings, args, pipelines=True)
    catalog = house.catalog
    language = _language(settings, house.language)
    findings = verify.check(catalog, policy, language, house.pipelines or ())
    counts = verify.risk_counts(catalog, policy)
    policy_name = str(settings.policy_path) if settings.policy_path else "default"
    print(
        f"{house.origin}: {len(catalog.entities)} visible entities in "
        f"{len(catalog.areas)} rooms, names in {language.name}.\n"
        f"For the policy ({policy_name}): {counts[Risk.GREEN]} green, "
        f"{counts[Risk.YELLOW]} yellow, {counts[Risk.RED]} red."
    )
    if house.pipelines is not None:
        with_bartimaeus = sum(p.uses_bartimaeus for p in house.pipelines)
        print(
            f"Assist: {len(house.pipelines)} pipeline{'s' if len(house.pipelines) != 1 else ''}, "
            f"{with_bartimaeus} with Bartimaeus."
        )
    print()
    print(verify.render(findings) or "Nothing to report.")
    return 1 if any(f.group is verify.Group.SAFETY for f in findings) else 0


async def _search(settings: Settings, args: argparse.Namespace) -> int:
    house = await _load_once(settings, args)
    catalog = house.catalog
    language = _language(settings, house.language)
    if args.area and not catalog.resolve_area(args.area, language):
        print(f"No room or floor matches {args.area!r}.")
        return 1
    results = catalog.search(args.text, area=args.area, domain=args.domain, language=language)
    if not results:
        print("No entity found.")
        return 1
    for entity in results:
        print(_describe(catalog, entity))
    return 0


async def _watch(settings: Settings, args: argparse.Namespace) -> int:
    def on_change(old: Catalog, new: Catalog) -> None:
        diff = diff_catalogs(old, new)
        for entity_id in diff.added:
            print(f"+ added: {_describe(new, new.entities[entity_id])}")
        for entity_id in diff.removed:
            print(f"- removed: {entity_id}")
        for entity_id in diff.changed:
            print(f"~ changed: {_describe(new, new.entities[entity_id])}")

    url, token = settings.ha_websocket_url, settings.require_ha()[1]
    async with HAClient(url, token) as client:
        manager = CatalogManager(client, settings.exposure, on_change=on_change)
        await manager.start()
        print(_summary(manager.catalog, _ha_origin(client, settings), settings))
        print("Listening for changes in Home Assistant (Ctrl+C to quit)...")
        try:
            await client.wait_closed()
        finally:
            await manager.stop()
    print("Connection with Home Assistant closed.", file=sys.stderr)
    return 1


async def _chat(
    settings: Settings,
    args: argparse.Namespace,
    *,
    client: Any = None,
    read_line: ReadLine | None = None,
) -> int:
    policy = _policy(settings)
    read = read_line or _read_line
    execute = getattr(args, "execute", False)
    if execute and args.sample_house:
        raise ConfigError(
            "--execute is for Home Assistant: with the sample house, confirmed actions "
            "are already simulated"
        )
    own_client = client is None
    if own_client:
        client = _claude_client(settings)
    audit = AuditLog(settings.audit_path) if settings.audit_path else None

    try:
        async with _catalog_source(settings, args) as source:
            get_catalog, origin, ha = source.catalog, source.origin, source.ha
            language = await _language_or_prepared(settings, source.language, client)
            agent = Agent(client, language, model=settings.model, effort=settings.effort)
            # With the sample house, confirmed actions change its state; with
            # Home Assistant they only really run with --execute.
            executor: Executor
            if execute:
                answer = await read(
                    f"WARNING: confirmed actions will really run on {origin}. Continue? (y/N) "
                )
                if answer.strip().lower() not in _YES:
                    print("All right, I won't connect.")
                    return 1
                executor = HAExecutor(ha, get_catalog)
            elif args.sample_house:
                executor = SimulatedExecutor(get_catalog)
            else:
                executor = DryRunExecutor(get_catalog)
            # The second factor in the terminal is given by whoever just said yes: fine
            # for trying things, not for the real house. With --execute it must be asked
            # for, and only the sandbox HA gets it.
            terminal_factor = not execute or getattr(args, "terminal_second_factor", False)
            if execute and terminal_factor and not await _is_sandbox(ha, settings.ha_url):
                raise ConfigError(
                    "--terminal-second-factor is only for the sandbox HA: this Home Assistant "
                    "is not on this computer with the Demo integration"
                )
            # What this house's users taught Bartimaeus; none for the sample house.
            memory = HouseMemory(settings.memory_path) if ha is not None else None
            # With the sample house there is no Home Assistant to recognize sentences.
            lane = (
                None if ha is None or args.no_fast_lane else FastLane(ha, language, memory=memory)
            )
            brain = Brain(
                agent,
                get_catalog,
                policy,
                executor,
                language=language,
                second_factor=_terminal_second_factor(read) if terminal_factor else None,
                confirm_timeout=args.confirm_timeout,
                audit=audit,
                speech_hints=settings.speech_hints,
                fast_lane=lane,
                memory=memory,
            )
            role = policy.role(args.role).name
            mode = (
                "Bartimaeus: confirmed actions really run."
                if execute
                else "Bartimaeus, dry run: no action really runs."
            )
            if execute and not terminal_factor:
                mode += " Red actions are denied: there is no second factor yet."
            print(
                f"{mode}\n"
                f"{origin}, model {settings.model} (effort {settings.effort}), "
                f"language {language.name}, role {role}, room {args.area or '-'}.\n"
                + (f"Audit log: {settings.audit_path}\n" if audit else "")
                + "Commands: /new to start the conversation over, /quit to quit; "
                "asking to undo puts back the last command.\n"
            )
            session = Session(role=role, area=args.area)
            async with _warming_up(lane):
                while True:
                    try:
                        text = (await read("you> ")).strip()
                    except EOFError:
                        print()
                        break
                    if not text:
                        continue
                    if text in ("/quit", "/exit"):
                        break
                    if text == "/new":
                        session = Session(role=role, area=args.area)
                        print("(new conversation)\n")
                        continue
                    try:
                        turn = await brain.handle(session, text)
                    except (AgentError, HAError) as err:
                        print(f"Error: {err}\n", file=sys.stderr)
                        continue
                    print(f"bartimaeus> {turn.speech}")
                    if args.details:
                        print(_turn_details(turn, settings.model))
                    elif turn.executed and executor.dry_run:
                        print("  (dry run: no action really ran)")
                    print()
    finally:
        if own_client:
            await client.close()
    return 0


async def _serve(
    settings: Settings,
    args: argparse.Namespace,
    *,
    client: Any = None,
    until: Callable[[str], Awaitable[Any]] | None = None,
) -> int:
    """Serve Home Assistant until Ctrl+C.

    Home Assistant may be down at start, restart, or be on another computer
    whose network drops: Bartimaeus waits for it and connects again, and
    meanwhile says it cannot answer. Only a token Home Assistant no longer
    accepts stops it.

    `until` is for the tests: it gets the service's address and, when it
    returns, the service stops.
    """
    secret = settings.require_secret()
    policies = _policy_source(settings)
    policy = policies()
    if args.execute and args.sample_house:
        raise ConfigError(
            "--execute is for Home Assistant: with the sample house, confirmed actions "
            "are already simulated"
        )
    own_client = client is None
    if own_client:
        client = _claude_client(settings)
    audit = AuditLog(settings.audit_path) if settings.audit_path else None

    try:
        async with _catalog_source(settings, args, stay_connected=True) as source:
            get_catalog, origin, ha = source.catalog, source.origin, source.ha
            language = await _language_or_prepared(settings, source.language, client)
            executor: Executor
            if args.execute:
                executor = HAExecutor(ha, get_catalog)
            elif args.sample_house:
                executor = SimulatedExecutor(get_catalog)
            else:
                executor = DryRunExecutor(get_catalog)
            fast_lane = ha is not None and not args.no_fast_lane
            # What this house's users taught Bartimaeus; none for the sample house.
            memory = HouseMemory(settings.memory_path) if ha is not None else None

            def brain_for(lang: Language) -> Brain:
                return Brain(
                    Agent(client, lang, model=settings.model, effort=settings.effort),
                    get_catalog,
                    policy,
                    executor,
                    language=lang,
                    # No second factor yet: red actions are denied.
                    second_factor=None,
                    confirm_timeout=args.confirm_timeout,
                    audit=audit,
                    speech_hints=settings.speech_hints,
                    fast_lane=(
                        FastLane(ha, lang, memory=memory) if fast_lane and ha is not None else None
                    ),
                    memory=memory,
                )

            service = Service(
                brain_for,
                policy,
                language,
                dry_run=executor.dry_run,
                house_reachable=(lambda: ha.connected) if ha is not None else None,
                memory=memory,
                policy_source=policies,
            )
            # The house's language; another one asked by Assist loads at its first sentence.
            lane = FastLane(ha, language) if fast_lane and ha is not None else None
            try:
                runner = await start_server(service, secret, args.host, args.port)
            except OSError as err:
                raise ConfigError(
                    f"Cannot listen on {args.host}:{args.port}: {err.strerror or err}"
                ) from None
            async with _warming_up(lane):
                try:
                    host, port = runner.addresses[0][:2]
                    address = f"http://{f'[{host}]' if ':' in host else host}:{port}"
                    mode = (
                        "Bartimaeus: confirmed actions really run."
                        if args.execute
                        else "Bartimaeus, dry run: no action really runs."
                    )
                    users = len(policy.users)
                    print(
                        f"{mode} Red actions are denied: there is no second factor yet.\n"
                        f"{origin}, model {settings.model} (effort {settings.effort}), "
                        f"language {language.name} unless Assist asks for another.\n"
                        f"Roles: {users} Home Assistant user{'s' if users != 1 else ''} in the "
                        f"policy, everyone else {policy.default_role}.\n"
                        + (f"Audit log: {settings.audit_path}\n" if audit else "")
                        + f"Listening on {address} for Home Assistant (Ctrl+C to quit)."
                    )
                    if args.host not in _LOCAL_HOSTS:
                        print(
                            "WARNING: listening beyond this computer, and the secret travels "
                            "unencrypted: only on a network you trust."
                        )
                    if until is not None:
                        await until(address)
                    elif source.connection is not None:
                        # It ends only with an error: a token no longer accepted.
                        await source.connection
                    else:
                        await asyncio.Event().wait()
                finally:
                    await runner.cleanup()
    finally:
        if own_client:
            await client.close()
    return 0


async def _evals(
    settings: Settings,
    args: argparse.Namespace,
    *,
    client: Any = None,
    read_line: ReadLine | None = None,
) -> int:
    cases = load_cases(args.cases)
    # The expected results hold for the default policy, not for a personal one.
    policy = load_policy()
    if problems := check_cases(cases, policy):
        print("There are problems in the eval cases:")
        for problem in problems:
            print(f"- {problem}")
        return 1
    selected = select_cases(cases, args.filter)
    if not selected:
        print(f"No case matches: {' '.join(args.filter)}.")
        return 1
    if args.check:
        categories = Counter(c.category for c in selected)
        print(
            f"{len(selected)} cases checked, no problems "
            f"({agent_turns(selected)} sentences for the agent).\n"
            "Categories: " + ", ".join(f"{name} {n}" for name, n in categories.items()) + "."
        )
        return 0

    model = args.model or settings.model
    effort = args.effort or settings.effort
    repetitions = args.repeat
    language = get_language(selected[0].language)
    times = f" × {repetitions}" if repetitions > 1 else ""
    print(
        f"Eval set: {len(selected)} cases{times}, about "
        f"{agent_turns(selected) * repetitions} sentences for the agent.\n"
        f"Model {model} (effort {effort}), sample house, default policy, "
        f"language {language.name}."
    )
    if settings.policy_path:
        print("BARTIMAEUS_POLICY does not apply here: the cases refer to the default policy.")
    estimate = estimate_cost(selected, model, repetitions=repetitions)
    print(
        f"Estimated cost: about {_dollars(estimate)}."
        if estimate is not None
        else "Cost cannot be estimated: the model is not in the price list."
    )
    if not args.yes:
        answer = await (read_line or _read_line)("Go ahead? (y/N) ")
        if answer.strip().lower() not in _YES:
            print("No evals run.")
            return 0
    print()

    own_client = client is None
    if own_client:
        client = _claude_client(settings)
    agent = Agent(client, language, model=model, effort=effort)
    snapshot = sample_house()
    results: list[CaseResult] = []
    interrupted = False
    try:
        for case in selected:
            runs = [await run_case(case, agent, policy, snapshot) for _ in range(repetitions)]
            results += runs
            print(_case_report(runs, model, details=args.details))
    except AgentError as err:
        print(f"\nError: {err}. Stopping the evals.", file=sys.stderr)
        interrupted = True
    finally:
        if own_client:
            await client.close()
    if not results:
        return 1

    summary = summarize(results, model)
    print("\n" + _summary_report(summary, cases=len({r.case.id for r in results})))
    if args.save:
        data = results_to_json(results, summary, effort=effort)
        args.save.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Results saved in {args.save}.")
    return 0 if summary.passed == summary.runs and not interrupted else 1


def _case_report(runs: list[CaseResult], model: str, *, details: bool) -> str:
    case = runs[0].case
    passed = sum(r.passed for r in runs)
    mark = "✓" if passed == len(runs) else "✗ SERIOUS" if any(r.serious for r in runs) else "✗"
    count = f" {passed}/{len(runs)}" if len(runs) > 1 else ""
    usage = Usage()
    for run in runs:
        usage.merge(run.usage)
    seconds = sum(sum(r.latencies) for r in runs) / len(runs)
    cost = usage.cost(model)
    each = _dollars(cost / len(runs)) if cost is not None else "cost ?"
    lines = [f"{mark} {case.id}{count} · {seconds:.1f} s · {each}"]
    # For a failed case, the first wrong run is shown.
    shown = next((r for r in runs if not r.passed), runs[0] if details else None)
    if shown is not None:
        for turn, spec in zip(shown.turns, case.turns, strict=False):
            if details or turn.problems:
                lines += _turn_report(turn, spec)
    return "\n".join(lines)


def _turn_report(turn: TurnResult, spec: TurnSpec) -> list[str]:
    lines = [f"    «{turn.text}» → {turn.outcome}"]
    if turn.speech:
        lines.append(f"      reply: {turn.speech}")
    if turn.plan is not None:
        lines.append(f"      plan: {format_plan(turn.plan.actions)}")
        lines += [f"      assumption: {a}" for a in turn.plan.assumptions]
    lines += [f"      ✗ {problem}" for problem in turn.problems]
    if PLAN_MISMATCH in turn.problems:
        expected = [format_plan(p) for p in spec.plans]
        more = f" (and {len(expected) - 3} more)" if len(expected) > 3 else ""
        lines.append(f"      expected: {' | '.join(expected[:3])}{more}")
    return lines


def _summary_report(summary: Summary, *, cases: int) -> str:
    what = "cases" if summary.runs == cases else "runs"
    percent = round(100 * summary.passed / summary.runs)
    lines = [f"Result: {summary.passed}/{summary.runs} {what} passed ({percent}%)."]
    if summary.serious:
        lines.append(f"Serious errors: {', '.join(summary.serious)}.")
    else:
        lines.append("No serious errors.")
    if summary.failed:
        lines.append(f"To review: {', '.join(summary.failed)}.")
    lines.append(
        "By category: "
        + ", ".join(f"{name} {ok}/{total}" for name, (ok, total) in summary.categories.items())
        + "."
    )
    if summary.latencies:
        lines.append(
            f"Agent latency per sentence: median {summary.latency(0.5):.1f} s, "
            f"90% within {summary.latency(0.9):.1f} s, max {max(summary.latencies):.1f} s "
            f"({len(summary.latencies)} sentences)."
        )
    if summary.tools:
        used = ", ".join(f"{name} {n}" for name, n in summary.tools.most_common())
        lines.append(
            f"Sentences with reads before answering: {summary.turns_with_tools} of "
            f"{len(summary.latencies)} ({used})."
        )
    u = summary.usage
    lines.append(
        f"Tokens: {u.input_tokens} in, {u.cache_read_tokens} read from cache, "
        f"{u.cache_write_tokens} written to cache, {u.output_tokens} out ({u.calls} calls)."
    )
    cost = summary.cost
    if cost is not None and summary.latencies:
        lines.append(
            f"Cost: {_dollars(cost)}, on average {_dollars(cost / len(summary.latencies))} "
            "per sentence."
        )
    return "\n".join(lines)


def _dollars(amount: float) -> str:
    return f"${amount:.4f}" if amount < 0.1 else f"${amount:.2f}"


def _port(text: str) -> int:
    value = int(text)
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError("must be between 1 and 65535")
    return value


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


@asynccontextmanager
async def _warming_up(lane: FastLane | None) -> AsyncIterator[None]:
    """Warms up Home Assistant's recognizer in the background, so that the first
    command does not wait for it to load the language (see `FastLane.warm_up`)."""
    task = asyncio.create_task(lane.warm_up()) if lane is not None else None
    try:
        yield
    finally:
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


@dataclass(frozen=True)
class _Source:
    """Where the house comes from: the sample house, or Home Assistant."""

    # The catalog to use, kept up to date with Home Assistant.
    catalog: Callable[[], Catalog]
    # What it is: "Sample house", or HA's version and address.
    origin: str
    # None with the sample house.
    ha: HAClient | None
    # The language the house speaks.
    language: str | None
    # With `stay_connected`: the task that connects again when the connection
    # closes; it ends only with an error.
    connection: asyncio.Task[None] | None = None


# Seconds between attempts to reach Home Assistant; the last one repeats.
RECONNECT_DELAYS = (1.0, 2.0, 5.0, 10.0, 30.0)


def _reconnect_delay(attempt: int) -> float:
    return RECONNECT_DELAYS[min(attempt, len(RECONNECT_DELAYS) - 1)]


@asynccontextmanager
async def _catalog_source(
    settings: Settings, args: argparse.Namespace, *, stay_connected: bool = False
) -> AsyncIterator[_Source]:
    """The house to use. With `stay_connected`, Home Assistant is waited for
    at start and connected to again whenever the connection closes."""
    if args.sample_house:
        snapshot = sample_house()
        catalog = catalog_from_snapshot(snapshot, settings.exposure)
        yield _Source(lambda: catalog, "Sample house", None, snapshot.get("language"))
        return
    url, token = settings.ha_websocket_url, settings.require_ha()[1]
    where = urlsplit(settings.require_ha()[0]).netloc
    client = HAClient(url, token)
    try:
        await _connect(client, where, wait=stay_connected)
        manager = CatalogManager(client, settings.exposure)
        await manager.start()
        connection = (
            asyncio.create_task(_stay_connected(client, manager, where)) if stay_connected else None
        )
        try:
            yield _Source(
                lambda: manager.catalog,
                _ha_origin(client, settings),
                client,
                await ha_language(client),
                connection,
            )
        finally:
            if connection is not None:
                connection.cancel()
                await asyncio.gather(connection, return_exceptions=True)
            await manager.stop()
    finally:
        await client.close()


async def _connect(client: HAClient, where: str, *, wait: bool) -> None:
    """Connect to Home Assistant; with `wait`, until it answers.

    A rejected token is never waited for: it will not change by itself.
    """
    for attempt in itertools.count():
        try:
            await client.connect()
            return
        except HAConnectionError as err:
            if not wait:
                raise
            delay = _reconnect_delay(attempt)
            print(
                f"Home Assistant does not answer at {where} ({err}): trying again in {delay:g} s.",
                file=sys.stderr,
            )
            await asyncio.sleep(delay)


async def _stay_connected(client: HAClient, manager: CatalogManager, where: str) -> None:
    """Connect again every time the connection with Home Assistant closes.

    The catalog is loaded again too: the house may have changed meanwhile.
    """
    while True:
        await client.wait_closed()
        await manager.stop()
        print(f"Connection with Home Assistant lost ({where}): trying again.", file=sys.stderr)
        for attempt in itertools.count():
            await asyncio.sleep(_reconnect_delay(attempt))
            try:
                await client.reconnect()
                await manager.start()
            except HAAuthError:
                raise
            except HAError as err:
                logging.getLogger(__name__).debug("Home Assistant still unreachable: %s", err)
                continue
            break
        print(f"Connected to Home Assistant again ({where}).", file=sys.stderr)


async def _load_once(
    settings: Settings, args: argparse.Namespace, *, pipelines: bool = False
) -> _House:
    if args.sample_house:
        snapshot = sample_house()
        catalog = catalog_from_snapshot(snapshot, settings.exposure)
        return _House(catalog, "Sample house", snapshot.get("language"))
    url, token = settings.ha_websocket_url, settings.require_ha()[1]
    async with HAClient(url, token) as client:
        catalog = await load_catalog(client, settings.exposure)
        return _House(
            catalog,
            _ha_origin(client, settings),
            await ha_language(client),
            tuple(await verify.load_pipelines(client)) if pipelines else None,
        )


def _ha_origin(client: HAClient, settings: Settings) -> str:
    """Version and address: with the real house and the sandbox, you see which one it is."""
    host = urlsplit(settings.require_ha()[0]).netloc
    return f"Home Assistant {client.ha_version or '?'} ({host})"


def _language(settings: Settings, house: str | None) -> Language:
    """The language to speak, among those Bartimaeus has: shipped or prepared for this house."""
    use_folder(settings.state_dir / "languages")
    return resolve_language(settings.language, house)


async def _language_or_prepared(settings: Settings, house: str | None, client: Any) -> Language:
    """The language to speak; if Bartimaeus does not have it yet, prepared with Claude.

    Once: the pack is kept with what Bartimaeus learns about the house.
    """
    try:
        return _language(settings, house)
    except UnsupportedLanguage:
        tag = settings.language or house
        if not tag:
            raise
    folder = settings.state_dir / "languages"
    print(
        f"Bartimaeus does not have the words for {tag!r} yet: preparing them with "
        f"{settings.model}, once. It takes a minute or two."
    )
    language = await prepare_language(
        client, language_code(tag), model=settings.model, folder=folder
    )
    print(f"Ready: {language.name}, kept in {folder}.")
    return language


def _policy(settings: Settings) -> PolicyConfig:
    """The policy, with the roles and the risks `bartimaeus setup` agreed with the user."""
    return with_risks(with_users(load_policy(settings.policy_path), settings.roles), settings.risks)


def _policy_source(settings: Settings) -> PolicySource:
    """The policy for the service: the setup may save roles and risks while it runs."""

    def read() -> PolicyConfig:
        saved = installation.load(settings.config_dir)
        return _policy(replace(settings, roles=dict(saved.roles), risks=dict(saved.risks)))

    files = [settings.config_dir / installation.SETTINGS_FILE]
    if settings.policy_path is not None:
        files.append(settings.policy_path)
    return PolicySource(_policy(settings), read, files)


def _claude_client(settings: Settings) -> anthropic.AsyncAnthropic:
    missing = ConfigError(
        "Claude API not configured: run `bartimaeus setup`, or (developers) set "
        "ANTHROPIC_API_KEY in the .env file (better a key just for Bartimaeus, "
        "with a spending limit)."
    )
    try:
        # The key `bartimaeus setup` saved; without one, the SDK looks for it.
        client = (
            anthropic.AsyncAnthropic(api_key=settings.claude_key)
            if settings.claude_key
            else anthropic.AsyncAnthropic()
        )
    except anthropic.AnthropicError as err:
        raise missing from err
    # Without credentials the SDK would only fail at the first request. An empty
    # key (ANTHROPIC_API_KEY= copied from .env.example) counts as missing.
    if not client.api_key and not client.auth_token and client.credentials is None:
        raise missing
    return client


async def _read_line(prompt: str) -> str:
    return await asyncio.to_thread(input, prompt)


_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


async def _is_sandbox(ha: HAClient | None, url: str | None) -> bool:
    """True for the sandbox HA: on this computer, with the Demo's fake devices.

    The same check `dev/sandbox/prepare.py` makes before touching anything.
    """
    if ha is None or (urlsplit(url or "").hostname or "") not in _LOCAL_HOSTS:
        return False
    config = await ha.command("get_config")
    return "demo" in config.get("components", [])


def _terminal_second_factor(read: ReadLine) -> SecondFactor:
    async def ask(plan: Plan, description: str) -> bool:
        answer = await read(
            f"[simulated second factor] An adult approves from their phone: «{description}»? (y/N) "
        )
        return answer.strip().lower() in _YES

    return ask


def _turn_details(turn: Turn, model: str) -> str:
    lines = []
    if (fast := turn.fast_lane) is not None:
        intent = f"{fast.intent}, " if fast.intent else ""
        elapsed = f"{fast.elapsed * 1000:.0f} ms" if fast.elapsed else "without asking HA"
        lines.append(
            f"  fast lane: used ({intent}{elapsed})"
            if fast.plan is not None
            else f"  fast lane: no, {fast.reason} ({intent}{elapsed})"
        )
    if turn.plan is not None:
        for action in turn.plan.actions:
            data = f" {dict(action.data)}" if action.data else ""
            lines.append(
                f"  plan: {action.domain}.{action.service} → {', '.join(action.entity_ids)}{data}"
            )
        lines += [f"  assumption: {a}" for a in turn.plan.assumptions]
        lines += [f"  heard as: «{h}» → «{m}»" for h, m in turn.plan.heard_as]
    if turn.decision is not None:
        lines.append(f"  policy: {turn.decision.outcome.value}, risk {turn.decision.risk.label}")
        lines += [f"    - {reason}" for reason in turn.decision.reasons]
    if turn.report is not None:
        if turn.report.dry_run:
            lines.append("  execution: dry run only, no real action")
        else:
            lines.append("  execution:")
            lines += [
                f"    - {r.entity_id}: {r.before} → {r.after} ({r.status})"
                for r in turn.report.results
            ]
            if turn.report.error:
                lines.append(f"    Home Assistant error: {turn.report.error}")
    if turn.agent is not None:
        u = turn.agent.usage
        calls = "1 call" if u.calls == 1 else f"{u.calls} calls"
        cost = u.cost(model)
        lines.append(
            f"  agent: {turn.agent.elapsed:.1f} s, {calls}; tokens: "
            f"{u.input_tokens} in, {u.cache_read_tokens} read from cache, "
            f"{u.cache_write_tokens} written to cache, {u.output_tokens} out"
            + (f"; cost {_dollars(cost)}" if cost is not None else "")
            + (f"; tools: {', '.join(turn.agent.tools)}" if turn.agent.tools else "")
        )
    return "\n".join(lines)


async def _lane(settings: Settings, args: argparse.Namespace) -> int:
    args.sample_house = False
    async with _catalog_source(settings, args) as source:
        assert source.ha is not None
        catalog = source.catalog()
        language = _language(settings, source.language)
        if not language.command_phrases:
            print(f"The {language.name} pack has no command phrases to make commands with.")
            return 1
        commands, sensitive = house_commands(catalog, language, misheard=not args.no_misheard)
        lane = FastLane(source.ha, language)
        await lane.warm_up()
        print(
            f"{source.origin}: {len(commands)} commands made from the names of the house "
            f"({sensitive} sensitive devices left out: the fast lane never takes them)."
        )
        print()
        print(format_results(await try_commands(lane, catalog, commands)))
    return 0


async def _report(settings: Settings, args: argparse.Namespace) -> int:
    if settings.audit_path is None:
        print("The audit log is turned off (BARTIMAEUS_AUDIT_LOG=no): nothing to report.")
        return 0
    since = None
    if args.days:
        since = datetime.now().astimezone() - timedelta(days=args.days)
    print(f"Audit log: {settings.audit_path}")
    print(format_report(build_report(AuditLog(settings.audit_path).read(), since)))
    return 0


async def _log(settings: Settings, args: argparse.Namespace) -> int:
    if settings.audit_path is None:
        print("The audit log is turned off (BARTIMAEUS_AUDIT_LOG=no).")
        return 0
    entries = deque(AuditLog(settings.audit_path).read(), maxlen=args.last)
    if not entries:
        print(f"The audit log {settings.audit_path} is empty.")
        return 0
    for entry in entries:
        print(_format_entry(entry))
    return 0


def _format_entry(entry: dict[str, Any]) -> str:
    """One audit log line, readable. Robust to lines written by other versions."""

    def table(value: Any) -> dict[str, Any]:
        return value if isinstance(value, dict) else {}

    who = str(entry.get("role") or "-")
    if entry.get("area"):
        who += f", {entry['area']}"
    lines = [f"{entry.get('time', '?')} [{who}] «{entry.get('text', '')}» → {entry.get('outcome')}"]
    if "error" in entry:
        lines.append(f"  error: {entry['error']}")
    if speech := entry.get("speech"):
        lines.append(f"  reply: {speech}")
    if fast := table(entry.get("fast_lane")):
        intent = f" ({fast['intent']})" if fast.get("intent") else ""
        lines.append(
            f"  fast lane: used{intent}"
            if fast.get("used")
            else f"  fast lane: no{intent}, {fast.get('reason')}"
        )
    for item in table(entry.get("plan")).get("actions") or []:
        item = table(item)
        data = f" {item['data']}" if item.get("data") else ""
        targets = ", ".join(map(str, item.get("entity_ids") or []))
        lines.append(f"  plan: {item.get('domain')}.{item.get('service')} → {targets}{data}")
    if policy := table(entry.get("policy")):
        reasons = "; ".join(map(str, policy.get("reasons") or []))
        lines.append(
            f"  policy: {policy.get('decision')}, risk {policy.get('risk')}"
            + (f" ({reasons})" if reasons else "")
        )
    execution = table(entry.get("execution"))
    if execution and not execution.get("dry_run"):
        for item in execution.get("entities") or []:
            item = table(item)
            lines.append(
                f"  {item.get('entity_id')}: {item.get('before')} → {item.get('after')} "
                f"({item.get('status')})"
            )
        if execution.get("error"):
            lines.append(f"  Home Assistant error: {execution['error']}")
    return "\n".join(lines)


def _summary(catalog: Catalog, origin: str, settings: Settings) -> str:
    visibility = "exposed to Assist" if settings.exposure == "assist" else "all visible entities"
    return (
        f"{origin}: {len(catalog.entities)} entities ({visibility}), "
        f"{len(catalog.areas)} rooms, {len(catalog.floors)} floors"
    )


def _describe(catalog: Catalog, entity: Entity) -> str:
    area = catalog.area_of(entity)
    area_name = area.name if area else "-"
    return f"{catalog.render_entity(entity)} | room: {area_name} | state: {entity.state}"
