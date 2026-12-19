"""The language packs: what Bartimaeus says, and the words it listens for."""

import copy
import json
import re
from importlib import resources
from typing import Any

import pytest

from bartimaeus import verify
from bartimaeus.dialog import is_undo_request, parse_yes_no
from bartimaeus.ha.catalog import Area, Catalog, Entity
from bartimaeus.languages import (
    LANGUAGES,
    Language,
    UnsupportedLanguage,
    get_language,
    resolve_language,
)
from bartimaeus.languages.base import PackError
from bartimaeus.policy import Risk, Rule, load_policy
from bartimaeus.verify import Group

EN = get_language("en")
IT = get_language("it")
PACKS = [get_language(code) for code in LANGUAGES]

RULE_KINDS = (
    Rule("entity", "switch.boiler", Risk.RED),
    Rule("type", "cover.garage"),
    Rule("service", "lock.unlock"),
    Rule("domain", "cover"),
    Rule("unclassified", "vacuum"),
    Rule("scene_unknown"),
    Rule("scene_unseen", "lock.front_door"),
    Rule("scene_member", "Front door", Risk.RED),
)


# --- The packs ---------------------------------------------------------------


def test_the_languages_bartimaeus_speaks() -> None:
    assert LANGUAGES == ("en", "it")


def pack(code: str) -> dict[str, Any]:
    """The JSON of a pack that comes with Bartimaeus, as a fresh dictionary."""
    text = (resources.files("bartimaeus.languages") / "packs" / f"{code}.json").read_text("utf-8")
    return dict(json.loads(text))


@pytest.mark.parametrize("language", PACKS, ids=LANGUAGES)
def test_every_pack_says_everything(language: Language) -> None:
    assert language.code in LANGUAGES
    assert get_language(language.code) is language
    assert repr(language) == f"<Language {language.code}>"
    # misheard: only what speech recognition was really heard to get wrong.
    # name_links: English says a device's name as it is written.
    # number_form_rules: English says a number the same way after any word.
    empty_allowed = (
        "foreign_words",
        "foreign_language",
        "misheard",
        "name_links",
        "number_form_rules",
    )
    for name, value in vars(language).items():
        assert value or name in empty_allowed, name
    assert set(language.risk_names) == {risk.label for risk in Risk}
    assert language.risk_name(Risk.RED) == language.risk_names["red"]


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda p: p.pop("refusal"), r"'refusal' must be a non-empty text"),
        (lambda p: p.update(format=2), r"unknown pack format 2"),
        (lambda p: p.update(yes_words=[]), r"'yes_words' is empty"),
        (lambda p: p.update(yes_words=["Sì"]), r"'Sì' is not normalized"),
        (lambda p: p["risk_names"].pop("red"), r"'risk_names' has no 'red'"),
        (lambda p: p["templates"].pop("already"), r"template 'already' must be a non-empty text"),
        (
            lambda p: p["templates"].update(already="{names} {house} as you asked."),
            r"template 'already' uses \['house'\]",
        ),
        (
            lambda p: p["templates"].update(already={"one": "{names} was."}),
            r"a plural has 'one' and 'other'",
        ),
        (lambda p: p["templates"].update(farewell="Bye."), r"unknown templates: \['farewell'\]"),
        (lambda p: p["templates"].update(done="Done: {description!r}."), r"only plain"),
        (lambda p: p["templates"].update(done="Done: {description."), r"malformed template"),
        (
            lambda p: p["action_phrases"].update(turn_on=["Turning on.", "Turned on."]),
            r"'turn_on' does not say \{names\}",
        ),
        (lambda p: p["number_forms"].update(al={"0": "allo {n}"}), r"'al' has no 'default'"),
        (lambda p: p["number_forms"].update(al={"default": "al"}), r"must say \{n\}"),
        (lambda p: p["number_forms"].update(al={"x": "al {n}", "default": "al {n}"}), r"'x'"),
        (lambda p: p.update(compound_heads=[["porta", "finestra"]]), r"\[first, second, joined\]"),
    ],
)
def test_a_pack_that_cannot_be_used_is_refused(change: Any, error: str) -> None:
    data = copy.deepcopy(pack("en"))
    change(data)
    with pytest.raises(PackError, match=error):
        Language.from_pack(data)


def test_a_pack_for_another_language_is_refused() -> None:
    with pytest.raises(PackError, match=r"the pack is for 'en', not 'it'"):
        Language.from_pack(pack("en"), code="it")


def test_a_pack_with_other_sentences_speaks_them() -> None:
    data = pack("en")
    data["cancelled"] = "Right you are, I shan't do anything."
    british = Language.from_pack(data)

    assert british.cancelled.startswith("Right you are")
    assert british.join_names(["A", "B"]) == "A and B"


def test_numbers_are_said_with_their_forms() -> None:
    # Italian: "al 30", "all'80", "allo 0", and "allo 0,5" (zero starts with z).
    said = {value: IT.number_forms("position", value)["al_position"] for value in (30, 80, 0, 0.5)}
    assert said == {30: "al 30", 80: "all'80", 0: "allo 0", 0.5: "allo 0,5"}
    assert EN.number_forms("position", 80) == {}


@pytest.mark.parametrize(
    ("tag", "code"),
    [("en", "en"), ("en-GB", "en"), ("EN_us", "en"), (" it ", "it"), ("it-IT", "it")],
)
def test_get_language_ignores_the_region(tag: str, code: str) -> None:
    assert get_language(tag) is get_language(code)


def test_get_language_refuses_what_it_does_not_speak() -> None:
    with pytest.raises(UnsupportedLanguage, match=r"doesn't speak 'pt' yet \(available: en, it\)"):
        get_language("pt")
    assert issubclass(UnsupportedLanguage, ValueError)


@pytest.mark.parametrize(
    ("requested", "house", "code"),
    [
        ("en", "it", "en"),
        ("it-IT", "en", "it"),
        ("en", None, "en"),
        (None, "it", "it"),
        ("", "it", "it"),
        (None, "en-GB", "en"),
    ],
)
def test_resolve_language_prefers_the_one_requested(
    requested: str | None, house: str | None, code: str
) -> None:
    assert resolve_language(requested, house).code == code


def test_resolve_language_explains_what_to_do() -> None:
    with pytest.raises(UnsupportedLanguage, match=r"which language.*BARTIMAEUS_LANGUAGE"):
        resolve_language(None, None)
    with pytest.raises(UnsupportedLanguage, match=r"'pt'.*Set BARTIMAEUS_LANGUAGE"):
        resolve_language(None, "pt")
    # A language asked for and not spoken is an error, not a reason to use the house's.
    with pytest.raises(UnsupportedLanguage, match="'pt'"):
        resolve_language("pt", "it")


# --- Words recognized without an LLM ---------------------------------------------

_NORMALIZED = re.compile(r"[a-z0-9]+( [a-z0-9]+)*")


@pytest.mark.parametrize("language", PACKS, ids=LANGUAGES)
def test_words_are_normalized(language: Language) -> None:
    words = [
        *language.yes_words,
        *language.no_words,
        *language.fillers,
        *language.agent_words,
        *language.undo_phrases,
        *language.yes_no_phrases,
    ]
    assert [w for w in words if not _NORMALIZED.fullmatch(w)] == []


@pytest.mark.parametrize("language", PACKS, ids=LANGUAGES)
def test_yes_no_phrases_become_a_yes_a_no_or_a_filler(language: Language) -> None:
    known = language.yes_words | language.no_words | language.fillers
    assert {
        phrase: word for phrase, word in language.yes_no_phrases.items() if word not in known
    } == {}
    assert not language.yes_words & language.no_words


@pytest.mark.parametrize("language", PACKS, ids=LANGUAGES)
def test_misheard_words_are_normalized(language: Language) -> None:
    # They are compared with the normalized sentence: anything else would never match.
    words = re.compile(r"[a-z0-9]+( [a-z0-9]+)*")
    assert [k for k, v in language.misheard.items() if not words.fullmatch(f"{k} {v}")] == []


@pytest.mark.parametrize("language", PACKS, ids=LANGUAGES)
def test_small_talk_is_normalized(language: Language) -> None:
    # Compared with the whole normalized sentence, like the misheard words.
    words = re.compile(r"[a-z0-9]+( [a-z0-9]+)*")
    assert [k for k in language.small_talk if not words.fullmatch(k)] == []


@pytest.mark.parametrize("language", PACKS, ids=LANGUAGES)
def test_every_undo_phrase_can_be_recognized(language: Language) -> None:
    # The fillers are removed before comparing: a phrase with one would never match.
    assert [p for p in language.undo_phrases if set(p.split()) & language.fillers] == []
    assert all(is_undo_request(phrase, language) for phrase in language.undo_phrases)


@pytest.mark.parametrize(
    ("text", "meaning"),
    [
        ("yes please", True),
        ("Yes, thank you!", True),
        ("Go ahead", True),
        ("OK", True),
        ("sure, do it", True),
        ("don't do it", False),
        ("Don't!", False),
        ("no thanks", False),
        ("never mind", False),
        ("yes but only the kitchen", None),
        ("no, the kitchen", None),
        ("please", None),
        ("", None),
    ],
)
def test_english_yes_and_no(text: str, meaning: bool | None) -> None:
    assert parse_yes_no(text, EN) is meaning


@pytest.mark.parametrize(
    ("text", "undo"),
    [
        ("undo", True),
        ("Undo that, please.", True),
        ("put everything back as it was", True),
        ("Bartimaeus, go back", True),
        ("undo the kitchen light", False),
        ("turn off the light", False),
    ],
)
def test_english_undo(text: str, undo: bool) -> None:
    assert is_undo_request(text, EN) is undo


# --- English sentences -------------------------------------------------------------


@pytest.mark.parametrize(
    ("names", "joined"),
    [
        (["Kitchen light"], "Kitchen light"),
        (["Kitchen light", "Hall light"], "Kitchen light and Hall light"),
        (["A", "B", "C"], "A, B and C"),
        (["A", "B", "C", "D"], "A, B, C and D"),
        (["A", "B", "C", "D", "E"], "A, B, C and 2 more"),
    ],
)
def test_english_join_names(names: list[str], joined: str) -> None:
    assert EN.join_names(names) == joined


@pytest.mark.parametrize(
    ("domain", "service", "names", "data", "proposed", "done"),
    [
        (
            "light",
            "turn_on",
            ["Kitchen light"],
            {},
            "I'll turn on Kitchen light",
            "I turned on Kitchen light",
        ),
        (
            "light",
            "turn_on",
            ["Kitchen light", "Hall light"],
            {"brightness_pct": 40},
            "I'll turn on Kitchen light and Hall light at 40%",
            "I turned on Kitchen light and Hall light at 40%",
        ),
        (
            "cover",
            "set_cover_position",
            ["Kitchen blind"],
            {"position": 80},
            "I'll set Kitchen blind to 80%",
            "I set Kitchen blind to 80%",
        ),
        (
            "climate",
            "set_temperature",
            ["Thermostat"],
            {"temperature": 20.5, "hvac_mode": "heat"},
            "I'll set Thermostat to 20.5 degrees in heat mode",
            "I set Thermostat to 20.5 degrees in heat mode",
        ),
        (
            "climate",
            "set_temperature",
            ["Thermostat"],
            {"temperature": 21.0},
            "I'll set Thermostat to 21 degrees",
            "I set Thermostat to 21 degrees",
        ),
        (
            "scene",
            "turn_on",
            ["Goodnight"],
            {},
            "I'll activate the scene Goodnight",
            "I activated the scene Goodnight",
        ),
        (
            "scene",
            "turn_on",
            ["Goodnight", "Leaving home"],
            {},
            "I'll activate the scenes Goodnight and Leaving home",
            "I activated the scenes Goodnight and Leaving home",
        ),
        (
            "light",
            "flash",
            ["Kitchen light"],
            {"times": 3},
            "I'll run light.flash (times=3) on Kitchen light",
            "I ran light.flash (times=3) on Kitchen light",
        ),
    ],
)
def test_english_describe_action(
    domain: str,
    service: str,
    names: list[str],
    data: dict[str, object],
    proposed: str,
    done: str,
) -> None:
    assert EN.describe_action(domain, service, names, data) == proposed
    assert EN.describe_action(domain, service, names, data, done=True) == done


def test_english_says_the_parameters_its_sentence_does_not() -> None:
    lamp = ["Kitchen light"]
    assert EN.describe_action("light", "turn_on", lamp, {"color_name": "red"}) == (
        "I'll turn on Kitchen light (color_name red)"
    )
    assert EN.describe_action(
        "light", "turn_on", lamp, {"brightness_pct": 40, "transition": 2.5}
    ) == ("I'll turn on Kitchen light at 40% (transition 2.5)")


def test_the_code_is_not_said_out_loud() -> None:
    for language in PACKS:
        for done in (False, True):
            text = language.describe_action(
                "lock", "unlock", ["Front door"], {"code": "1234"}, done=done
            )
            assert "1234" not in text
    assert EN.describe_action("lock", "unlock", ["Front door"], {"code": "1234"}) == (
        "I'll unlock Front door (with the code)"
    )


@pytest.mark.parametrize("language", PACKS, ids=LANGUAGES)
def test_proposed_and_done_sentences_say_the_same_things(language: Language) -> None:
    for key, (proposed, done) in language.action_phrases.items():
        assert "{names}" in proposed and "{names}" in done, key
        assert re.findall(r"\{(\w+)\}", proposed) == re.findall(r"\{(\w+)\}", done), key


def test_english_rules() -> None:
    assert [EN.rule(rule) for rule in RULE_KINDS] == [
        "red level (set for this entity)",
        "type cover.garage",
        "action lock.unlock",
        "domain cover",
        "domain vacuum is not classified",
        "I don't know which devices it controls",
        "it controls lock.front_door, which Bartimaeus can't see",
        "it controls Front door (red level)",
    ]


@pytest.mark.parametrize("language", PACKS, ids=LANGUAGES)
def test_every_pack_says_every_rule(language: Language) -> None:
    assert all(language.rule(rule) for rule in RULE_KINDS)
    with pytest.raises(ValueError, match="unknown rule: whim"):
        language.rule(Rule("whim"))


def test_english_dialog_sentences() -> None:
    assert EN.done("I turned on Kitchen light") == "Done: I turned on Kitchen light."
    assert EN.denied("the 'guest' role only goes up to green") == (
        "I can't do that: the 'guest' role only goes up to green."
    )
    assert EN.cannot_restore(["Alarm"]) == "I can't put Alarm back the way it was."
    assert (
        EN.cannot_restore(["Alarm", "Gate"]) == "I can't put Alarm and Gate back the way they were."
    )
    assert EN.still_moving(["Gate"]) == (
        "Gate hasn't finished moving yet: check that it gets all the way"
    )


# --- Italian sentences -----------------------------------------------------------


@pytest.mark.parametrize(
    ("number", "said"),
    [
        (0, "allo 0"),
        (1, "all'1"),
        (8, "all'8"),
        (11, "all'11"),
        (18, "al 18"),
        (30, "al 30"),
        (80, "all'80"),
        (85, "all'85"),
        (89, "all'89"),
        (90, "al 90"),
        (100, "al 100"),
        (20.5, "al 20,5"),
        (80.0, "all'80"),
    ],
)
def test_italian_number_with_its_article(number: float, said: str) -> None:
    assert IT.number_forms("position", number) == {"al_position": said}
    assert IT.describe_action(
        "cover", "set_cover_position", ["Tapparella"], {"position": number}
    ) == (f"porto Tapparella {said}%")


def test_italian_decimal_comma() -> None:
    assert IT.spoken(20.5) == "20,5"
    assert IT.spoken(21.0) == 21
    assert IT.spoken(0.35) == "0,35"
    assert IT.spoken(3) == 3
    assert IT.spoken("heat") == "heat"
    assert EN.spoken(20.5) == "20.5"
    assert IT.describe_action("media_player", "volume_set", ["TV"], {"volume_level": 0.35}) == (
        "imposto il volume di TV a 0,35"
    )


def test_italian_join_names() -> None:
    assert IT.join_names(["A"]) == "A"
    assert IT.join_names(["A", "B", "C"]) == "A, B e C"
    assert IT.join_names(["A", "B", "C", "D", "E"]) == "A, B, C e altre 2"


@pytest.mark.parametrize(
    ("text", "meaning"),
    [
        ("sì", True),
        ("Sì, grazie", True),
        ("va bene", True),
        ("d'accordo", True),
        ("no", False),
        ("lascia stare", False),
        ("non farlo", False),
        ("sì ma solo la cucina", None),
    ],
)
def test_italian_yes_and_no(text: str, meaning: bool | None) -> None:
    assert parse_yes_no(text, IT) is meaning


# --- verify with an English house --------------------------------------------------


def test_verify_reads_english_names_with_the_english_pack() -> None:
    catalog = Catalog(
        floors={},
        areas={"garden": Area("garden", "Garden"), "bathroom": Area("bathroom", "Bathroom")},
        devices={},
        entities={
            e.entity_id: e
            for e in (
                Entity("switch.relay_1", "Front gate relay", area_id="garden"),
                Entity("switch.heater_plug", "Space heater", area_id="bathroom"),
                Entity("switch.garden_plug", "Garden plug", area_id="garden"),
            )
        },
        services={},
    )
    found = [f for f in verify.check(catalog, load_policy(), EN) if f.group is Group.SAFETY]

    assert [(f.subject, f.detail, f.snippet) for f in found] == [
        (
            '"Space heater" (switch.heater_plug)',
            "an appliance that heats (heater), but for the policy it is green (domain switch)",
            '"switch.heater_plug" = "yellow"',
        ),
        (
            '"Front gate relay" (switch.relay_1)',
            "a gate, but for the policy it is green (domain switch)",
            '"switch.relay_1" = "red"',
        ),
    ]
    # With the Italian pack the same names say nothing about access, only that they are English.
    italian = verify.check(catalog, load_policy(), IT)
    assert [f.subject for f in italian if f.group is Group.SAFETY] == [
        '"Space heater" (switch.heater_plug)'
    ]
