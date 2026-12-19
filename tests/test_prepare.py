"""A language Bartimaeus does not speak yet: prepared with Claude once, checked, kept."""

import json
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from bartimaeus.languages import get_language, use_folder
from bartimaeus.languages.base import Language, PackError
from bartimaeus.languages.prepare import (
    LanguagePreparationError,
    check_against,
    prepare_language,
)
from tests.fake_claude import FakeClaude, response, text


def english() -> dict[str, Any]:
    path = resources.files("bartimaeus.languages") / "packs" / "en.json"
    return dict(json.loads(path.read_text("utf-8")))


def german() -> dict[str, Any]:
    """What Claude would answer: here the English pack, said to be German."""
    return {**english(), "code": "de", "name": "German", "misheard": {"c": "yes"}}


@pytest.fixture(autouse=True)
def no_prepared_packs() -> Any:
    yield
    use_folder(None)


async def test_a_language_is_prepared_checked_and_kept(tmp_path: Path) -> None:
    claude = FakeClaude(response(text("Here it is:\n" + json.dumps(german()))))

    language = await prepare_language(claude, "de", model="claude-haiku-5-5", folder=tmp_path)

    assert language.code == "de"
    assert language.name == "German"
    # What speech recognition gets wrong is learned from use, never prepared.
    assert dict(language.misheard) == {}
    (request,) = claude.requests
    assert request["model"] == "claude-haiku-5-5"
    assert "'de'" in request["messages"][0]["content"]
    # Kept, and found again without asking Claude.
    use_folder(tmp_path)
    assert get_language("de-DE").name == "German"


async def test_a_refused_pack_is_asked_again_with_the_reason(tmp_path: Path) -> None:
    broken = german()
    broken["templates"] = {**broken["templates"], "already": "{house} was already as you asked."}
    claude = FakeClaude(response(text(json.dumps(broken))), response(text(json.dumps(german()))))

    language = await prepare_language(claude, "de", model="m", folder=tmp_path)

    assert language.code == "de"
    second = claude.requests[1]["messages"]
    assert second[-1]["content"].startswith("The pack was refused: template 'already'")


async def test_after_two_refusals_nothing_is_kept(tmp_path: Path) -> None:
    claude = FakeClaude(response(text("Non lo so.")), response(text("{ not json }")))

    with pytest.raises(LanguagePreparationError, match=r"'de' \(the answer is not valid JSON"):
        await prepare_language(claude, "de", model="m", folder=tmp_path)

    assert list(tmp_path.iterdir()) == []


async def test_a_pack_for_another_language_is_refused(tmp_path: Path) -> None:
    claude = FakeClaude(
        response(text(json.dumps(english()))), response(text(json.dumps(english())))
    )

    with pytest.raises(LanguagePreparationError, match="the pack is for 'en', not 'de'"):
        await prepare_language(claude, "de", model="m", folder=tmp_path)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda p: p["action_phrases"].pop("turn_on"), r"'action_phrases' has no \['turn_on'\]"),
        (
            lambda p: p["action_phrases"].update(
                set_cover_position=["Moving {names}.", "Moved {names}."]
            ),
            r"'set_cover_position' does not say \['position'\]",
        ),
        (lambda p: p["search_words"].pop("light"), r"'search_words' has no \['light'\]"),
        (lambda p: p["templates"].update(failed="I couldn't."), r"'failed' does not say"),
        (lambda p: p.update(no_words=[*p["no_words"], "yes"]), r"both a yes and a no: \['yes'\]"),
    ],
)
def test_what_a_prepared_pack_must_share_with_english(change: Any, error: str) -> None:
    data = german()
    change(data)
    with pytest.raises(PackError, match=error):
        check_against(Language.from_pack(data), Language.from_pack(english()))


def test_number_forms_say_the_parameter() -> None:
    # Italian says "all'80" for the position: it still says the position.
    italian = get_language("it")
    check_against(italian, Language.from_pack(english()))
