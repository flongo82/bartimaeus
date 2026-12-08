"""La corsia veloce: i comandi semplici riconosciuti da Home Assistant, senza LLM.

Home Assistant sa riconoscere le frasi italiane più comuni ("spegni la luce
della cucina", "tapparella cucina al 50%") in pochi millisecondi. Qui si usa
solo il suo riconoscitore (`conversation/agent/homeassistant/debug`), che non
esegue niente: dice quale intento ha capito e su quali entità. Da questo si
costruisce un piano, che poi segue la stessa strada di quelli dell'agente:
validazione, policy, conferme, esecuzione verificata.

La corsia è prudente di proposito. Basta un dubbio e la frase va all'agente:
- domande e frasi con negazioni, condizioni o tempi ("non", "se", "tra"...);
- intenti diversi da accendi/spegni, luminosità, posizione e temperatura;
- frasi riconosciute solo in parte, o con parametri che non sa gestire;
- dispositivi delicati (serrature, allarmi, valvole, garage, cancelli,
  porte) o di domini che non conosce;
- un nome che corrisponde a più dispositivi;
- entità che Bartimaeus non vede;
- riconoscitore lento o non disponibile.

Le frasi senza stanza ("accendi la luce") per ora vanno all'agente: Home
Assistant le risolve con la stanza del dispositivo che ascolta, che si avrà
con l'integrazione (Fase 2).

È un'API pensata per il debug e può cambiare da una versione all'altra: per
questo ogni risposta inattesa manda la frase all'agente invece di fallire.
"""

from __future__ import annotations

import asyncio
import logging
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from bartimaeus.execution import is_delicate
from bartimaeus.ha.catalog import Catalog, Entity
from bartimaeus.plan import Action, Plan, validate_plan

_LOGGER = logging.getLogger(__name__)

RECOGNIZE_COMMAND = "conversation/agent/homeassistant/debug"
SOURCE = "corsia_veloce"

# Intento -> dominio -> servizio, come lo eseguirebbe Home Assistant.
_SERVICES: dict[str, dict[str, str]] = {
    "HassTurnOn": {
        "light": "turn_on",
        "switch": "turn_on",
        "fan": "turn_on",
        "media_player": "turn_on",
        "climate": "turn_on",
        "cover": "open_cover",
        "scene": "turn_on",
    },
    "HassTurnOff": {
        "light": "turn_off",
        "switch": "turn_off",
        "fan": "turn_off",
        "media_player": "turn_off",
        "climate": "turn_off",
        "cover": "close_cover",
    },
    "HassLightSet": {"light": "turn_on"},
    "HassSetPosition": {"cover": "set_cover_position"},
    "HassClimateSetTemperature": {"climate": "set_temperature"},
}

# Intento -> (slot con il valore, parametro del servizio).
_VALUES = {
    "HassLightSet": ("brightness", "brightness_pct"),
    "HassSetPosition": ("position", "position"),
    "HassClimateSetTemperature": ("temperature", "temperature"),
}

# Slot che dicono solo su cosa agire.
_TARGET_SLOTS = frozenset({"name", "area", "floor", "domain", "device_class"})

# Parole che cambiano il senso del comando: negazioni, condizioni, tempi,
# ripensamenti. Con queste decide l'agente, anche se HA riconoscesse la frase.
_AGENT_WORDS = frozenset(
    "non anzi se quando dopo tra fra alle entro finche appena mentre poi".split()
)


class CommandSender(Protocol):
    async def command(self, command_type: str, **payload: Any) -> Any: ...


@dataclass(frozen=True)
class FastLaneResult:
    """Cosa ha deciso la corsia veloce per una frase."""

    # Il piano, o None se la frase va all'agente.
    plan: Plan | None
    # L'intento riconosciuto da Home Assistant, se c'è.
    intent: str | None = None
    # Perché la frase va all'agente (vuoto se c'è un piano).
    reason: str = ""
    # Quanto ci ha messo il riconoscitore.
    elapsed: float = 0.0


class FastLane:
    def __init__(
        self,
        client: CommandSender,
        *,
        language: str = "it",
        timeout: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._language = language
        self._timeout = timeout
        self._clock = clock

    async def propose(self, text: str, catalog: Catalog) -> FastLaneResult:
        """Il piano per la frase, se è un comando semplice e senza dubbi."""
        if reason := agent_only(text):
            return FastLaneResult(None, reason=reason)
        started = self._clock()
        try:
            response = await asyncio.wait_for(
                self._client.command(RECOGNIZE_COMMAND, sentences=[text], language=self._language),
                self._timeout,
            )
            result = response["results"][0]
        except Exception as err:
            # Non deve mai fermare la frase: al peggio risponde l'agente.
            _LOGGER.warning("Riconoscitore di Home Assistant non disponibile: %r", err)
            return FastLaneResult(
                None,
                reason=f"riconoscitore non disponibile ({type(err).__name__})",
                elapsed=self._clock() - started,
            )
        elapsed = self._clock() - started
        try:
            plan, intent, reason = interpret(result, catalog)
        except Exception as err:
            _LOGGER.warning("Risposta inattesa dal riconoscitore: %r", result, exc_info=True)
            return FastLaneResult(
                None, reason=f"risposta inattesa ({type(err).__name__})", elapsed=elapsed
            )
        return FastLaneResult(plan, intent, reason, elapsed)


def agent_only(text: str) -> str:
    """Perché la frase va comunque all'agente; vuoto se la corsia può provarci."""
    if "?" in text:
        return "è una domanda"
    words = _words(text)
    if not words:
        return "frase vuota"
    if found := [w for w in words if w in _AGENT_WORDS]:
        return f"contiene «{found[0]}»"
    return ""


def interpret(
    result: Mapping[str, Any] | None, catalog: Catalog
) -> tuple[Plan | None, str | None, str]:
    """Dal risultato del riconoscitore al piano: (piano, intento, perché no)."""
    if not result:
        return None, None, "Home Assistant non l'ha riconosciuta"
    if result.get("source") != "builtin":
        # Una frase personalizzata o un'automazione: può fare qualsiasi cosa.
        return None, None, f"frase {result.get('source') or 'sconosciuta'} di Home Assistant"
    intent = (result.get("intent") or {}).get("name")
    services = _SERVICES.get(intent or "")
    if services is None:
        return None, intent, f"intento {intent} non gestito"
    if not result.get("match"):
        unmatched = result.get("unmatched_slots") or {}
        if unmatched:
            missing = ", ".join(f"{k}={v!r}" for k, v in unmatched.items())
            return None, intent, f"riconosciuta solo in parte ({missing})"
        return None, intent, "manca su cosa agire (forse la stanza)"

    details: Mapping[str, Any] = result.get("details") or {}
    value_slot, parameter = _VALUES.get(intent or "", (None, None))
    if extra := sorted(set(details) - _TARGET_SLOTS - {value_slot}):
        return None, intent, f"parametri non gestiti: {', '.join(extra)}"
    data: dict[str, Any] = {}
    if value_slot is not None and parameter is not None:
        value = (details.get(value_slot) or {}).get("value")
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None, intent, f"valore di {value_slot} non numerico: {value!r}"
        data[parameter] = int(value) if float(value).is_integer() else value

    targets: Mapping[str, Any] = result.get("targets") or {}
    if not targets:
        return None, intent, "nessun dispositivo corrisponde"
    if any(not (t or {}).get("matched") for t in targets.values()):
        return None, intent, "bersagli non tutti confermati"
    if "name" in details and len(targets) > 1:
        names = ", ".join(targets)
        return None, intent, f"il nome corrisponde a più dispositivi ({names})"

    groups: dict[tuple[str, str], list[str]] = {}
    for entity_id in targets:
        entity = catalog.entities.get(entity_id)
        if entity is None:
            return None, intent, f"{entity_id} non è visibile a Bartimaeus"
        if reason := _not_for_fast_lane(entity, services):
            return None, intent, reason
        key = (entity.domain, services[entity.domain])
        groups.setdefault(key, []).append(entity_id)

    plan = Plan(
        tuple(
            Action(domain, service, tuple(entity_ids), dict(data))
            for (domain, service), entity_ids in groups.items()
        ),
        source=SOURCE,
    )
    if problems := validate_plan(plan, catalog):
        return None, intent, "; ".join(problems)
    return plan, intent, ""


def _not_for_fast_lane(entity: Entity, services: Mapping[str, str]) -> str:
    if is_delicate(entity):
        return f"{entity.name} è un dispositivo delicato"
    if entity.domain not in services:
        return f"dominio {entity.domain} non gestito dalla corsia veloce"
    return ""


def _words(text: str) -> list[str]:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    letters = "".join(c if c.isalnum() else " " for c in decomposed if not unicodedata.combining(c))
    return letters.split()
