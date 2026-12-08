"""Corsia veloce: dal riconoscitore di Home Assistant al piano, senza LLM.

Le risposte del riconoscitore sono copiate da Home Assistant 2026.11 (l'HA di
prova), così se HA cambia formato basta confrontarle.
"""

import asyncio
from typing import Any

import pytest

from bartimaeus.fast_lane import RECOGNIZE_COMMAND, FastLane, agent_only, interpret
from bartimaeus.ha.catalog import Catalog
from bartimaeus.ha.client import HAError
from bartimaeus.plan import Action


def recognized(
    intent: str,
    targets: list[str],
    *,
    match: bool = True,
    source: str = "builtin",
    unmatched: dict[str, Any] | None = None,
    **slots: Any,
) -> dict[str, Any]:
    """Una risposta del riconoscitore: `slots` sono i valori (es. area="Cucina")."""
    return {
        "intent": {"name": intent},
        "slots": {name: str(value) for name, value in slots.items()},
        "details": {
            name: {"name": name, "value": value, "text": str(value)}
            for name, value in slots.items()
        },
        "targets": {entity_id: {"matched": True} for entity_id in targets},
        "match": match,
        "sentence_template": "",
        "unmatched_slots": unmatched or {},
        "source": source,
    }


# "spegni la luce della cucina"
KITCHEN_LIGHT_OFF = recognized("HassTurnOff", ["light.cucina"], area="Cucina", domain="light")


def test_turn_off_by_area(catalog: Catalog) -> None:
    plan, intent, reason = interpret(KITCHEN_LIGHT_OFF, catalog)

    assert plan is not None, reason
    assert plan.actions == (Action("light", "turn_off", ("light.cucina",)),)
    assert plan.source == "corsia_veloce"
    assert plan.assumptions == ()
    assert intent == "HassTurnOff"


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        # "chiudi la tapparella della cucina": per le tapparelle spegni vuol dire chiudi.
        (
            recognized(
                "HassTurnOff",
                ["cover.tapparella_cucina"],
                device_class="shutter",
                area="Cucina",
                domain="cover",
            ),
            Action("cover", "close_cover", ("cover.tapparella_cucina",)),
        ),
        # "apri la tapparella cucina"
        (
            recognized("HassTurnOn", ["cover.tapparella_cucina"], name="Tapparella cucina"),
            Action("cover", "open_cover", ("cover.tapparella_cucina",)),
        ),
        # "chiudi la tapparella della cucina a metà"
        (
            recognized(
                "HassSetPosition",
                ["cover.tapparella_cucina"],
                device_class="shutter",
                area="Cucina",
                position=50,
                domain="cover",
            ),
            Action("cover", "set_cover_position", ("cover.tapparella_cucina",), {"position": 50}),
        ),
        # "imposta la luminosità della cucina al 40%"
        (
            recognized(
                "HassLightSet", ["light.cucina"], area="Cucina", brightness=40, domain="light"
            ),
            Action("light", "turn_on", ("light.cucina",), {"brightness_pct": 40}),
        ),
        # "imposta il termostato di casa a 22 gradi": 22.0 diventa 22.
        (
            recognized(
                "HassClimateSetTemperature",
                ["climate.termostato"],
                name="Termostato di casa",
                temperature=22.0,
            ),
            Action("climate", "set_temperature", ("climate.termostato",), {"temperature": 22}),
        ),
        # "accendi presa caldaia"
        (
            recognized("HassTurnOn", ["switch.presa_caldaia"], name="Presa caldaia"),
            Action("switch", "turn_on", ("switch.presa_caldaia",)),
        ),
        # "buonanotte"
        (
            recognized("HassTurnOn", ["scene.buonanotte"], name="Buonanotte"),
            Action("scene", "turn_on", ("scene.buonanotte",)),
        ),
    ],
)
def test_supported_intents(catalog: Catalog, result: dict[str, Any], expected: Action) -> None:
    plan, _, reason = interpret(result, catalog)
    assert plan is not None, reason
    assert plan.actions == (expected,)


def test_several_targets_become_one_action(catalog: Catalog) -> None:
    # "spegni tutte le luci"
    lights = ["light.comodino", "light.plafoniera_soggiorno", "light.cucina"]
    plan, _, _ = interpret(recognized("HassTurnOff", lights, domain="light"), catalog)

    assert plan is not None
    assert plan.actions == (Action("light", "turn_off", tuple(lights)),)


def test_mixed_domains_get_one_action_each(catalog: Catalog) -> None:
    result = recognized("HassTurnOff", ["light.cucina", "cover.tapparella_cucina"], area="Cucina")
    plan, _, _ = interpret(result, catalog)

    assert plan is not None
    assert plan.actions == (
        Action("light", "turn_off", ("light.cucina",)),
        Action("cover", "close_cover", ("cover.tapparella_cucina",)),
    )


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        (None, "non l'ha riconosciuta"),
        # "spegni la luce della cucina tra 5 minuti": un timer che poi esegue la frase.
        (
            recognized(
                "HassStartTimer",
                [],
                conversation_command="spegni la luce della cucina",
                minutes=5.0,
            ),
            "intento HassStartTimer non gestito",
        ),
        # "la luce della cucina è accesa?": una domanda.
        (recognized("HassGetState", [], match=False, state="on"), "HassGetState non gestito"),
        # "apri il garage": nessuna entità si chiama così.
        (
            recognized("HassTurnOn", [], match=False, unmatched={"name": "garage"}),
            "solo in parte (name='garage')",
        ),
        # "accendi la luce": manca la stanza, che HA prenderebbe dal dispositivo che ascolta.
        (recognized("HassTurnOn", [], match=False, domain="light"), "manca su cosa agire"),
        # Frasi personalizzate e automazioni possono fare qualsiasi cosa.
        ({"match": True, "source": "trigger", "sentence_template": "ciao"}, "frase trigger"),
        (
            recognized("HassTurnOn", ["light.cucina"], source="custom", name="Luce cucina"),
            "frase custom",
        ),
        # "apri basculante garage": i dispositivi delicati li gestisce l'agente.
        (
            recognized("HassTurnOn", ["cover.basculante_garage"], name="Basculante garage"),
            "Basculante garage è un dispositivo delicato",
        ),
        # Spegnere una scena non vuol dire niente.
        (
            recognized("HassTurnOff", ["scene.buonanotte"], name="Buonanotte"),
            "dominio scene non gestito",
        ),
        # Lo stesso nome su più dispositivi: decide l'agente.
        (
            recognized("HassTurnOn", ["light.cucina", "light.comodino"], name="lampada"),
            "il nome corrisponde a più dispositivi",
        ),
        # Esposta ad Assist ma non a Bartimaeus.
        (
            recognized("HassTurnOff", ["media_player.tv_soggiorno"], name="TV"),
            "media_player.tv_soggiorno non è visibile a Bartimaeus",
        ),
        # "accendi la luce della cucina rossa": il colore non lo sa gestire.
        (
            recognized("HassLightSet", ["light.cucina"], area="Cucina", color="red"),
            "parametri non gestiti: color",
        ),
        (
            recognized("HassLightSet", ["light.cucina"], area="Cucina", brightness="tanto"),
            "valore di brightness non numerico",
        ),
        # La tapparella della cameretta si apre e si chiude soltanto.
        (
            recognized("HassSetPosition", ["cover.tapparella_cameretta"], name="x", position=50),
            "non supporta questa azione",
        ),
        (recognized("HassTurnOff", [], area="Cucina", domain="light"), "nessun dispositivo"),
    ],
)
def test_goes_to_the_agent(catalog: Catalog, result: dict[str, Any] | None, reason: str) -> None:
    plan, _, why = interpret(result, catalog)
    assert plan is None
    assert reason in why


def test_unconfirmed_targets_go_to_the_agent(catalog: Catalog) -> None:
    result = dict(KITCHEN_LIGHT_OFF, targets={"light.cucina": {"matched": False}})
    plan, _, reason = interpret(result, catalog)
    assert plan is None
    assert "non tutti confermati" in reason


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("spegni la luce della cucina?", "è una domanda"),
        ("non spegnere la luce della cucina", "«non»"),
        ("spegni la luce della cucina tra 5 minuti", "«tra»"),
        ("se piove chiudi la tapparella", "«se»"),
        ("spegni la luce, anzi no", "«anzi»"),
        ("lascia accesa la luce finché non torno", "«finche»"),
        ("spegni la luce della cucina alle 22", "«alle»"),
        ("   ", "frase vuota"),
        ("spegni la luce della cucina", ""),
        ("Chiudi la tapparella della cucina, per favore.", ""),
    ],
)
def test_agent_only(text: str, reason: str) -> None:
    if reason:
        assert reason in agent_only(text)
    else:
        assert agent_only(text) == ""


class StubClient:
    """Risponde al riconoscitore come Home Assistant, o fallisce come richiesto."""

    def __init__(self, result: Any = None, *, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.hang = False
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def command(self, command_type: str, **payload: Any) -> Any:
        self.sent.append((command_type, payload))
        if self.hang:
            await asyncio.sleep(10)
        if self.error is not None:
            raise self.error
        return self.result


async def test_propose_asks_home_assistant(catalog: Catalog) -> None:
    times = iter([10.0, 10.02])
    client = StubClient({"results": [KITCHEN_LIGHT_OFF]})
    lane = FastLane(client, clock=lambda: next(times))

    result = await lane.propose("spegni la luce della cucina", catalog)

    assert client.sent == [
        (RECOGNIZE_COMMAND, {"sentences": ["spegni la luce della cucina"], "language": "it"})
    ]
    assert result.plan is not None
    assert result.plan.actions == (Action("light", "turn_off", ("light.cucina",)),)
    assert result.intent == "HassTurnOff"
    assert result.reason == ""
    assert result.elapsed == pytest.approx(0.02)


async def test_propose_skips_home_assistant_for_agent_only_sentences(catalog: Catalog) -> None:
    client = StubClient({"results": [KITCHEN_LIGHT_OFF]})

    result = await FastLane(client).propose("non spegnere la luce della cucina", catalog)

    assert result.plan is None
    assert result.reason == "contiene «non»"
    assert client.sent == []


@pytest.mark.parametrize(
    "client",
    [
        StubClient(error=HAError("Connessione con Home Assistant interrotta")),
        StubClient({"results": []}),
        StubClient(None),
    ],
)
async def test_propose_never_fails(catalog: Catalog, client: StubClient) -> None:
    result = await FastLane(client).propose("spegni la luce della cucina", catalog)
    assert result.plan is None
    assert "riconoscitore non disponibile" in result.reason


async def test_propose_gives_up_when_home_assistant_is_slow(catalog: Catalog) -> None:
    client = StubClient({"results": [KITCHEN_LIGHT_OFF]})
    client.hang = True

    result = await FastLane(client, timeout=0.01).propose("spegni la luce della cucina", catalog)

    assert result.plan is None
    assert result.reason == "riconoscitore non disponibile (TimeoutError)"


async def test_propose_survives_an_unexpected_format(catalog: Catalog) -> None:
    # Se una versione futura di HA cambia formato, decide l'agente.
    weird = dict(KITCHEN_LIGHT_OFF, targets=["light.cucina"])
    result = await FastLane(StubClient({"results": [weird]})).propose("spegni la luce", catalog)

    assert result.plan is None
    assert result.reason == "risposta inattesa (AttributeError)"
    assert result.intent is None
