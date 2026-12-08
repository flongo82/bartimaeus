import pytest

from bartimaeus.execution import SimulatedExecutor
from bartimaeus.ha.catalog import Catalog
from bartimaeus.plan import Action, Plan
from bartimaeus.simulation import simulate


def after(catalog: Catalog, entity_id: str, service: str, **data: object) -> dict[str, object]:
    entity = catalog.entities[entity_id]
    return simulate(entity, Action(entity.domain, service, (entity_id,), data))


@pytest.mark.parametrize(
    ("entity_id", "service", "data", "state", "attribute", "value"),
    [
        ("light.comodino", "turn_on", {"brightness_pct": 40}, "on", "brightness", 102),
        ("light.plafoniera_soggiorno", "turn_off", {}, "off", None, None),
        ("light.cucina", "toggle", {}, "on", None, None),
        ("cover.tapparella_cucina", "close_cover", {}, "closed", "current_position", 0),
        ("cover.tapparella_camera", "open_cover", {}, "open", "current_position", 100),
        (
            "cover.tapparella_cucina",
            "set_cover_position",
            {"position": 0},
            "closed",
            "current_position",
            0,
        ),
        (
            "cover.tapparella_camera",
            "set_cover_position",
            {"position": 30},
            "open",
            "current_position",
            30,
        ),
        ("cover.tapparella_cucina", "stop_cover", {}, "open", "current_position", 80),
        ("climate.termostato", "set_temperature", {"temperature": 23}, "heat", "temperature", 23),
        ("climate.termostato", "set_hvac_mode", {"hvac_mode": "off"}, "off", None, None),
        ("switch.presa_caldaia", "turn_off", {}, "off", None, None),
    ],
)
def test_simulated_effects(
    catalog: Catalog,
    entity_id: str,
    service: str,
    data: dict[str, object],
    state: str,
    attribute: str | None,
    value: object,
) -> None:
    result = after(catalog, entity_id, service, **data)
    assert result["state"] == state
    if attribute is not None:
        assert result["attributes"][attribute] == value  # type: ignore[index]


def test_climate_turn_on_goes_back_to_heating(catalog: Catalog) -> None:
    off = catalog.entities["climate.termostato"]
    catalog.update_state(off.entity_id, {"state": "off", "attributes": dict(off.attributes)})
    assert after(catalog, "climate.termostato", "turn_on")["state"] == "heat"


async def test_executor_updates_the_catalog_and_keeps_other_attributes(catalog: Catalog) -> None:
    executor = SimulatedExecutor(lambda: catalog)
    plan = Plan(
        (
            Action(
                "cover", "close_cover", ("cover.tapparella_cucina", "cover.tapparella_cameretta")
            ),
            Action("scene", "turn_on", ("scene.buonanotte",)),
        )
    )

    await executor.execute(plan)

    kitchen = catalog.entities["cover.tapparella_cucina"]
    assert (kitchen.state, kitchen.attributes["current_position"]) == ("closed", 0)
    assert kitchen.attributes["device_class"] == "shutter"
    # Without a position it stays without a position.
    assert "current_position" not in catalog.entities["cover.tapparella_cameretta"].attributes
    assert catalog.entities["cover.tapparella_cameretta"].state == "closed"
    assert executor.executed == [plan]
    assert executor.dry_run
