"""The language pack: everything Bartimaeus says, and the words it listens for.

Code, logs, the command line and the agent's instructions are in English.
What Bartimaeus says to the people in the house, and the fixed phrases it
recognizes without an LLM ("yes", "no", "undo"), come from a language pack:
a JSON file with the fixed shape described here, one for each language.

There are no words of any language in the code. A pack holds word lists,
fixed sentences and sentence templates; the code holds what is the same in
every language: which placeholder gets which value, when a plural is
needed, how many names are said before "and N more".

Packs are checked when they are read (`Language.from_pack`): every entry
present, of the right kind, and every template with only the placeholders
it may use. A pack that fails is not used.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from string import Formatter
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bartimaeus.policy import Risk, Rule

FORMAT = 1
# Past this many names, a list ends with "and N more" (unless it must name them all).
MAX_NAMES = 4


class PackError(ValueError):
    """A language pack that cannot be used."""


# --- The shape of a pack ------------------------------------------------------------
# Words are all normalized: lowercase, no accents, punctuation turned into
# spaces ("d'accordo" becomes "d accordo").

WORDS = (
    # A reply made only of these words (and fillers) is a yes, or a no. A
    # question never is: "sure?" questions the plan, it does not confirm it.
    "yes_words",
    "no_words",
    # Words that can go with a yes or a no without changing it ("please").
    "fillers",
    # Whole sentences (without fillers) that ask to undo the last command.
    "undo_phrases",
    # Whole sentences (without fillers) that, in answer to a confirmation,
    # doubt it or ask to hear it again ("are you sure", "pardon"): nothing
    # runs, the plan stays on hold and the question is asked again. Without a
    # question mark, a yes word wins ("sure" in English).
    "doubt_phrases",
    # Words that change what a command means (negations, conditions, times):
    # with any of them the sentence goes to the agent, not the fast lane.
    "agent_words",
    # Words that can stand between the words of a device's name when it is
    # said in full: "lampada del comodino" for "Lampada comodino". Empty where
    # a language says the name as it is written.
    "name_links",
    # Words a catalog search ignores: articles, prepositions, "all".
    "stopwords",
    # For `bartimaeus verify`: words that suggest an appliance that heats.
    "heat_words",
    # Words that come before the controlled thing in a name: "Relay gate".
    "actuator_words",
    # Words that say what a device is but not which one ("light", "plug").
    "generic_words",
    # Frequent device-name words of another language, which Assist in this
    # language would not understand; empty if there is none worth checking.
    "foreign_words",
)
MAPPINGS = (
    # Multi-word phrases replaced before checking, in order: "va bene" -> "ok".
    # Each value must be a yes word, a no word or a filler.
    "yes_no_phrases",
    # How speech recognition writes some fixed words, normalized: replaced
    # before looking for a yes, a no, an undo or a doubt, and only there.
    "misheard",
    # Whole sentences that only thank or acknowledge, with their reply: when
    # nothing waits for an answer, they need no agent.
    "small_talk",
    # Risk label ("green", "yellow", "red") -> its spoken name.
    "risk_names",
    # The words people use for each kind of entity, added to what a search can
    # match. Keys "domain" or "domain.device_class"; the more specific wins.
    "search_words",
    # Head words of names that suggest access to the house or a sensitive
    # system, with what they suggest (in English, for the report): "a gate".
    "access_words",
)
SENTENCES = (
    "name",  # the language's English name, for the agent's instructions ("Italian")
    "expired",  # a yes or no that came too late
    "cancelled",  # the user said no
    "confirm",  # the question after a plan's description
    "confirm_second_factor",
    "not_done_yet",  # before the plan, when the answer to a confirmation was a doubt
    "not_understood",  # before a confirmation asked again
    "answer_yes_or_no",  # after the question asked again
    "house_changed",  # the plan is no longer valid after the yes
    "no_second_factor",
    "second_factor_denied",
    "nothing_to_undo",
    "undo_too_late",
    "already_restored",
    "refusal",  # the model refused the request
    "gave_up",  # the agent ran out of rounds or said nothing
    "unavailable",  # an error: no reply can be given (Claude or HA unreachable)
    "dry_run",  # after "done" when nothing really ran (`serve` without --execute)
    "listening",  # the name alone: the request comes next
    "quiet_hours_notice",  # said with the question to confirm
    "foreign_language",  # the English name of the language of `foreign_words`
    "alias_example",  # a good spoken name, e.g. "kitchen ceiling light"
    # How a list of names is joined: "A, B and C".
    "list_separator",
    "last_separator",
    "decimal_separator",
)

# Template -> the placeholders it may use. A template is a string, or
# {"one": ..., "other": ...} where the plural matters: "one" for a single
# device (or a count of 1), "other" for the rest.
TEMPLATES: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "and_more": frozenset({"names", "count"}),  # "A, B, C and 2 more"
        # A parameter the action's sentence does not mention, said after it.
        "say_parameter": frozenset({"name", "value"}),
        "say_code": frozenset(),  # a code is never repeated out loud
        "denied": frozenset({"reason"}),
        # After running a plan: "Done: I turned on ...". `description_lower`
        # is the description with its first letter in lower case.
        "done": frozenset({"description", "description_lower"}),
        "problem": frozenset({"problems"}),
        "rest_done": frozenset({"names"}),  # after a problem: what worked anyway
        "undo_proposal": frozenset({"description", "description_lower"}),
        "cannot_restore": frozenset({"names"}),
        # The execution report: one clause each, joined by the dialog.
        "failed": frozenset({"names"}),  # Home Assistant refused the command
        "uncertain": frozenset({"names"}),  # no answer: the command may have arrived
        "no_response": frozenset({"names"}),  # accepted, but the devices did not react
        "skipped": frozenset({"names"}),  # not tried after an earlier action failed
        "still_moving": frozenset({"names"}),  # a lock, door or gate still moving
        # Whole sentences.
        "changed_since": frozenset({"names"}),  # undo leaves them: someone changed them
        "unverified": frozenset({"names"}),  # the command went out, its effect unseen
        "already": frozenset({"names"}),  # already as requested: nothing changed
        # Why a device has its risk level.
        "rule_entity": frozenset({"risk"}),
        "rule_type": frozenset({"key"}),
        "rule_service": frozenset({"key"}),
        "rule_domain": frozenset({"key"}),
        "rule_unclassified": frozenset({"key"}),
        "rule_scene_unknown": frozenset(),
        "rule_scene_unseen": frozenset({"key"}),
        "rule_scene_member": frozenset({"key", "risk"}),
        # Policy reasons.
        "quiet_hours": frozenset({"domain"}),
        "many_devices": frozenset({"count"}),
        "assumptions": frozenset({"items"}),
        # The fast lane's guess on misheard words, as an assumption of the plan.
        "misheard_as": frozenset({"pairs"}),
        "misheard_pair": frozenset({"heard", "meant"}),
        "too_many": frozenset({"count", "maximum"}),
        "role_denied_domains": frozenset({"role", "domains"}),
        "role_max_risk": frozenset({"role", "risk"}),
        "no_guessing": frozenset({"names"}),  # red actions are not done on an assumption
        "out_of_range": frozenset({"name", "value", "low", "high"}),
        "out_of_range_notice": frozenset({"value", "low", "high"}),  # a whole sentence
    }
)
# Two sentences each: the action proposed, and the action done.
PAIRED_TEMPLATES: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        # An action without a sentence of its own: "I'll run light.turn_on on ...".
        # `details` is " (key=value, ...)" or nothing.
        "generic_action": frozenset({"action", "details", "names"}),
    }
)
# What else a pack holds, checked on its own (see `Language.from_pack`):
# - "action_phrases": sentences that describe an action, proposed and done.
#   Keys are "domain.service" or just "service"; a key with parameters
#   ("service+param") wins over one without, and a domain key wins over a
#   bare service. {names} are the devices, the other placeholders the
#   action's parameters (plus `number_forms`). Parameters a sentence does
#   not mention are said after it: the user confirms everything that runs.
# - "domain_nouns": domain -> [singular, plural], for the domains where the
#   name alone is not enough ("the scene Goodnight").
# - "compound_heads": [first, second, joined]: two words that make one head
#   word ("porta", "finestra" -> "portafinestra").
# - "number_forms": prefix -> how a whole number is said with it, e.g. "al"
#   -> {"default": "al {n}", "0": "allo {n}", "80-89": "all'{n}"}: the
#   placeholder "al_position" then says "all'80". Keys are a number or a
#   range; the first that holds wins, else "default".


@dataclass(frozen=True, eq=False)
class Language:
    """A language pack, checked. Build it with `from_pack`."""

    code: str
    name: str
    yes_words: frozenset[str]
    no_words: frozenset[str]
    yes_no_phrases: Mapping[str, str]
    fillers: frozenset[str]
    undo_phrases: frozenset[str]
    doubt_phrases: frozenset[str]
    misheard: Mapping[str, str]
    small_talk: Mapping[str, str]
    agent_words: frozenset[str]
    name_links: frozenset[str]
    action_phrases: Mapping[str, tuple[str, str]]
    domain_nouns: Mapping[str, tuple[str, str]]
    risk_names: Mapping[str, str]
    search_words: Mapping[str, str]
    stopwords: frozenset[str]
    expired: str
    cancelled: str
    confirm: str
    confirm_second_factor: str
    not_done_yet: str
    not_understood: str
    answer_yes_or_no: str
    house_changed: str
    no_second_factor: str
    second_factor_denied: str
    nothing_to_undo: str
    undo_too_late: str
    already_restored: str
    refusal: str
    gave_up: str
    unavailable: str
    dry_run: str
    listening: str
    quiet_hours_notice: str
    access_words: Mapping[str, str]
    heat_words: frozenset[str]
    actuator_words: frozenset[str]
    compound_heads: Mapping[tuple[str, str], str]
    generic_words: frozenset[str]
    foreign_words: frozenset[str]
    foreign_language: str
    alias_example: str
    list_separator: str
    last_separator: str
    decimal_separator: str
    number_form_rules: Mapping[str, tuple[tuple[tuple[float, float] | None, str], ...]]
    templates: Mapping[str, Any] = field(repr=False)
    # How the language's spelling maps to sound (see `sound`).
    sound_rules: tuple[tuple[re.Pattern[str], str], ...] = ()
    # Commands as people give them, with {name}: "turn_on", "turn_off", "open",
    # "close". Only to measure the fast lane on a house (`bartimaeus lane`).
    command_phrases: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def __repr__(self) -> str:
        return f"<Language {self.code}>"

    # --- Reading a pack ----------------------------------------------------------

    @classmethod
    def from_pack(cls, data: Any, *, code: str | None = None) -> Language:
        """The language in a pack (the JSON already parsed); `PackError` if it is not usable."""
        if not isinstance(data, Mapping):
            raise PackError("a language pack is a JSON object")
        if data.get("format") != FORMAT:
            raise PackError(f"unknown pack format {data.get('format')!r} (expected {FORMAT})")
        pack_code = _text(data, "code")
        if code is not None and pack_code != code:
            raise PackError(f"the pack is for {pack_code!r}, not {code!r}")
        fields: dict[str, Any] = {"code": pack_code}
        for key in WORDS:
            fields[key] = frozenset(_words(data, key))
        for key in ("yes_words", "no_words", "undo_phrases"):
            if not fields[key]:
                raise PackError(f"{key!r} is empty")
        if both := fields["yes_words"] & fields["no_words"]:
            raise PackError(f"both a yes and a no: {sorted(both)}")
        for key in MAPPINGS:
            fields[key] = MappingProxyType(_mapping(data, key))
        for key in SENTENCES:
            fields[key] = _text(
                data, key, empty=key in ("list_separator", "last_separator", "foreign_language")
            )
        for label in ("green", "yellow", "red"):
            if label not in fields["risk_names"]:
                raise PackError(f"'risk_names' has no {label!r}")
        fields["action_phrases"] = MappingProxyType(_action_phrases(data))
        fields["domain_nouns"] = MappingProxyType(_pairs(data, "domain_nouns"))
        fields["compound_heads"] = MappingProxyType(_compound_heads(data))
        fields["number_form_rules"] = MappingProxyType(_number_forms(data))
        fields["templates"] = MappingProxyType(_templates(data))
        fields["sound_rules"] = _sound_rules(data)
        fields["command_phrases"] = MappingProxyType(_command_phrases(data))
        return cls(**fields)

    # --- Sound -----------------------------------------------------------------------

    def sound(self, text: str) -> str:
        """Words as they sound, roughly: lowercase, without accents, spaces or
        punctuation, then the pack's `sound_rules` in order. "Se renda" and
        "serranda" come out close in Italian, where double letters sound
        almost single: "serenda" and "seranda"."""
        decomposed = unicodedata.normalize("NFKD", text.lower())
        sound = "".join(c for c in decomposed if c.isalnum() and not unicodedata.combining(c))
        for pattern, replacement in self.sound_rules:
            sound = pattern.sub(replacement, sound)
        return sound

    # --- Grammar ---------------------------------------------------------------------

    def join_names(self, names: Sequence[str], *, every: bool = False) -> str:
        """'A', 'A and B', 'A, B and C'; past four names 'A, B, C and N more',
        unless `every` (a confirmation names everything it will touch)."""
        if len(names) > MAX_NAMES and not every:
            shown = names[: MAX_NAMES - 1]
            return self._say(
                "and_more", names=self.list_separator.join(shown), count=len(names) - len(shown)
            )
        if len(names) == 1:
            return names[0]
        return f"{self.list_separator.join(names[:-1])}{self.last_separator}{names[-1]}"

    def spoken(self, value: Any) -> Any:
        """A value as it is said: 21.0 becomes 21, a decimal gets the right separator."""
        if not isinstance(value, float):
            return value
        if value.is_integer():
            return int(value)
        return f"{value:g}".replace(".", self.decimal_separator)

    def number_forms(self, name: str, value: float) -> dict[str, str]:
        """Extra placeholders for a numeric parameter (e.g. Italian "all'80")."""
        whole = int(value)
        forms = {}
        for prefix, rules in self.number_form_rules.items():
            template = next(t for span, t in rules if span is None or span[0] <= whole <= span[1])
            forms[f"{prefix}_{name}"] = template.replace("{n}", str(self.spoken(value)))
        return forms

    def say_parameter(self, name: str, value: Any) -> str:
        """A parameter that the sentence does not mention, said after it."""
        if name == "code":
            return self._say("say_code")
        return self._say("say_parameter", name=name, value=self.spoken(value))

    def generic_action(
        self, domain: str, service: str, targets: str, data: Mapping[str, Any], *, done: bool
    ) -> str:
        """An action without a sentence of its own: "I'll run domain.service on ..."."""
        details = ", ".join(f"{k}={v}" for k, v in data.items())
        template = self.templates["generic_action"][1 if done else 0]
        return template.format(
            action=f"{domain}.{service}",
            details=f" ({details})" if details else "",
            names=targets,
        )

    def denied(self, reason: str) -> str:
        return self._say("denied", reason=reason)

    def done(self, description: str) -> str:
        """After running a plan: "Done: I turned on ..."."""
        return self._say(
            "done", description=description, description_lower=lower_first(description)
        )

    def problem(self, problems: Sequence[str]) -> str:
        return self._say("problem", problems="; ".join(problems))

    def rest_done(self, names: Sequence[str]) -> str:
        """After a problem: what worked anyway."""
        return self._names("rest_done", names)

    def undo_proposal(self, description: str) -> str:
        return self._say(
            "undo_proposal", description=description, description_lower=lower_first(description)
        )

    def cannot_restore(self, names: Sequence[str]) -> str:
        return self._names("cannot_restore", names)

    def failed(self, names: Sequence[str]) -> str:
        return self._names("failed", names)

    def uncertain(self, names: Sequence[str]) -> str:
        return self._names("uncertain", names)

    def no_response(self, names: Sequence[str]) -> str:
        return self._names("no_response", names)

    def skipped(self, names: Sequence[str]) -> str:
        return self._names("skipped", names)

    def still_moving(self, names: Sequence[str]) -> str:
        return self._names("still_moving", names)

    def changed_since(self, names: Sequence[str]) -> str:
        return self._names("changed_since", names)

    def unverified(self, names: Sequence[str]) -> str:
        return self._names("unverified", names)

    def already(self, names: Sequence[str]) -> str:
        return self._names("already", names)

    def rule(self, rule: Rule) -> str:
        """Why a device has its risk level."""
        key = f"rule_{rule.kind}"
        if key not in self.templates:
            raise ValueError(f"unknown rule: {rule.kind}")
        risk = self.risk_name(rule.risk) if rule.risk is not None else ""
        return self._say(key, key=rule.key, risk=risk)

    def quiet_hours(self, domain: str) -> str:
        return self._say("quiet_hours", domain=domain)

    def many_devices(self, count: int) -> str:
        return self._say("many_devices", count=count)

    def assumptions(self, items: Sequence[str]) -> str:
        return self._say("assumptions", items="; ".join(items))

    def misheard_as(self, corrections: Sequence[tuple[str, str]]) -> str:
        """The fast lane's guess on misheard words, as an assumption of the plan."""
        pairs = ", ".join(
            self._say("misheard_pair", heard=heard, meant=meant) for heard, meant in corrections
        )
        return self._say("misheard_as", pairs=pairs)

    def too_many(self, count: int, maximum: int) -> str:
        return self._say("too_many", count=count, maximum=maximum)

    def role_denied_domains(self, role: str, domains: Sequence[str]) -> str:
        return self._say("role_denied_domains", role=repr(role), domains=", ".join(domains))

    def role_max_risk(self, role: str, risk: Risk) -> str:
        return self._say("role_max_risk", role=repr(role), risk=self.risk_name(risk))

    def no_guessing(self, names: Sequence[str]) -> str:
        """Red actions are not done on an assumption."""
        return self._names("no_guessing", names)

    def out_of_range(self, name: str, value: Any, low: float, high: float) -> str:
        return self._say("out_of_range", name=name, value=value, low=low, high=high)

    def out_of_range_notice(self, value: Any, low: float, high: float) -> str:
        return self._say(
            "out_of_range_notice",
            value=self.spoken(value),
            low=self.spoken(low),
            high=self.spoken(high),
        )

    def risk_name(self, risk: Risk) -> str:
        return self.risk_names[risk.label]

    def describe_action(
        self,
        domain: str,
        service: str,
        names: Sequence[str],
        data: Mapping[str, Any],
        *,
        done: bool = False,
    ) -> str:
        """The sentence for one action, as it is proposed or, with `done`, as it was done.

        A proposal names every device: the user must know what they are saying yes to.
        """
        targets = self.join_names(names, every=not done)
        if domain in self.domain_nouns:
            singular, plural = self.domain_nouns[domain]
            targets = f"{singular if len(names) == 1 else plural} {targets}"
        phrases = self._phrases_for(domain, service, data)
        if phrases is not None:
            template = phrases[1 if done else 0]
            fields = {name: self.spoken(value) for name, value in data.items()}
            # Placeholder -> the parameter it says.
            owner = {name: name for name in data}
            for name, value in data.items():
                if _is_number(value):
                    for placeholder, text in self.number_forms(name, value).items():
                        fields[placeholder] = text
                        owner[placeholder] = name
            try:
                text = template.format(**fields, names=targets)
            except (KeyError, IndexError, ValueError, TypeError):
                pass
            else:
                used = {owner.get(f) for _, f, _, _ in Formatter().parse(template) if f}
                unsaid = [self.say_parameter(k, v) for k, v in data.items() if k not in used]
                return text + (f" ({', '.join(unsaid)})" if unsaid else "")
        return self.generic_action(domain, service, targets, data, done=done)

    def _phrases_for(
        self, domain: str, service: str, data: Mapping[str, Any]
    ) -> tuple[str, str] | None:
        """The sentence that says the most parameters of the action; on a tie, the domain's."""
        best: tuple[tuple[int, bool], tuple[str, str]] | None = None
        for key, phrases in self.action_phrases.items():
            base, *params = key.split("+")
            if base not in (f"{domain}.{service}", service):
                continue
            if not set(params) <= set(data):
                continue
            score = (len(params), base != service)
            if best is None or score > best[0]:
                best = (score, phrases)
        return best[1] if best else None

    def _names(self, key: str, names: Sequence[str]) -> str:
        return self._say(key, count=len(names), names=self.join_names(names))

    def _say(self, which: str, /, *, count: int | None = None, **values: Any) -> str:
        template = self.templates[which]
        if isinstance(template, Mapping):
            template = template["one" if count == 1 else "other"]
        if count is not None and "count" in TEMPLATES[which]:
            values["count"] = count
        return str(template).format(**values)


def upper_first(text: str) -> str:
    return text[:1].upper() + text[1:]


def lower_first(text: str) -> str:
    return text[:1].lower() + text[1:]


def placeholders(template: str) -> set[str]:
    """The names between braces in a template; `PackError` if it is malformed."""
    try:
        parsed = list(Formatter().parse(template))
    except ValueError as err:
        raise PackError(f"malformed template {template!r}: {err}") from None
    found = set()
    for _, name, spec, conversion in parsed:
        if name is None:
            continue
        if not name.isidentifier() or spec or conversion:
            raise PackError(f"template {template!r}: only plain {{name}} placeholders")
        found.add(name)
    return found


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _text(data: Mapping[str, Any], key: str, *, empty: bool = False) -> str:
    value = data.get(key)
    if not isinstance(value, str) or (not value.strip() and not empty):
        raise PackError(f"{key!r} must be a non-empty text")
    return value


def _words(data: Mapping[str, Any], key: str) -> list[str]:
    value = data.get(key)
    if not isinstance(value, list) or not all(isinstance(w, str) and w.strip() for w in value):
        raise PackError(f"{key!r} must be a list of words")
    return [_normalized(w, key) for w in value]


def _mapping(data: Mapping[str, Any], key: str) -> dict[str, str]:
    value = data.get(key)
    if not isinstance(value, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise PackError(f"{key!r} must map texts to texts")
    return dict(value)


def _pairs(data: Mapping[str, Any], key: str) -> dict[str, tuple[str, str]]:
    value = data.get(key)
    if not isinstance(value, Mapping):
        raise PackError(f"{key!r} must be an object")
    pairs = {}
    for name, pair in value.items():
        if not (
            isinstance(pair, list) and len(pair) == 2 and all(isinstance(p, str) for p in pair)
        ):
            raise PackError(f"{key!r}: {name!r} must have two texts")
        pairs[name] = (pair[0], pair[1])
    return pairs


def _action_phrases(data: Mapping[str, Any]) -> dict[str, tuple[str, str]]:
    phrases = _pairs(data, "action_phrases")
    for key, pair in phrases.items():
        for template in pair:
            # Parameters may be any of the action's, and their number forms: a
            # sentence that cannot be said falls back to `generic_action`.
            if "names" not in placeholders(template):
                raise PackError(f"'action_phrases': {key!r} does not say {{names}}")
    return phrases


def _compound_heads(data: Mapping[str, Any]) -> dict[tuple[str, str], str]:
    value = data.get("compound_heads")
    if not isinstance(value, list):
        raise PackError("'compound_heads' must be a list of [first, second, joined]")
    heads = {}
    for item in value:
        if not (
            isinstance(item, list) and len(item) == 3 and all(isinstance(w, str) for w in item)
        ):
            raise PackError("'compound_heads' must be a list of [first, second, joined]")
        heads[(item[0], item[1])] = item[2]
    return heads


COMMANDS = ("turn_on", "turn_off", "open", "close")


def _command_phrases(data: Mapping[str, Any]) -> dict[str, str]:
    """Optional: a pack prepared before had none."""
    value = data.get("command_phrases", {})
    if not isinstance(value, Mapping):
        raise PackError("'command_phrases' must be an object")
    for key, phrase in value.items():
        if key not in COMMANDS:
            raise PackError(f"'command_phrases': unknown {key!r} (one of {', '.join(COMMANDS)})")
        if not isinstance(phrase, str) or placeholders(phrase) != {"name"}:
            raise PackError(f"'command_phrases': {key!r} must say {{name}}, only that")
    return dict(value)


def _sound_rules(data: Mapping[str, Any]) -> tuple[tuple[re.Pattern[str], str], ...]:
    """[[pattern, replacement], ...]: regular expressions on the sound of a
    word, applied in order. Optional: without them, spelling is the sound."""
    value = data.get("sound_rules", [])
    if not isinstance(value, list):
        raise PackError("'sound_rules' must be a list of [pattern, replacement]")
    rules = []
    for rule in value:
        if not (
            isinstance(rule, list)
            and len(rule) == 2
            and all(isinstance(part, str) for part in rule)
            and rule[0]
        ):
            raise PackError(f"'sound_rules': {rule!r} is not [pattern, replacement]")
        try:
            pattern = re.compile(rule[0])
            pattern.sub(rule[1], "abcdefghijklmnopqrstuvwxyz")
        except (re.error, IndexError) as err:
            raise PackError(f"'sound_rules': {rule!r} is not usable ({err})") from None
        rules.append((pattern, rule[1]))
    return tuple(rules)


def _number_forms(
    data: Mapping[str, Any],
) -> dict[str, tuple[tuple[tuple[float, float] | None, str], ...]]:
    value = data.get("number_forms")
    if not isinstance(value, Mapping):
        raise PackError("'number_forms' must be an object")
    forms = {}
    for prefix, rules in value.items():
        if not (isinstance(prefix, str) and prefix.isidentifier() and isinstance(rules, Mapping)):
            raise PackError(f"'number_forms': {prefix!r} is not usable")
        parsed: list[tuple[tuple[float, float] | None, str]] = []
        for span, template in rules.items():
            if not isinstance(template, str) or placeholders(template) != {"n"}:
                raise PackError(f"'number_forms': {prefix!r} {span!r} must say {{n}}, only that")
            if span == "default":
                continue
            low, _, high = str(span).partition("-")
            try:
                parsed.append(((float(low), float(high or low)), template))
            except ValueError:
                raise PackError(f"'number_forms': {span!r} is not a number or a range") from None
        if "default" not in rules:
            raise PackError(f"'number_forms': {prefix!r} has no 'default'")
        forms[prefix] = (*parsed, (None, rules["default"]))
    return forms


def _templates(data: Mapping[str, Any]) -> dict[str, Any]:
    value = data.get("templates")
    if not isinstance(value, Mapping):
        raise PackError("'templates' must be an object")
    templates: dict[str, Any] = {}

    def check(key: str, template: Any, allowed: frozenset[str]) -> str:
        if not isinstance(template, str) or not template.strip():
            raise PackError(f"template {key!r} must be a non-empty text")
        if extra := placeholders(template) - allowed:
            raise PackError(f"template {key!r} uses {sorted(extra)}: allowed {sorted(allowed)}")
        return template

    for key, allowed in TEMPLATES.items():
        template = value.get(key)
        if isinstance(template, Mapping):
            if set(template) != {"one", "other"}:
                raise PackError(f"template {key!r}: a plural has 'one' and 'other'")
            templates[key] = MappingProxyType(
                {form: check(key, template[form], allowed) for form in ("one", "other")}
            )
        else:
            templates[key] = check(key, template, allowed)
    for key, allowed in PAIRED_TEMPLATES.items():
        pair = value.get(key)
        if not (isinstance(pair, list) and len(pair) == 2):
            raise PackError(f"template {key!r} must have two texts: proposed and done")
        templates[key] = tuple(check(key, t, allowed) for t in pair)
    if unknown := set(value) - set(TEMPLATES) - set(PAIRED_TEMPLATES):
        raise PackError(f"unknown templates: {sorted(unknown)}")
    return templates


def _normalized(word: str, key: str) -> str:
    if word != " ".join(word.split()) or word != word.lower():
        raise PackError(f"{key!r}: {word!r} is not normalized (lowercase, single spaces)")
    return word
