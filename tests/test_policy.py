import tomllib
from dataclasses import replace
from datetime import time
from pathlib import Path
from typing import Any

import pytest

from bartimaeus.ha.catalog import Catalog, build_catalog
from bartimaeus.plan import Action, Plan
from bartimaeus.policy import (
    Outcome,
    PolicyConfig,
    PolicyConfigError,
    QuietHours,
    Risk,
    default_policy_text,
    evaluate,
    load_policy,
    parse_policy,
)
from tests.conftest import raw_from


@pytest.fixture
def policy() -> PolicyConfig:
    # Come la predefinita, ma senza "conferma sempre" per vedere anche il verde.
    return replace(load_policy(), always_confirm=False)


@pytest.fixture
def full_catalog(casa: dict[str, Any]) -> Catalog:
    """Il catalogo con tutte le entità, serratura compresa."""
    return build_catalog(raw_from(casa, exposure="all"))


def plan(*actions: Action, assumptions: tuple[str, ...] = ()) -> Plan:
    return Plan(actions, assumptions)


LIGHT_ON = Action("light", "turn_on", ("light.cucina",))
CLOSE_KITCHEN = Action("cover", "close_cover", ("cover.tapparella_cucina",))
OPEN_GARAGE = Action("cover", "open_cover", ("cover.basculante_garage",))


def test_green_action_runs(catalog: Catalog, policy: PolicyConfig) -> None:
    decision = evaluate(plan(LIGHT_ON), catalog, policy, "adulto")
    assert decision.outcome is Outcome.EXECUTE
    assert decision.risk is Risk.GREEN


def test_default_policy_always_confirms(catalog: Catalog) -> None:
    decision = evaluate(plan(LIGHT_ON), catalog, load_policy(), "adulto")
    assert decision.outcome is Outcome.CONFIRM
    assert decision.risk is Risk.GREEN


def test_shutters_need_confirmation(catalog: Catalog, policy: PolicyConfig) -> None:
    decision = evaluate(plan(CLOSE_KITCHEN), catalog, policy, "adulto")
    assert decision.outcome is Outcome.CONFIRM
    assert decision.reasons == ("Tapparella cucina: dominio cover",)


def test_garage_door_needs_second_factor(catalog: Catalog, policy: PolicyConfig) -> None:
    decision = evaluate(plan(OPEN_GARAGE), catalog, policy, "adulto")
    assert decision.outcome is Outcome.CONFIRM_SECOND_FACTOR
    assert decision.reasons == ("Basculante garage: tipo cover.garage",)


def test_lock_is_red(full_catalog: Catalog, policy: PolicyConfig) -> None:
    unlock = Action("lock", "unlock", ("lock.porta_ingresso",))
    assert evaluate(plan(unlock), full_catalog, policy, "adulto").risk is Risk.RED


def test_unclassified_domain_is_red(catalog: Catalog, policy: PolicyConfig) -> None:
    without_lights = replace(
        policy, domain_risk={k: v for k, v in policy.domain_risk.items() if k != "light"}
    )
    decision = evaluate(plan(LIGHT_ON), catalog, without_lights, "adulto")
    assert decision.risk is Risk.RED
    assert "non classificato" in decision.reasons[0]


def test_entity_override_wins(catalog: Catalog, policy: PolicyConfig) -> None:
    boiler = Action("switch", "turn_off", ("switch.presa_caldaia",))
    assert evaluate(plan(boiler), catalog, policy, "adulto").outcome is Outcome.EXECUTE
    strict = replace(policy, entity_risk={"switch.presa_caldaia": Risk.RED})
    assert evaluate(plan(boiler), catalog, strict, "adulto").risk is Risk.RED


def test_many_entities_need_confirmation(catalog: Catalog, policy: PolicyConfig) -> None:
    all_lights = Action("light", "turn_off", ("light.cucina", "light.comodino"))
    assert evaluate(plan(all_lights), catalog, policy, "adulto").outcome is Outcome.EXECUTE
    few = replace(policy, max_entities_without_confirm=1)
    decision = evaluate(plan(all_lights), catalog, few, "adulto")
    assert decision.outcome is Outcome.CONFIRM
    assert decision.reasons == ("coinvolge 2 dispositivi",)


def test_assumptions_raise_caution(catalog: Catalog, policy: PolicyConfig) -> None:
    decision = evaluate(
        plan(LIGHT_ON, assumptions=("intende la cucina",)), catalog, policy, "adulto"
    )
    assert decision.outcome is Outcome.CONFIRM
    assert "intende la cucina" in decision.reasons[0]


def test_no_red_actions_on_a_guess(catalog: Catalog, policy: PolicyConfig) -> None:
    guess = ("non c'è un cancello: intendo il garage",)
    decision = evaluate(plan(OPEN_GARAGE, assumptions=guess), catalog, policy, "adulto")
    assert decision.outcome is Outcome.DENY
    assert decision.reasons[0] == (
        "su un'azione delicata (Basculante garage) non vado a intuito, chiedimelo in modo esplicito"
    )
    assert f"ho dovuto fare delle ipotesi: {guess[0]}" in decision.reasons
    # Senza ipotesi la stessa azione chiede conferma e secondo fattore.
    clear = evaluate(plan(OPEN_GARAGE), catalog, policy, "adulto")
    assert clear.outcome is Outcome.CONFIRM_SECOND_FACTOR


def test_a_red_scene_on_a_guess_is_denied_by_name(catalog: Catalog, policy: PolicyConfig) -> None:
    leaving = Action("scene", "turn_on", ("scene.esco_di_casa",))
    decision = evaluate(plan(leaving, assumptions=("x",)), catalog, policy, "adulto")
    assert decision.outcome is Outcome.DENY
    assert "(Esco di casa)" in decision.reasons[0]


def test_assumptions_never_lower_the_risk(catalog: Catalog, policy: PolicyConfig) -> None:
    # Il verde con ipotesi chiede conferma anche senza "conferma sempre".
    light = evaluate(plan(LIGHT_ON, assumptions=("x",)), catalog, policy, "adulto")
    assert light.outcome is Outcome.CONFIRM
    kitchen = evaluate(plan(CLOSE_KITCHEN, assumptions=("x",)), catalog, policy, "adulto")
    assert kitchen.outcome is Outcome.CONFIRM
    # Chi consente il rosso con ipotesi ottiene comunque il secondo fattore.
    lenient = replace(policy, red_with_assumptions=True)
    garage = evaluate(plan(OPEN_GARAGE, assumptions=("x",)), catalog, lenient, "adulto")
    assert garage.outcome is Outcome.CONFIRM_SECOND_FACTOR


def test_role_denial_comes_before_the_guess_rule(catalog: Catalog, policy: PolicyConfig) -> None:
    decision = evaluate(plan(OPEN_GARAGE, assumptions=("x",)), catalog, policy, "ragazzo")
    assert decision.reasons[0].startswith("il ruolo 'ragazzo'")


def test_red_with_assumptions_is_configurable() -> None:
    assert load_policy().red_with_assumptions is False
    data = tomllib.loads(
        default_policy_text().replace("rosso_con_ipotesi = false", "rosso_con_ipotesi = true")
    )
    assert parse_policy(data).red_with_assumptions is True


@pytest.mark.parametrize(("temperature", "outcome"), [(21, Outcome.CONFIRM), (30, Outcome.CONFIRM)])
def test_out_of_range_values_are_reported(
    catalog: Catalog, policy: PolicyConfig, temperature: float, outcome: Outcome
) -> None:
    heat = Action(
        "climate", "set_temperature", ("climate.termostato",), {"temperature": temperature}
    )
    decision = evaluate(plan(heat), catalog, policy, "adulto")
    assert decision.outcome is outcome
    assert any("fuori dall'intervallo" in r for r in decision.reasons) == (temperature == 30)


def test_child_cannot_go_beyond_yellow(catalog: Catalog, policy: PolicyConfig) -> None:
    assert evaluate(plan(CLOSE_KITCHEN), catalog, policy, "ragazzo").outcome is Outcome.CONFIRM
    decision = evaluate(plan(OPEN_GARAGE), catalog, policy, "ragazzo")
    assert decision.outcome is Outcome.DENY
    assert "ragazzo" in decision.reasons[0]


def test_denied_domains(full_catalog: Catalog, policy: PolicyConfig) -> None:
    lock = Action("lock", "lock", ("lock.porta_ingresso",))
    decision = evaluate(plan(lock), full_catalog, policy, "ragazzo")
    assert decision.outcome is Outcome.DENY
    assert decision.reasons[0] == "il ruolo 'ragazzo' non può usare: lock"


def test_unknown_people_get_the_default_role(catalog: Catalog, policy: PolicyConfig) -> None:
    assert evaluate(plan(LIGHT_ON), catalog, policy, None).outcome is Outcome.EXECUTE
    for role in (None, "sconosciuto"):
        assert evaluate(plan(CLOSE_KITCHEN), catalog, policy, role).outcome is Outcome.DENY


def test_load_custom_policy(tmp_path: Path) -> None:
    path = tmp_path / "policy.toml"
    path.write_text(
        """
conferma_sempre = false
ruolo_predefinito = "tutti"

[rischio.domini]
light = "giallo"

[rischio.entita]
"switch.presa_caldaia" = "rosso"

[limiti]
"climate.set_temperature.temperature" = [18, 24]

[ruoli.tutti]
rischio_massimo = "rosso"
domini_vietati = ["lock"]
""",
        encoding="utf-8",
    )
    config = load_policy(path)
    assert config.always_confirm is False
    assert config.domain_risk == {"light": Risk.YELLOW}
    assert config.entity_risk == {"switch.presa_caldaia": Risk.RED}
    assert config.limits == {"climate.set_temperature.temperature": (18, 24)}
    assert config.role(None).denied_domains == frozenset({"lock"})


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ('[rischio.domini]\nlight = "viola"\n[ruoli.ospite]\nrischio_massimo = "verde"', "viola"),
        ('ruolo_predefinito = "nessuno"', "nessuno"),
        ('[limiti]\n"x.y.z" = [5, 1]\n[ruoli.ospite]\nrischio_massimo = "verde"', "limiti.x.y.z"),
        ("non è toml", "non valida"),
    ],
)
def test_invalid_policy_files(tmp_path: Path, content: str, message: str) -> None:
    path = tmp_path / "policy.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(PolicyConfigError, match=message):
        load_policy(path)


def test_missing_policy_file(tmp_path: Path) -> None:
    with pytest.raises(PolicyConfigError, match="Impossibile leggere"):
        load_policy(tmp_path / "manca.toml")


# --- Direzione, scene, orari, tetto ---------------------------------------------

TV_ON = Action("media_player", "turn_on", ("media_player.tv_soggiorno",))


def test_lock_risk_depends_on_direction(full_catalog: Catalog, policy: PolicyConfig) -> None:
    lock = Action("lock", "lock", ("lock.porta_ingresso",))
    unlock = Action("lock", "unlock", ("lock.porta_ingresso",))
    assert evaluate(plan(lock), full_catalog, policy, "adulto").outcome is Outcome.CONFIRM
    decision = evaluate(plan(unlock), full_catalog, policy, "adulto")
    assert decision.outcome is Outcome.CONFIRM_SECOND_FACTOR
    assert decision.reasons == ("Porta ingresso: azione lock.unlock",)


def test_device_class_wins_over_service_rules(catalog: Catalog, policy: PolicyConfig) -> None:
    lenient = replace(policy, service_risk={**policy.service_risk, "cover.close_cover": Risk.GREEN})
    close = Action("cover", "close_cover", ("cover.tapparella_cucina", "cover.basculante_garage"))
    decision = evaluate(plan(close), catalog, lenient, "adulto")
    assert decision.risk is Risk.RED
    assert decision.reasons == ("Basculante garage: tipo cover.garage",)


def test_scene_is_as_risky_as_what_it_controls(catalog: Catalog, policy: PolicyConfig) -> None:
    good_night = Action("scene", "turn_on", ("scene.buonanotte",))
    decision = evaluate(plan(good_night), catalog, policy, "adulto")
    assert decision.outcome is Outcome.CONFIRM
    assert decision.reasons == ("Buonanotte: dominio scene",)


def test_scene_with_invisible_devices_is_red(catalog: Catalog, policy: PolicyConfig) -> None:
    leaving = Action("scene", "turn_on", ("scene.esco_di_casa",))
    decision = evaluate(plan(leaving), catalog, policy, "adulto")
    assert decision.outcome is Outcome.CONFIRM_SECOND_FACTOR
    assert decision.reasons == (
        "Esco di casa: comanda lock.porta_ingresso, che Bartimaeus non vede",
    )


def test_scene_with_a_lock_is_red(full_catalog: Catalog, policy: PolicyConfig) -> None:
    leaving = Action("scene", "turn_on", ("scene.esco_di_casa",))
    decision = evaluate(plan(leaving), full_catalog, policy, "adulto")
    assert decision.risk is Risk.RED
    assert decision.reasons == ("Esco di casa: comanda Porta ingresso (livello rosso)",)


def test_deleting_a_harmless_scene_is_red(catalog: Catalog, policy: PolicyConfig) -> None:
    delete = Action("scene", "delete", ("scene.buonanotte",))
    decision = evaluate(plan(delete), catalog, policy, "adulto")
    assert decision.outcome is Outcome.CONFIRM_SECOND_FACTOR
    assert decision.reasons == ("Buonanotte: azione scene.delete",)


def test_scripts_and_automations_are_red_by_default() -> None:
    config = load_policy()
    assert config.domain_risk["script"] is Risk.RED
    assert config.domain_risk["automation"] is Risk.RED


@pytest.mark.parametrize(
    ("now", "quiet"),
    [
        (time(23, 0), True),
        (time(3, 0), True),
        (time(7, 0), False),
        (time(12, 0), False),
        (None, False),
    ],
)
def test_quiet_hours(
    full_catalog: Catalog, policy: PolicyConfig, now: time | None, quiet: bool
) -> None:
    decision = evaluate(plan(TV_ON, TV_ON), full_catalog, policy, "adulto", now=now)
    assert decision.outcome is (Outcome.CONFIRM if quiet else Outcome.EXECUTE)
    assert decision.reasons == (("media_player in orario silenzioso",) if quiet else ())


def test_quiet_hours_within_the_same_day() -> None:
    afternoon = QuietHours(time(13, 0), time(15, 0), frozenset({"vacuum"}))
    assert afternoon.contains(time(14, 0))
    assert not afternoon.contains(time(15, 0))
    assert not afternoon.contains(time(23, 0))


def test_too_many_entities_are_refused(catalog: Catalog, policy: PolicyConfig) -> None:
    lights = Action("light", "turn_off", ("light.cucina", "light.comodino"))
    decision = evaluate(plan(lights), catalog, replace(policy, max_entities=1), "adulto")
    assert decision.outcome is Outcome.DENY
    assert decision.reasons[0] == "coinvolge 2 dispositivi, il massimo per un comando è 1"


def test_load_services_quiet_hours_and_cap(tmp_path: Path) -> None:
    path = tmp_path / "policy.toml"
    path.write_text(
        """
max_entita_per_comando = 5

[rischio.servizi]
"lock.lock" = "verde"

[orari_silenziosi]
inizio = 21:00:00
fine = "06:30"
domini = ["vacuum"]

[ruoli.ospite]
rischio_massimo = "verde"
""",
        encoding="utf-8",
    )
    config = load_policy(path)
    assert config.max_entities == 5
    assert config.service_risk == {"lock.lock": Risk.GREEN}
    assert config.quiet_hours == QuietHours(time(21, 0), time(6, 30), frozenset({"vacuum"}))


def test_invalid_quiet_hours(tmp_path: Path) -> None:
    path = tmp_path / "policy.toml"
    path.write_text(
        '[orari_silenziosi]\ninizio = "tardi"\nfine = "07:00"\n'
        '[ruoli.ospite]\nrischio_massimo = "verde"\n',
        encoding="utf-8",
    )
    with pytest.raises(PolicyConfigError, match="orari_silenziosi"):
        load_policy(path)


def test_reasons_are_grouped_by_rule(catalog: Catalog, policy: PolicyConfig) -> None:
    shutters = (
        "cover.tapparella_soggiorno",
        "cover.tapparella_cucina",
        "cover.tapparella_camera",
        "cover.tapparella_cameretta",
    )
    decision = evaluate(plan(Action("cover", "close_cover", shutters)), catalog, policy, "adulto")
    assert decision.reasons == (
        "Tapparella soggiorno, Tapparella cucina, Tapparella camera e Tapparella cameretta: "
        "dominio cover",
        "coinvolge 4 dispositivi",
    )
