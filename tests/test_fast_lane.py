"""The fast lane: from Home Assistant's recognizer to the plan, without an LLM.

The recognizer's answers are copied from Home Assistant 2026.11 (the sandbox
HA): if HA changes its format, comparing them is enough to see how.
"""

import asyncio
from dataclasses import replace
from typing import Any

import pytest

from bartimaeus.fast_lane import (
    RECOGNIZE_COMMAND,
    WARM_UP_SENTENCE,
    FastLane,
    agent_only,
    house_words,
    interpret,
    misheard_names,
    plain_names,
    sounding_names,
)
from bartimaeus.ha.catalog import Catalog
from bartimaeus.ha.client import HAError
from bartimaeus.languages import get_language
from bartimaeus.memory import HouseMemory
from bartimaeus.plan import Action

IT = get_language("it")
EN = get_language("en")


def recognized(
    intent: str,
    targets: list[str],
    *,
    match: bool = True,
    source: str = "builtin",
    unmatched: dict[str, Any] | None = None,
    **slots: Any,
) -> dict[str, Any]:
    """An answer of the recognizer: `slots` are the values (e.g. area="Cucina")."""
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


# "spegni la luce della cucina" (turn off the kitchen light)
KITCHEN_LIGHT_OFF = recognized("HassTurnOff", ["light.cucina"], area="Cucina", domain="light")


def test_turn_off_by_area(catalog: Catalog) -> None:
    plan, intent, reason = interpret(KITCHEN_LIGHT_OFF, catalog)

    assert plan is not None, reason
    assert plan.actions == (Action("light", "turn_off", ("light.cucina",)),)
    assert plan.source == "fast_lane"
    assert plan.assumptions == ()
    assert intent == "HassTurnOff"


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        # "chiudi la tapparella della cucina": for blinds, "turn off" means close.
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
        # "apri la tapparella cucina" (open the kitchen blind)
        (
            recognized("HassTurnOn", ["cover.tapparella_cucina"], name="Tapparella cucina"),
            Action("cover", "open_cover", ("cover.tapparella_cucina",)),
        ),
        # "chiudi la tapparella della cucina a metà" (close the kitchen blind halfway)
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
        # "imposta la luminosità della cucina al 40%" (kitchen brightness to 40%)
        (
            recognized(
                "HassLightSet", ["light.cucina"], area="Cucina", brightness=40, domain="light"
            ),
            Action("light", "turn_on", ("light.cucina",), {"brightness_pct": 40}),
        ),
        # "imposta il termostato di casa a 22 gradi" (thermostat to 22 degrees): 22.0 becomes 22.
        (
            recognized(
                "HassClimateSetTemperature",
                ["climate.termostato"],
                name="Termostato di casa",
                temperature=22.0,
            ),
            Action("climate", "set_temperature", ("climate.termostato",), {"temperature": 22}),
        ),
        # "accendi presa caldaia" (turn on the boiler plug)
        (
            recognized("HassTurnOn", ["switch.presa_caldaia"], name="Presa caldaia"),
            Action("switch", "turn_on", ("switch.presa_caldaia",)),
        ),
        # "buonanotte" (goodnight)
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
    # "spegni tutte le luci" (turn off all the lights)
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
        (None, "did not recognize it"),
        # "spegni la luce della cucina tra 5 minuti" (in 5 minutes): a timer that then runs
        # the sentence.
        (
            recognized(
                "HassStartTimer",
                [],
                conversation_command="spegni la luce della cucina",
                minutes=5.0,
            ),
            "intent HassStartTimer not handled",
        ),
        # "la luce della cucina è accesa?" (is the kitchen light on?): a question.
        (recognized("HassGetState", [], match=False, state="on"), "HassGetState not handled"),
        # "apri il garage" (open the garage): no entity has that name.
        (
            recognized("HassTurnOn", [], match=False, unmatched={"name": "garage"}),
            "partly recognized (name='garage')",
        ),
        # "accendi la luce" (turn on the light): the room is missing, which HA would take
        # from the device that is listening.
        (recognized("HassTurnOn", [], match=False, domain="light"), "nothing to act on"),
        # Custom sentences and automations can do anything.
        ({"match": True, "source": "trigger", "sentence_template": "ciao"}, "trigger sentence"),
        (
            recognized("HassTurnOn", ["light.cucina"], source="custom", name="Luce cucina"),
            "custom sentence",
        ),
        # "apri basculante garage" (open the garage door): sensitive devices are for the agent.
        (
            recognized("HassTurnOn", ["cover.basculante_garage"], name="Basculante garage"),
            "Basculante garage is a sensitive device",
        ),
        # Turning off a scene means nothing.
        (
            recognized("HassTurnOff", ["scene.buonanotte"], name="Buonanotte"),
            "domain scene not handled",
        ),
        # The same name on several devices: the agent decides.
        (
            recognized("HassTurnOn", ["light.cucina", "light.comodino"], name="lampada"),
            "the name matches more than one device",
        ),
        # Exposed to Assist but not to Bartimaeus.
        (
            recognized("HassTurnOff", ["media_player.tv_soggiorno"], name="TV"),
            "media_player.tv_soggiorno is not visible to Bartimaeus",
        ),
        # "accendi la luce della cucina rossa" (make the kitchen light red): it cannot
        # handle colors.
        (
            recognized("HassLightSet", ["light.cucina"], area="Cucina", color="red"),
            "parameters not handled: color",
        ),
        (
            recognized("HassLightSet", ["light.cucina"], area="Cucina", brightness="tanto"),
            "value of brightness is not a number",
        ),
        # The kids' room blind only opens and closes.
        (
            recognized("HassSetPosition", ["cover.tapparella_cameretta"], name="x", position=50),
            "does not support this action",
        ),
        (recognized("HassTurnOff", [], area="Cucina", domain="light"), "no device matches"),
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
    assert "not all targets matched" in reason


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("spegni la luce della cucina?", "it is a question"),
        ("non spegnere la luce della cucina", "it contains “non”"),
        ("spegni la luce della cucina tra 5 minuti", "it contains “tra”"),
        ("se piove chiudi la tapparella", "it contains “se”"),
        ("spegni la luce, anzi no", "it contains “anzi”"),
        ("lascia accesa la luce finché non torno", "it contains “finche”"),
        ("spegni la luce della cucina alle 22", "it contains “alle”"),
        ("   ", "empty sentence"),
        ("spegni la luce della cucina", ""),
        ("Chiudi la tapparella della cucina, per favore.", ""),
    ],
)
def test_agent_only(text: str, reason: str) -> None:
    if reason:
        assert agent_only(text, IT) == reason
    else:
        assert agent_only(text, IT) == ""


class StubClient:
    """Answers for the recognizer like Home Assistant, or fails as asked."""

    def __init__(self, result: Any = None, *, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.hang = False
        # Seconds it takes to answer, like a server loading a language.
        self.delay = 0.0
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def command(self, command_type: str, **payload: Any) -> Any:
        self.sent.append((command_type, payload))
        if self.hang:
            await asyncio.sleep(10)
        await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.result


async def test_propose_asks_home_assistant(catalog: Catalog) -> None:
    times = iter([10.0, 10.02])
    client = StubClient({"results": [KITCHEN_LIGHT_OFF]})
    lane = FastLane(client, IT, clock=lambda: next(times))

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

    result = await FastLane(client, IT).propose("non spegnere la luce della cucina", catalog)

    assert result.plan is None
    assert result.reason == "it contains “non”"
    assert client.sent == []


@pytest.mark.parametrize(
    "client",
    [
        StubClient(error=HAError("Connection with Home Assistant lost")),
        StubClient({"results": []}),
        StubClient(None),
    ],
)
async def test_propose_never_fails(catalog: Catalog, client: StubClient) -> None:
    result = await FastLane(client, IT).propose("spegni la luce della cucina", catalog)
    assert result.plan is None
    assert "recognizer not available" in result.reason


async def test_propose_gives_up_when_home_assistant_is_slow(catalog: Catalog) -> None:
    client = StubClient({"results": [KITCHEN_LIGHT_OFF]})
    client.hang = True

    lane = FastLane(client, IT, timeout=0.01)
    result = await lane.propose("spegni la luce della cucina", catalog)

    assert result.plan is None
    assert result.reason == "recognizer not available (TimeoutError)"


async def test_warm_up_has_home_assistant_load_the_language() -> None:
    times = iter([5.0, 8.5])
    client = StubClient({"results": [None]})
    lane = FastLane(client, IT, clock=lambda: next(times))

    assert await lane.warm_up() == pytest.approx(3.5)
    assert client.sent == [(RECOGNIZE_COMMAND, {"sentences": [WARM_UP_SENTENCE], "language": "it"})]


async def test_warm_up_waits_longer_than_a_command(catalog: Catalog) -> None:
    # Loading the language is the slow time: a command would give up first.
    client = StubClient({"results": [KITCHEN_LIGHT_OFF]})
    client.delay = 0.05
    lane = FastLane(client, IT, timeout=0.01, warm_up_timeout=5.0)

    assert await lane.warm_up() is not None
    result = await lane.propose("spegni la luce della cucina", catalog)
    assert result.reason == "recognizer not available (TimeoutError)"


async def test_warm_up_never_fails() -> None:
    # Without it the first command is only slower: it must not stop Bartimaeus.
    broken = StubClient(error=HAError("Connection with Home Assistant lost"))
    assert await FastLane(broken, IT).warm_up() is None

    silent = StubClient({"results": [None]})
    silent.hang = True
    assert await FastLane(silent, IT, warm_up_timeout=0.01).warm_up() is None


async def test_propose_survives_an_unexpected_format(catalog: Catalog) -> None:
    # If a future version of HA changes the format, the agent decides.
    weird = dict(KITCHEN_LIGHT_OFF, targets=["light.cucina"])
    lane = FastLane(StubClient({"results": [weird]}), IT)
    result = await lane.propose("spegni la luce", catalog)

    assert result.plan is None
    assert result.reason == "unexpected answer (AttributeError)"
    assert result.intent is None


# --- In English ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("is the kitchen light on?", "it is a question"),
        ("don't turn off the kitchen light", "it contains “don”"),
        ("turn off the kitchen light in 5 minutes", "it contains “minutes”"),
        ("if it rains close the blind", "it contains “if”"),
        ("turn on the light when I get home", "it contains “when”"),
        ("turn off the kitchen light at 10", "it contains “at”"),
        ("turn off the light in the kitchen", ""),
        ("Close the kitchen blind, please.", ""),
    ],
)
def test_agent_only_in_english(text: str, reason: str) -> None:
    assert agent_only(text, EN) == reason


async def test_propose_asks_in_the_language_of_the_house(catalog: Catalog) -> None:
    client = StubClient({"results": [KITCHEN_LIGHT_OFF]})

    result = await FastLane(client, EN).propose("turn off the kitchen light", catalog)

    assert client.sent == [
        (RECOGNIZE_COMMAND, {"sentences": ["turn off the kitchen light"], "language": "en"})
    ]
    assert result.plan is not None


# --- Misheard names ----------------------------------------------------------------

# "Chiudi tutte le tappadelle del piano di sopra", as Canary heard it.
MISHEARD = recognized(
    "HassTurnOff",
    [],
    match=False,
    unmatched={"device_class": "tappadelle del piano "},
    floor="sopra",
    domain="cover",
)
# The same sentence with "tapparella": Home Assistant takes it.
UPSTAIRS_BLINDS = recognized(
    "HassTurnOff",
    ["cover.tapparella_camera", "cover.tapparella_cameretta"],
    device_class="tapparella",
    floor="piano di sopra",
    domain="cover",
)


class BySentence:
    """Answers for the recognizer depending on the sentence."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.sent: list[str] = []

    async def command(self, command_type: str, **payload: Any) -> Any:
        sentence = payload["sentences"][0]
        self.sent.append(sentence)
        return {"results": [self.answers.get(sentence)]}


def test_misheard_names(catalog: Catalog) -> None:
    def misheard(part: str) -> tuple[tuple[str, str], ...]:
        result = recognized("HassTurnOff", [], match=False, unmatched={"name": part})
        return misheard_names(result, catalog, IT)

    assert misheard("tappadelle del piano ") == (("tappadelle", "tapparella"),)
    assert misheard("dampparella della camera al 30%") == (("dampparella", "tapparella"),)
    # Right words, short words, and words too far from any name stay as they are.
    assert misheard("camera al 30%") == ()
    assert misheard("addapparecchio del soggiorno") == ()
    assert misheard("sala") == ()
    assert misheard_names(KITCHEN_LIGHT_OFF, catalog, IT) == ()
    assert misheard_names(None, catalog, IT) == ()


def test_house_words(catalog: Catalog) -> None:
    words = house_words(catalog, IT)
    # Devices, aliases, rooms, floors and the kinds of device of the language.
    assert {"plafoniera", "persiana", "soggiorno", "salotto", "sopra", "serranda"} <= set(words)
    assert all(len(w) >= 5 for w in words)


async def test_a_misheard_name_is_put_right(catalog: Catalog) -> None:
    heard = "Chiudi tutte le tappadelle del piano di sopra."
    meant = "Chiudi tutte le tapparella del piano di sopra."
    client = BySentence({heard: MISHEARD, meant: UPSTAIRS_BLINDS})

    result = await FastLane(client, IT).propose(heard, catalog)

    assert client.sent == [heard, meant]
    assert result.plan is not None
    assert result.plan.actions == (
        Action("cover", "close_cover", ("cover.tapparella_camera", "cover.tapparella_cameretta")),
    )
    # A guess: the policy will ask for confirmation.
    assert result.plan.assumptions == ("ho inteso «tappadelle» come «tapparella»",)
    assert result.corrections == (("tappadelle", "tapparella"),)
    assert result.reason == ""


async def test_nothing_close_means_no_second_try(catalog: Catalog) -> None:
    heard = "Chiudi l'addapparecchio del soggiorno."
    client = BySentence(
        {heard: recognized("HassTurnOn", [], match=False, unmatched={"name": "addapparecchio"})}
    )

    result = await FastLane(client, IT).propose(heard, catalog)

    assert client.sent == [heard]
    assert result.plan is None
    assert result.reason == "only partly recognized (name='addapparecchio')"


async def test_a_failed_second_try_keeps_the_first_reason(catalog: Catalog) -> None:
    heard = "Chiudi tutte le tappadelle del piano di sopra."
    client = BySentence({heard: MISHEARD})  # the corrected sentence is not recognized

    result = await FastLane(client, IT).propose(heard, catalog)

    assert len(client.sent) == 2
    assert result.plan is None
    assert result.reason == "only partly recognized (device_class='tappadelle del piano ')"
    assert result.corrections == ()


# --- Names said in full ------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "asked"),
    [
        ("accendi la lampada del comodino", "accendi la Lampada comodino"),
        ("Spegni la Lampada del comodino.", "Spegni la Lampada comodino."),
        ("apri la tapparella della camera", "apri la Tapparella camera"),
        ("imposta la tapparella della camera al 50%", "imposta la Tapparella camera al 50%"),
        (
            "accendi la presa della caldaia e la plafoniera del soggiorno",
            "accendi la Presa caldaia e la Plafoniera soggiorno",
        ),
        # A linking word that is part of the name, said another way or left out.
        ("imposta il termostato della casa a 20", "imposta il Termostato di casa a 20"),
        ("imposta il termostato casa a 20", "imposta il Termostato di casa a 20"),
    ],
)
def test_a_name_said_in_full_is_put_as_it_is_written(
    catalog: Catalog, said: str, asked: str
) -> None:
    assert plain_names(said, catalog, IT) == asked


@pytest.mark.parametrize(
    "said",
    [
        # Already as it is written, alias included.
        "accendi la lampada comodino",
        "imposta il termostato di casa a 20",
        "chiudi la persiana del salotto",
        # Half a name, or other words in between, is not the name.
        "accendi la lampada del",
        "accendi la lampada grande del comodino",
        "accendi la luce",
        "",
    ],
)
def test_anything_else_stays_as_it_was_said(catalog: Catalog, said: str) -> None:
    assert plain_names(said, catalog, IT) == said


def test_a_name_two_devices_would_share_stays_as_it_was_said(catalog: Catalog) -> None:
    twin = replace(catalog.entities["light.comodino"], entity_id="light.comodino_2")
    two = replace(catalog, entities={**catalog.entities, twin.entity_id: twin})

    assert plain_names("accendi la lampada del comodino", two, IT) == (
        "accendi la lampada del comodino"
    )


def test_english_says_names_as_they_are_written(catalog: Catalog) -> None:
    assert plain_names("accendi la lampada del comodino", catalog, EN) == (
        "accendi la lampada del comodino"
    )


BEDSIDE_LAMP_ON = recognized("HassTurnOn", ["light.comodino"], name="Lampada comodino")
# "accendi la lampada del comodino": Home Assistant looks for a device called "comodino".
BEDSIDE_NOT_FOUND = recognized("HassTurnOn", [], match=False, unmatched={"name": "comodino"})


async def test_a_name_said_in_full_is_asked_again_as_it_is_written(catalog: Catalog) -> None:
    said = "Accendi la lampada del comodino."
    asked = "Accendi la Lampada comodino."
    client = BySentence({said: BEDSIDE_NOT_FOUND, asked: BEDSIDE_LAMP_ON})

    result = await FastLane(client, IT).propose(said, catalog)

    assert client.sent == [said, asked]
    assert result.plan is not None
    assert result.plan.actions == (Action("light", "turn_on", ("light.comodino",)),)
    # Not a guess: the name is all there, so nothing more is asked than usual.
    assert result.plan.assumptions == ()
    assert result.corrections == ()
    assert result.asked_as == asked
    assert result.reason == ""


async def test_a_name_not_found_even_so_keeps_the_first_reason(catalog: Catalog) -> None:
    said = "Accendi la lampada del comodino."
    client = BySentence({said: BEDSIDE_NOT_FOUND})

    result = await FastLane(client, IT).propose(said, catalog)

    assert client.sent == [said, "Accendi la Lampada comodino."]
    assert result.plan is None
    assert result.reason == "only partly recognized (name='comodino')"
    assert result.asked_as == ""


async def test_a_misheard_name_said_in_full(catalog: Catalog) -> None:
    said = "Chiudi la dapparella della camera."
    asked = "Chiudi la Tapparella camera."
    client = BySentence(
        {
            said: recognized(
                "HassTurnOff", [], match=False, unmatched={"name": "dapparella della camera"}
            ),
            asked: recognized("HassTurnOff", ["cover.tapparella_camera"], name="Tapparella camera"),
        }
    )

    result = await FastLane(client, IT).propose(said, catalog)

    assert client.sent == [said, asked]
    assert result.plan is not None
    assert result.plan.actions == (Action("cover", "close_cover", ("cover.tapparella_camera",)),)
    # The misheard word is still a guess: the policy will ask for confirmation.
    assert result.plan.assumptions == ("ho inteso «dapparella» come «tapparella»",)
    assert result.corrections == (("dapparella", "tapparella"),)


async def test_a_sensitive_device_said_in_full_still_goes_to_the_agent(catalog: Catalog) -> None:
    said = "Apri il basculante del garage."
    asked = "Apri il Basculante garage."
    client = BySentence(
        {
            said: recognized("HassTurnOn", [], match=False, unmatched={"name": "basculante"}),
            asked: recognized("HassTurnOn", ["cover.basculante_garage"], name="Basculante garage"),
        }
    )

    result = await FastLane(client, IT).propose(said, catalog)

    assert client.sent == [said, asked]
    assert result.plan is None
    assert result.reason == "only partly recognized (name='basculante')"


# The kitchen's shutter, as Home Assistant understands "abbassa la serranda della cucina".
KITCHEN_SHUTTER = recognized(
    "HassTurnOff",
    ["cover.tapparella_cucina"],
    device_class="serranda",
    area="Cucina",
    domain="cover",
)


def test_names_are_compared_as_they_sound(catalog: Catalog) -> None:
    def heard(text: str, **among: Any) -> tuple[tuple[str, str], ...]:
        return sounding_names(text, catalog, IT, **among)

    # The words Whisper wrote on 17/12 for "serranda".
    assert heard("se renda") == (("se renda", "serranda"),)
    assert heard("serande") == (("serande", "serranda"),)
    assert heard("seranda") == (("seranda", "serranda"),)
    # Too far: the agent understands these, and the house memory keeps them.
    assert heard("sera in") == ()
    # Here only one word is close to a name, and to another one: a guess the
    # user is asked about, as before.
    assert heard("si renda") == (("renda", "tenda"),)
    # A word that is already a name is never part of a stretch.
    assert heard("se renda cucina") == (("se renda", "serranda"),)
    assert heard("sala") == ()
    # With the agent's words: only stretches that hold one of them.
    agent = {"among": IT.agent_words}
    assert heard("abbassa se renda", **agent) == (("se renda", "serranda"),)
    assert heard("abbassa serande", **agent) == ()
    assert heard("se piove abbassa la tapparella", **agent) == ()


def test_the_sound_of_a_word() -> None:
    assert IT.sound("Serranda") == "seranda"
    assert IT.sound("se renda") == "serenda"
    assert IT.sound("Chiave cucina") == "kiavekucina"
    assert IT.sound("Città") == "cita"
    assert EN.sound("Kitchen ceiling") == "kichenseiling"
    assert EN.sound("Phone") == "fone"


async def test_a_name_heard_in_two_words(catalog: Catalog) -> None:
    heard = "Abbassa la ser randa della cucina."
    meant = "Abbassa la serranda della cucina."
    split = recognized("HassTurnOff", [], match=False, unmatched={"name": "ser randa "})
    client = BySentence({heard: split, meant: KITCHEN_SHUTTER})

    result = await FastLane(client, IT).propose(heard, catalog)

    assert client.sent == [heard, meant]
    assert result.plan is not None
    assert result.plan.assumptions == ("ho inteso «ser randa» come «serranda»",)


async def test_a_word_for_the_agent_inside_a_misheard_name(catalog: Catalog) -> None:
    heard = "Abbassa la se renda della cucina."
    meant = "Abbassa la serranda della cucina."
    client = BySentence({meant: KITCHEN_SHUTTER})

    result = await FastLane(client, IT).propose(heard, catalog)

    # "se" was not a condition: the sentence goes to Home Assistant put right.
    assert client.sent == [meant]
    assert result.plan is not None
    assert result.plan.actions == (Action("cover", "close_cover", ("cover.tapparella_cucina",)),)
    # Still a guess: the policy asks for confirmation.
    assert result.plan.assumptions == ("ho inteso «se renda» come «serranda»",)
    assert result.corrections == (("se renda", "serranda"),)
    assert result.asked_as == meant


async def test_a_real_condition_still_goes_to_the_agent(catalog: Catalog) -> None:
    client = BySentence({})
    result = await FastLane(client, IT).propose("Se piove abbassa la serranda.", catalog)
    assert client.sent == []
    assert result.plan is None
    assert result.reason == "it contains “se”"


async def test_not_recognized_put_right_keeps_the_agent_word_reason(catalog: Catalog) -> None:
    client = BySentence({})
    result = await FastLane(client, IT).propose("Abbassa la se renda della cucina.", catalog)
    assert client.sent == ["Abbassa la serranda della cucina."]
    assert result.plan is None
    assert result.reason == "it contains “se”"


async def test_what_the_house_taught_comes_before_the_agent_words(catalog: Catalog) -> None:
    memory = HouseMemory(None)
    for _ in range(2):
        memory.confirm("name", "se renda", "serranda")
    meant = "Abbassa la serranda della cucina."
    client = BySentence({meant: KITCHEN_SHUTTER})

    result = await FastLane(client, IT, memory=memory).propose(
        "Abbassa la se renda della cucina.", catalog
    )

    assert client.sent == [meant]
    assert result.plan is not None
    # Confirmed twice already: no longer a guess.
    assert result.plan.assumptions == ()
    assert result.learned == (("se renda", "serranda"),)
