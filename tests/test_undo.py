from typing import Any

from bartimaeus.ha.catalog import Catalog, Entity, build_catalog
from bartimaeus.plan import Action, Plan
from bartimaeus.simulation import simulate
from bartimaeus.undo import restore_plan, take_snapshot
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
    assert restore.plan.source == "annulla"
    assert restore.plan.actions == (
        # Con la posizione si torna all'80%; senza, solo aperta.
        Action("cover", "set_cover_position", ("cover.tapparella_cucina",), {"position": 80}),
        Action("cover", "open_cover", ("cover.tapparella_cameretta",)),
    )


def test_lights_go_back_off_or_to_their_brightness(catalog: Catalog) -> None:
    plafoniera = catalog.entities["light.plafoniera_soggiorno"]
    brightness = plafoniera.attributes["brightness"]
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
    # 180 si imposta come 71%, che HA porta a 181: non è una differenza da annullare.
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


def test_locking_is_undone_by_unlocking(casa: dict[str, Any]) -> None:
    catalog = build_catalog(raw_from(casa, exposure="all"))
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
    # Con l'esposizione "assist" la serratura comandata dalla scena non si vede.
    leaving = Plan((Action("scene", "turn_on", ("scene.esco_di_casa",)),))
    snapshot = take_snapshot(leaving, catalog)
    assert snapshot.unseen == ("lock.porta_ingresso",)

    restore = restore_plan(snapshot, catalog)
    assert restore.lost == ("lock.porta_ingresso",)


def test_what_cannot_be_restored_is_reported(catalog: Catalog) -> None:
    # Una tapparella ferma a metà corsa non ha uno stato preciso da ripristinare.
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
    # Il servizio per riaccendere non c'è più (es. l'integrazione è cambiata).
    del catalog.services["light"]["turn_off"]
    set_state(catalog, "light.cucina", "on")

    restore = restore_plan(before, catalog)

    assert restore.plan is None
    assert restore.lost == (kitchen.name,)


def test_changes_that_cannot_be_restored_are_said(catalog: Catalog) -> None:
    lamp = Action("light", "turn_on", ("light.plafoniera_soggiorno",))
    snapshot = take_snapshot(Plan((lamp,)), catalog)
    set_state(catalog, "light.plafoniera_soggiorno", "on", hs_color=[30, 80])

    restore = restore_plan(snapshot, catalog)

    assert restore.plan is None
    assert restore.lost == ("Plafoniera soggiorno",)


def test_what_can_be_restored_is_restored_even_if_not_all(catalog: Catalog) -> None:
    lamp = Action("light", "turn_on", ("light.plafoniera_soggiorno",), {"brightness_pct": 10})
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
        script.entity_id, {"state": "off", "attributes": {"last_triggered": "ora"}}
    )

    assert restore_plan(snapshot, catalog).lost == ("Notte",)


def test_each_entity_keeps_its_own_order(casa: dict[str, Any]) -> None:
    # Due televisori: uno ha cambiato solo il volume, l'altro è anche stato spento.
    tv = next(s for s in casa["states"] if s["entity_id"] == "media_player.tv_soggiorno")
    entry = next(e for e in casa["entity_registry"] if e["entity_id"] == tv["entity_id"])
    casa["states"].append({**tv, "entity_id": "media_player.tv_camera"})
    casa["entity_registry"].append({**entry, "entity_id": "media_player.tv_camera"})
    catalog = build_catalog(raw_from(casa, exposure="all"))
    for entity_id in ("media_player.tv_soggiorno", "media_player.tv_camera"):
        set_state(catalog, entity_id, "on", volume_level=0.3)
    plan = Plan(
        (
            Action("media_player", "turn_off", ("media_player.tv_camera",)),
            Action("media_player", "volume_set", ("media_player.tv_soggiorno",)),
        )
    )
    snapshot = take_snapshot(plan, catalog)
    set_state(catalog, "media_player.tv_soggiorno", "on", volume_level=0.8)
    set_state(catalog, "media_player.tv_camera", "off", volume_level=0.8)

    restore = restore_plan(snapshot, catalog)

    assert restore.plan is not None
    # La TV della camera si riaccende prima di riceverne il volume; non c'è un
    # unico volume_set per tutte e due, che arriverebbe prima dell'accensione.
    assert [(a.service, a.entity_ids) for a in restore.plan.actions] == [
        ("turn_on", ("media_player.tv_camera",)),
        ("volume_set", ("media_player.tv_soggiorno",)),
        ("volume_set", ("media_player.tv_camera",)),
    ]
