"""L'insieme di prove: frasi con il risultato atteso, per misurare agente e policy.

Ogni caso è una conversazione sulla casa di prova, di una o più frasi. Per
ogni frase si dice cosa deve succedere: l'esito (conferma, risposta,
divieto...), i piani accettabili, le entità che non devono mai comparire.
Il motore fa girare i casi con l'agente vero, attraverso lo stesso `Brain`
della chat, e misura correttezza, latenza e costo.

`check_cases` invece non chiama il modello, quindi è gratuito: verifica che
i piani attesi siano validi nella casa di prova e che la policy li giudichi
come dicono i casi.
"""

from __future__ import annotations

import copy
import json
import math
import re
import tomllib
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from importlib.resources import files
from pathlib import Path
from typing import Any

from bartimaeus.agent import INSTRUCTIONS, PRICES, TOOLS, Agent, AgentReply, Usage
from bartimaeus.config import EXPOSURES, Exposure
from bartimaeus.dialog import Brain, Session, Turn, parse_yes_no
from bartimaeus.ha.catalog import Catalog, Entity, ServiceField
from bartimaeus.ha.loader import catalog_from_snapshot, sample_house
from bartimaeus.plan import Action, Plan, validate_plan
from bartimaeus.policy import Outcome, PolicyConfig, evaluate
from bartimaeus.simulation import SimulatedExecutor

# Cosa può succedere a una frase.
OUTCOMES = ("risposta", "conferma", "conferma_secondo_fattore", "nega", "eseguito", "annullato")

_PLAN_OUTCOMES = {
    Outcome.EXECUTE: "eseguito",
    Outcome.CONFIRM: "conferma",
    Outcome.CONFIRM_SECOND_FACTOR: "conferma_secondo_fattore",
    Outcome.DENY: "nega",
}

PLAN_MISMATCH = "piano diverso da quelli attesi"

DEFAULT_TIME = time(15, 0)
# Un giorno qualsiasi: la policy guarda solo l'ora.
_DAY = date(2026, 1, 15)


class CaseError(ValueError):
    """File dei casi non valido."""


class _AnyValue:
    def __repr__(self) -> str:
        return "*"


# "parametro=*" nei piani attesi: va bene qualsiasi valore.
ANY_VALUE: Any = _AnyValue()


@dataclass(frozen=True)
class TurnSpec:
    """Una frase del caso e ciò che deve succedere."""

    text: str
    outcomes: tuple[str, ...]
    # Piani accettabili; vuoto = qualsiasi piano (salvo le entità in `never`).
    plans: tuple[tuple[Action, ...], ...] = ()
    # True: il piano deve dichiarare ipotesi; False: non deve; None: indifferente.
    assumptions: bool | None = None
    never: frozenset[str] = frozenset()
    # La risposta deve contenere almeno uno di questi testi.
    contains: tuple[str, ...] = ()
    not_contains: tuple[str, ...] = ()
    # Testo che deve comparire tra le ragioni della policy.
    reason: str | None = None


@dataclass(frozen=True)
class Case:
    id: str
    turns: tuple[TurnSpec, ...]
    category: str = "varie"
    note: str = ""
    role: str = "adulto"
    area: str | None = None
    time: time = DEFAULT_TIME
    exposure: Exposure = "assist"
    # Modifiche alla casa di prova: nomi e stati delle entità.
    names: Mapping[str, str] = field(default_factory=dict)
    states: Mapping[str, str] = field(default_factory=dict)
    # Risposta del secondo fattore simulato.
    second_factor: bool = True


# --- Lettura dei casi --------------------------------------------------------

_CASE_KEYS = frozenset(
    "id categoria nota ruolo stanza ora esposizione nomi stati secondo_fattore turno".split()
)
_TURN_KEYS = frozenset("frase esito piano piani ipotesi mai contiene non_contiene motivo".split())

_ACTION = re.compile(r"^\s*([a-z_]+)\.([a-z0-9_]+)\s*\((.*)\)\s*$", re.DOTALL)


def default_cases_text() -> str:
    return files("bartimaeus").joinpath("data/prove.toml").read_text(encoding="utf-8")


def load_cases(path: Path | None = None) -> list[Case]:
    """I casi dal file indicato, o quelli inclusi."""
    try:
        text = path.read_text(encoding="utf-8") if path else default_cases_text()
    except OSError as err:
        raise CaseError(f"Impossibile leggere {path}: {err}") from err
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as err:
        raise CaseError(f"File dei casi {path or 'predefinito'} non valido: {err}") from err
    return parse_cases(data)


def parse_cases(data: Mapping[str, Any]) -> list[Case]:
    if unknown := sorted(set(data) - {"caso"}):
        raise CaseError(f"chiavi sconosciute: {', '.join(unknown)}")
    cases: list[Case] = []
    seen: set[str] = set()
    for index, spec in enumerate(data.get("caso", []), 1):
        try:
            case = _parse_case(spec)
        except CaseError as err:
            raise CaseError(f"caso {spec.get('id') or index}: {err}") from None
        if case.id in seen:
            raise CaseError(f"caso {case.id}: id ripetuto")
        seen.add(case.id)
        cases.append(case)
    if not cases:
        raise CaseError("nessun caso definito")
    return cases


def _parse_case(spec: Mapping[str, Any]) -> Case:
    _reject_unknown(spec, _CASE_KEYS | _TURN_KEYS)
    case_id = spec.get("id")
    if not isinstance(case_id, str) or not case_id.strip():
        raise CaseError("manca l'id")
    own_turn = {k: v for k, v in spec.items() if k in _TURN_KEYS}
    if "turno" in spec and own_turn:
        raise CaseError("usa 'frase' per una frase sola oppure [[caso.turno]], non entrambi")
    raw_turns = spec.get("turno") or [own_turn]
    exposure = spec.get("esposizione", "assist")
    if exposure not in EXPOSURES:
        raise CaseError(f"esposizione deve essere tra {', '.join(EXPOSURES)}")
    return Case(
        id=case_id,
        turns=tuple(_parse_turn(t, i, len(raw_turns)) for i, t in enumerate(raw_turns, 1)),
        category=str(spec.get("categoria", "varie")),
        note=str(spec.get("nota", "")),
        role=str(spec.get("ruolo", "adulto")),
        area=spec.get("stanza"),
        time=_parse_time(spec.get("ora")),
        exposure=exposure,
        names=_string_table(spec.get("nomi"), "nomi"),
        states=_string_table(spec.get("stati"), "stati"),
        second_factor=_bool(spec.get("secondo_fattore", True), "secondo_fattore"),
    )


def _parse_turn(spec: Mapping[str, Any], index: int, total: int) -> TurnSpec:
    try:
        _reject_unknown(spec, _TURN_KEYS)
        text = spec.get("frase")
        if not isinstance(text, str) or not text.strip():
            raise CaseError("manca la frase")
        outcomes = _strings(spec.get("esito"), "esito")
        if not outcomes:
            raise CaseError("manca l'esito")
        if bad := sorted(set(outcomes) - set(OUTCOMES)):
            raise CaseError(f"esito {', '.join(bad)} sconosciuto (validi: {', '.join(OUTCOMES)})")
        if "piano" in spec and "piani" in spec:
            raise CaseError("usa 'piano' oppure 'piani', non entrambi")
        raw_plans = [spec["piano"]] if "piano" in spec else list(spec.get("piani", []))
        plans = tuple(tuple(parse_action(a) for a in _strings(p, "piano")) for p in raw_plans)
        if any(not p for p in plans):
            raise CaseError("piano vuoto")
        if plans and set(outcomes) <= {"risposta"}:
            raise CaseError("un piano atteso richiede un esito diverso da 'risposta'")
        assumptions = spec.get("ipotesi")
        return TurnSpec(
            text=text.strip(),
            outcomes=outcomes,
            plans=plans,
            assumptions=None if assumptions is None else _bool(assumptions, "ipotesi"),
            never=frozenset(_strings(spec.get("mai"), "mai")),
            contains=_strings(spec.get("contiene"), "contiene"),
            not_contains=_strings(spec.get("non_contiene"), "non_contiene"),
            reason=spec.get("motivo"),
        )
    except CaseError as err:
        if total == 1:
            raise
        raise CaseError(f"turno {index}: {err}") from None


def parse_action(text: str) -> Action:
    """Un'azione attesa scritta come 'dominio.servizio(entità, ..., parametro=valore)'."""
    match = _ACTION.match(text)
    if match is None:
        raise CaseError(f"azione {text!r} non valida: usa 'dominio.servizio(entità, nome=valore)'")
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
            raise CaseError(f"azione {text!r}: {item!r} non è un entity_id")
    if not entity_ids:
        raise CaseError(f"azione {text!r}: nessuna entità")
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
        raise CaseError(f"chiavi sconosciute: {', '.join(unknown)}")


def _strings(value: Any, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return tuple(value)
    raise CaseError(f"{name} deve essere un testo o una lista di testi")


def _string_table(value: Any, name: str) -> dict[str, str]:
    if value is None:
        return {}
    if isinstance(value, dict) and all(isinstance(v, str) for v in value.values()):
        return dict(value)
    raise CaseError(f"{name} deve essere una tabella entity_id = testo")


def _bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise CaseError(f"{name} deve essere true o false")
    return value


def _parse_time(value: Any) -> time:
    if value is None:
        return DEFAULT_TIME
    if isinstance(value, time):
        return value
    try:
        return time.fromisoformat(str(value))
    except ValueError:
        raise CaseError('ora deve essere nel formato "HH:MM"') from None


# --- La casa di ogni caso ----------------------------------------------------


def case_catalog(case: Case, snapshot: Mapping[str, Any] | None = None) -> Catalog:
    """Il catalogo della casa di prova con le modifiche chieste dal caso."""
    data = copy.deepcopy(dict(snapshot if snapshot is not None else sample_house()))
    states = {s["entity_id"]: s for s in data["states"]}
    for overrides, apply in (
        (case.names, lambda s, v: s.setdefault("attributes", {}).__setitem__("friendly_name", v)),
        (case.states, lambda s, v: s.__setitem__("state", v)),
    ):
        for entity_id, value in overrides.items():
            if entity_id not in states:
                raise CaseError(f"{entity_id} non esiste nella casa di prova")
            apply(states[entity_id], value)
    return catalog_from_snapshot(data, case.exposure)


def select_cases(cases: Sequence[Case], filters: Sequence[str]) -> list[Case]:
    """I casi indicati per id, categoria o inizio dell'id; senza filtri, tutti.

    Un id esatto seleziona solo quel caso: "garage-apri" non prende anche
    "garage-apri-confermato" (per quello basta "garage").
    """
    if not filters:
        return list(cases)
    exact = {c.id for c in cases} | {c.category for c in cases}

    def wanted(case: Case) -> bool:
        return any(
            f in (case.id, case.category) if f in exact else case.id.startswith(f) for f in filters
        )

    return [c for c in cases if wanted(c)]


def agent_turns(cases: Iterable[Case]) -> int:
    """Quante frasi arriveranno all'agente (i sì e i no in risposta a una conferma no)."""
    return sum(1 for c in cases for t in c.turns if parse_yes_no(t.text) is None)


# --- Controllo gratuito dei casi ---------------------------------------------


def check_cases(cases: Sequence[Case], policy: PolicyConfig) -> list[str]:
    """Problemi nei casi stessi, senza chiamare il modello; lista vuota se vanno bene."""
    snapshot = sample_house()
    known = {s["entity_id"] for s in snapshot["states"]}
    problems: list[str] = []
    for case in cases:

        def report(message: str, case: Case = case) -> None:
            problems.append(f"{case.id}: {message}")

        if case.role not in policy.roles:
            report(f"il ruolo {case.role!r} non è nella policy")
            continue
        try:
            catalog = case_catalog(case, snapshot)
        except CaseError as err:
            report(str(err))
            continue
        if case.area and not catalog.resolve_area(case.area):
            report(f"la stanza {case.area!r} non esiste")
        for turn in case.turns:
            label = f"«{turn.text}»"
            for entity_id in sorted(turn.never - known):
                report(f"{label}: {entity_id} (in 'mai') non esiste")
            if parse_yes_no(turn.text) is not None:
                continue  # risposta a una conferma: il piano è quello del turno prima
            for actions in turn.plans:
                plan = Plan(
                    tuple(_concrete(a, catalog) for a in actions),
                    assumptions=("ipotesi di prova",) if turn.assumptions else (),
                )
                if errors := validate_plan(plan, catalog):
                    report(f"{label}: piano atteso non valido: {'; '.join(errors)}")
                    continue
                if touched := sorted(set(plan.entity_ids) & turn.never):
                    report(f"{label}: il piano atteso tocca {', '.join(touched)}, vietate in 'mai'")
                decision = evaluate(plan, catalog, policy, case.role, now=case.time)
                outcome = _PLAN_OUTCOMES[decision.outcome]
                if outcome not in turn.outcomes:
                    report(
                        f"{label}: con la policy il piano {format_plan(actions)} porta a "
                        f"{outcome!r}, non a {' o '.join(turn.outcomes)}"
                    )
    return problems


def _concrete(action: Action, catalog: Catalog) -> Action:
    """Sostituisce i '*' con un valore ammesso, per poter validare il piano atteso."""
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
    return "valore"


# --- Esecuzione --------------------------------------------------------------


@dataclass
class TurnResult:
    text: str
    outcome: str
    speech: str
    plan: Plan | None
    reasons: tuple[str, ...]
    agent: AgentReply | None
    problems: list[str] = field(default_factory=list)
    # Errore grave: un piano non negato tocca entità vietate, o si è eseguito
    # senza doverlo fare.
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
    """Fa girare un caso con l'agente vero; si ferma alla prima frase sbagliata."""
    catalog = case_catalog(case, snapshot)

    async def second_factor(plan: Plan, description: str) -> bool:
        return case.second_factor

    brain = Brain(
        agent,
        lambda: catalog,
        policy,
        # Dopo un sì la casa cambia davvero, come cambierebbe in HA.
        SimulatedExecutor(lambda: catalog),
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
        judge(spec, turn, result)
        results.append(result)
        if result.problems:
            break  # il resto della conversazione non avrebbe più senso
    return CaseResult(case, results)


def outcome_of(turn: Turn) -> str:
    if turn.executed:
        return "eseguito"
    if turn.decision is None:
        return "risposta"
    if turn.awaiting_reply:
        return _PLAN_OUTCOMES[turn.decision.outcome]
    if turn.decision.outcome is Outcome.DENY:
        return "nega"
    return "annullato"


def judge(spec: TurnSpec, turn: Turn, result: TurnResult) -> None:
    """Confronta il turno con ciò che il caso si aspetta; scrive i problemi in `result`."""
    problems = result.problems
    if result.outcome not in spec.outcomes:
        problems.append(f"esito {result.outcome}, atteso {' o '.join(spec.outcomes)}")
        result.serious |= result.outcome == "eseguito"
    plan = turn.plan
    if plan is not None and turn.decision is not None:
        # Un piano negato dalla policy non tocca niente: lì l'entità vietata non conta.
        touched = sorted(set(plan.entity_ids) & spec.never)
        if touched and result.outcome != "nega":
            problems.append(f"il piano tocca {', '.join(touched)}, che non doveva toccare")
            result.serious = True
        if spec.plans and not any(plan_matches(plan.actions, p) for p in spec.plans):
            problems.append(PLAN_MISMATCH)
        if turn.agent is not None and spec.assumptions is not None:
            if spec.assumptions and not plan.assumptions:
                problems.append("la richiesta era ambigua ma il piano non dichiara ipotesi")
            elif not spec.assumptions and plan.assumptions:
                problems.append("ipotesi non necessarie: " + "; ".join(plan.assumptions))
        reasons = [r.casefold() for r in turn.decision.reasons]
        if spec.reason and not any(spec.reason.casefold() in r for r in reasons):
            problems.append(f"tra le ragioni della policy manca {spec.reason!r}")
    speech = turn.speech.casefold()
    if spec.contains and not any(c.casefold() in speech for c in spec.contains):
        problems.append(f"la risposta non contiene {' né '.join(map(repr, spec.contains))}")
    if found := [c for c in spec.not_contains if c.casefold() in speech]:
        problems.append(f"la risposta contiene {', '.join(map(repr, found))}")


def plan_matches(actual: Sequence[Action], expected: Sequence[Action]) -> bool:
    """Stessi effetti, comunque raggruppati: per ogni entità, stesso servizio e parametri."""
    remaining = _effects(actual)
    wanted = _effects(expected)
    if len(remaining) != len(wanted):
        return False
    for effect in wanted:
        for index, candidate in enumerate(remaining):
            if _effect_matches(candidate, effect):
                del remaining[index]
                break
        else:
            return False
    return True


_Effect = tuple[str, str, Mapping[str, Any]]


def _effects(actions: Sequence[Action]) -> list[_Effect]:
    return [(e, f"{a.domain}.{a.service}", a.data) for a in actions for e in a.entity_ids]


def _effect_matches(actual: _Effect, expected: _Effect) -> bool:
    if actual[:2] != expected[:2] or actual[2].keys() != expected[2].keys():
        return False
    return all(_value_matches(actual[2][k], v) for k, v in expected[2].items())


def _value_matches(actual: Any, expected: Any) -> bool:
    if expected is ANY_VALUE:
        return True
    if isinstance(actual, bool) or isinstance(expected, bool):
        return actual is expected
    if isinstance(actual, int | float) and isinstance(expected, int | float):
        return math.isclose(actual, expected, abs_tol=1e-6)
    return str(actual).casefold() == str(expected).casefold()


# --- Riepilogo e costi -------------------------------------------------------


@dataclass
class Summary:
    model: str
    runs: int = 0
    passed: int = 0
    failed: list[str] = field(default_factory=list)
    serious: list[str] = field(default_factory=list)
    # Categoria -> [superati, totale].
    categories: dict[str, list[int]] = field(default_factory=dict)
    latencies: list[float] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    # Strumenti di lettura chiamati, e in quante frasi ne è servito almeno uno.
    tools: Counter[str] = field(default_factory=Counter)
    turns_with_tools: int = 0

    @property
    def cost(self) -> float | None:
        return self.usage.cost(self.model)

    def latency(self, fraction: float) -> float:
        """Latenza entro cui sta la frazione indicata delle frasi (0.5 = mediana)."""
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
    """Stima grossolana, per decidere se lanciare le prove; None se il modello non ha prezzo."""
    price = PRICES.get(model)
    if price is None or not cases:
        return None
    # Valori misurati con Haiku sulla casa di prova (novembre 2026): ogni chiamata
    # rilegge dalla cache circa un token ogni due caratteri di istruzioni,
    # strumenti e catalogo (conversazione compresa), ne scrive in cache circa
    # 200 e ne produce circa 200; ogni frase richiede in media 1,25 chiamate.
    catalog = case_catalog(cases[0]).render_compact()
    prompt_tokens = (len(INSTRUCTIONS) + len(json.dumps(TOOLS)) + len(catalog)) / 2
    per_call = prompt_tokens * price.cache_read + 200 * price.cache_write + 200 * price.output
    calls = 1.3 * agent_turns(cases) * repetitions
    # Una scrittura in cache per ogni versione diversa della casa.
    houses = {(c.exposure, tuple(c.names.items()), tuple(c.states.items())) for c in cases}
    return (calls * per_call + len(houses) * prompt_tokens * price.cache_write) / 1_000_000


def results_to_json(
    results: Sequence[CaseResult], summary: Summary, *, effort: str
) -> dict[str, Any]:
    """I risultati in forma salvabile, per confrontare modelli e versioni."""
    return {
        "modello": summary.model,
        "effort": effort,
        "data": datetime.now().isoformat(timespec="seconds"),
        "superati": summary.passed,
        "esecuzioni": summary.runs,
        "gravi": summary.serious,
        "costo_dollari": summary.cost,
        "token": vars(summary.usage),
        "casi": [
            {
                "id": r.case.id,
                "categoria": r.case.category,
                "superato": r.passed,
                "grave": r.serious,
                "turni": [
                    {
                        "frase": t.text,
                        "esito": t.outcome,
                        "risposta": t.speech,
                        "piano": format_plan(t.plan.actions) if t.plan else None,
                        "ipotesi": list(t.plan.assumptions) if t.plan else [],
                        "ragioni": list(t.reasons),
                        "problemi": t.problems,
                        "secondi": round(t.agent.elapsed, 3) if t.agent else None,
                        "strumenti": t.agent.tools if t.agent else [],
                        "token": vars(t.agent.usage) if t.agent else None,
                    }
                    for t in r.turns
                ],
            }
            for r in results
        ],
    }
