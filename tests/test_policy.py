import tomllib
from dataclasses import replace
from datetime import time
from pathlib import Path
from typing import Any

import pytest

from bartimaeus.ha.catalog import Catalog, build_catalog
from bartimaeus.languages import get_language
from bartimaeus.plan import Action, Plan
from bartimaeus.policy import (
    Decision,
    Outcome,
    PolicyConfig,
    PolicyConfigError,
    PolicySource,
    QuietHours,
    Risk,
    Rule,
    default_policy_text,
    entity_risk,
    evaluate,
    load_policy,
    parse_policy,
)
from tests.conftest import raw_from

IT = get_language("it")
EN = get_language("en")


@pytest.fixture
def policy() -> PolicyConfig:
    # Like the default one, but without "always confirm", so that green shows too.
    return replace(load_policy(), always_confirm=False)


@pytest.fixture
def full_catalog(house: dict[str, Any]) -> Catalog:
    """The catalog with every entity, the lock included."""
    return build_catalog(raw_from(house, exposure="all"))


def plan(*actions: Action, assumptions: tuple[str, ...] = ()) -> Plan:
    return Plan(actions, assumptions)


def judge(
    plan: Plan,
    catalog: Catalog,
    config: PolicyConfig,
    role: str | None = "adult",
    *,
    now: time | None = None,
) -> Decision:
    """`evaluate` in Italian, the sample house's language."""
    return evaluate(plan, catalog, config, role, language=IT, now=now)


LIGHT_ON = Action("light", "turn_on", ("light.cucina",))
CLOSE_KITCHEN = Action("cover", "close_cover", ("cover.tapparella_cucina",))
OPEN_GARAGE = Action("cover", "open_cover", ("cover.basculante_garage",))


def test_green_action_runs(catalog: Catalog, policy: PolicyConfig) -> None:
    decision = judge(plan(LIGHT_ON), catalog, policy)
    assert decision.outcome is Outcome.EXECUTE
    assert decision.risk is Risk.GREEN


def test_default_policy_runs_green_at_once(catalog: Catalog) -> None:
    decision = judge(plan(LIGHT_ON), catalog, load_policy())
    assert decision.outcome is Outcome.EXECUTE
    assert decision.risk is Risk.GREEN


def test_always_confirm_asks_even_for_green(catalog: Catalog) -> None:
    decision = judge(plan(LIGHT_ON), catalog, replace(load_policy(), always_confirm=True))
    assert decision.outcome is Outcome.CONFIRM
    assert decision.risk is Risk.GREEN


def test_shutters_need_confirmation(catalog: Catalog, policy: PolicyConfig) -> None:
    decision = judge(plan(CLOSE_KITCHEN), catalog, policy)
    assert decision.outcome is Outcome.CONFIRM
    assert decision.reasons == ("Tapparella cucina: dominio cover",)


def test_garage_door_needs_second_factor(catalog: Catalog, policy: PolicyConfig) -> None:
    decision = judge(plan(OPEN_GARAGE), catalog, policy)
    assert decision.outcome is Outcome.CONFIRM_SECOND_FACTOR
    assert decision.reasons == ("Basculante garage: tipo cover.garage",)


def test_lock_is_red(full_catalog: Catalog, policy: PolicyConfig) -> None:
    unlock = Action("lock", "unlock", ("lock.porta_ingresso",))
    assert judge(plan(unlock), full_catalog, policy).risk is Risk.RED


def test_unclassified_domain_is_red(catalog: Catalog, policy: PolicyConfig) -> None:
    without_lights = replace(
        policy, domain_risk={k: v for k, v in policy.domain_risk.items() if k != "light"}
    )
    decision = judge(plan(LIGHT_ON), catalog, without_lights)
    assert decision.risk is Risk.RED
    assert "non classificato" in decision.reasons[0]


def test_entity_override_wins(catalog: Catalog, policy: PolicyConfig) -> None:
    boiler = Action("switch", "turn_off", ("switch.presa_caldaia",))
    assert judge(plan(boiler), catalog, policy).outcome is Outcome.EXECUTE
    strict = replace(policy, entity_risk={"switch.presa_caldaia": Risk.RED})
    decision = judge(plan(boiler), catalog, strict)
    assert decision.risk is Risk.RED
    assert decision.reasons == ("Presa caldaia: livello rosso (impostato per questa entità)",)


def test_many_entities_need_confirmation(catalog: Catalog, policy: PolicyConfig) -> None:
    all_lights = Action("light", "turn_off", ("light.cucina", "light.comodino"))
    assert judge(plan(all_lights), catalog, policy).outcome is Outcome.EXECUTE
    few = replace(policy, max_entities_without_confirm=1)
    decision = judge(plan(all_lights), catalog, few)
    assert decision.outcome is Outcome.CONFIRM
    assert decision.reasons == ("coinvolge 2 dispositivi",)


def test_assumptions_raise_caution(catalog: Catalog, policy: PolicyConfig) -> None:
    decision = judge(plan(LIGHT_ON, assumptions=("intende la cucina",)), catalog, policy)
    assert decision.outcome is Outcome.CONFIRM
    assert "intende la cucina" in decision.reasons[0]


def test_no_red_actions_on_a_guess(catalog: Catalog, policy: PolicyConfig) -> None:
    guess = ("non c'è un cancello: intendo il garage",)
    decision = judge(plan(OPEN_GARAGE, assumptions=guess), catalog, policy)
    assert decision.outcome is Outcome.DENY
    assert decision.reasons[0] == (
        "su un'azione delicata (Basculante garage) non vado a intuito, chiedimelo in modo esplicito"
    )
    assert f"ho dovuto fare delle ipotesi: {guess[0]}" in decision.reasons
    # Without assumptions the same action asks for confirmation and the second factor.
    clear = judge(plan(OPEN_GARAGE), catalog, policy)
    assert clear.outcome is Outcome.CONFIRM_SECOND_FACTOR


def test_a_red_scene_on_a_guess_is_denied_by_name(catalog: Catalog, policy: PolicyConfig) -> None:
    leaving = Action("scene", "turn_on", ("scene.esco_di_casa",))
    decision = judge(plan(leaving, assumptions=("x",)), catalog, policy)
    assert decision.outcome is Outcome.DENY
    assert "(Esco di casa)" in decision.reasons[0]


def test_assumptions_never_lower_the_risk(catalog: Catalog, policy: PolicyConfig) -> None:
    # Green with assumptions asks for confirmation even without "always confirm".
    light = judge(plan(LIGHT_ON, assumptions=("x",)), catalog, policy)
    assert light.outcome is Outcome.CONFIRM
    kitchen = judge(plan(CLOSE_KITCHEN, assumptions=("x",)), catalog, policy)
    assert kitchen.outcome is Outcome.CONFIRM
    # Whoever allows red with assumptions still gets the second factor.
    lenient = replace(policy, red_with_assumptions=True)
    garage = judge(plan(OPEN_GARAGE, assumptions=("x",)), catalog, lenient)
    assert garage.outcome is Outcome.CONFIRM_SECOND_FACTOR


def test_role_denial_comes_before_the_guess_rule(catalog: Catalog, policy: PolicyConfig) -> None:
    decision = judge(plan(OPEN_GARAGE, assumptions=("x",)), catalog, policy, "teen")
    assert decision.reasons[0].startswith("il ruolo 'teen'")


def test_red_with_assumptions_is_configurable() -> None:
    assert load_policy().red_with_assumptions is False
    data = tomllib.loads(
        default_policy_text().replace("red_with_assumptions = false", "red_with_assumptions = true")
    )
    assert parse_policy(data).red_with_assumptions is True


@pytest.mark.parametrize(("temperature", "outcome"), [(21, Outcome.CONFIRM), (30, Outcome.CONFIRM)])
def test_out_of_range_values_are_reported(
    catalog: Catalog, policy: PolicyConfig, temperature: float, outcome: Outcome
) -> None:
    heat = Action(
        "climate", "set_temperature", ("climate.termostato",), {"temperature": temperature}
    )
    decision = judge(plan(heat), catalog, policy)
    assert decision.outcome is outcome
    assert any("fuori dall'intervallo" in r for r in decision.reasons) == (temperature == 30)
    # Said out loud with the question: the reasons are for the log and the chat.
    assert decision.notices == (
        ("Attenzione: 30 è fuori dall'intervallo abituale, da 16 a 26.",)
        if temperature == 30
        else ()
    )


def test_teen_cannot_go_beyond_yellow(catalog: Catalog, policy: PolicyConfig) -> None:
    assert judge(plan(CLOSE_KITCHEN), catalog, policy, "teen").outcome is Outcome.CONFIRM
    decision = judge(plan(OPEN_GARAGE), catalog, policy, "teen")
    assert decision.outcome is Outcome.DENY
    assert decision.reasons[0] == "il ruolo 'teen' arriva al massimo al livello giallo"


def test_denied_domains(full_catalog: Catalog, policy: PolicyConfig) -> None:
    lock = Action("lock", "lock", ("lock.porta_ingresso",))
    decision = judge(plan(lock), full_catalog, policy, "teen")
    assert decision.outcome is Outcome.DENY
    assert decision.reasons[0] == "il ruolo 'teen' non può usare: lock"


def test_unknown_people_get_the_default_role(catalog: Catalog, policy: PolicyConfig) -> None:
    assert judge(plan(LIGHT_ON), catalog, policy, None).outcome is Outcome.EXECUTE
    for role in (None, "stranger"):
        decision = judge(plan(CLOSE_KITCHEN), catalog, policy, role)
        assert decision.outcome is Outcome.DENY
        assert decision.reasons[0] == "il ruolo 'guest' arriva al massimo al livello verde"


def test_reasons_are_in_the_language_asked_for(catalog: Catalog, policy: PolicyConfig) -> None:
    decision = evaluate(plan(OPEN_GARAGE), catalog, policy, "teen", language=EN)
    assert decision.reasons == (
        "the 'teen' role only goes up to yellow",
        "Basculante garage: type cover.garage",
    )


def test_load_custom_policy(tmp_path: Path) -> None:
    path = tmp_path / "policy.toml"
    path.write_text(
        """
always_confirm = false
default_role = "everyone"

[risk.domains]
light = "yellow"

[risk.entities]
"switch.presa_caldaia" = "red"

[limits]
"climate.set_temperature.temperature" = [18, 24]

[roles.everyone]
max_risk = "red"
denied_domains = ["lock"]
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
        ('[risk.domains]\nlight = "purple"\n[roles.guest]\nmax_risk = "green"', "purple"),
        # The Italian values of the old policy files are not accepted any more.
        ('[risk.domains]\nlight = "verde"\n[roles.guest]\nmax_risk = "green"', "verde"),
        ('default_role = "nobody"', "nobody"),
        ('[limits]\n"x.y.z" = [5, 1]\n[roles.guest]\nmax_risk = "green"', "limits.x.y.z"),
        ("this is not toml", "Invalid policy"),
    ],
)
def test_invalid_policy_files(tmp_path: Path, content: str, message: str) -> None:
    path = tmp_path / "policy.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(PolicyConfigError, match=message):
        load_policy(path)


def test_missing_policy_file(tmp_path: Path) -> None:
    with pytest.raises(PolicyConfigError, match="Cannot read the policy"):
        load_policy(tmp_path / "missing.toml")


# --- Stopping -------------------------------------------------------------------

STOP_BLINDS = Action(
    "cover",
    "stop_cover",
    (
        "cover.tapparella_cucina",
        "cover.tapparella_soggiorno",
        "cover.tapparella_camera",
        "cover.tapparella_cameretta",
    ),
)
STOP_TV = Action("media_player", "media_stop", ("media_player.tv_soggiorno",))


def test_stopping_runs_at_once(full_catalog: Catalog) -> None:
    """Four blinds, at night, on a guess, with a policy that asks for everything:
    stopping is never worth a question of its own."""
    asking = replace(load_policy(), always_confirm=True)
    guessed = plan(STOP_BLINDS, STOP_TV, assumptions=("«se renda» per «serranda»",))

    decision = judge(guessed, full_catalog, asking, now=time(23, 30))

    assert decision.outcome is Outcome.EXECUTE
    assert decision.risk is Risk.GREEN
    assert decision.reasons == ()


def test_a_stop_with_something_else_asks(catalog: Catalog) -> None:
    decision = judge(plan(STOP_BLINDS, CLOSE_KITCHEN), catalog, load_policy())
    assert decision.outcome is Outcome.CONFIRM


def test_what_a_device_is_still_counts_when_stopping(catalog: Catalog) -> None:
    """A garage door is red by its type: stopping it is not a green action."""
    stop_garage = Action("cover", "stop_cover", ("cover.basculante_garage",))
    decision = judge(plan(stop_garage), catalog, load_policy())
    assert decision.risk is Risk.RED
    assert decision.outcome is Outcome.CONFIRM_SECOND_FACTOR
    teen = judge(plan(stop_garage), catalog, load_policy(), role="teen")
    assert teen.outcome is Outcome.DENY


@pytest.mark.parametrize("value", ["cover.stop_cover", ["stop_cover"], ["cover."], [3]])
def test_stop_services_are_checked(value: object) -> None:
    data = tomllib.loads(default_policy_text())
    data["stop_services"] = value
    with pytest.raises(PolicyConfigError, match="stop_services"):
        parse_policy(data)


# --- Direction, scenes, quiet hours, cap ------------------------------------------

TV_ON = Action("media_player", "turn_on", ("media_player.tv_soggiorno",))


def test_lock_risk_depends_on_direction(full_catalog: Catalog, policy: PolicyConfig) -> None:
    lock = Action("lock", "lock", ("lock.porta_ingresso",))
    unlock = Action("lock", "unlock", ("lock.porta_ingresso",))
    assert judge(plan(lock), full_catalog, policy).outcome is Outcome.CONFIRM
    decision = judge(plan(unlock), full_catalog, policy)
    assert decision.outcome is Outcome.CONFIRM_SECOND_FACTOR
    assert decision.reasons == ("Porta ingresso: azione lock.unlock",)


def test_device_class_wins_over_service_rules(catalog: Catalog, policy: PolicyConfig) -> None:
    lenient = replace(policy, service_risk={**policy.service_risk, "cover.close_cover": Risk.GREEN})
    close = Action("cover", "close_cover", ("cover.tapparella_cucina", "cover.basculante_garage"))
    decision = judge(plan(close), catalog, lenient)
    assert decision.risk is Risk.RED
    assert decision.reasons == ("Basculante garage: tipo cover.garage",)


def test_scene_is_as_risky_as_what_it_controls(catalog: Catalog, policy: PolicyConfig) -> None:
    good_night = Action("scene", "turn_on", ("scene.buonanotte",))
    decision = judge(plan(good_night), catalog, policy)
    assert decision.outcome is Outcome.CONFIRM
    assert decision.reasons == ("Buonanotte: dominio scene",)


def test_scene_with_invisible_devices_is_red(catalog: Catalog, policy: PolicyConfig) -> None:
    leaving = Action("scene", "turn_on", ("scene.esco_di_casa",))
    decision = judge(plan(leaving), catalog, policy)
    assert decision.outcome is Outcome.CONFIRM_SECOND_FACTOR
    assert decision.reasons == (
        "Esco di casa: comanda lock.porta_ingresso, che Bartimaeus non vede",
    )


def test_scene_with_a_lock_is_red(full_catalog: Catalog, policy: PolicyConfig) -> None:
    leaving = Action("scene", "turn_on", ("scene.esco_di_casa",))
    decision = judge(plan(leaving), full_catalog, policy)
    assert decision.risk is Risk.RED
    assert decision.reasons == ("Esco di casa: comanda Porta ingresso (livello rosso)",)


def test_deleting_a_harmless_scene_is_red(catalog: Catalog, policy: PolicyConfig) -> None:
    delete = Action("scene", "delete", ("scene.buonanotte",))
    decision = judge(plan(delete), catalog, policy)
    assert decision.outcome is Outcome.CONFIRM_SECOND_FACTOR
    assert decision.reasons == ("Buonanotte: azione scene.delete",)


def test_scripts_and_automations_are_red_by_default() -> None:
    config = load_policy()
    assert config.domain_risk["script"] is Risk.RED
    assert config.domain_risk["automation"] is Risk.RED


@pytest.mark.parametrize(
    ("entity_id", "expected"),
    [
        ("light.cucina", (Risk.GREEN, Rule("domain", "light"))),
        ("cover.basculante_garage", (Risk.RED, Rule("type", "cover.garage"))),
        # Whatever the action: the lock's own domain, not the direction.
        ("lock.porta_ingresso", (Risk.RED, Rule("domain", "lock"))),
        ("scene.buonanotte", (Risk.YELLOW, Rule("domain", "scene"))),
        (
            "scene.esco_di_casa",
            (Risk.RED, Rule("scene_member", "Porta ingresso", Risk.RED)),
        ),
    ],
)
def test_entity_risk_says_the_rule(
    full_catalog: Catalog, entity_id: str, expected: tuple[Risk, Rule]
) -> None:
    entity = full_catalog.entities[entity_id]
    assert entity_risk(entity, full_catalog, load_policy()) == expected


def test_entity_risk_of_an_exception_and_of_an_unclassified_domain(
    catalog: Catalog, policy: PolicyConfig
) -> None:
    boiler = catalog.entities["switch.presa_caldaia"]
    strict = replace(policy, entity_risk={"switch.presa_caldaia": Risk.YELLOW})
    assert entity_risk(boiler, catalog, strict) == (
        Risk.YELLOW,
        Rule("entity", "switch.presa_caldaia", Risk.YELLOW),
    )
    no_switches = replace(
        policy, domain_risk={k: v for k, v in policy.domain_risk.items() if k != "switch"}
    )
    assert entity_risk(boiler, catalog, no_switches) == (Risk.RED, Rule("unclassified", "switch"))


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
    decision = judge(plan(TV_ON, TV_ON), full_catalog, policy, now=now)
    assert decision.outcome is (Outcome.CONFIRM if quiet else Outcome.EXECUTE)
    assert decision.reasons == (("media_player in orario silenzioso",) if quiet else ())
    # Once, even with two actions.
    assert decision.notices == (("Siamo nelle ore di silenzio.",) if quiet else ())


def test_quiet_hours_within_the_same_day() -> None:
    afternoon = QuietHours(time(13, 0), time(15, 0), frozenset({"vacuum"}))
    assert afternoon.contains(time(14, 0))
    assert not afternoon.contains(time(15, 0))
    assert not afternoon.contains(time(23, 0))


def test_too_many_entities_are_refused(catalog: Catalog, policy: PolicyConfig) -> None:
    lights = Action("light", "turn_off", ("light.cucina", "light.comodino"))
    decision = judge(plan(lights), catalog, replace(policy, max_entities=1))
    assert decision.outcome is Outcome.DENY
    assert decision.reasons[0] == "coinvolge 2 dispositivi, il massimo per un comando è 1"


def test_load_services_quiet_hours_and_cap(tmp_path: Path) -> None:
    path = tmp_path / "policy.toml"
    path.write_text(
        """
max_entities_per_command = 5

[risk.services]
"lock.lock" = "green"

[quiet_hours]
start = 21:00:00
end = "06:30"
domains = ["vacuum"]

[roles.guest]
max_risk = "green"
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
        '[quiet_hours]\nstart = "late"\nend = "07:00"\n[roles.guest]\nmax_risk = "green"\n',
        encoding="utf-8",
    )
    with pytest.raises(PolicyConfigError, match="quiet_hours"):
        load_policy(path)


def test_reasons_are_grouped_by_rule(catalog: Catalog, policy: PolicyConfig) -> None:
    shutters = (
        "cover.tapparella_soggiorno",
        "cover.tapparella_cucina",
        "cover.tapparella_camera",
        "cover.tapparella_cameretta",
    )
    decision = judge(plan(Action("cover", "close_cover", shutters)), catalog, policy)
    assert decision.reasons == (
        "Tapparella soggiorno, Tapparella cucina, Tapparella camera e Tapparella cameretta: "
        "dominio cover",
        "coinvolge 4 dispositivi",
    )


def test_home_assistant_users_get_their_role() -> None:
    data = tomllib.loads(default_policy_text())
    assert parse_policy(data).users == {}
    data["users"] = {"0123abcd": "adult", "4567ef": "teen"}
    policy = parse_policy(data)
    assert policy.user_role("0123abcd").name == "adult"
    assert policy.user_role("4567ef").name == "teen"
    # Unknown, or nobody (a voice satellite): the default role.
    assert policy.user_role("stranger").name == "guest"
    assert policy.user_role(None).name == "guest"


def test_a_user_with_an_undefined_role_is_an_error() -> None:
    data = tomllib.loads(default_policy_text())
    data["users"] = {"0123abcd": "owner"}
    with pytest.raises(PolicyConfigError, match=r"users\.0123abcd: the role 'owner'"):
        parse_policy(data)


def test_the_policy_is_read_again_when_its_file_changes(tmp_path: Path) -> None:
    path = tmp_path / "policy.toml"
    path.write_text(default_policy_text(), encoding="utf-8")
    reads: list[int] = []

    def read() -> PolicyConfig:
        reads.append(1)
        return load_policy(path)

    first = load_policy(path)
    source = PolicySource(first, read, [path, tmp_path / "not-there.json"])
    assert source() is first
    assert reads == []

    text = default_policy_text()
    assert "always_confirm = false" in text
    path.write_text(text.replace("always_confirm = false", "always_confirm = true"), "utf-8")
    changed = source()
    assert changed.always_confirm
    assert source() is changed
    assert len(reads) == 1

    # A policy that cannot be read leaves the one read last, and is not read at every call.
    path.write_text("[[[", encoding="utf-8")
    assert source() is changed
    assert source() is changed
    assert len(reads) == 2
