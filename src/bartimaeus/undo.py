"""Annulla: rimettere com'era ciò che l'ultimo comando ha cambiato.

L'architettura prevedeva un'istantanea con `scene.create`, da riattivare per
annullare. Qui l'istantanea è invece lo stato che Bartimaeus conosce già, e
"annulla" diventa un piano come gli altri: passa dalla policy e chiede
conferma. Per tre ragioni:
- riattivare una scena scavalcherebbe la policy: se l'ultimo comando ha
  chiuso a chiave la porta, annullarlo vuol dire sbloccarla, un'azione rossa;
- l'utente sente che cosa verrà fatto ("porto la tapparella all'80%") e lo
  conferma, come per ogni altro piano;
- niente scene temporanee in HA, che comparirebbero nel catalogo e, con le
  impostazioni predefinite, verrebbero perfino esposte ad Assist.

Si ripristina ciò che i servizi sanno ripristinare: acceso o spento e
luminosità, posizione delle tapparelle, modalità e temperatura dei
termostati, serrature, valvole, volume. Colori ed effetti delle luci restano
come sono. Ciò che non si sa rimettere com'era (un allarme che vuole il
codice, un dispositivo che Bartimaeus non vede) viene detto all'utente, non
ignorato in silenzio.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from bartimaeus.ha.catalog import Catalog, Entity
from bartimaeus.plan import Action, Plan, validate_plan
from bartimaeus.simulation import OFF_STATES

_ON_OFF_DOMAINS = frozenset({"switch", "fan", "input_boolean", "humidifier", "media_player"})

# Attributi che "annulla" non sa rimettere com'erano: se cambiano, lo si dice.
_NOT_RESTORED = {
    "light": (
        "hs_color",
        "rgb_color",
        "rgbw_color",
        "rgbww_color",
        "xy_color",
        "color_temp_kelvin",
        "effect",
    ),
    "fan": ("percentage", "preset_mode", "oscillating", "direction"),
    "climate": (
        "target_temp_low",
        "target_temp_high",
        "target_humidity",
        "preset_mode",
        "fan_mode",
        "swing_mode",
    ),
    "humidifier": ("humidity", "mode"),
    "cover": ("current_tilt_position",),
    "media_player": ("source", "sound_mode", "is_volume_muted", "media_content_id"),
}


@dataclass(frozen=True)
class Snapshot:
    """Lo stato delle entità toccate da un piano, prima di eseguirlo."""

    entities: Mapping[str, Entity]
    # Entità comandate (per esempio da una scena) che Bartimaeus non vede.
    unseen: tuple[str, ...] = ()

    def restricted_to(self, other: Snapshot) -> Snapshot:
        """Solo le entità presenti anche in `other` (es. quelle davvero comandate)."""
        return Snapshot(
            {e: v for e, v in self.entities.items() if e in other.entities},
            tuple(u for u in self.unseen if u in other.unseen),
        )


@dataclass(frozen=True)
class Restore:
    """Il piano che rimette le cose com'erano, e ciò che non si può rimettere."""

    plan: Plan | None
    lost: tuple[str, ...] = ()


def take_snapshot(plan: Plan, catalog: Catalog) -> Snapshot:
    """Fotografa le entità del piano; di una scena, i dispositivi che comanda."""
    entities: dict[str, Entity] = {}
    unseen: list[str] = []
    for entity_id in plan.entity_ids:
        entity = catalog.entities.get(entity_id)
        if entity is None:
            continue
        if entity.domain != "scene":
            entities.setdefault(entity_id, entity)
            continue
        members = entity.attributes.get("entity_id")
        if not isinstance(members, list):
            unseen.append(entity.name)
            continue
        for member_id in members:
            member = catalog.entities.get(member_id)
            if member is None:
                unseen.append(str(member_id))
            else:
                entities.setdefault(member_id, member)
    return Snapshot(entities, tuple(dict.fromkeys(unseen)))


def restore_plan(snapshot: Snapshot, catalog: Catalog) -> Restore:
    """Le azioni che riportano le entità allo stato dell'istantanea.

    Solo per le entità cambiate. Ogni azione è validata come quelle proposte
    dall'agente; quelle non valide finiscono tra ciò che non si può rimettere.
    """
    lost: list[str] = list(snapshot.unseen)
    todo: list[tuple[Entity, list[tuple[str, dict]]]] = []
    for entity_id, before in snapshot.entities.items():
        now = catalog.entities.get(entity_id)
        if now is None:
            lost.append(before.name)
            continue
        steps = _restore(before, now, catalog)
        if steps is None or _unrestorable_change(before, now):
            # Ciò che si sa rimettere si rimette, ma si dice che non è tutto.
            lost.append(now.name)
        if steps:
            todo.append((now, steps))

    # A turni: prima il primo passo di ogni entità, poi il secondo... Così i
    # passi di un'entità restano nel loro ordine, e quelli uguali si raggruppano.
    valid: list[Action] = []
    dropped: set[str] = set()
    for index in range(max((len(steps) for _, steps in todo), default=0)):
        groups: dict[tuple[str, str, tuple[tuple[str, Any], ...]], list[Entity]] = {}
        for entity, steps in todo:
            if index < len(steps) and entity.entity_id not in dropped:
                service, data = steps[index]
                key = (entity.domain, service, tuple(sorted(data.items())))
                groups.setdefault(key, []).append(entity)
        for (domain, service, data), entities in groups.items():
            ids = tuple(e.entity_id for e in entities)
            action = Action(domain, service, ids, dict(data))
            if validate_plan(Plan((action,)), catalog):
                lost += [e.name for e in entities]
                dropped.update(ids)
            else:
                valid.append(action)
    plan = Plan(tuple(valid), source="annulla") if valid else None
    return Restore(plan, tuple(dict.fromkeys(lost)))


def _unrestorable_change(before: Entity, now: Entity) -> bool:
    """True se è cambiato qualcosa che i passi di ripristino non toccano."""
    if before.state in OFF_STATES or now.state in OFF_STATES:
        return False  # da spento conta solo lo stato
    if now.domain == "media_player" and before.state != now.state:
        return True  # da "playing" a "paused": la riproduzione non si riprende
    attributes = _NOT_RESTORED.get(now.domain, ())
    return any(before.attributes.get(a) != now.attributes.get(a) for a in attributes)


def _restore(before: Entity, now: Entity, catalog: Catalog) -> list[tuple[str, dict]] | None:
    """Servizi e parametri per tornare a `before`; [] se non serve niente, None se non si può."""
    if before.state == now.state and before.attributes == now.attributes:
        return []
    if before.state in ("unavailable", "unknown"):
        return None
    steps = _steps(before, now)
    if steps is None:
        return None
    services = catalog.services.get(now.domain, {})
    for service, _ in steps:
        offered = services.get(service)
        if offered is None or not offered.applies_to(now):
            return None
    return steps


def _steps(before: Entity, now: Entity) -> list[tuple[str, dict]] | None:
    b, n = before.attributes, now.attributes
    match now.domain:
        case "light":
            if before.state == "off":
                return [] if now.state == "off" else [("turn_off", {})]
            data = {}
            # Si confronta in percentuale, come si imposta: 180 diventa 71%, cioè 181.
            if _number(b.get("brightness")):
                percent = max(1, round(b["brightness"] * 100 / 255))
                now_percent = (
                    round(n["brightness"] * 100 / 255) if _number(n.get("brightness")) else None
                )
                if percent != now_percent:
                    data["brightness_pct"] = percent
            return [("turn_on", data)] if now.state == "off" or data else []
        case domain if domain in _ON_OFF_DOMAINS:
            was_off, is_off = before.state in OFF_STATES, now.state in OFF_STATES
            steps: list[tuple[str, dict]] = []
            if was_off != is_off:
                steps.append(("turn_off" if was_off else "turn_on", {}))
            volume = b.get("volume_level")
            if (
                domain == "media_player"
                and not was_off
                and _number(volume)
                and volume != n.get("volume_level")
            ):
                steps.append(("volume_set", {"volume_level": volume}))
            return steps
        case "cover":
            position = b.get("current_position")
            if _number(position) and before.state in ("open", "closed"):
                if position == n.get("current_position") and now.state == before.state:
                    return []
                return [("set_cover_position", {"position": position})]
            if before.state in ("open", "closed"):
                if now.state == before.state:
                    return []
                return [("open_cover" if before.state == "open" else "close_cover", {})]
            return None
        case "climate":
            temperature = b.get("temperature")
            new_temperature = _number(temperature) and temperature != n.get("temperature")
            new_mode = before.state != now.state
            modes = b.get("hvac_modes")
            if new_mode and (not isinstance(modes, list) or before.state not in modes):
                return None
            if new_temperature and new_mode:
                # Un comando solo: un termostato spento potrebbe rifiutare la temperatura.
                return [
                    ("set_temperature", {"temperature": temperature, "hvac_mode": before.state})
                ]
            if new_temperature:
                return [("set_temperature", {"temperature": temperature})]
            return [("set_hvac_mode", {"hvac_mode": before.state})] if new_mode else []
        case "lock":
            if now.state == before.state:
                return []
            services = {"locked": "lock", "unlocked": "unlock"}
            return [(services[before.state], {})] if before.state in services else None
        case "valve":
            if now.state == before.state:
                return []
            services = {"open": "open_valve", "closed": "close_valve"}
            return [(services[before.state], {})] if before.state in services else None
        case "script" | "automation" | "button":
            return None  # quello che hanno fatto non si disfa
        case _:
            # Allarmi (vogliono un codice) e tutto il resto: se lo stato è
            # cambiato, non so rimetterlo com'era.
            return [] if now.state == before.state else None


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)
