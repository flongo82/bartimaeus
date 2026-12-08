from typing import Any

from bartimaeus.ha.catalog import Catalog, Entity, build_catalog
from bartimaeus.plan import Action, Plan
from bartimaeus.simulation import simulate
from bartimaeus.undo import Snapshot, restore_plan, take_snapshot
from tests.conftest import raw_from


def apply(catalog: Catalog, *actions: Action) -> None:
    for action in actions:
        for entity_id in action.entity_ids:
            catalog.update_state(entity_id, simulate(catalog.entities[entity_id], action))


def set_state(catalog: Catalog, entity_id: str, state: str, **attributes: Any) -> None:
    entity = catalog.entities[entity_id]
    catalog.update_state(
        entity_id, {"state": state, "attributes": {**entity.attributes, **attributes}}
    )


def test_nothing_changed_means_nothing_to_do(catalog: Catalog) -> None:
    plan = Plan((Action("light", "turn_off", ("light.cucina",)),))
    restore = restore_plan(take_snapshot(plan, catalog), catalog)
    assert restore.plan is None
    assert restore.lost == ()


def test_shutter_goes_back_to_its_position(catalog: Catalog) -> None:
    close = Action(
        "cover", "close_cover", ("cover.tapparella_cucina", "cover.tapparella_cameretta")
    )
    snapshot = take_snapshot(Plan((close,)), catalog)
    apply(catalog, close)

    restore = restore_plan(snapshot, catalog)

    assert restore.plan is not None
    assert restore.plan.source == "undo"
    assert restore.plan.actions == (
        # With a position it goes back to 80%; without one, just open.
        Action("cover", "set_cover_position", ("cover.tapparella_cucina",), {"position": 80}),
        Action("cover", "open_cover", ("cover.tapparella_cameretta",)),
    )


def test_lights_go_back_off_or_to_their_brightness(catalog: Catalog) -> None:
    ceiling = catalog.entities["light.plafoniera_soggiorno"]
    brightness = ceiling.attributes["brightness"]
    actions = (
        Action("light", "turn_on", ("light.cucina",)),
        Action("light", "turn_on", ("light.plafoniera_soggiorno",), {"brightness_pct": 10}),
    )
    snapshot = take_snapshot(Plan(actions), catalog)
    apply(catalog, *actions)

    restore = restore_plan(snapshot, catalog)

    assert restore.plan is not None
    assert restore.plan.actions == (
        Action("light", "turn_off", ("light.cucina",)),
        Action(
            "light",
            "turn_on",
            ("light.plafoniera_soggiorno",),
            {"brightness_pct": round(brightness * 100 / 255)},
        ),
    )


def test_brightness_off_by_rounding_is_not_restored(catalog: Catalog) -> None:
    # 180 is set as 71%, which HA turns into 181: not a difference worth undoing.
    action = Action("light", "turn_on", ("light.plafoniera_soggiorno",), {"brightness_pct": 71})
    snapshot = take_snapshot(Plan((action,)), catalog)
    set_state(catalog, "light.plafoniera_soggiorno", "on", brightness=181)

    assert restore_plan(snapshot, catalog).plan is None


def test_thermostat_temperature_and_mode_together(catalog: Catalog) -> None:
    thermostat = catalog.entities["climate.termostato"]
    actions = (
        Action("climate", "set_temperature", ("climate.termostato",), {"temperature": 23}),
        Action("climate", "set_hvac_mode", ("climate.termostato",), {"hvac_mode": "off"}),
    )
    snapshot = take_snapshot(Plan(actions), catalog)
    apply(catalog, *actions)

    restore = restore_plan(snapshot, catalog)

    assert restore.plan is not None
    assert restore.plan.actions == (
        Action(
            "climate",
            "set_temperature",
            ("climate.termostato",),
            {"temperature": thermostat.attributes["temperature"], "hvac_mode": "heat"},
        ),
    )


def test_locking_is_undone_by_unlocking(house: dict[str, Any]) -> None:
    catalog = build_catalog(raw_from(house, exposure="all"))
    set_state(catalog, "lock.porta_ingresso", "unlocked")
    lock = Action("lock", "lock", ("lock.porta_ingresso",))
    snapshot = take_snapshot(Plan((lock,)), catalog)
    apply(catalog, lock)

    restore = restore_plan(snapshot, catalog)

    assert restore.plan is not None
    assert restore.plan.actions == (Action("lock", "unlock", ("lock.porta_ingresso",)),)


def test_scene_snapshot_covers_what_it_controls(catalog: Catalog) -> None:
    good_night = Plan((Action("scene", "turn_on", ("scene.buonanotte",)),))
    snapshot = take_snapshot(good_night, catalog)
    assert set(snapshot.entities) == {
        "light.plafoniera_soggiorno",
        "light.cucina",
        "cover.tapparella_soggiorno",
        "cover.tapparella_cucina",
    }
    assert snapshot.unseen == ()

    set_state(catalog, "light.plafoniera_soggiorno", "off")
    set_state(catalog, "cover.tapparella_soggiorno", "closed", current_position=0)
    restore = restore_plan(snapshot, catalog)

    assert restore.plan is not None
    assert {(a.service, a.entity_ids) for a in restore.plan.actions} == {
        ("turn_on", ("light.plafoniera_soggiorno",)),
        ("set_cover_position", ("cover.tapparella_soggiorno",)),
    }


def test_invisible_devices_are_reported(catalog: Catalog) -> None:
    # With the "assist" exposure the lock the scene controls cannot be seen.
    leaving = Plan((Action("scene", "turn_on", ("scene.esco_di_casa",)),))
    snapshot = take_snapshot(leaving, catalog)
    assert snapshot.unseen == ("lock.porta_ingresso",)

    restore = restore_plan(snapshot, catalog)
    assert restore.lost == ("lock.porta_ingresso",)


def test_what_cannot_be_restored_is_reported(catalog: Catalog) -> None:
    # A blind stopped halfway has no precise state to restore.
    set_state(catalog, "cover.tapparella_cameretta", "opening")
    close = Action("cover", "close_cover", ("cover.tapparella_cameretta",))
    snapshot = take_snapshot(Plan((close,)), catalog)
    apply(catalog, close)

    restore = restore_plan(snapshot, catalog)

    assert restore.plan is None
    assert restore.lost == ("Tapparella cameretta",)


def test_restore_actions_are_validated(catalog: Catalog) -> None:
    kitchen = catalog.entities["light.cucina"]
    before = take_snapshot(Plan((Action("light", "turn_on", ("light.cucina",)),)), catalog)
    # The service to turn it back off is gone (e.g. the integration changed).
    del catalog.services["light"]["turn_off"]
    set_state(catalog, "light.cucina", "on")

    restore = restore_plan(before, catalog)

    assert restore.plan is None
    assert restore.lost == (kitchen.name,)


def test_changes_that_cannot_be_restored_are_said(catalog: Catalog) -> None:
    lamp = Action("light", "turn_on", ("light.plafoniera_soggiorno",), {"hs_color": [30, 80]})
    snapshot = take_snapshot(Plan((lamp,)), catalog)
    set_state(catalog, "light.plafoniera_soggiorno", "on", hs_color=[30, 80])

    restore = restore_plan(snapshot, catalog)

    assert restore.plan is None
    assert restore.lost == ("Plafoniera soggiorno",)


def test_what_can_be_restored_is_restored_even_if_not_all(catalog: Catalog) -> None:
    lamp = Action(
        "light",
        "turn_on",
        ("light.plafoniera_soggiorno",),
        {"brightness_pct": 10, "hs_color": [30, 80]},
    )
    snapshot = take_snapshot(Plan((lamp,)), catalog)
    set_state(catalog, "light.plafoniera_soggiorno", "on", brightness=25, hs_color=[30, 80])

    restore = restore_plan(snapshot, catalog)

    assert restore.plan is not None
    assert [a.service for a in restore.plan.actions] == ["turn_on"]
    assert restore.lost == ("Plafoniera soggiorno",)


def test_scripts_cannot_be_undone(catalog: Catalog) -> None:
    script = Entity("script.notte", "Notte", state="off", attributes={"last_triggered": None})
    catalog.entities[script.entity_id] = script
    snapshot = take_snapshot(Plan((Action("script", "turn_on", ("script.notte",)),)), catalog)
    catalog.update_state(
        script.entity_id, {"state": "off", "attributes": {"last_triggered": "now"}}
    )

    assert restore_plan(snapshot, catalog).lost == ("Notte",)


def test_each_entity_keeps_its_own_order(house: dict[str, Any]) -> None:
    # Two TVs: one only changed its volume, the other was also turned off.
    tv = next(s for s in house["states"] if s["entity_id"] == "media_player.tv_soggiorno")
    entry = next(e for e in house["entity_registry"] if e["entity_id"] == tv["entity_id"])
    house["states"].append({**tv, "entity_id": "media_player.tv_camera"})
    house["entity_registry"].append({**entry, "entity_id": "media_player.tv_camera"})
    catalog = build_catalog(raw_from(house, exposure="all"))
    for entity_id in ("media_player.tv_soggiorno", "media_player.tv_camera"):
        set_state(catalog, entity_id, "on", volume_level=0.3)
    plan = Plan(
        (
            Action("media_player", "volume_set", ("media_player.tv_camera",)),
            Action("media_player", "turn_off", ("media_player.tv_camera",)),
            Action("media_player", "volume_set", ("media_player.tv_soggiorno",)),
        )
    )
    snapshot = take_snapshot(plan, catalog)
    set_state(catalog, "media_player.tv_soggiorno", "on", volume_level=0.8)
    set_state(catalog, "media_player.tv_camera", "off", volume_level=0.8)

    restore = restore_plan(snapshot, catalog)

    assert restore.plan is not None
    # The bedroom TV is turned back on before it gets its volume; there is no
    # single volume_set for both, which would arrive before it is on.
    assert [(a.service, a.entity_ids) for a in restore.plan.actions] == [
        ("turn_on", ("media_player.tv_camera",)),
        ("volume_set", ("media_player.tv_soggiorno",)),
        ("volume_set", ("media_player.tv_camera",)),
    ]


# --- Only what the command changed ---------------------------------------------------


def run(catalog: Catalog, plan: Plan) -> Snapshot:
    """Take the snapshot, apply the plan and observe the result, as the dialog does."""
    snapshot = take_snapshot(plan, catalog)
    apply(catalog, *plan.actions)
    return snapshot.observed(catalog)


def test_a_change_by_someone_else_is_not_undone(catalog: Catalog) -> None:
    # The thermostat heats at 21 °C; Bartimaeus only sets 22 °C.
    set_state(catalog, "climate.termostato", "heat", temperature=21)
    snapshot = run(
        catalog,
        Plan((Action("climate", "set_temperature", ("climate.termostato",), {"temperature": 22}),)),
    )
    # Later someone switches it to cooling, from the app.
    set_state(catalog, "climate.termostato", "cool")

    restore = restore_plan(snapshot, catalog)

    # Only the temperature goes back: the mode is someone else's decision.
    assert restore.plan is not None
    assert restore.plan.actions == (
        Action("climate", "set_temperature", ("climate.termostato",), {"temperature": 21}),
    )
    assert restore.changed_since == ()


def test_what_someone_else_changed_after_the_command_is_left_alone(catalog: Catalog) -> None:
    set_state(catalog, "climate.termostato", "heat", temperature=21)
    snapshot = run(
        catalog,
        Plan((Action("climate", "set_temperature", ("climate.termostato",), {"temperature": 22}),)),
    )
    # Someone else changes the very thing Bartimaeus commanded.
    set_state(catalog, "climate.termostato", "heat", temperature=24)

    restore = restore_plan(snapshot, catalog)

    assert restore.plan is None
    assert restore.changed_since == ("Termostato di casa",)


def test_rounding_is_not_someone_else(catalog: Catalog) -> None:
    lamp = Action("light", "turn_on", ("light.plafoniera_soggiorno",), {"brightness_pct": 10})
    snapshot = run(catalog, Plan((lamp,)))
    brightness = catalog.entities["light.plafoniera_soggiorno"].attributes["brightness"]
    set_state(catalog, "light.plafoniera_soggiorno", "on", brightness=brightness + 1)

    restore = restore_plan(snapshot, catalog)

    assert restore.changed_since == ()
    assert restore.plan is not None


def test_a_blind_still_moving_after_the_command_is_not_a_conflict(catalog: Catalog) -> None:
    close = Action("cover", "close_cover", ("cover.tapparella_cucina",))
    snapshot = take_snapshot(Plan((close,)), catalog)
    set_state(catalog, "cover.tapparella_cucina", "closing", current_position=60)
    snapshot = snapshot.observed(catalog)
    # It got to the bottom on its own: that is still Bartimaeus's command.
    set_state(catalog, "cover.tapparella_cucina", "closed", current_position=0)

    restore = restore_plan(snapshot, catalog)

    assert restore.changed_since == ()
    assert restore.plan is not None
    assert restore.plan.actions == (
        Action("cover", "set_cover_position", ("cover.tapparella_cucina",), {"position": 80}),
    )


def test_a_color_changed_by_someone_else_is_not_reported(catalog: Catalog) -> None:
    lamp = Action("light", "turn_on", ("light.plafoniera_soggiorno",), {"brightness_pct": 10})
    snapshot = take_snapshot(Plan((lamp,)), catalog)
    set_state(catalog, "light.plafoniera_soggiorno", "on", brightness=25, hs_color=[30, 80])

    restore = restore_plan(snapshot, catalog)

    # The brightness goes back; the color was not this command's doing.
    assert restore.plan is not None
    assert restore.lost == ()
