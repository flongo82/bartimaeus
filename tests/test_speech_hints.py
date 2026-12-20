"""The words Whisper is told to expect: the house's own, within a budget."""

from __future__ import annotations

from bartimaeus.config import load_settings
from bartimaeus.dialog import hint_items, is_hint_echo
from bartimaeus.ha.catalog import Catalog
from bartimaeus.installation import Installation
from bartimaeus.speech_hints import house_hints

ANSWERS = ["Sì", "No", "Annulla"]


def test_answers_then_rooms_then_the_names_said_out_loud(catalog: Catalog) -> None:
    hints = house_hints(catalog, ANSWERS)
    assert hints.startswith("Sì, No, Annulla. Soggiorno, salotto, Cucina")
    # Rooms before floors, floors before names; aliases next to their name.
    assert hints.index("Garage") < hints.index("Piano terra") < hints.index("Basculante garage")
    assert "Plafoniera soggiorno, luce grande" in hints
    # The scenes are said by name; a sensor is not, so it would come last: here
    # the budget leaves it out.
    assert "Buonanotte" in hints
    assert "Temperatura soggiorno" not in hints


def test_the_budget_cuts_whole_names(catalog: Catalog) -> None:
    hints = house_hints(catalog, ANSWERS, max_chars=40)
    assert hints == "Sì, No, Annulla. Soggiorno, salotto"
    assert len(house_hints(catalog, ANSWERS)) <= 400


def test_each_name_once_and_nothing_that_would_split_it(catalog: Catalog) -> None:
    hints = house_hints(catalog, ["Sì", "sì", 'Va "bene", sì'])
    assert hints.startswith("Sì, Va bene sì. ")


def test_a_cough_that_repeats_the_hints_is_recognized(catalog: Catalog) -> None:
    hints = hint_items(house_hints(catalog, ANSWERS))
    assert is_hint_echo("Sì, no, annulla.", hints)
    assert is_hint_echo("Soggiorno, salotto, Cucina.", hints)
    assert not is_hint_echo("Accendi la luce cucina.", hints)


def test_the_saved_hints_reach_bartimaeus_unless_the_environment_says_otherwise() -> None:
    saved = Installation(speech_hints="Sì, No. Cucina")
    assert load_settings({}, saved=saved).speech_hints == "Sì, No. Cucina"
    env = {"BARTIMAEUS_SPEECH_HINTS": "Yes, No"}
    assert load_settings(env, saved=saved).speech_hints == "Yes, No"
