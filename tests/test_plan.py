from dataclasses import replace
from typing import Any

import pytest

from bartimaeus.ha.catalog import Catalog
from bartimaeus.plan import (
    Action,
    Plan,
    PlanError,
    describe_plan,
    plan_from_tool_input,
    validate_plan,
)
from tests.fake_claude import action


def plan(*actions: Action, assumptions: tuple[str, ...] = ()) -> Plan:
    return Plan(actions, assumptions)


def test_plan_from_tool_input() -> None:
    result = plan_from_tool_input(
        {
            "azioni": [
                action("cover", "set_cover_position", ["cover.tapparella_cucina"], position=30),
                action("light", "turn_off", ["light.cucina", "light.cucina"]),
            ],
            "assunzioni": ["intende la cucina", " "],
        }
    )
    assert result.actions == (
        Action("cover", "set_cover_position", ("cover.tapparella_cucina",), {"position": 30}),
        Action("light", "turn_off", ("light.cucina",)),
    )
    assert result.assumptions == ("intende la cucina",)
    assert result.entity_ids == ("cover.tapparella_cucina", "light.cucina")


@pytest.mark.parametrize("data", [{}, {"azioni": [{"dominio": "light"}]}, {"azioni": None}])
def test_plan_from_tool_input_rejects_malformed_data(data: dict[str, Any]) -> None:
    with pytest.raises(PlanError):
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
        (Action("light", "turn_on", ("light.garage",)), "light.garage non esiste"),
        (Action("light", "explode", ("light.cucina",)), "light.explode non esiste"),
        (Action("light", "turn_on", ()), "nessuna entità"),
        # Il servizio di un dominio non si applica a entità di un altro.
        (Action("light", "turn_on", ("switch.presa_caldaia",)), "non supporta"),
        # La tapparella della cameretta sa solo aprire e chiudere.
        (
            Action("cover", "set_cover_position", ("cover.tapparella_cameretta",), {"position": 5}),
            "non supporta",
        ),
        # Non esposta ad Assist: per Bartimaeus non esiste.
        (Action("lock", "unlock", ("lock.porta_ingresso",)), "non esiste o non è visibile"),
        (
            Action("cover", "set_cover_position", ("cover.tapparella_cucina",)),
            "manca il parametro obbligatorio 'position'",
        ),
        (
            Action("cover", "set_cover_position", ("cover.tapparella_cucina",), {"position": 150}),
            "fuori dall'intervallo",
        ),
        (
            Action(
                "cover", "set_cover_position", ("cover.tapparella_cucina",), {"position": "metà"}
            ),
            "deve essere un numero",
        ),
        (
            Action("light", "turn_on", ("light.cucina",), {"colore": "rosso"}),
            "'colore' non esiste",
        ),
        (
            Action("climate", "set_hvac_mode", ("climate.termostato",), {"hvac_mode": "cool"}),
            "non è tra",
        ),
    ],
)
def test_invalid_actions(catalog: Catalog, bad_action: Action, problem: str) -> None:
    problems = validate_plan(plan(bad_action), catalog)
    assert any(problem in p for p in problems), problems


def test_empty_plan_is_invalid(catalog: Catalog) -> None:
    assert validate_plan(plan(), catalog) == ["il piano non contiene azioni"]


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
        plan(Action("cover", "set_cover_position", covers[:1], {"position": 30})), catalog
    ) == ("Porto Tapparella soggiorno al 30%")
    temperature = Action(
        "climate", "set_temperature", ("climate.termostato",), {"temperature": 21.0}
    )
    assert describe_plan(plan(temperature), catalog) == "Imposto Termostato di casa a 21 gradi"
    half = replace(temperature, data={"temperature": 20.5})
    assert describe_plan(plan(half), catalog) == "Imposto Termostato di casa a 20,5 gradi"
    for position, phrase in ((80, "all'80%"), (8, "all'8%"), (0, "allo 0%"), (100, "al 100%")):
        action = Action("cover", "set_cover_position", covers[:1], {"position": position})
        assert describe_plan(plan(action), catalog) == f"Porto Tapparella soggiorno {phrase}"
    assert describe_plan(plan(Action("cover", "open_cover", covers)), catalog) == (
        "Apro Tapparella soggiorno, Tapparella cucina, Tapparella camera e altre 2"
    )


def test_describe_plan_says_every_parameter(catalog: Catalog) -> None:
    # Il sì dell'utente vale per tutto ciò che verrà eseguito, quindi la frase dice tutto.
    def light(**data: object) -> Plan:
        return plan(Action("light", "turn_on", ("light.cucina",), data))

    assert describe_plan(light(brightness_pct=40), catalog) == "Accendo Luce cucina al 40%"
    assert describe_plan(light(brightness_pct=80), catalog, done=True) == (
        "Ho acceso Luce cucina all'80%"
    )
    assert describe_plan(light(color_name="red"), catalog) == (
        "Accendo Luce cucina (color_name red)"
    )
    assert describe_plan(light(brightness_pct=40, transition=2), catalog) == (
        "Accendo Luce cucina al 40% (transition 2)"
    )
    both = Action(
        "climate",
        "set_temperature",
        ("climate.termostato",),
        {"temperature": 21, "hvac_mode": "heat"},
    )
    assert describe_plan(plan(both), catalog) == (
        "Imposto Termostato di casa a 21 gradi in modalità heat"
    )
    unlock = Action("lock", "unlock", ("lock.porta_ingresso",), {"code": "1234"})
    text = describe_plan(plan(unlock), catalog)
    assert text.endswith("(con il codice)")
    assert "1234" not in text


def test_describe_plan_falls_back_to_service_name(catalog: Catalog) -> None:
    text = describe_plan(plan(Action("light", "flash", ("light.cucina",), {"volte": 3})), catalog)
    assert text == "Eseguo light.flash (volte=3) su Luce cucina"


def test_describe_plan_in_the_past(catalog: Catalog) -> None:
    heat = Action("climate", "set_temperature", ("climate.termostato",), {"temperature": 21})
    close = Action("cover", "close_cover", ("cover.tapparella_cucina",))
    assert describe_plan(plan(heat), catalog) == "Imposto Termostato di casa a 21 gradi"
    assert describe_plan(plan(heat, close), catalog, done=True) == (
        "Ho impostato Termostato di casa a 21 gradi; ho chiuso Tapparella cucina"
    )


def test_describe_scenes(catalog: Catalog) -> None:
    one = Action("scene", "turn_on", ("scene.buonanotte",))
    two = Action("scene", "turn_on", ("scene.buonanotte", "scene.esco_di_casa"))
    assert describe_plan(plan(one), catalog) == "Attivo la scena Buonanotte"
    assert describe_plan(plan(two), catalog, done=True) == (
        "Ho attivato le scene Buonanotte e Esco di casa"
    )
