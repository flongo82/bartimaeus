"""The fast lane: simple commands recognized by Home Assistant, without an LLM.

Home Assistant can recognize the most common sentences ("turn off the
kitchen light", "kitchen blind to 50%") in a few milliseconds. Only its
recognizer is used here (`conversation/agent/homeassistant/debug`), which
runs nothing: it says which intent it understood and on which entities.
From that a plan is built, which then follows the same road as the agent's
plans: validation, policy, confirmations, verified execution.

The lane is cautious on purpose. One doubt and the sentence goes to the agent:
- questions and sentences with negations, conditions or times (the
  language's `agent_words`: "not", "if", "in"...);
- intents other than on/off, brightness, position and temperature;
- sentences recognized only in part, or with parameters it cannot handle;
- sensitive devices (locks, alarms, valves, garages, gates, doors) or
  domains it does not know;
- a name that matches more than one device;
- entities Bartimaeus cannot see;
- a slow or unavailable recognizer.

Speech recognition sometimes gets a name wrong ("tappadelle" for
"tapparelle"), or splits it ("se renda" for "serranda"). When Home Assistant
does not understand part of a sentence, the stretches of that part, of one
word or a few, that sound close to a word of the house's names are put right
and Home Assistant is asked once more. They are compared without spaces and
as they sound in the language (its pack's `sound_rules`: Italian double
letters sound almost single). A plan found that way carries the guess as an
assumption: the policy then always asks for confirmation, and allows nothing
red on it. A word that sends a sentence to the agent ("se", "if") can be part
of such a stretch too: "abbassa se renda" is a command, not a condition.

A name is often said in full: "la lampada del comodino" for the device
called "Lampada comodino". Home Assistant looks for the name as it is
written, so when it finds nothing the sentence is asked again with the name
put that way. Nothing is guessed: the words of the name are all there, in
their order, with only linking words between them.

Sentences without a room ("turn on the light") go to the agent for now:
Home Assistant resolves them with the room of the device that is
listening, which will come with the integration (Phase 2).

It is an API meant for debugging and it may change from one version to the
next: that is why any unexpected answer sends the sentence to the agent
instead of failing.

Home Assistant loads a language's sentences the first time it is asked to
recognize one. On a small server that takes longer than the lane waits: on
an Atom with HA 2026.12 the first Italian sentence ran past the second and
went to the agent, 7 seconds in all, while the next ones took 0.1 seconds.
`warm_up` asks once, at start, so that the first command does not pay for it.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from difflib import SequenceMatcher, get_close_matches
from typing import TYPE_CHECKING, Any, Protocol

from bartimaeus.execution import is_delicate
from bartimaeus.ha.catalog import Catalog, Entity
from bartimaeus.memory import HouseMemory
from bartimaeus.plan import Action, Plan, validate_plan

if TYPE_CHECKING:
    from bartimaeus.languages import Language

_LOGGER = logging.getLogger(__name__)

RECOGNIZE_COMMAND = "conversation/agent/homeassistant/debug"
# Any sentence will do to warm up: what loads the language is being asked to
# recognize one, and recognizing runs nothing.
WARM_UP_SENTENCE = "Bartimaeus"
_WORD = re.compile(r"[^\W_]+")
SOURCE = "fast_lane"

# A misheard word is put right only if it is at least this close (difflib's
# ratio) to a word of the house's names: "tappadelle" and "tapparella" are 0.8,
# "lampadina" and "lampada" 0.88; "sala" and "salotto" only 0.55.
CLOSE_ENOUGH = 0.8
# Shorter words are too easy to take for one another.
MIN_MISHEARD = 5
# A misheard name can come split in up to this many words ("se renda").
MAX_SPAN = 3

# Intent -> domain -> service, as Home Assistant would run it.
_SERVICES: dict[str, dict[str, str]] = {
    "HassTurnOn": {
        "light": "turn_on",
        "switch": "turn_on",
        "fan": "turn_on",
        "media_player": "turn_on",
        "climate": "turn_on",
        "cover": "open_cover",
        "scene": "turn_on",
    },
    "HassTurnOff": {
        "light": "turn_off",
        "switch": "turn_off",
        "fan": "turn_off",
        "media_player": "turn_off",
        "climate": "turn_off",
        "cover": "close_cover",
    },
    "HassLightSet": {"light": "turn_on"},
    "HassSetPosition": {"cover": "set_cover_position"},
    "HassClimateSetTemperature": {"climate": "set_temperature"},
}

# Intent -> (slot with the value, service parameter).
_VALUES = {
    "HassLightSet": ("brightness", "brightness_pct"),
    "HassSetPosition": ("position", "position"),
    "HassClimateSetTemperature": ("temperature", "temperature"),
}

# Slots that only say what to act on.
_TARGET_SLOTS = frozenset({"name", "area", "floor", "domain", "device_class"})


class CommandSender(Protocol):
    async def command(self, command_type: str, **payload: Any) -> Any: ...


@dataclass(frozen=True)
class FastLaneResult:
    """What the fast lane decided for a sentence."""

    # The plan, or None if the sentence goes to the agent.
    plan: Plan | None
    # The intent Home Assistant recognized, if any.
    intent: str | None = None
    # Why the sentence goes to the agent (empty if there is a plan).
    reason: str = ""
    # How long the recognizer took.
    elapsed: float = 0.0
    # Words put right before asking Home Assistant again: (heard, meant).
    corrections: tuple[tuple[str, str], ...] = ()
    # The sentence as Home Assistant understood it, if a name said in full
    # ("lampada del comodino") had to be put as it is written.
    asked_as: str = ""
    # Trusted corrections from the house memory that made it understood: (heard, meant).
    learned: tuple[tuple[str, str], ...] = ()


class FastLane:
    def __init__(
        self,
        client: CommandSender,
        language: Language,
        *,
        timeout: float = 1.0,
        warm_up_timeout: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        memory: HouseMemory | None = None,
    ) -> None:
        self._client = client
        self._language = language
        # The corrections this house's users confirmed (see `bartimaeus.memory`).
        self._memory = memory
        self._timeout = timeout
        self._warm_up_timeout = warm_up_timeout
        self._clock = clock

    async def warm_up(self) -> float | None:
        """Has Home Assistant load the language's sentences before the first command.

        It waits longer than `propose`, because this is the slow time. Returns
        how long it took, or None if Home Assistant did not answer: then the
        first command will simply be slower.
        """
        started = self._clock()
        try:
            await asyncio.wait_for(
                self._client.command(
                    RECOGNIZE_COMMAND,
                    sentences=[WARM_UP_SENTENCE],
                    language=self._language.code,
                ),
                self._warm_up_timeout,
            )
        except Exception as err:
            _LOGGER.info("Home Assistant's recognizer did not warm up: %r", err)
            return None
        elapsed = self._clock() - started
        _LOGGER.debug("Home Assistant's recognizer warmed up in %.1f s", elapsed)
        return elapsed

    async def propose(self, text: str, catalog: Catalog) -> FastLaneResult:
        """The plan for the sentence, if it is a simple command with no doubts."""
        reason = agent_only(text, self._language)
        if not reason:
            return await self._propose(text, catalog)
        # A word for the agent ("se") may be a piece of a misheard name: put
        # right by what this house taught, else by sound, and tried again.
        learned = self._learned(text)
        known = _put_right(text, learned)
        if learned and not agent_only(known, self._language):
            result = await self._propose(known, catalog)
            if result.plan is not None:
                return replace(
                    result, asked_as=result.asked_as or known, learned=(*learned, *result.learned)
                )
        heard_as = sounding_names(text, catalog, self._language, among=self._language.agent_words)
        corrected = _put_right(text, heard_as)
        if not heard_as or agent_only(corrected, self._language):
            return FastLaneResult(None, reason=reason)
        result = await self._propose(corrected, catalog)
        if result.plan is None:
            return replace(result, reason=reason)
        corrections = (*heard_as, *result.corrections)
        plan = replace(result.plan, assumptions=(self._language.misheard_as(corrections),))
        return replace(
            result, plan=plan, corrections=corrections, asked_as=result.asked_as or corrected
        )

    async def _propose(self, text: str, catalog: Catalog) -> FastLaneResult:
        started = self._clock()
        try:
            result = await self._recognize(text)
        except Exception as err:
            # It must never stop the sentence: at worst the agent answers.
            _LOGGER.warning("Home Assistant's recognizer is not available: %r", err)
            return FastLaneResult(
                None,
                reason=f"recognizer not available ({type(err).__name__})",
                elapsed=self._clock() - started,
            )
        first = self._interpret(result, catalog, started)
        if first.plan is not None:
            return first

        # A name said in full: asked again as Home Assistant knows it.
        plain = plain_names(text, catalog, self._language)
        if plain != text:
            try:
                again = self._interpret(await self._recognize(plain), catalog, started)
            except Exception as err:
                _LOGGER.warning("Home Assistant's recognizer is not available: %r", err)
                return replace(first, elapsed=self._clock() - started)
            if again.plan is not None:
                return replace(again, asked_as=plain)
            first = replace(first, elapsed=again.elapsed)

        learned = self._learned(text)
        if learned:
            corrected = plain_names(_put_right(text, learned), catalog, self._language)
            try:
                again = self._interpret(await self._recognize(corrected), catalog, started)
            except Exception as err:
                _LOGGER.warning("Home Assistant's recognizer is not available: %r", err)
                return replace(first, elapsed=self._clock() - started)
            if again.plan is not None:
                # Confirmed by this house's users at least twice: no longer a guess.
                return replace(again, asked_as=corrected, learned=learned)
            first = replace(first, elapsed=again.elapsed)

        corrections = misheard_names(result, catalog, self._language)
        if _put_right(text, corrections) == text:
            return first
        corrected = plain_names(_put_right(text, corrections), catalog, self._language)
        try:
            second = self._interpret(await self._recognize(corrected), catalog, started)
        except Exception as err:
            _LOGGER.warning("Home Assistant's recognizer is not available: %r", err)
            return replace(first, elapsed=self._clock() - started)
        if second.plan is None:
            return replace(first, elapsed=second.elapsed)
        # A guess: the policy asks for confirmation and allows nothing red on it.
        plan = replace(second.plan, assumptions=(self._language.misheard_as(corrections),))
        return replace(second, plan=plan, corrections=corrections)

    def _learned(self, text: str) -> tuple[tuple[str, str], ...]:
        """The trusted corrections that change something in the sentence."""
        if self._memory is None:
            return ()
        return tuple(
            (heard, meant)
            for heard, meant in self._memory.trusted("name").items()
            if _put_right(text, ((heard, meant),)) != text
        )

    async def _recognize(self, text: str) -> Any:
        response = await asyncio.wait_for(
            self._client.command(RECOGNIZE_COMMAND, sentences=[text], language=self._language.code),
            self._timeout,
        )
        return response["results"][0]

    def _interpret(self, result: Any, catalog: Catalog, started: float) -> FastLaneResult:
        elapsed = self._clock() - started
        try:
            plan, intent, reason = interpret(result, catalog)
        except Exception as err:
            _LOGGER.warning("Unexpected answer from the recognizer: %r", result, exc_info=True)
            return FastLaneResult(
                None, reason=f"unexpected answer ({type(err).__name__})", elapsed=elapsed
            )
        return FastLaneResult(plan, intent, reason, elapsed)


def misheard_names(
    result: Any, catalog: Catalog, language: Language
) -> tuple[tuple[str, str], ...]:
    """Stretches of the part Home Assistant did not understand that sound close
    to a word of the house's names: (heard, meant)."""
    unmatched = result.get("unmatched_slots") if isinstance(result, Mapping) else None
    if not isinstance(unmatched, Mapping):
        return ()
    found: dict[str, str] = {}
    for part in unmatched.values():
        for heard, meant in sounding_names(str(part), catalog, language):
            found.setdefault(heard, meant)
    return tuple(found.items())


def sounding_names(
    text: str, catalog: Catalog, language: Language, *, among: frozenset[str] = frozenset()
) -> tuple[tuple[str, str], ...]:
    """Stretches of one to `MAX_SPAN` words that sound close to a word of the
    house's names, compared without spaces: (heard, meant), left to right.

    A word that is already a name is never part of one. With `among`, only
    stretches of two words or more that hold one of those words.
    """
    vocabulary = house_words(catalog, language)
    # Written form or sound -> the house's word.
    spellings = {word: word for word in vocabulary}
    sounds: dict[str, str] = {}
    for word in vocabulary:
        sounds.setdefault(language.sound(word), word)
    known = frozenset(vocabulary)
    words = _words(text)
    found: list[tuple[str, str]] = []
    at = 0
    while at < len(words):
        best: tuple[float, int, str] | None = None
        for size in range(1, MAX_SPAN + 1):
            span = words[at : at + size]
            if len(span) < size or span[-1] in known:
                break
            joined = "".join(span)
            if len(joined) < MIN_MISHEARD or (among and (size < 2 or not among & set(span))):
                continue
            # As written or as it sounds, whichever is closer: collapsing
            # double letters also shortens the words, and a plural
            # ("tappadelle") can stay closer as written.
            for heard, names in ((joined, spellings), (language.sound(joined), sounds)):
                match = get_close_matches(heard, list(names), n=1, cutoff=CLOSE_ENOUGH)
                if not match:
                    continue
                closeness = SequenceMatcher(None, heard, match[0]).ratio()
                if best is None or closeness > best[0]:
                    best = (closeness, size, names[match[0]])
        if best is None:
            at += 1
            continue
        _, size, meant = best
        found.append((" ".join(words[at : at + size]), meant))
        at += size
    return tuple(dict(found).items())


def house_words(catalog: Catalog, language: Language) -> list[str]:
    """The words of the names of devices, rooms and floors, aliases included,
    and of what the language calls the kinds of device ("tapparella")."""
    names = list(language.search_words.values())
    for item in (*catalog.entities.values(), *catalog.areas.values(), *catalog.floors.values()):
        names += [item.name, *item.aliases]
    return sorted({w for name in names for w in _words(name) if len(w) >= MIN_MISHEARD})


def _put_right(text: str, corrections: tuple[tuple[str, str], ...]) -> str:
    for heard, meant in corrections:
        # The words heard, with whatever was between them ("se, renda").
        pattern = r"\W+".join(re.escape(word) for word in heard.split())
        text = re.sub(
            rf"(?<!\w){pattern}(?!\w)", lambda _, meant=meant: meant, text, flags=re.IGNORECASE
        )
    return text


def plain_names(text: str, catalog: Catalog, language: Language) -> str:
    """The sentence with the devices' names as they are written in Home Assistant.

    "La lampada del comodino" becomes "la Lampada comodino": the words of the
    name, in their order, with only the language's linking words between them.
    A name two devices would share that way is left as it was said.
    """
    links = language.name_links
    if not links:
        return text
    names: dict[tuple[str, ...], dict[str, str]] = {}
    for entity in catalog.entities.values():
        for name in (entity.name, *entity.aliases):
            core = tuple(w for w in _words(name) if w not in links)
            if len(core) >= 2:
                names.setdefault(core, {}).setdefault(entity.entity_id, name)
    cores = sorted((c for c, found in names.items() if len(found) == 1), key=len, reverse=True)

    spoken = [(m.start(), m.end(), "".join(_words(m.group()))) for m in _WORD.finditer(text)]
    heard = [word for _, _, word in spoken]

    def ends_at(start: int, core: tuple[str, ...]) -> int | None:
        at = start
        for position, word in enumerate(core):
            while position and at < len(heard) and heard[at] in links and heard[at] != word:
                at += 1
            if at >= len(heard) or heard[at] != word:
                return None
            at += 1
        return at

    pieces: list[str] = []
    done = 0  # how far the text was copied
    at = 0
    while at < len(spoken):
        for core in cores:
            end = ends_at(at, core)
            if end is None:
                continue
            (name,) = names[core].values()
            if heard[at:end] != _words(name):
                pieces += [text[done : spoken[at][0]], name]
                done = spoken[end - 1][1]
            at = end
            break
        else:
            at += 1
    return "".join(pieces) + text[done:]


def agent_only(text: str, language: Language) -> str:
    """Why the sentence goes to the agent anyway; empty if the lane can try."""
    if "?" in text:
        return "it is a question"
    words = _words(text)
    if not words:
        return "empty sentence"
    if found := [w for w in words if w in language.agent_words]:
        return f"it contains “{found[0]}”"
    return ""


def interpret(
    result: Mapping[str, Any] | None, catalog: Catalog
) -> tuple[Plan | None, str | None, str]:
    """From the recognizer's result to the plan: (plan, intent, why not)."""
    if not result:
        return None, None, "Home Assistant did not recognize it"
    if result.get("source") != "builtin":
        # A custom sentence or an automation: it can do anything.
        return None, None, f"Home Assistant {result.get('source') or 'unknown'} sentence"
    intent = (result.get("intent") or {}).get("name")
    services = _SERVICES.get(intent or "")
    if services is None:
        return None, intent, f"intent {intent} not handled"
    if not result.get("match"):
        unmatched = result.get("unmatched_slots") or {}
        if unmatched:
            missing = ", ".join(f"{k}={v!r}" for k, v in unmatched.items())
            return None, intent, f"only partly recognized ({missing})"
        return None, intent, "nothing to act on (maybe the room is missing)"

    details: Mapping[str, Any] = result.get("details") or {}
    value_slot, parameter = _VALUES.get(intent or "", (None, None))
    if extra := sorted(set(details) - _TARGET_SLOTS - {value_slot}):
        return None, intent, f"parameters not handled: {', '.join(extra)}"
    data: dict[str, Any] = {}
    if value_slot is not None and parameter is not None:
        value = (details.get(value_slot) or {}).get("value")
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None, intent, f"value of {value_slot} is not a number: {value!r}"
        data[parameter] = int(value) if float(value).is_integer() else value

    targets: Mapping[str, Any] = result.get("targets") or {}
    if not targets:
        return None, intent, "no device matches"
    if any(not (t or {}).get("matched") for t in targets.values()):
        return None, intent, "not all targets matched"
    if "name" in details and len(targets) > 1:
        names = ", ".join(targets)
        return None, intent, f"the name matches more than one device ({names})"

    groups: dict[tuple[str, str], list[str]] = {}
    for entity_id in targets:
        entity = catalog.entities.get(entity_id)
        if entity is None:
            return None, intent, f"{entity_id} is not visible to Bartimaeus"
        if reason := _not_for_fast_lane(entity, services):
            return None, intent, reason
        key = (entity.domain, services[entity.domain])
        groups.setdefault(key, []).append(entity_id)

    plan = Plan(
        tuple(
            Action(domain, service, tuple(entity_ids), dict(data))
            for (domain, service), entity_ids in groups.items()
        ),
        source=SOURCE,
    )
    if problems := validate_plan(plan, catalog):
        return None, intent, "; ".join(problems)
    return plan, intent, ""


def _not_for_fast_lane(entity: Entity, services: Mapping[str, str]) -> str:
    if is_delicate(entity):
        return f"{entity.name} is a sensitive device"
    if entity.domain not in services:
        return f"domain {entity.domain} not handled by the fast lane"
    return ""


def _words(text: str) -> list[str]:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    letters = "".join(c if c.isalnum() else " " for c in decomposed if not unicodedata.combining(c))
    return letters.split()
