"""Esecuzione dei piani e verifica del loro effetto.

Tre esecutori con la stessa interfaccia:
- `DryRunExecutor` non esegue niente (chat collegata ad HA in modalità prova);
- `SimulatedExecutor` applica al catalogo gli effetti attesi (casa di prova);
- `HAExecutor` chiama davvero i servizi di Home Assistant e verifica che lo
  stato delle entità cambi.

Regole di `HAExecutor`:
- le azioni partono in ordine; al primo errore si ferma, e il resoconto dice
  cosa è stato fatto e cosa no: mai eseguire una parte del piano in silenzio.
  Se HA non risponde, il comando potrebbe essere arrivato lo stesso: in quel
  caso si dice "non so", non "non ci sono riuscito";
- la verifica non usa attese fisse. Segue lo stato che il catalogo riceve
  dagli eventi di HA e finisce appena ogni entità ha reagito, o allo scadere
  del tempo. Una tapparella "in chiusura" conta come reazione: per la voce non
  si aspettano i secondi della corsa.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any, Protocol

from bartimaeus.ha.catalog import Catalog, Entity
from bartimaeus.ha.client import HACommandError
from bartimaeus.plan import Action, Plan, join_names
from bartimaeus.simulation import OFF_STATES, PREDICTABLE, simulate


class Status(StrEnum):
    """Esito di un'azione su un'entità."""

    DONE = "fatto"
    MOVING = "in_corso"  # ha reagito ed è in movimento (es. tapparella in chiusura)
    UNVERIFIED = "non_verificabile"  # eseguito, ma lo stato non dice se ha funzionato
    NO_RESPONSE = "nessuna_risposta"
    FAILED = "errore"  # HA ha rifiutato il comando
    UNCERTAIN = "incerto"  # HA non ha risposto al comando: potrebbe averlo eseguito
    SKIPPED = "non_eseguito"  # un'azione precedente è fallita
    DRY_RUN = "prova"


WORKED = frozenset({Status.DONE, Status.MOVING, Status.UNVERIFIED, Status.DRY_RUN})


@dataclass(frozen=True)
class EntityResult:
    entity_id: str
    name: str
    status: Status
    before: str | None = None
    after: str | None = None
    # Serrature, porte, cancelli...: se sono ancora in movimento lo si dice.
    delicate: bool = False


@dataclass(frozen=True)
class ExecutionReport:
    results: tuple[EntityResult, ...]
    dry_run: bool
    # Messaggio di Home Assistant per l'azione non riuscita.
    error: str | None = None
    # Quante azioni del piano sono partite verso HA; None se tutte.
    sent: int | None = None

    @property
    def ok(self) -> bool:
        return all(r.status in WORKED for r in self.results)

    @property
    def worked(self) -> bool:
        """True se almeno un'entità ha fatto ciò che doveva."""
        return any(r.status in WORKED for r in self.results)

    def names(self, statuses: Iterable[Status]) -> list[str]:
        wanted = set(statuses)
        return [r.name for r in self.results if r.status in wanted]

    def problems(self) -> list[str]:
        """Le frasi sui problemi, da dire all'utente; lista vuota se è andato tutto bene."""
        problems = []
        if failed := self.names([Status.FAILED]):
            problems.append(f"non sono riuscito a comandare {join_names(failed)}")
        if uncertain := self.names([Status.UNCERTAIN]):
            problems.append(
                f"Home Assistant non ha risposto, quindi non so se {join_names(uncertain)} "
                f"{'abbia' if len(uncertain) == 1 else 'abbiano'} ricevuto il comando"
            )
        if silent := self.names([Status.NO_RESPONSE]):
            verb = "ha" if len(silent) == 1 else "hanno"
            problems.append(f"{join_names(silent)} non {verb} risposto")
        if skipped := self.names([Status.SKIPPED]):
            problems.append(f"per questo mi sono fermato e non ho toccato {join_names(skipped)}")
        return problems

    def notes(self) -> list[str]:
        """Avvisi anche quando è andato tutto bene: una porta che si sta ancora muovendo."""
        moving = [r.name for r in self.results if r.status is Status.MOVING and r.delicate]
        if not moving:
            return []
        plural = len(moving) > 1
        return [
            f"{join_names(moving)} non {'hanno' if plural else 'ha'} ancora finito: "
            f"controlla che {'arrivino' if plural else 'arrivi'} in fondo"
        ]


class Executor(Protocol):
    dry_run: bool

    async def execute(self, plan: Plan) -> ExecutionReport: ...


@dataclass
class DryRunExecutor:
    """Non esegue nulla: registra i piani che sarebbero stati eseguiti."""

    catalog: Callable[[], Catalog] | None = None
    dry_run: bool = True
    executed: list[Plan] = field(default_factory=list)

    async def execute(self, plan: Plan) -> ExecutionReport:
        self.executed.append(plan)
        entities = self.catalog().entities if self.catalog else {}
        results = []
        for entity_id in plan.entity_ids:
            entity = entities.get(entity_id)
            state = entity.state if entity else None
            name = entity.name if entity else entity_id
            results.append(EntityResult(entity_id, name, Status.DRY_RUN, state, state))
        return ExecutionReport(tuple(results), dry_run=True)


@dataclass
class SimulatedExecutor:
    """Esecutore della casa di prova: aggiorna il catalogo invece di chiamare HA."""

    catalog: Callable[[], Catalog]
    dry_run: bool = True
    executed: list[Plan] = field(default_factory=list)

    async def execute(self, plan: Plan) -> ExecutionReport:
        catalog = self.catalog()
        before = {e: catalog.entities[e].state for e in plan.entity_ids if e in catalog.entities}
        for action in plan.actions:
            for entity_id in action.entity_ids:
                entity = catalog.entities.get(entity_id)
                if entity is not None:
                    catalog.update_state(entity_id, simulate(entity, action))
        self.executed.append(plan)
        results = tuple(
            EntityResult(
                entity_id,
                catalog.entities[entity_id].name,
                Status.DONE,
                before[entity_id],
                catalog.entities[entity_id].state,
            )
            for entity_id in plan.entity_ids
            if entity_id in catalog.entities
        )
        return ExecutionReport(results, dry_run=True)


class ServiceCaller(Protocol):
    async def command(self, command_type: str, **payload: Any) -> Any: ...


@dataclass
class HAExecutor:
    """Esegue davvero il piano su Home Assistant e verifica che le entità reagiscano.

    `catalog` deve essere tenuto aggiornato dagli eventi di HA (`CatalogManager`):
    la verifica legge da lì lo stato delle entità.
    """

    client: ServiceCaller
    catalog: Callable[[], Catalog]
    verify_timeout: float = 3.0
    call_timeout: float = 10.0
    poll_interval: float = 0.05
    dry_run: bool = field(default=False, init=False)

    async def execute(self, plan: Plan) -> ExecutionReport:
        before = {e: self.catalog().entities.get(e) for e in plan.entity_ids}
        sent: list[Action] = []
        failure: Status | None = None
        error = None
        for action in plan.actions:
            sent.append(action)
            try:
                async with asyncio.timeout(self.call_timeout):
                    await self.client.command(
                        "call_service",
                        domain=action.domain,
                        service=action.service,
                        service_data=dict(action.data),
                        target={"entity_id": list(action.entity_ids)},
                    )
            except HACommandError as err:
                failure, error = Status.FAILED, str(err)
                break
            except Exception as err:
                # Timeout o connessione caduta: il comando può essere arrivato.
                failure = Status.UNCERTAIN
                error = str(err) or "nessuna risposta da Home Assistant"
                break

        # Anche le entità dell'azione non riuscita si controllano: HA può averne
        # comandate alcune prima dell'errore, o averle comandate senza rispondere.
        failed_ids = set(sent[-1].entity_ids) if failure else set()
        sent_ids = dict.fromkeys(e for a in sent for e in a.entity_ids)
        expected = {}
        for entity_id in sent_ids:
            entity = before[entity_id]
            actions = [a for a in sent if entity_id in a.entity_ids]
            expected[entity_id] = expectation(entity, actions) if entity is not None else None
        fallback = {e: failure for e in failed_ids if failure is not None}
        statuses = await self._verify(expected, fallback)
        statuses.update({e: Status.SKIPPED for e in plan.entity_ids if e not in sent_ids})

        now = self.catalog().entities
        results = []
        for entity_id, entity in before.items():
            current = now.get(entity_id)
            known = current or entity
            results.append(
                EntityResult(
                    entity_id,
                    known.name if known else entity_id,
                    statuses[entity_id],
                    entity.state if entity else None,
                    current.state if current else None,
                    delicate=known is not None and is_delicate(known),
                )
            )
        return ExecutionReport(tuple(results), dry_run=False, error=error, sent=len(sent))

    async def _verify(
        self, expected: Mapping[str, Expectation | None], fallback: Mapping[str, Status]
    ) -> dict[str, Status]:
        """Aspetta che le entità reagiscano; chi non lo fa prende lo stato di `fallback`
        (errore o incerto, per l'azione non riuscita) o NO_RESPONSE."""
        result = {
            e: fallback.get(e, Status.UNVERIFIED) for e, exp in expected.items() if exp is None
        }
        waiting = {e: exp for e, exp in expected.items() if exp is not None}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.verify_timeout
        while True:
            entities = self.catalog().entities
            for entity_id, exp in list(waiting.items()):
                status = check(entities.get(entity_id), exp)
                if status is not None:
                    result[entity_id] = status
                    del waiting[entity_id]
            if not waiting or loop.time() >= deadline:
                break
            await asyncio.sleep(self.poll_interval)
        result.update({e: fallback.get(e, Status.NO_RESPONSE) for e in waiting})
        return result


def is_delicate(entity: Entity) -> bool:
    """Entità su cui un movimento non finito va segnalato: serrature, porte, cancelli."""
    if entity.domain in ("lock", "alarm_control_panel", "valve"):
        return True
    return entity.domain == "cover" and entity.device_class in ("garage", "gate", "door")


# --- Verifica ---------------------------------------------------------------

# Attributi controllati quando l'azione li cambia, con la tolleranza ammessa.
_TOLERANCE = {"brightness": 3, "current_position": 2, "temperature": 0.5, "volume_level": 0.02}

# Parametri di cui `simulate` conosce l'effetto; con altri l'esito non si può prevedere.
_MODELED = {
    "turn_on": {"brightness_pct"},
    "set_cover_position": {"position"},
    "set_temperature": {"temperature", "hvac_mode"},
    "set_hvac_mode": {"hvac_mode"},
    "volume_set": {"volume_level"},
}
# Parametri che non cambiano lo stato finale.
_HARMLESS = {"transition", "code"}
# Servizi che impostano uno stato preciso (dopo un turn_on, conta questo).
_STATE_SETTERS = frozenset({"set_cover_position", "set_hvac_mode"}) | (
    PREDICTABLE - {"turn_on", "toggle", "set_temperature", "volume_set"}
)

_MOVING = {"closed": "closing", "open": "opening", "locked": "locking", "unlocked": "unlocking"}

_NOT_ON = OFF_STATES | {"unavailable", "unknown"}


@dataclass(frozen=True)
class Expectation:
    """Che cosa deve risultare su un'entità dopo le azioni."""

    state: str
    attributes: Mapping[str, float] = field(default_factory=dict)
    # Basta che sia acceso, in qualunque modo (un lettore "playing", un termostato "heat").
    any_on: bool = False
    # Stati di movimento che contano come reazione.
    moving: frozenset[str] = frozenset()
    # Per le scene: basta che lo stato (l'ora dell'ultima attivazione) cambi.
    changed_from: str | None = None
    # Altri stati che contano come riuscita (es. "unlocked" dopo aver aperto una serratura).
    accepted: frozenset[str] = frozenset()


def expectation(entity: Entity, actions: Sequence[Action]) -> Expectation | None:
    """Cosa deve risultare dopo le azioni; None se lo stato non può dirlo."""
    if not actions:
        return None
    if entity.domain == "scene":
        return Expectation(entity.state, changed_from=entity.state)
    if entity.domain in ("script", "automation"):
        return None  # lo stato di uno script veloce torna "off" prima che lo si guardi
    for action in actions:
        if action.service not in PREDICTABLE:
            return None
        if set(action.data) - _MODELED.get(action.service, set()) - _HARMLESS:
            return None
    moving_cover = entity.domain == "cover" and entity.state in ("opening", "closing")
    if moving_cover and any(a.service == "toggle" for a in actions):
        return None  # su una tapparella in movimento HA la ferma, non la inverte
    current = entity
    any_on = False
    for action in actions:
        predicted = simulate(current, action)
        current = replace(current, state=predicted["state"], attributes=predicted["attributes"])
        if action.service in ("turn_on", "toggle"):
            any_on = current.state not in OFF_STATES
        elif action.service in _STATE_SETTERS or "hvac_mode" in action.data:
            any_on = False
    attributes = {
        key: current.attributes[key]
        for key in _TOLERANCE
        if _number(current.attributes.get(key))
        and current.attributes.get(key) != entity.attributes.get(key)
    }
    moving = {_MOVING[current.state]} if current.state in _MOVING else set()
    if current.state.startswith("armed_"):
        moving |= {"arming", "pending"}  # il ritardo d'uscita dell'allarme
    accepted: set[str] = set()
    if entity.domain == "lock" and actions[-1].service == "open":
        if entity.state == "unlocked":
            return None  # molte serrature tornano subito a "unlocked": non si vede niente
        accepted.add("unlocked")
    if "current_position" in attributes:
        old = entity.attributes.get("current_position")
        target = attributes["current_position"]
        if not _number(old):
            moving = {"opening", "closing"}
        elif target != old:
            moving = {"opening" if target > old else "closing"}
    return Expectation(
        current.state, attributes, any_on, frozenset(moving), accepted=frozenset(accepted)
    )


def check(entity: Entity | None, exp: Expectation) -> Status | None:
    """DONE o MOVING se l'entità ha reagito come atteso; None se non ancora."""
    if entity is None:
        return None
    if exp.changed_from is not None:
        return Status.DONE if entity.state != exp.changed_from else None
    if exp.any_on:
        state_ok = entity.state not in _NOT_ON
    elif exp.state in OFF_STATES:
        state_ok = entity.state in OFF_STATES
    else:
        state_ok = entity.state == exp.state or entity.state in exp.accepted
    attributes_ok = all(
        _number(entity.attributes.get(key))
        and abs(entity.attributes[key] - value) <= _TOLERANCE[key]
        for key, value in exp.attributes.items()
    )
    if state_ok and attributes_ok:
        return Status.DONE
    if entity.state in exp.moving:
        return Status.MOVING
    return None


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)
