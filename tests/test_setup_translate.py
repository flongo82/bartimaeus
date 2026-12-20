"""The setup's sentences in a language it does not have: prepared with Claude once."""

from __future__ import annotations

import json
from collections.abc import Iterator
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from bartimaeus.languages import use_folder
from bartimaeus.languages.prepare import LanguagePreparationError
from bartimaeus.setup import computer
from bartimaeus.setup.texts import SetupTexts, available, browser_language, check, setup_texts
from bartimaeus.setup.translate import prepare_setup_texts
from tests.fake_claude import FakeClaude, response, text


def english() -> dict[str, Any]:
    path = resources.files("bartimaeus.setup") / "texts" / "en.json"
    return dict(json.loads(path.read_text("utf-8")))


def german() -> dict[str, Any]:
    """What Claude would answer: the English texts, said to be German."""
    return {**english(), "language": "de", "piper_voice": "de_DE-made-up", "welcome": "Hallo!"}


@pytest.fixture(autouse=True)
def no_prepared_words() -> Iterator[None]:
    yield
    use_folder(None)


async def test_the_texts_are_translated_checked_and_kept(tmp_path: Path) -> None:
    claude = FakeClaude(response(text("Here:\n" + json.dumps(german()))))

    texts = await prepare_setup_texts(claude, "de", model="claude-haiku-5-5", folder=tmp_path)

    assert texts.code == "de"
    assert texts("welcome") == "Hallo!"
    # The voice comes from Piper's list, not from Claude.
    assert texts.piper_voice == ""
    (request,) = claude.requests
    assert request["model"] == "claude-haiku-5-5"
    assert request["output_config"] == {"effort": "low"}
    assert "'de'" in request["messages"][0]["content"]
    assert json.loads((tmp_path / "de.json").read_text())["welcome"] == "Hallo!"


async def test_kept_with_the_house_prepared_languages(tmp_path: Path) -> None:
    claude = FakeClaude(response(text(json.dumps(german()))))
    await prepare_setup_texts(claude, "de", model="m", folder=tmp_path / "setup")

    use_folder(tmp_path)
    assert "de" in available()
    assert setup_texts("de-AT")("welcome") == "Hallo!"
    assert browser_language("de-DE,de;q=0.9") == "de"
    use_folder(None)
    assert setup_texts("de")("welcome") == setup_texts("en")("welcome")


async def test_a_lost_placeholder_is_asked_again_with_the_reason(tmp_path: Path) -> None:
    broken = german()
    broken["ha_found_one"] = "Home Assistant gefunden."
    claude = FakeClaude(response(text(json.dumps(broken))), response(text(json.dumps(german()))))

    texts = await prepare_setup_texts(claude, "de", model="m", folder=tmp_path)

    assert texts.code == "de"
    retry = claude.requests[1]["messages"][-1]["content"]
    assert "'ha_found_one' has the placeholders [], not ['name', 'url']" in retry


async def test_two_refusals_and_nothing_is_kept(tmp_path: Path) -> None:
    broken = {k: v for k, v in german().items() if k != "welcome"}
    claude = FakeClaude(response(text(json.dumps(broken))), response(text("Nein.")))

    with pytest.raises(LanguagePreparationError, match="setup's sentences for 'de'"):
        await prepare_setup_texts(claude, "de", model="m", folder=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_a_broken_prepared_file_gives_english(tmp_path: Path) -> None:
    (tmp_path / "setup").mkdir()
    (tmp_path / "setup" / "de.json").write_text(
        json.dumps({**german(), "welcome": "Hallo {name}!"})
    )
    use_folder(tmp_path)
    assert setup_texts("de").code == "en"


def test_check_names_what_is_missing() -> None:
    reference = SetupTexts(english())
    with pytest.raises(ValueError, match="missing keys \\['welcome'\\]"):
        check(SetupTexts({k: v for k, v in english().items() if k != "welcome"}), reference)
    with pytest.raises(ValueError, match="unknown keys \\['extra'\\]"):
        check(SetupTexts({**english(), "extra": "x"}), reference)


class VoicesShell:
    def __init__(self, code: int, output: str) -> None:
        self.answer = (code, output)
        self.ran: list[list[str]] = []

    async def run(self, args: Any, *, timeout: float | None = 120) -> tuple[int, str]:
        self.ran.append(list(args))
        return self.answer


VOICES = {
    f"{code}-{name}-{quality}": {
        "language": {"code": code, "family": code.split("_")[0], "region": code.split("_")[1]},
        "quality": quality,
    }
    for code, name, quality in [
        ("de_DE", "eva_k", "x_low"),
        ("de_DE", "thorsten", "high"),
        ("de_DE", "thorsten", "medium"),
        ("pt_BR", "faber", "medium"),
        ("pt_PT", "tugao", "medium"),
    ]
}


@pytest.mark.parametrize(
    ("language", "voice"),
    [
        ("de", "de_DE-thorsten-medium"),
        ("pt-PT", "pt_PT-tugao-medium"),
        ("pt-BR", "pt_BR-faber-medium"),
        ("pt", "pt_BR-faber-medium"),
        ("eu", None),
    ],
)
async def test_the_piper_voice_comes_from_its_own_list(language: str, voice: str | None) -> None:
    shell = VoicesShell(0, "WARN pulling\n" + json.dumps(VOICES))
    assert await computer.piper_voice(shell, language) == voice
    assert shell.ran[0][-2:] == [computer.PIPER_IMAGE, computer.PIPER_VOICES]


async def test_no_list_no_voice() -> None:
    assert await computer.piper_voice(VoicesShell(125, "Error: no such image"), "de") is None
