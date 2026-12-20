"""The setup's sentences in a language it does not have yet, prepared with Claude once.

Like a language pack (see `bartimaeus.languages.prepare`): the first time a
house speaks a language the setup has no texts for, Claude translates the
English ones, with the Italian as an example of a translation. The answer is
checked (the same keys, each sentence with the same placeholders) and, if
refused, asked once more with the reason. The texts are then kept with the
house's prepared languages, and never asked for again. The Piper voice is not
Claude's to choose: the setup takes it from Piper's own list.
"""

from __future__ import annotations

import json
import logging
from importlib import resources
from pathlib import Path
from typing import Any

import anthropic

from bartimaeus.agent import fallback_options
from bartimaeus.languages import available_languages, prepared_folder
from bartimaeus.languages.base import PackError
from bartimaeus.languages.prepare import (
    LanguagePreparationError,
    json_in,
    prepare_language,
    save_json,
)
from bartimaeus.setup.texts import FORMAT, SetupTexts, check, prepared_texts_folder
from bartimaeus.setup.texts import prepared as prepared_texts

_LOGGER = logging.getLogger(__name__)

# Two tries: the first, and one more with the reason it was refused.
ATTEMPTS = 2
# The texts are about 4000 tokens in English; the rest is room. Past 16000
# the SDK asks for streaming.
MAX_TOKENS = 16000

_INSTRUCTIONS = """\
You translate the sentences of the setup of Bartimaeus, a voice assistant \
for Home Assistant, into the language asked. The setup talks with the \
person installing Bartimaeus on a web page; a few sentences are also said \
aloud during the guided warm-up. You get the English file and, as an \
example of a translation, the Italian one.

Rules:
- Reply with the JSON object only, nothing before or after it.
- Exactly the keys of the English file. "format" stays 1, "language" is the \
code asked, "piper_voice" is "" (the setup chooses the voice).
- Keep every {placeholder} of each English sentence, in braces and spelled \
the same, and add none.
- Keep the names of programs, services, commands, files and addresses as \
they are (Home Assistant, Whisper, Piper, HACS, Claude, `bartimaeus`, \
paths). For the labels of other programs' screens, use their translation \
in that language if you know it, else keep the English one in quotes.
- The tone of the examples: plain, short and friendly, addressing the \
person as the Italian file does. "warm_up_yes", "warm_up_no" and \
"warm_up_cancel" are the words people say aloud to answer.
"""


async def prepare_words(key: str, model: str, code: str) -> None:
    """What the setup needs for the house's language and does not have yet:
    Bartimaeus's words (the language pack) and the setup's sentences."""
    folder = prepared_folder()
    if folder is None:
        raise LanguagePreparationError("no folder for the prepared languages")
    client = anthropic.AsyncAnthropic(api_key=key, max_retries=2, timeout=600)
    if code not in available_languages():
        await prepare_language(client, code, model=model, folder=folder)
    texts_folder = prepared_texts_folder()
    if texts_folder is not None and prepared_texts(code) is None:
        await prepare_setup_texts(client, code, model=model, folder=texts_folder)


async def prepare_setup_texts(
    client: Any, code: str, *, model: str, folder: Path, effort: str = "low"
) -> SetupTexts:
    """The setup's texts for `code`, asked to Claude, checked and saved in `folder`."""
    english = _shipped("en")
    reference = SetupTexts(english)
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                f"English:\n{json.dumps(english, ensure_ascii=False)}\n\n"
                f"Italian:\n{json.dumps(_shipped('it'), ensure_ascii=False)}\n\n"
                f"Translate into the language with code {code!r}."
            ),
        }
    ]
    error = ""
    for attempt in range(1, ATTEMPTS + 1):
        reply = await _ask(client, model, effort, messages)
        try:
            data = json_in(reply)
            if not isinstance(data, dict):
                raise ValueError("the answer is not a JSON object")
            data |= {"format": FORMAT, "language": code, "piper_voice": ""}
            texts = SetupTexts(data)
            check(texts, reference)
        except (PackError, ValueError, KeyError) as err:
            error = str(err)
            _LOGGER.warning("Setup texts for %r refused (try %d): %s", code, attempt, error)
            messages += [
                {"role": "assistant", "content": reply},
                {
                    "role": "user",
                    "content": f"The file was refused: {error}. Write it again, whole, fixed.",
                },
            ]
            continue
        save_json(folder / f"{code}.json", data)
        return texts
    raise LanguagePreparationError(
        f"Claude could not prepare the setup's sentences for {code!r} ({error})"
    )


async def _ask(client: Any, model: str, effort: str, messages: list[dict[str, Any]]) -> str:
    try:
        response = await client.beta.messages.create(
            model=model,
            max_tokens=MAX_TOKENS,
            system=_INSTRUCTIONS,
            messages=messages,
            output_config={"effort": effort},
            **fallback_options(model),
        )
    except anthropic.AnthropicError as err:
        raise LanguagePreparationError(
            f"Claude API error while translating the setup: {err}"
        ) from err
    if response.stop_reason in ("max_tokens", "refusal"):
        raise LanguagePreparationError(
            f"the setup's sentences did not come back whole ({response.stop_reason})"
        )
    return "".join(block.text for block in response.content if block.type == "text")


def _shipped(code: str) -> dict[str, Any]:
    path = resources.files("bartimaeus.setup") / "texts" / f"{code}.json"
    return dict(json.loads(path.read_text(encoding="utf-8")))
