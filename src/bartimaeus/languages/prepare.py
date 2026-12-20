"""A language Bartimaeus does not speak yet: its pack, prepared with Claude once.

Nobody writes a pack by hand. The first time a house speaks a language
Bartimaeus has no pack for, Bartimaeus asks Claude for one, with the English
and Italian packs as examples, and checks the answer like any pack (see
`base.Language.from_pack`) and more: the same action sentences as English,
every template saying what the English one says, no word both a yes and a
no. If the check fails, Claude is told why and tries once more. The pack is
then kept on disk, and never asked for again.

What speech recognition gets wrong is never in a prepared pack: the house
memory learns it from use (see `bartimaeus.memory`).
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Mapping
from importlib import resources
from pathlib import Path
from typing import Any

import anthropic

from bartimaeus.languages.base import TEMPLATES, Language, PackError, placeholders

_LOGGER = logging.getLogger(__name__)

# Two tries: the first, and one more with the reason it was refused.
ATTEMPTS = 2
# A pack is about 5000 tokens; the rest is room for thinking. Past 16000 the
# SDK asks for streaming.
MAX_TOKENS = 16000

_INSTRUCTIONS = """\
You prepare a language pack for Bartimaeus, a voice assistant for Home \
Assistant. The pack holds everything Bartimaeus says to the people of a \
house, and the words it recognizes without an LLM. You get the English and \
the Italian pack as examples: write the pack for the language asked, with \
exactly the same keys and the same JSON shape.

Rules:
- Reply with the JSON object only, nothing before or after it.
- "code" is the ISO 639-1 code asked; "name" is the language's English name.
- Word lists and the keys of "yes_no_phrases", "small_talk" and "misheard" \
are normalized: lowercase, no accents, punctuation turned into spaces \
("d'accordo" becomes "d accordo"), single spaces.
- "yes_words" and "no_words" must not share a word. Include the short \
answers people really say, also the colloquial ones.
- "misheard" is always {}: Bartimaeus learns from use what speech \
recognition gets wrong.
- Sentences are said aloud by a speech synthesizer: natural, short, the \
register of a helpful person at home, as in the examples.
- Templates keep exactly the placeholders of the English one, in braces; \
where English writes {description}, you may write {description_lower} for \
the description with a lowercase first letter. Where the verb or the words \
change with the number of devices, write {"one": ..., "other": ...}.
- "action_phrases": the same keys as English, each with the proposal and \
the sentence once done, with the same placeholders. If your language \
changes the word before a number (Italian "al 30", "all'80"), describe it \
in "number_forms" as the Italian pack does and use that placeholder; \
otherwise "number_forms" is {}.
- "search_words": the same keys as English, with the words of your \
language for each kind of device. "access_words" keeps the English \
explanations as values. "risk_names" keeps the keys green, yellow, red.
- "foreign_words": frequent English words in device names that Home \
Assistant's recognizer in your language would not understand, with \
"foreign_language": "English"; for English itself both are empty.
- "name_links": the small words that can stand between the words of a \
device's name when it is said in full ("lampada del comodino" for \
"Lampada comodino"); empty if your language says names as written.
- "sound_rules": a few [pattern, replacement] regular expressions, applied \
in order to words written lowercase, without accents and without spaces, \
that bring the spelling close to the sound, as the examples do (double \
letters, letters written differently that sound the same). Only safe ones; \
[] if your language is written as it sounds.
- "command_phrases": how people give the four commands, with {name} for \
the device's name, as the examples do.
"""


class LanguagePreparationError(Exception):
    """Claude could not give a pack that passes the checks."""


async def prepare_language(
    client: Any, code: str, *, model: str, folder: Path, effort: str = "medium"
) -> Language:
    """The pack for `code`, asked to Claude, checked and saved in `folder`."""
    english, italian = _shipped("en"), _shipped("it")
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                f"English pack:\n{json.dumps(english, ensure_ascii=False)}\n\n"
                f"Italian pack:\n{json.dumps(italian, ensure_ascii=False)}\n\n"
                f"Write the pack for the language with code {code!r}."
            ),
        }
    ]
    reference = Language.from_pack(english)
    error = ""
    for attempt in range(1, ATTEMPTS + 1):
        reply = await _ask(client, model, effort, messages)
        try:
            data = json_in(reply)
            # Only what was really heard wrong, and that the house memory learns.
            data["misheard"] = {}
            language = Language.from_pack(data, code=code)
            check_against(language, reference)
        except PackError as err:
            error = str(err)
            _LOGGER.warning("Pack for %r refused (try %d): %s", code, attempt, error)
            messages += [
                {"role": "assistant", "content": reply},
                {
                    "role": "user",
                    "content": f"The pack was refused: {error}. Write it again, whole, fixed.",
                },
            ]
            continue
        save_json(folder / f"{code}.json", data)
        return language
    raise LanguagePreparationError(f"Claude could not prepare the words for {code!r} ({error})")


def check_against(language: Language, reference: Language) -> None:
    """What a prepared pack must share with the English one; `PackError` if it does not."""
    if missing := set(reference.action_phrases) - set(language.action_phrases):
        raise PackError(f"'action_phrases' has no {sorted(missing)}")
    for key, pair in reference.action_phrases.items():
        number_forms = set(language.number_form_rules)
        for theirs, ours in zip(language.action_phrases[key], pair, strict=True):
            said = {_parameter(p, number_forms) for p in placeholders(theirs)}
            if lost := placeholders(ours) - said:
                raise PackError(f"'action_phrases': {key!r} does not say {sorted(lost)}")
    if missing := set(reference.search_words) - set(language.search_words):
        raise PackError(f"'search_words' has no {sorted(missing)}")
    for key in TEMPLATES:
        for ours, theirs in zip(_forms(reference, key), _forms(language, key), strict=False):
            said = {p.removesuffix("_lower") for p in placeholders(theirs)}
            if lost := {p.removesuffix("_lower") for p in placeholders(ours)} - said:
                raise PackError(f"template {key!r} does not say {sorted(lost)}")


def _forms(language: Language, key: str) -> list[str]:
    template = language.templates[key]
    if isinstance(template, Mapping):
        return [template["one"], template["other"]]
    return [template, template]


def _parameter(placeholder: str, number_forms: set[str]) -> str:
    """The parameter a placeholder says: "position" for "al_position"."""
    prefix, _, rest = placeholder.partition("_")
    return rest if prefix in number_forms and rest else placeholder


async def _ask(client: Any, model: str, effort: str, messages: list[dict[str, Any]]) -> str:
    try:
        response = await client.beta.messages.create(
            model=model,
            max_tokens=MAX_TOKENS,
            system=_INSTRUCTIONS,
            messages=messages,
            output_config={"effort": effort},
        )
    except anthropic.AnthropicError as err:
        raise LanguagePreparationError(
            f"Claude API error while preparing a language: {err}"
        ) from err
    if response.stop_reason == "max_tokens":
        raise LanguagePreparationError("the language pack did not fit in one answer")
    return "".join(block.text for block in response.content if block.type == "text")


def json_in(reply: str) -> Any:
    """The JSON object in Claude's answer; `PackError` if there is none."""
    start, end = reply.find("{"), reply.rfind("}")
    if start < 0 or end < start:
        raise PackError("the answer has no JSON object")
    try:
        return json.loads(reply[start : end + 1])
    except json.JSONDecodeError as err:
        raise PackError(f"the answer is not valid JSON: {err}") from None


def _shipped(code: str) -> dict[str, Any]:
    text = (resources.files("bartimaeus.languages") / "packs" / f"{code}.json").read_text("utf-8")
    return dict(json.loads(text))


def save_json(path: Path, data: Mapping[str, Any]) -> None:
    """Write a JSON file whole or not at all."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=1)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
