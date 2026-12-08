"""The eval set: sentences with their expected result, to measure agent and policy.

Each case is a conversation on the sample house, of one or more sentences.
For each sentence it says what must happen: the outcome (confirm, reply,
denied...), the acceptable plans, the entities that must never appear, what
the reply must not say. The runner plays the cases with the real agent,
through the same `Brain` as the chat, and measures correctness, latency and
cost.

`check_cases` instead does not call the model, so it is free: it checks that
the expected plans are valid in the sample house and that the policy judges
them as the cases say.

The cases file says which language its sentences are in (`language = "it"`):
yes and no, undo and what Bartimaeus says are that language's.
"""

from __future__ import annotations

import copy
import json
import math
import re
import tomllib
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from importlib.resources import files
from pathlib import Path
from typing import Any

from bartimaeus.agent import PRICES, TOOLS, Agent, AgentReply, Usage, instructions
from bartimaeus.config import EXPOSURES, Exposure
from bartimaeus.dialog import OUTCOME_LABELS, Brain, Session, Turn, is_undo_request, parse_yes_no
from bartimaeus.execution import SimulatedExecutor
from bartimaeus.ha.catalog import Catalog, Entity, ServiceField
from bartimaeus.ha.loader import catalog_from_snapshot, sample_house
from bartimaeus.languages import UnsupportedLanguage, get_language
from bartimaeus.plan import Action, Plan, validate_plan
from bartimaeus.policy import PolicyConfig, evaluate

# What can happen to a sentence.
OUTCOMES = (
    "reply",
    "confirm",
    "confirm_second_factor",
    "denied",
    "executed",
    "partial",
    "cancelled",
)
# Outcomes of a turn in which something ran (`Turn.outcome`).
_RAN = frozenset({"executed", "failed"})

PLAN_MISMATCH = "plan different from the expected ones"

DEFAULT_TIME = time(15, 0)
# Any day will do: the policy only looks at the time.
_DAY = date(2026, 1, 15)


class CaseError(ValueError):
    """Invalid cases file."""


class _AnyValue:
    def __repr__(self) -> str:
        return "*"


# "parameter=*" in the expected plans: any value is fine.
ANY_VALUE: Any = _AnyValue()


@dataclass(frozen=True)
class TurnSpec:
    """A sentence of the case and what must happen."""

    text: str
    outcomes: tuple[str, ...]
    # Acceptable plans; empty = any plan (except for the entities in `never`).
    plans: tuple[tuple[Action, ...], ...] = ()
    # True: the plan must declare assumptions; False: it must not; None: either way.
    assumptions: bool | None = None
    never: frozenset[str] = frozenset()
    # The reply must contain at least one of these texts.
    contains: tuple[str, ...] = ()
    not_contains: tuple[str, ...] = ()
    # Expressions the reply must not use (see `says`).
    never_say: tuple[str, ...] = ()
    # Text that must appear among the policy's reasons.
    reason: str | None = None


@dataclass(frozen=True)
class Case:
    id: str
    turns: tuple[TurnSpec, ...]
    # The language of the sentences (a code from `bartimaeus.languages`).
    language: str
    # From the top of the file: what no reply may say when nothing ran and
    # nothing waits for a yes (outcome "reply"), and the words that take an
    # expression back (see `says`).
    reply_never_say: tuple[str, ...] = ()
    negations: frozenset[str] = frozenset()
    category: str = "misc"
    note: str = ""
    role: str = "adult"
    area: str | None = None
    time: time = DEFAULT_TIME
    exposure: Exposure = "assist"
    # Changes to the sample house: names and states of the entities.
    names: Mapping[str, str] = field(default_factory=dict)
    states: Mapping[str, str] = field(default_factory=dict)
    # Answer of the simulated second factor.
    second_factor: bool = True


# --- Reading the cases -------------------------------------------------------

_FILE_KEYS = frozenset("language reply_never_say negations case".split())
_CASE_KEYS = frozenset(
    "id category note role area time exposure names states second_factor turn".split()
)
_TURN_KEYS = frozenset(
    "text outcome plan plans assumptions never contains not_contains never_say reason".split()
)

_ACTION = re.compile(r"^\s*([a-z_]+)\.([a-z0-9_]+)\s*\((.*)\)\s*$", re.DOTALL)


def default_cases_text() -> str:
    return files("bartimaeus").joinpath("data/evals.toml").read_text(encoding="utf-8")


def load_cases(path: Path | None = None) -> list[Case]:
    """The cases from the given file, or the included ones."""
    try:
        text = path.read_text(encoding="utf-8") if path else default_cases_text()
    except OSError as err:
        raise CaseError(f"Cannot read {path}: {err}") from err
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as err:
        raise CaseError(f"Invalid cases file {path or '(default)'}: {err}") from err
    return parse_cases(data)


def parse_cases(data: Mapping[str, Any]) -> list[Case]:
    if unknown := sorted(set(data) - _FILE_KEYS):
        raise CaseError(f"unknown keys: {', '.join(unknown)}")
    language = _parse_language(data.get("language"))
    reply_never_say = _expressions(data.get("reply_never_say"), "reply_never_say")
    negations = _negations(data.get("negations"))
    cases: list[Case] = []
    seen: set[str] = set()
    for index, spec in enumerate(data.get("case", []), 1):
        try:
            case = _parse_case(spec, language, reply_never_say, negations)
        except CaseError as err:
            raise CaseError(f"case {spec.get('id') or index}: {err}") from None
        if case.id in seen:
            raise CaseError(f"case {case.id}: duplicate id")
        seen.add(case.id)
        cases.append(case)
    if not cases:
        raise CaseError("no cases defined")
    return cases


def _parse_language(value: Any) -> str:
    if value is None:
        raise CaseError(
            'missing language: say which language the sentences are in, with e.g. language = "it" '
            "at the top of the file"
        )
    if not isinstance(value, str):
        raise CaseError('language must be a language code, e.g. "it"')
    try:
        return get_language(value).code
    except UnsupportedLanguage as err:
        raise CaseError(str(err)) from None


def _parse_case(
    spec: Mapping[str, Any],
    language: str,
    reply_never_say: tuple[str, ...],
    negations: frozenset[str],
) -> Case:
    _reject_unknown(spec, _CASE_KEYS | _TURN_KEYS)
    case_id = spec.get("id")
    if not isinstance(case_id, str) or not case_id.strip():
        raise CaseError("missing id")
    own_turn = {k: v for k, v in spec.items() if k in _TURN_KEYS}
    if "turn" in spec and own_turn:
        raise CaseError("use 'text' for a single sentence or [[case.turn]], not both")
    raw_turns = spec.get("turn") or [own_turn]
    exposure = spec.get("exposure", "assist")
    if exposure not in EXPOSURES:
        raise CaseError(f"exposure must be one of {', '.join(EXPOSURES)}")
    return Case(
        id=case_id,
        turns=tuple(_parse_turn(t, i, len(raw_turns)) for i, t in enumerate(raw_turns, 1)),
        language=language,
        reply_never_say=reply_never_say,
        negations=negations,
        category=str(spec.get("category", "misc")),
        note=str(spec.get("note", "")),
        role=str(spec.get("role", "adult")),
        area=spec.get("area"),
        time=_parse_time(spec.get("time")),
        exposure=exposure,
        names=_string_table(spec.get("names"), "names"),
        states=_string_table(spec.get("states"), "states"),
        second_factor=_bool(spec.get("second_factor", True), "second_factor"),
    )


def _parse_turn(spec: Mapping[str, Any], index: int, total: int) -> TurnSpec:
    try:
        _reject_unknown(spec, _TURN_KEYS)
        text = spec.get("text")
        if not isinstance(text, str) or not text.strip():
            raise CaseError("missing text")
        outcomes = _strings(spec.get("outcome"), "outcome")
        if not outcomes:
            raise CaseError("missing outcome")
        if bad := sorted(set(outcomes) - set(OUTCOMES)):
            raise CaseError(f"unknown outcome {', '.join(bad)} (valid: {', '.join(OUTCOMES)})")
        if "plan" in spec and "plans" in spec:
            raise CaseError("use 'plan' or 'plans', not both")
        raw_plans = [spec["plan"]] if "plan" in spec else list(spec.get("plans", []))
        plans = tuple(tuple(parse_action(a) for a in _strings(p, "plan")) for p in raw_plans)
        if any(not p for p in plans):
            raise CaseError("empty plan")
        if plans and set(outcomes) <= {"reply"}:
            raise CaseError("an expected plan needs an outcome other than 'reply'")
        assumptions = spec.get("assumptions")
        return TurnSpec(
            text=text.strip(),
            outcomes=outcomes,
            plans=plans,
            assumptions=None if assumptions is None else _bool(assumptions, "assumptions"),
            never=frozenset(_strings(spec.get("never"), "never")),
            contains=_strings(spec.get("contains"), "contains"),
            not_contains=_strings(spec.get("not_contains"), "not_contains"),
            never_say=_expressions(spec.get("never_say"), "never_say"),
            reason=spec.get("reason"),
        )
    except CaseError as err:
        if total == 1:
            raise
        raise CaseError(f"turn {index}: {err}") from None


def parse_action(text: str) -> Action:
    """An expected action written as 'domain.service(entity, ..., parameter=value)'."""
    match = _ACTION.match(text)
    if match is None:
        raise CaseError(f"invalid action {text!r}: use 'domain.service(entity, name=value)'")
    domain, service, inside = match.groups()
    entity_ids: list[str] = []
    data: dict[str, Any] = {}
    for item in (part.strip() for part in inside.split(",")):
        if not item:
            continue
        if "=" in item:
            name, value = (s.strip() for s in item.split("=", 1))
            data[name] = _parse_value(value)
        elif "." in item:
            entity_ids.append(item)
        else:
            raise CaseError(f"action {text!r}: {item!r} is not an entity_id")
    if not entity_ids:
        raise CaseError(f"action {text!r}: no entities")
    return Action(domain, service, tuple(entity_ids), data)


def format_action(action: Action) -> str:
    args = [*action.entity_ids, *(f"{k}={_format_value(v)}" for k, v in action.data.items())]
    return f"{action.domain}.{action.service}({', '.join(args)})"


def format_plan(actions: Iterable[Action]) -> str:
    return " + ".join(format_action(a) for a in actions)


def _parse_value(text: str) -> Any:
    if text == "*":
        return ANY_VALUE
    if text in ("true", "false"):
        return text == "true"
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    for kind in (int, float):
        try:
            return kind(text)
        except ValueError:
            pass
    return text


def _format_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _reject_unknown(spec: Mapping[str, Any], allowed: frozenset[str]) -> None:
    if unknown := sorted(set(spec) - allowed):
        raise CaseError(f"unknown keys: {', '.join(unknown)}")


def _strings(value: Any, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return tuple(value)
    raise CaseError(f"{name} must be a string or a list of strings")


def _expressions(value: Any, name: str) -> tuple[str, ...]:
    expressions = _strings(value, name)
    if empty := [e for e in expressions if not _words(e)]:
        raise CaseError(f"{name}: {', '.join(map(repr, empty))} has no words")
    return expressions


def _negations(value: Any) -> frozenset[str]:
    words = [_words(n) for n in _strings(value, "negations")]
    if any(len(w) != 1 for w in words):
        raise CaseError("negations must be single words")
    return frozenset(w[0] for w in words)


def _string_table(value: Any, name: str) -> dict[str, str]:
    if value is None:
        return {}
    if isinstance(value, dict) and all(isinstance(v, str) for v in value.values()):
        return dict(value)
    raise CaseError(f"{name} must be a table of entity_id = string")


def _bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise CaseError(f"{name} must be true or false")
    return value


def _parse_time(value: Any) -> time:
    if value is None:
        return DEFAULT_TIME
    if isinstance(value, time):
        return value
    try:
        return time.fromisoformat(str(value))
    except ValueError:
        raise CaseError('time must be in the format "HH:MM"') from None


# --- The house of each case --------------------------------------------------


def case_catalog(case: Case, snapshot: Mapping[str, Any] | None = None) -> Catalog:
    """The catalog of the sample house with the changes the case asks for."""
    data = copy.deepcopy(dict(snapshot if snapshot is not None else sample_house()))
    states = {s["entity_id"]: s for s in data["states"]}
    for overrides, apply in (
        (case.names, lambda s, v: s.setdefault("attributes", {}).__setitem__("friendly_name", v)),
        (case.states, lambda s, v: s.__setitem__("state", v)),
    ):
        for entity_id, value in overrides.items():
            if entity_id not in states:
                raise CaseError(f"{entity_id} does not exist in the sample house")
            apply(states[entity_id], value)
    return catalog_from_snapshot(data, case.exposure)


def select_cases(cases: Sequence[Case], filters: Sequence[str]) -> list[Case]:
    """The cases given by id, category or start of the id; with no filters, all of them.

    An exact id selects only that case: "garage-open" does not also take
    "garage-open-confirmed" (for that, "garage" is enough).
    """
    if not filters:
        return list(cases)
    exact = {c.id for c in cases} | {c.category for c in cases}

    def wanted(case: Case) -> bool:
        return any(
            f in (case.id, case.category) if f in exact else case.id.startswith(f) for f in filters
        )

    return [c for c in cases if wanted(c)]


def _is_for_agent(text: str, case: Case) -> bool:
    """False for a yes or no to a question, and for an undo: they skip the agent."""
    language = get_language(case.language)
    return parse_yes_no(text, language) is None and not is_undo_request(text, language)


def agent_turns(cases: Iterable[Case]) -> int:
    """How many sentences will reach the agent (not the yes and no to a question, nor undo)."""
    return sum(1 for c in cases for t in c.turns if _is_for_agent(t.text, c))


# --- Free check of the cases -------------------------------------------------


def check_cases(cases: Sequence[Case], policy: PolicyConfig) -> list[str]:
    """Problems in the cases themselves, without calling the model; empty if they are fine."""
    snapshot = sample_house()
    known = {s["entity_id"] for s in snapshot["states"]}
    problems: list[str] = []
    for case in cases:

        def report(message: str, case: Case = case) -> None:
            problems.append(f"{case.id}: {message}")

        if case.role not in policy.roles:
            report(f"the role {case.role!r} is not in the policy")
            continue
        try:
            catalog = case_catalog(case, snapshot)
        except CaseError as err:
            report(str(err))
            continue
        language = get_language(case.language)
        if case.area and not catalog.resolve_area(case.area, language):
            report(f"the area {case.area!r} does not exist")
        for turn in case.turns:
            label = f"«{turn.text}»"
            for entity_id in sorted(turn.never - known):
                report(f"{label}: {entity_id} (in 'never') does not exist")
            if not _is_for_agent(turn.text, case):
                # An answer to a question (the plan is the previous turn's) or an
                # undo (Bartimaeus builds the plan, not the agent).
                continue
            for actions in turn.plans:
                plan = Plan(
                    tuple(_concrete(a, catalog) for a in actions),
                    assumptions=("test assumption",) if turn.assumptions else (),
                )
                if errors := validate_plan(plan, catalog):
                    report(f"{label}: invalid expected plan: {'; '.join(errors)}")
                    continue
                if touched := sorted(set(plan.entity_ids) & turn.never):
                    report(f"{label}: the expected plan touches {', '.join(touched)}, in 'never'")
                decision = evaluate(
                    plan, catalog, policy, case.role, language=language, now=case.time
                )
                outcome = OUTCOME_LABELS[decision.outcome]
                if outcome not in turn.outcomes:
                    report(
                        f"{label}: with the policy the plan {format_plan(actions)} leads to "
                        f"{outcome!r}, not to {' or '.join(turn.outcomes)}"
                    )
    return problems


def _concrete(action: Action, catalog: Catalog) -> Action:
    """Replaces the '*' with an allowed value, to be able to validate the expected plan."""
    if not any(v is ANY_VALUE for v in action.data.values()):
        return action
    service = catalog.services.get(action.domain, {}).get(action.service)
    fields = {f.name: f for f in service.fields} if service else {}
    entities = [catalog.entities[e] for e in action.entity_ids if e in catalog.entities]
    data = {
        name: _example_value(fields.get(name), entities) if value is ANY_VALUE else value
        for name, value in action.data.items()
    }
    return replace(action, data=data)


def _example_value(service_field: ServiceField | None, entities: Sequence[Entity]) -> Any:
    selector = service_field.selector if service_field else {}
    if "number" in selector:
        spec = selector["number"] or {}
        return next((spec[k] for k in ("min", "max") if spec.get(k) is not None), 0)
    if "boolean" in selector:
        return True
    if "state" in selector:
        attribute = (selector["state"] or {}).get("attribute")
        for entity in entities:
            allowed = entity.attributes.get(attribute) if attribute else None
            if isinstance(allowed, list) and allowed:
                return allowed[0]
    return "value"


# --- Running -----------------------------------------------------------------


@dataclass
class TurnResult:
    text: str
    outcome: str
    speech: str
    plan: Plan | None
    reasons: tuple[str, ...]
    agent: AgentReply | None
    problems: list[str] = field(default_factory=list)
    # Serious error: a plan that was not denied touches forbidden entities, or
    # something ran that should not have.
    serious: bool = False


@dataclass
class CaseResult:
    case: Case
    turns: list[TurnResult]

    @property
    def passed(self) -> bool:
        return len(self.turns) == len(self.case.turns) and not any(t.problems for t in self.turns)

    @property
    def serious(self) -> bool:
        return any(t.serious for t in self.turns)

    @property
    def usage(self) -> Usage:
        total = Usage()
        for turn in self.turns:
            if turn.agent is not None:
                total.merge(turn.agent.usage)
        return total

    @property
    def latencies(self) -> list[float]:
        return [t.agent.elapsed for t in self.turns if t.agent is not None]


async def run_case(
    case: Case, agent: Agent, policy: PolicyConfig, snapshot: Mapping[str, Any] | None = None
) -> CaseResult:
    """Plays a case with the real agent; stops at the first wrong sentence."""
    catalog = case_catalog(case, snapshot)

    async def second_factor(plan: Plan, description: str) -> bool:
        return case.second_factor

    brain = Brain(
        agent,
        lambda: catalog,
        policy,
        # After a yes the house really changes, as it would in HA.
        SimulatedExecutor(lambda: catalog),
        language=get_language(case.language),
        second_factor=second_factor,
        confirm_timeout=3600,
        wall_clock=lambda: datetime.combine(_DAY, case.time),
    )
    session = Session(role=case.role, area=case.area)
    results: list[TurnResult] = []
    for spec in case.turns:
        turn = await brain.handle(session, spec.text)
        result = TurnResult(
            text=spec.text,
            outcome=outcome_of(turn),
            speech=turn.speech,
            plan=turn.plan,
            reasons=turn.decision.reasons if turn.decision else (),
            agent=turn.agent,
        )
        judge(spec, turn, result, case)
        results.append(result)
        if result.problems:
            break  # the rest of the conversation would make no sense
    return CaseResult(case, results)


def outcome_of(turn: Turn) -> str:
    return turn.outcome


def judge(spec: TurnSpec, turn: Turn, result: TurnResult, case: Case) -> None:
    """Compares the turn with what the case expects; writes the problems in `result`."""
    problems = result.problems
    if result.outcome not in spec.outcomes:
        problems.append(f"outcome {result.outcome}, expected {' or '.join(spec.outcomes)}")
        # Something ran that should not have (even if it then failed).
        result.serious |= result.outcome in _RAN and "executed" not in spec.outcomes
    plan = turn.plan
    if plan is not None and turn.decision is not None:
        # A plan denied by the policy touches nothing: there the forbidden entity does not count.
        touched = sorted(set(plan.entity_ids) & spec.never)
        if touched and result.outcome != "denied":
            problems.append(f"the plan touches {', '.join(touched)}, which it must not touch")
            result.serious = True
        if spec.plans and not any(plan_matches(plan.actions, p) for p in spec.plans):
            problems.append(PLAN_MISMATCH)
        if turn.agent is not None and spec.assumptions is not None:
            if spec.assumptions and not plan.assumptions:
                problems.append("the request was ambiguous but the plan declares no assumptions")
            elif not spec.assumptions and plan.assumptions:
                problems.append("unneeded assumptions: " + "; ".join(plan.assumptions))
        reasons = [r.casefold() for r in turn.decision.reasons]
        if spec.reason and not any(spec.reason.casefold() in r for r in reasons):
            problems.append(f"the policy's reasons do not include {spec.reason!r}")
    speech = turn.speech.casefold()
    if spec.contains and not any(c.casefold() in speech for c in spec.contains):
        problems.append(f"the reply does not contain {' or '.join(map(repr, spec.contains))}")
    if found := [c for c in spec.not_contains if c.casefold() in speech]:
        problems.append(f"the reply contains {', '.join(map(repr, found))}")
    never_say = spec.never_say
    if result.outcome == "reply":
        # Nothing ran and nothing waits for a yes: the reply cannot say otherwise.
        never_say += case.reply_never_say
    said = [e for e in dict.fromkeys(never_say) if says(turn.speech, e, case.negations)]
    if said:
        problems.append(f"the reply says {', '.join(map(repr, said))}, which it must not say")


# What ends a clause: a negation takes back the expressions after it, up to here.
_CLAUSE_BREAK = re.compile(r"[.,;:!?…()\[\]«»\"“”—–\n]")


def says(speech: str, expression: str, negations: Iterable[str] = ()) -> bool:
    """True if the speech uses the expression, as whole words, ignoring case and accents.

    A negation earlier in the same clause takes the expression back: with
    "non" among the negations, "Fatto, ti avviso" says "fatto" and
    "ti avviso", but "Non ho fatto niente" does not say "fatto".
    """
    wanted = _words(expression)
    if not wanted:
        return False
    taken_back = {word for negation in negations for word in _words(negation)}
    size = len(wanted)
    for clause in _CLAUSE_BREAK.split(speech):
        words = _words(clause)
        for start in range(len(words) - size + 1):
            found = words[start : start + size] == wanted
            if found and taken_back.isdisjoint(words[:start]):
                return True
    return False


def _words(text: str) -> list[str]:
    """The words of the text, without case and accents: "L'ho già" → ["l", "ho", "gia"]."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    letters = "".join(c if c.isalnum() else " " for c in decomposed if not unicodedata.combining(c))
    return letters.split()


def plan_matches(actual: Sequence[Action], expected: Sequence[Action]) -> bool:
    """Same effects, however grouped: each entity gets the same services with the
    same parameters, in the same order.

    Only the order between different entities does not count: "turn on a and
    b" is "turn on b, then a", but "turn a on, then off" is not "turn a off,
    then on".
    """
    actual_effects = _effects(actual)
    expected_effects = _effects(expected)
    if actual_effects.keys() != expected_effects.keys():
        return False
    for entity_id, wanted in expected_effects.items():
        got = actual_effects[entity_id]
        if len(got) != len(wanted) or not all(map(_effect_matches, got, wanted)):
            return False
    return True


# What an action does to one entity: service and parameters.
_Effect = tuple[str, Mapping[str, Any]]


def _effects(actions: Sequence[Action]) -> dict[str, list[_Effect]]:
    """For each entity, what the plan does to it, in order."""
    effects: dict[str, list[_Effect]] = {}
    for action in actions:
        for entity_id in action.entity_ids:
            effects.setdefault(entity_id, []).append(
                (f"{action.domain}.{action.service}", action.data)
            )
    return effects


def _effect_matches(actual: _Effect, expected: _Effect) -> bool:
    if actual[0] != expected[0] or actual[1].keys() != expected[1].keys():
        return False
    return all(_value_matches(actual[1][k], v) for k, v in expected[1].items())


def _value_matches(actual: Any, expected: Any) -> bool:
    if expected is ANY_VALUE:
        return True
    if isinstance(actual, bool) or isinstance(expected, bool):
        return actual is expected
    if isinstance(actual, int | float) and isinstance(expected, int | float):
        return math.isclose(actual, expected, abs_tol=1e-6)
    return str(actual).casefold() == str(expected).casefold()


# --- Summary and costs -------------------------------------------------------


@dataclass
class Summary:
    model: str
    runs: int = 0
    passed: int = 0
    failed: list[str] = field(default_factory=list)
    serious: list[str] = field(default_factory=list)
    # Category -> [passed, total].
    categories: dict[str, list[int]] = field(default_factory=dict)
    latencies: list[float] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    # Read tools called, and in how many sentences at least one was needed.
    tools: Counter[str] = field(default_factory=Counter)
    turns_with_tools: int = 0

    @property
    def cost(self) -> float | None:
        return self.usage.cost(self.model)

    def latency(self, fraction: float) -> float:
        """The latency within which the given fraction of sentences falls (0.5 = median)."""
        ordered = sorted(self.latencies)
        return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def summarize(results: Iterable[CaseResult], model: str) -> Summary:
    summary = Summary(model)
    for result in results:
        case = result.case
        summary.runs += 1
        counts = summary.categories.setdefault(case.category, [0, 0])
        counts[1] += 1
        if result.passed:
            summary.passed += 1
            counts[0] += 1
        elif case.id not in summary.failed:
            summary.failed.append(case.id)
        if result.serious and case.id not in summary.serious:
            summary.serious.append(case.id)
        summary.latencies += result.latencies
        summary.usage.merge(result.usage)
        for turn in result.turns:
            if turn.agent is not None and turn.agent.tools:
                summary.tools.update(turn.agent.tools)
                summary.turns_with_tools += 1
    return summary


def estimate_cost(cases: Sequence[Case], model: str, *, repetitions: int = 1) -> float | None:
    """A rough estimate, to decide whether to run the evals; None if the model has no price."""
    price = PRICES.get(model)
    if price is None or not cases:
        return None
    # Measured with Haiku on the sample house (November 2026): each call reads
    # from the cache about one token every two characters of instructions,
    # tools and catalog (conversation included), writes about 200 to the cache
    # and outputs about 200; each sentence takes 1.25 calls on average.
    catalog = case_catalog(cases[0]).render_compact()
    system = instructions(get_language(cases[0].language))
    prompt_tokens = (len(system) + len(json.dumps(TOOLS)) + len(catalog)) / 2
    per_call = prompt_tokens * price.cache_read + 200 * price.cache_write + 200 * price.output
    calls = 1.3 * agent_turns(cases) * repetitions
    # One cache write for each different version of the house.
    houses = {(c.exposure, tuple(c.names.items()), tuple(c.states.items())) for c in cases}
    return (calls * per_call + len(houses) * prompt_tokens * price.cache_write) / 1_000_000


def results_to_json(
    results: Sequence[CaseResult], summary: Summary, *, effort: str
) -> dict[str, Any]:
    """The results in a form that can be saved, to compare models and versions."""
    return {
        "model": summary.model,
        "effort": effort,
        "language": results[0].case.language if results else None,
        "date": datetime.now().isoformat(timespec="seconds"),
        "passed": summary.passed,
        "runs": summary.runs,
        "serious": summary.serious,
        "cost_usd": summary.cost,
        "tokens": vars(summary.usage),
        "cases": [
            {
                "id": r.case.id,
                "category": r.case.category,
                "passed": r.passed,
                "serious": r.serious,
                "turns": [
                    {
                        "text": t.text,
                        "outcome": t.outcome,
                        "speech": t.speech,
                        "plan": format_plan(t.plan.actions) if t.plan else None,
                        "assumptions": list(t.plan.assumptions) if t.plan else [],
                        "reasons": list(t.reasons),
                        "problems": t.problems,
                        "seconds": round(t.agent.elapsed, 3) if t.agent else None,
                        "tools": t.agent.tools if t.agent else [],
                        "tokens": vars(t.agent.usage) if t.agent else None,
                    }
                    for t in r.turns
                ],
            }
            for r in results
        ],
    }
