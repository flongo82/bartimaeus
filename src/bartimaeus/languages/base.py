"""The language pack interface: everything Bartimaeus says, and the words it listens for.

Code, logs, the command line and the agent's instructions are in English.
What Bartimaeus says to the people in the house, and the fixed phrases it
recognizes without an LLM ("yes", "no", "undo"), come from a language pack:
a subclass of `Language`, one module per language.

A pack is mostly data (word lists, sentence templates) plus the few
functions where grammar gets in the way of a template: plurals, articles,
how numbers are said, how a list of names is joined.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from string import Formatter
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from bartimaeus.policy import Risk, Rule


class Language(ABC):
    """Base class of the language packs. Subclasses must define every attribute below."""

    # ISO 639-1 code, as Home Assistant uses it for Assist ("it", "en").
    code: ClassVar[str]
    # The language's English name, for the agent's instructions ("Italian").
    name: ClassVar[str]

    # --- Words recognized without an LLM -------------------------------------
    # All normalized: lowercase, no accents, punctuation turned into spaces
    # ("d'accordo" becomes "d accordo").

    # A reply made only of these words (and fillers) is a yes, or a no. A
    # question never is: "sure?" questions the plan, it does not confirm it.
    yes_words: ClassVar[frozenset[str]]
    no_words: ClassVar[frozenset[str]]
    # Multi-word phrases replaced before checking, in order: "va bene" -> "ok".
    # Each value must be a yes word, a no word or a filler.
    yes_no_phrases: ClassVar[Mapping[str, str]]
    # Words that can go with a yes or a no without changing it ("please").
    fillers: ClassVar[frozenset[str]]
    # Whole sentences (without fillers) that ask to undo the last command.
    undo_phrases: ClassVar[frozenset[str]]
    # Whole sentences (without fillers) that, in answer to a confirmation,
    # doubt it or ask to hear it again ("are you sure", "pardon"): nothing
    # runs, the plan stays on hold and the question is asked again. Without a
    # question mark, a yes word wins ("sure" in English).
    doubt_phrases: ClassVar[frozenset[str]]
    # How speech recognition writes some fixed words, normalized (lower case,
    # no accents or punctuation): replaced before looking for a yes, a no, an
    # undo or a doubt, and only there. Only what was really heard.
    misheard: ClassVar[Mapping[str, str]] = MappingProxyType({})
    # Whole sentences (normalized, like `misheard`) that only thank or
    # acknowledge, with their reply: when nothing waits for an answer, they
    # need no agent. After one of its questions, "ok" is an answer instead.
    small_talk: ClassVar[Mapping[str, str]]
    # Words that change what a command means (negations, conditions, times):
    # with any of them the sentence goes to the agent, not the fast lane.
    agent_words: ClassVar[frozenset[str]]
    # Words that can stand between the words of a device's name when it is said
    # in full: "lampada del comodino" for "Lampada comodino". Empty where a
    # language says the name as it is written.
    name_links: ClassVar[frozenset[str]] = frozenset()

    # --- Plan descriptions -------------------------------------------------------
    # Sentences that describe an action: the first proposes it, the second
    # says it is done. Keys are "domain.service" or just "service"; a key
    # with parameters ("service+param") wins over one without, and a domain
    # key wins over a bare service. {names} are the devices, the other
    # placeholders are the action's parameters (plus `number_forms`).
    # Parameters a sentence does not mention are listed after it: the user
    # confirms everything that will run, not only what the sentence can say.
    action_phrases: ClassVar[Mapping[str, tuple[str, str]]]
    # For some domains the name alone is not enough: "activate the scene Goodnight".
    # Domain -> (singular, plural).
    domain_nouns: ClassVar[Mapping[str, tuple[str, str]]]
    # Risk.label -> spoken name ("green" -> "verde").
    risk_names: ClassVar[Mapping[str, str]]

    # --- Catalog search ---------------------------------------------------------------
    # The words people use for each kind of entity, added to what a search can
    # match. Keys "domain" or "domain.device_class"; the more specific wins: a
    # garage door is not a blind, even though in HA both are `cover`.
    search_words: ClassVar[Mapping[str, str]]
    # Words a search ignores: articles, prepositions, "all" ("all the blinds"
    # searches "blinds").
    stopwords: ClassVar[frozenset[str]]

    # --- Fixed sentences ----------------------------------------------------------
    expired: ClassVar[str]  # a yes or no that came too late
    cancelled: ClassVar[str]  # the user said no
    confirm: ClassVar[str]  # the question after a plan's description
    confirm_second_factor: ClassVar[str]
    # Before the plan, when the answer to a confirmation was a doubt.
    not_done_yet: ClassVar[str]
    not_understood: ClassVar[str]  # before a confirmation asked again
    answer_yes_or_no: ClassVar[str]  # after the question asked again
    house_changed: ClassVar[str]  # the plan is no longer valid after the yes
    no_second_factor: ClassVar[str]
    second_factor_denied: ClassVar[str]
    nothing_to_undo: ClassVar[str]
    undo_too_late: ClassVar[str]
    already_restored: ClassVar[str]
    refusal: ClassVar[str]  # the model refused the request
    gave_up: ClassVar[str]  # the agent ran out of rounds or said nothing
    unavailable: ClassVar[str]  # an error: no reply can be given (Claude or HA unreachable)
    dry_run: ClassVar[str]  # after "done" when nothing really ran (`serve` without --execute)
    listening: ClassVar[str]  # the name alone: the request comes next

    # --- Vocabulary for `bartimaeus verify` ------------------------------------------
    # Head words of names that suggest access to the house or a sensitive
    # system, with what they suggest (in English, for the report): "a gate".
    access_words: ClassVar[Mapping[str, str]]
    # Words that suggest an appliance that heats.
    heat_words: ClassVar[frozenset[str]]
    # Words that come before the controlled thing in a name: "Relay gate", "Open gate".
    actuator_words: ClassVar[frozenset[str]]
    # Two words that make a single head word: ("porta", "finestra") -> "portafinestra".
    compound_heads: ClassVar[Mapping[tuple[str, str], str]]
    # Words that say what a device is but not which one ("light", "plug", "channel").
    generic_words: ClassVar[frozenset[str]]
    # Frequent device-name words of another language, which Assist in this
    # language would not understand; empty if there is none worth checking.
    foreign_words: ClassVar[frozenset[str]]
    foreign_language: ClassVar[str]  # its English name, e.g. "English"
    alias_example: ClassVar[str]  # a good spoken name, e.g. "kitchen ceiling light"

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if missing := [name for name in Language.__annotations__ if not hasattr(cls, name)]:
            raise TypeError(f"language {cls.__name__} does not define: {', '.join(missing)}")

    def __repr__(self) -> str:
        return f"<Language {self.code}>"

    # --- Grammar: every pack implements these ----------------------------------

    @abstractmethod
    def join_names(self, names: Sequence[str], *, every: bool = False) -> str:
        """'A', 'A and B', 'A, B and C'; past four names 'A, B, C and N more',
        unless `every` (a confirmation names everything it will touch)."""
        raise NotImplementedError

    @abstractmethod
    def spoken(self, value: Any) -> Any:
        """A value as it is said: 21.0 becomes 21, a decimal gets the right separator."""
        raise NotImplementedError

    def number_forms(self, name: str, value: float) -> dict[str, str]:
        """Extra placeholders for a numeric parameter (e.g. Italian "all'80")."""
        return {}

    @abstractmethod
    def say_parameter(self, name: str, value: Any) -> str:
        """A parameter that the sentence does not mention, said after it."""
        raise NotImplementedError

    @abstractmethod
    def generic_action(
        self, domain: str, service: str, targets: str, data: Mapping[str, Any], *, done: bool
    ) -> str:
        """An action without a sentence of its own: "I'll run domain.service on ..."."""
        raise NotImplementedError

    # Dialog.
    @abstractmethod
    def denied(self, reason: str) -> str:
        raise NotImplementedError

    @abstractmethod
    def done(self, description: str) -> str:
        """After running a plan: "Done: I turned on ..."."""
        raise NotImplementedError

    @abstractmethod
    def problem(self, problems: Sequence[str]) -> str:
        raise NotImplementedError

    @abstractmethod
    def rest_done(self, names: Sequence[str]) -> str:
        """After a problem: what worked anyway."""
        raise NotImplementedError

    @abstractmethod
    def undo_proposal(self, description: str) -> str:
        raise NotImplementedError

    @abstractmethod
    def cannot_restore(self, names: Sequence[str]) -> str:
        raise NotImplementedError

    # Execution report: one clause each, joined by the dialog.
    @abstractmethod
    def failed(self, names: Sequence[str]) -> str:
        """Home Assistant refused the command."""
        raise NotImplementedError

    @abstractmethod
    def uncertain(self, names: Sequence[str]) -> str:
        """Home Assistant did not answer: the command may have arrived."""
        raise NotImplementedError

    @abstractmethod
    def no_response(self, names: Sequence[str]) -> str:
        """The command was accepted but the devices did not react."""
        raise NotImplementedError

    @abstractmethod
    def skipped(self, names: Sequence[str]) -> str:
        """Not attempted after an earlier action failed."""
        raise NotImplementedError

    @abstractmethod
    def still_moving(self, names: Sequence[str]) -> str:
        """A lock, door or gate that has not finished moving yet."""
        raise NotImplementedError

    @abstractmethod
    def changed_since(self, names: Sequence[str]) -> str:
        """A sentence: undo leaves them alone, someone else changed them after the command."""
        raise NotImplementedError

    @abstractmethod
    def unverified(self, names: Sequence[str]) -> str:
        """A sentence: the command went out, but its effect cannot be seen."""
        raise NotImplementedError

    @abstractmethod
    def already(self, names: Sequence[str]) -> str:
        """A sentence: they were already as requested, so nothing changed."""
        raise NotImplementedError

    # Policy reasons.
    @abstractmethod
    def rule(self, rule: Rule) -> str:
        """Why a device has its risk level."""
        raise NotImplementedError

    @abstractmethod
    def quiet_hours(self, domain: str) -> str:
        raise NotImplementedError

    @abstractmethod
    def many_devices(self, count: int) -> str:
        raise NotImplementedError

    @abstractmethod
    def assumptions(self, items: Sequence[str]) -> str:
        raise NotImplementedError

    @abstractmethod
    def misheard_as(self, corrections: Sequence[tuple[str, str]]) -> str:
        """The fast lane's guess on misheard words, as an assumption of the plan."""
        raise NotImplementedError

    @abstractmethod
    def too_many(self, count: int, maximum: int) -> str:
        raise NotImplementedError

    @abstractmethod
    def role_denied_domains(self, role: str, domains: Sequence[str]) -> str:
        raise NotImplementedError

    @abstractmethod
    def role_max_risk(self, role: str, risk: Risk) -> str:
        raise NotImplementedError

    @abstractmethod
    def no_guessing(self, names: Sequence[str]) -> str:
        """Red actions are not done on an assumption."""
        raise NotImplementedError

    @abstractmethod
    def out_of_range(self, name: str, value: Any, low: float, high: float) -> str:
        raise NotImplementedError

    # Said with the question to confirm (`Decision.notices`): whole sentences.
    quiet_hours_notice: ClassVar[str]

    @abstractmethod
    def out_of_range_notice(self, value: Any, low: float, high: float) -> str:
        raise NotImplementedError

    # --- Shared logic -------------------------------------------------------------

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


def upper_first(text: str) -> str:
    return text[:1].upper() + text[1:]


def lower_first(text: str) -> str:
    return text[:1].lower() + text[1:]


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)
