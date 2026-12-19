from dataclasses import replace
from typing import Any

import pytest

from bartimaeus.ha.catalog import Catalog
from bartimaeus.languages import get_language
from bartimaeus.plan import (
    Action,
    Plan,
    PlanError,
    describe_plan,
    plan_from_tool_input,
    validate_plan,
)
from tests.fake_claude import action

IT = get_language("it")


def plan(*actions: Action, assumptions: tuple[str, ...] = ()) -> Plan:
    return Plan(actions, assumptions)


def test_plan_from_tool_input() -> None:
    result = plan_from_tool_input(
        {
            "actions": [
                action("cover", "set_cover_position", ["cover.tapparella_cucina"], position=30),
                action("light", "turn_off", ["light.cucina", "light.cucina"]),
            ],
            "assumptions": ["intende la cucina", " "],
        }
    )
    assert result.actions == (
        Action("cover", "set_cover_position", ("cover.tapparella_cucina",), {"position": 30}),
        Action("light", "turn_off", ("light.cucina",)),
    )
    assert result.assumptions == ("intende la cucina",)
    assert result.entity_ids == ("cover.tapparella_cucina", "light.cucina")
    assert result.source == "agent"


@pytest.mark.parametrize("data", [{}, {"actions": [{"domain": "light"}]}, {"actions": None}])
def test_plan_from_tool_input_rejects_malformed_data(data: dict[str, Any]) -> None:
    with pytest.raises(PlanError, match="malformed plan"):
        plan_from_tool_input(data)


def test_valid_plan(catalog: Catalog) -> None:
    valid = plan(
        Action("cover", "set_cover_position", ("cover.tapparella_soggiorno",), {"position": 50}),
        Action("climate", "set_hvac_mode", ("climate.termostato",), {"hvac_mode": "off"}),
    )
    assert validate_plan(valid, catalog) == []


@pytest.mark.parametrize(
    ("bad_action", "problem"),
    [
        (Action("light", "turn_on", ("light.garage",)), "the entity light.garage does not exist"),
        (Action("light", "explode", ("light.cucina",)), "the service light.explode does not exist"),
        (Action("light", "turn_on", ()), "light.turn_on: no entity given"),
        # A domain's service does not apply to the entities of another domain.
        (Action("light", "turn_on", ("switch.presa_caldaia",)), "does not support this action"),
        # The small bedroom's blind can only open and close.
        (
            Action("cover", "set_cover_position", ("cover.tapparella_cameretta",), {"position": 5}),
            "does not support this action",
        ),
        # Not exposed to Assist: for Bartimaeus it does not exist.
        (Action("lock", "unlock", ("lock.porta_ingresso",)), "does not exist or is not visible"),
        (
            Action("cover", "set_cover_position", ("cover.tapparella_cucina",)),
            "the required parameter 'position' is missing",
        ),
        (
            Action("cover", "set_cover_position", ("cover.tapparella_cucina",), {"position": 150}),
            "'position'=150 is outside the range",
        ),
        (
            Action(
                "cover", "set_cover_position", ("cover.tapparella_cucina",), {"position": "half"}
            ),
            "'position' must be a number",
        ),
        (
            Action("light", "turn_on", ("light.cucina",), {"color": "red"}),
            "the parameter 'color' does not exist",
        ),
        (
            Action("climate", "set_hvac_mode", ("climate.termostato",), {"hvac_mode": "cool"}),
            "'hvac_mode'='cool' is not in",
        ),
    ],
)
def test_invalid_actions(catalog: Catalog, bad_action: Action, problem: str) -> None:
    problems = validate_plan(plan(bad_action), catalog)
    assert any(problem in p for p in problems), problems


def test_empty_plan_is_invalid(catalog: Catalog) -> None:
    assert validate_plan(plan(), catalog) == ["the plan has no actions"]


def test_describe_plan(catalog: Catalog) -> None:
    assert (
        describe_plan(
            plan(
                Action(
                    "cover", "close_cover", ("cover.tapparella_cucina", "cover.tapparella_camera")
                ),
                Action("light", "turn_on", ("light.cucina",)),
            ),
            catalog,
            IT,
        )
        == "Chiudo Tapparella cucina e Tapparella camera; accendo Luce cucina"
    )


def test_describe_plan_uses_parameters_and_shortens_long_lists(catalog: Catalog) -> None:
    covers = (
        "cover.tapparella_soggiorno",
        "cover.tapparella_cucina",
        "cover.tapparella_camera",
        "cover.tapparella_cameretta",
        "cover.basculante_garage",
    )
    assert describe_plan(
        plan(Action("cover", "set_cover_position", covers[:1], {"position": 30})), catalog, IT
    ) == ("Porto Tapparella soggiorno al 30%")
    temperature = Action(
        "climate", "set_temperature", ("climate.termostato",), {"temperature": 21.0}
    )
    assert describe_plan(plan(temperature), catalog, IT) == "Imposto Termostato di casa a 21 gradi"
    half = replace(temperature, data={"temperature": 20.5})
    assert describe_plan(plan(half), catalog, IT) == "Imposto Termostato di casa a 20,5 gradi"
    for position, phrase in ((80, "all'80%"), (8, "all'8%"), (0, "allo 0%"), (100, "al 100%")):
        action = Action("cover", "set_cover_position", covers[:1], {"position": position})
        assert describe_plan(plan(action), catalog, IT) == f"Porto Tapparella soggiorno {phrase}"
    # A proposal names every device: the garage door must not hide among "2 more".
    assert describe_plan(plan(Action("cover", "open_cover", covers)), catalog, IT) == (
        "Apro Tapparella soggiorno, Tapparella cucina, Tapparella camera, "
        "Tapparella cameretta e Basculante garage"
    )
    # What was done can be summed up.
    assert describe_plan(plan(Action("cover", "open_cover", covers)), catalog, IT, done=True) == (
        "Ho aperto Tapparella soggiorno, Tapparella cucina, Tapparella camera e altre 2"
    )


@pytest.mark.parametrize(
    ("service", "mode"),
    [
        ("alarm_arm_home", "casa"),
        ("alarm_arm_away", "fuori casa"),
        ("alarm_arm_night", "notte"),
        ("alarm_arm_vacation", "vacanza"),
    ],
)
def test_the_alarm_mode_is_said(catalog: Catalog, service: str, mode: str) -> None:
    sentence = IT.describe_action("alarm_control_panel", service, ["Allarme"], {})
    assert sentence.endswith(f"Allarme in modalità {mode}")


def test_describe_plan_says_every_parameter(catalog: Catalog) -> None:
    # The user's yes applies to everything that will run, so the sentence says everything.
    def light(**data: object) -> Plan:
        return plan(Action("light", "turn_on", ("light.cucina",), data))

    assert describe_plan(light(brightness_pct=40), catalog, IT) == "Accendo Luce cucina al 40%"
    assert describe_plan(light(brightness_pct=80), catalog, IT, done=True) == (
        "Ho acceso Luce cucina all'80%"
    )
    assert describe_plan(light(color_name="red"), catalog, IT) == (
        "Accendo Luce cucina (color_name red)"
    )
    assert describe_plan(light(brightness_pct=40, transition=2), catalog, IT) == (
        "Accendo Luce cucina al 40% (transition 2)"
    )
    both = Action(
        "climate",
        "set_temperature",
        ("climate.termostato",),
        {"temperature": 21, "hvac_mode": "heat"},
    )
    assert describe_plan(plan(both), catalog, IT) == (
        "Imposto Termostato di casa a 21 gradi in modalità heat"
    )
    unlock = Action("lock", "unlock", ("lock.porta_ingresso",), {"code": "1234"})
    text = describe_plan(plan(unlock), catalog, IT)
    assert text.endswith("(con il codice)")
    assert "1234" not in text


def test_describe_plan_falls_back_to_service_name(catalog: Catalog) -> None:
    flash = plan(Action("light", "flash", ("light.cucina",), {"times": 3}))
    assert describe_plan(flash, catalog, IT) == "Eseguo light.flash (times=3) su Luce cucina"


def test_describe_plan_in_the_past(catalog: Catalog) -> None:
    heat = Action("climate", "set_temperature", ("climate.termostato",), {"temperature": 21})
    close = Action("cover", "close_cover", ("cover.tapparella_cucina",))
    assert describe_plan(plan(heat), catalog, IT) == "Imposto Termostato di casa a 21 gradi"
    assert describe_plan(plan(heat, close), catalog, IT, done=True) == (
        "Ho impostato Termostato di casa a 21 gradi; ho chiuso Tapparella cucina"
    )


def test_describe_scenes(catalog: Catalog) -> None:
    one = Action("scene", "turn_on", ("scene.buonanotte",))
    two = Action("scene", "turn_on", ("scene.buonanotte", "scene.esco_di_casa"))
    assert describe_plan(plan(one), catalog, IT) == "Attivo la scena Buonanotte"
    assert describe_plan(plan(two), catalog, IT, done=True) == (
        "Ho attivato le scene Buonanotte e Esco di casa"
    )


def test_describe_plan_in_english(catalog: Catalog) -> None:
    english = get_language("en")
    close = Action("cover", "close_cover", ("cover.tapparella_cucina", "cover.tapparella_camera"))
    light = Action("light", "turn_on", ("light.cucina",), {"brightness_pct": 40})
    assert describe_plan(plan(close, light), catalog, english) == (
        "I'll close Tapparella cucina and Tapparella camera; I'll turn on Luce cucina at 40%"
    )
    assert describe_plan(plan(close), catalog, english, done=True) == (
        "I closed Tapparella cucina and Tapparella camera"
    )


def test_describe_plan_names_entities_it_cannot_see_by_id(catalog: Catalog) -> None:
    unseen = Action("light", "turn_off", ("light.cucina", "light.garage"))
    assert describe_plan(plan(unseen), catalog, IT) == "Spengo Luce cucina e light.garage"


def test_plan_from_tool_input_reads_what_was_heard_as_a_name() -> None:
    plan = plan_from_tool_input(
        {
            "actions": [],
            "assumptions": [],
            "heard_as": [{"heard": "seranda", "meant": "serranda"}],
        }
    )
    assert plan.heard_as == (("seranda", "serranda"),)
    # Older answers without the field still work.
    assert plan_from_tool_input({"actions": [], "assumptions": []}).heard_as == ()
