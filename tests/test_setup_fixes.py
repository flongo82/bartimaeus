"""The setup's fixes: proposed one at a time, applied after a yes, a no remembered."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import pytest

from bartimaeus.ha.catalog import Catalog, build_catalog
from bartimaeus.ha.client import HAClient
from bartimaeus.languages import Language, get_language
from bartimaeus.policy import PolicyConfigError, Risk, load_policy, with_risks
from bartimaeus.setup.aliases import checked, describe, refusal
from bartimaeus.setup.fixes import HouseFixes
from bartimaeus.verify import BadName, NameProblem, bad_names
from tests.conftest import raw_from
from tests.fake_ha import FakeHomeAssistant
from tests.test_setup_installer import Scripted

IT = get_language("it")


def add_entity(
    house: dict[str, Any],
    entity_id: str,
    name: str,
    *,
    area: str | None = None,
    aliases: list[str | None] | None = None,
    device_class: str | None = None,
) -> None:
    """A device in the sample house, exposed to Assist."""
    house["entity_registry"].append(
        {"entity_id": entity_id, "device_id": None, "area_id": area, "disabled_by": None,
         "hidden_by": None, "entity_category": None, "name": None, "original_name": None,
         "platform": "test", "labels": []}
    )  # fmt: skip
    attributes: dict[str, Any] = {"friendly_name": name}
    if device_class:
        attributes["device_class"] = device_class
    house["states"].append({"entity_id": entity_id, "state": "off", "attributes": attributes})
    house["exposed"][entity_id] = {"conversation": True}
    if aliases is not None:
        house["entity_details"][entity_id] = {"aliases": aliases}


class Run:
    """One run of the fixes, against the fake Home Assistant."""

    def __init__(self, fake_ha: FakeHomeAssistant, client: HAClient) -> None:
        self.fake_ha = fake_ha
        self.client = client
        self.declined: list[str] = []
        self.risks: dict[str, Risk] = {}
        self.proposals: dict[str, str] = {}
        self.asked_proposals: list[list[str]] = []

    async def __call__(
        self,
        answers: Sequence[tuple[str, Any]],
        *,
        language: Language | None = IT,
        declined: Sequence[str] = (),
    ) -> Scripted:
        talk = Scripted(answers)

        async def propose(
            items: Sequence[BadName], catalog: Catalog, language: Language
        ) -> dict[str, str]:
            self.asked_proposals.append([item.entity.entity_id for item in items])
            return {k: v for k, v in self.proposals.items() if k in self.asked_proposals[-1]}

        fixes = HouseFixes(
            talk,
            self.client,
            catalog=build_catalog(raw_from(self.fake_ha.data)),
            policy=load_policy(),
            language=language,
            declined=declined,
            decline=self.declined.append,
            set_risk=self.risks.__setitem__,
            propose=propose,
        )
        await fixes.run()
        assert talk.answers == [], f"not asked: {talk.answers}"
        return talk

    def aliases(self, entity_id: str) -> list[str | None]:
        return list(self.fake_ha.data["entity_details"].get(entity_id, {}).get("aliases", [None]))


@pytest.fixture
def run(fake_ha: FakeHomeAssistant, client: HAClient) -> Run:
    return Run(fake_ha, client)


async def test_a_plug_that_heats_becomes_yellow_with_a_yes(run: Run) -> None:
    talk = await run(
        [("«Presa caldaia» sembra più delicato", "yes"), ("Tapparella soggiorno", "no")]
    )
    assert run.risks == {"switch.presa_caldaia": Risk.YELLOW}
    said = " ".join(talk.said)
    assert "verde per le cose di tutti i giorni" in said
    assert "per Bartimaeus «Presa caldaia» ora è giallo" in said
    assert run.declined == ["name:cover.tapparella_soggiorno"]


async def test_what_was_declined_is_not_asked_again(run: Run) -> None:
    talk = await run([], declined=["risk:switch.presa_caldaia", "name:cover.tapparella_soggiorno"])
    assert talk.said == []


async def test_the_name_goes_back_among_the_aliases(run: Run) -> None:
    await run([("Presa caldaia", "no"), ("«Tapparella soggiorno»", "yes")])
    assert run.aliases("cover.tapparella_soggiorno") == ["persiana del salotto", None]


async def test_covers_without_a_type_one_of_them_a_gate(
    run: Run, fake_ha: FakeHomeAssistant
) -> None:
    add_entity(fake_ha.data, "cover.anta_esterna", "Anta esterna", area="ingresso")
    add_entity(fake_ha.data, "cover.tenda", "Tenda", area="soggiorno")
    await run(
        [
            ("Presa caldaia", "no"),
            ("«Anta esterna», «Tenda»", "no"),
            ("Che cos'è «Anta esterna»?", "gate"),
            ("Che cos'è «Tenda»?", "blind"),
            ("Tapparella soggiorno", "no"),
        ]
    )
    # A gate is red for the default policy; the curtain stays as it was.
    assert run.risks == {"cover.anta_esterna": Risk.RED}
    assert "cover:cover.tenda" in run.declined


async def test_covers_all_blinds_are_not_asked_again(run: Run, fake_ha: FakeHomeAssistant) -> None:
    add_entity(fake_ha.data, "cover.tenda", "Tenda", area="soggiorno")
    await run([("Presa caldaia", "no"), ("«Tenda»", "yes"), ("Tapparella soggiorno", "no")])
    assert run.risks == {}
    assert "cover:cover.tenda" in run.declined


async def test_one_name_for_two_devices_hides_the_other(
    run: Run, fake_ha: FakeHomeAssistant
) -> None:
    add_entity(fake_ha.data, "switch.rele_cucina", "Luce cucina", area="cucina")
    talk = await run(
        [
            ("Presa caldaia", "no"),
            ("«Luce cucina» (Cucina) è il nome di più dispositivi", "light.cucina"),
            ("Tapparella soggiorno", "no"),
        ]
    )
    assert fake_ha.data["exposed"]["switch.rele_cucina"]["conversation"] is False
    assert fake_ha.data["exposed"]["light.cucina"]["conversation"] is True
    assert "Nascosti ad Assist: «switch.rele_cucina»." in talk.said
    question = next(q for q in talk.asked if "Luce cucina" in q.text)
    assert [v for v, _ in question.options] == ["light.cucina", "switch.rele_cucina", "keep"]


async def test_one_name_for_two_devices_kept_as_it_is(run: Run, fake_ha: FakeHomeAssistant) -> None:
    add_entity(fake_ha.data, "switch.rele_cucina", "Luce cucina", area="cucina")
    await run([("Presa caldaia", "no"), ("«Luce cucina»", "keep"), ("Tapparella soggiorno", "no")])
    assert fake_ha.data["exposed"]["switch.rele_cucina"]["conversation"] is True
    assert "same:light.cucina,switch.rele_cucina" in run.declined


async def test_a_name_hard_to_say_gets_claude_s_alias(run: Run, fake_ha: FakeHomeAssistant) -> None:
    add_entity(fake_ha.data, "switch.shelly_plus_1", "Shelly Plus 1", area="bagno")
    run.proposals = {"switch.shelly_plus_1": "Scaldasalviette"}
    talk = await run(
        [
            ("Presa caldaia", "no"),
            ("Tapparella soggiorno", "no"),
            ("nomi che a voce si dicono male", "yes"),
            ("«Shelly Plus 1» (Bagno) contiene la marca (shelly). Gli aggiungo il soprannome "
             "«Scaldasalviette»?", "yes"),
        ]
    )  # fmt: skip
    assert run.aliases("switch.shelly_plus_1") == [None, "Scaldasalviette"]
    assert run.asked_proposals == [["switch.shelly_plus_1"]]
    assert "Aggiunto il soprannome «Scaldasalviette»." in talk.said


async def test_the_user_writes_the_alias_and_a_bad_one_is_refused(
    run: Run, fake_ha: FakeHomeAssistant
) -> None:
    add_entity(fake_ha.data, "light.lamp_23", "light.lamp_23", area="cameretta")
    talk = await run(
        [
            ("Presa caldaia", "no"),
            ("Tapparella soggiorno", "no"),
            ("si dicono male", "yes"),
            ("sembra un codice di sistema. Che soprannome gli do?", "other"),
            ("Scrivi il soprannome", "Tapparella cameretta"),
            ("Che soprannome gli do?", "other"),
            ("Scrivi il soprannome", "Lampada della scrivania"),
        ]
    )
    said = " ".join(talk.said)
    assert "«Tapparella cameretta» non va bene: lo usa già un altro dispositivo" in said
    assert run.aliases("light.lamp_23") == [None, "Lampada della scrivania"]


async def test_no_more_names_stops_without_declining(run: Run, fake_ha: FakeHomeAssistant) -> None:
    add_entity(fake_ha.data, "light.lamp_23", "light.lamp_23", area="cameretta")
    add_entity(fake_ha.data, "light.lamp_24", "light.lamp_24", area="cameretta")
    await run(
        [
            ("Presa caldaia", "no"),
            ("Tapparella soggiorno", "no"),
            ("si dicono male", "yes"),
            ("«light.lamp_23»", "no"),
            ("«light.lamp_24»", "stop"),
        ]
    )
    assert "alias:light.lamp_23" in run.declined
    assert "alias:light.lamp_24" not in run.declined


async def test_without_the_house_language_only_what_needs_no_words(
    run: Run, fake_ha: FakeHomeAssistant
) -> None:
    add_entity(fake_ha.data, "light.lamp_23", "light.lamp_23", area="cameretta")
    await run([("Tapparella soggiorno", "no")], language=None)


def catalog_with(fake_ha: FakeHomeAssistant) -> Catalog:
    return build_catalog(raw_from(fake_ha.data))


@pytest.mark.parametrize(
    ("alias", "why"),
    [
        ("", "alias_empty"),
        ("la lampada grande vicino alla finestra", "alias_long"),
        ("Shelly bagno", "name_brand"),
        ("Luce cucina", "alias_taken"),  # another device of the kitchen
        ("Garage", "alias_taken"),  # a room
        ("Lampada piano cottura", None),
    ],
)
def test_an_alias_is_checked(fake_ha: FakeHomeAssistant, alias: str, why: str | None) -> None:
    add_entity(fake_ha.data, "light.lamp_23", "light.lamp_23", area="cucina")
    catalog = catalog_with(fake_ha)
    found = refusal(alias, catalog.entities["light.lamp_23"], catalog, IT)
    assert (found.key if found else None) == why


def test_claude_s_proposals_are_checked(fake_ha: FakeHomeAssistant) -> None:
    add_entity(fake_ha.data, "light.lamp_23", "light.lamp_23", area="cucina")
    add_entity(fake_ha.data, "light.lamp_24", "light.lamp_24", area="cucina")
    catalog = catalog_with(fake_ha)
    items = bad_names(catalog, IT)
    assert [i.problem for i in items] == [NameProblem.IDENTIFIER, NameProblem.IDENTIFIER]
    text = json.dumps(
        {
            "names": [
                {"entity_id": "light.lamp_23", "name": "Lampada piano cottura"},
                {"entity_id": "light.lamp_24", "name": "Luce cucina"},  # taken
                {"entity_id": "light.altro", "name": "Altro"},  # not asked
            ]
        }
    )
    assert checked(text, items, catalog, IT) == {"light.lamp_23": "Lampada piano cottura"}
    assert checked("not json", items, catalog, IT) == {}
    described = describe(items[0], catalog, IT)
    assert described["room"] == "Cucina"
    assert "luce cucina" in described["names_used_in_the_room"]
    assert "garage" not in described["names_used_in_the_room"]


def test_saved_risks_join_the_policy_which_wins() -> None:
    policy = load_policy()
    joined = with_risks(policy, {"switch.presa_caldaia": "yellow"})
    assert joined.entity_risk["switch.presa_caldaia"] is Risk.YELLOW
    hand_written = with_risks(joined, {"switch.presa_caldaia": "red"})
    assert hand_written.entity_risk["switch.presa_caldaia"] is Risk.YELLOW
    with pytest.raises(PolicyConfigError):
        with_risks(policy, {"switch.x": "purple"})
