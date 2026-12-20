"""The dialog: from the user's sentence to the reply, through plan, policy and confirmations.

`Brain` is the entry point that both the terminal chat and, later, the
Home Assistant integration use. Confirmations ("yes" / "no") and requests
to undo the last command are recognized with fixed rules, without an LLM,
in the language of the house (see `languages`). Simple commands are
recognized, if there is one, by the fast lane (see `fast_lane`); everything
else goes to the agent. Wherever it comes from, a plan goes through the
same policy and the same confirmations.
"""

from __future__ import annotations

import difflib
import functools
import logging
import re
import time
import unicodedata
import uuid
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime

from bartimaeus.agent import Agent, AgentReply, Conversation
from bartimaeus.audit import AuditLog, turn_entry
from bartimaeus.execution import CHANGED, ExecutionReport, Executor, Status
from bartimaeus.fast_lane import FastLane, FastLaneResult
from bartimaeus.ha.catalog import Catalog
from bartimaeus.languages import Language
from bartimaeus.languages.base import upper_first
from bartimaeus.memory import HouseMemory
from bartimaeus.plan import Plan, describe_plan, validate_plan
from bartimaeus.policy import Decision, Outcome, PolicyConfig, evaluate
from bartimaeus.undo import Snapshot, restore_plan, take_snapshot

_LOGGER = logging.getLogger(__name__)

# Asks for a second factor (e.g. a notification on an adult's phone); True if approved.
SecondFactor = Callable[[Plan, str], Awaitable[bool]]

# What a turn's outcome is called in the audit log and in the evals.
OUTCOME_LABELS = {
    Outcome.EXECUTE: "executed",
    Outcome.CONFIRM: "confirm",
    Outcome.CONFIRM_SECOND_FACTOR: "confirm_second_factor",
    Outcome.DENY: "denied",
}

# What the agent is told when a plan was not its own (see `Brain._tell`).
_UNDO_NOTE = "the user asked to undo the last command."

# The assistant's name, as it may open a sentence ("Bartimeus, turn on…").
ASSISTANT_NAMES = ("bartimaeus", "bartimeus")
# How close a word must be to the name: speech recognition writes it in many
# ways (Bartimaus, Bartimeo, "Barti meus").
NAME_CLOSE = 0.75

# What the agent is told after a dry run. The user has already heard that it
# was only a test (`Language.dry_run`).
DRY_RUN_OUTCOME = (
    "Executed in dry-run mode: nothing really ran, so the states stay as they were. "
    "The user knows: do not point it out and do not offer to try again."
)


@dataclass
class PendingConfirmation:
    plan: Plan
    decision: Decision
    description: str
    expires_at: float
    # True if the plan undoes the last command.
    undo: bool = False
    # If the plan does not come from the agent: how to tell it the outcome (see `_tell`).
    note: str | None = None
    # True once the question was asked again after an answer not understood:
    # a second one goes to the agent.
    asked_again: bool = False
    # Names misheard in the request, (heard, meant): guessed by the fast lane,
    # already learned, or read so by the agent. A yes teaches them to the house
    # memory; a no makes it forget them, even those it had learned.
    corrections: tuple[tuple[str, str], ...] = ()
    # The last answer not understood ("c"): if a clear yes or no follows, the
    # house memory learns what it was.
    unclear: str = ""


@dataclass(frozen=True)
class LastExecution:
    """The last command that ran, with the state from before: it is needed to undo it."""

    plan: Plan
    snapshot: Snapshot
    at: float


@dataclass
class Session:
    """A conversation with one person, from one device."""

    role: str | None = None
    area: str | None = None
    conversation: Conversation = field(default_factory=Conversation)
    pending: PendingConfirmation | None = None
    last_execution: LastExecution | None = None
    # True while one of the agent's questions waits for the answer.
    question: bool = False
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


@dataclass
class Turn:
    """The result of a sentence: what to say, and what happened."""

    speech: str
    plan: Plan | None = None
    decision: Decision | None = None
    executed: bool = False
    # True if Bartimaeus asked a question and is waiting for the answer.
    awaiting_reply: bool = False
    agent: AgentReply | None = None
    # "command" (a sentence for the agent), "confirmation" (yes or no to a question), "undo".
    kind: str = "command"
    report: ExecutionReport | None = None
    # Outcome of the second factor, if it was asked for.
    second_factor: bool | None = None
    # What the fast lane decided, if there is one.
    fast_lane: FastLaneResult | None = None

    @property
    def outcome(self) -> str:
        """The outcome in one word: executed, partial, failed, confirm,
        confirm_second_factor, denied, cancelled, or reply (no plan)."""
        if self.executed:
            if self.report is None:
                return "executed"
            if not self.report.worked:
                return "failed"
            return "partial" if self.report.partial else "executed"
        if self.decision is None:
            return "reply"
        if self.awaiting_reply:
            # An undo asks for confirmation even when the policy would run it.
            if self.decision.outcome is Outcome.EXECUTE:
                return OUTCOME_LABELS[Outcome.CONFIRM]
            return OUTCOME_LABELS[self.decision.outcome]
        if self.decision.outcome is Outcome.DENY:
            return "denied"
        return "cancelled"


class Brain:
    def __init__(
        self,
        agent: Agent,
        catalog: Callable[[], Catalog],
        policy: PolicyConfig,
        executor: Executor,
        *,
        language: Language,
        second_factor: SecondFactor | None = None,
        confirm_timeout: float = 30.0,
        undo_window: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = datetime.now,
        audit: AuditLog | None = None,
        fast_lane: FastLane | None = None,
        speech_hints: str | None = None,
        memory: HouseMemory | None = None,
    ) -> None:
        self._agent = agent
        self._catalog = catalog
        self._policy = policy
        self._executor = executor
        self.language = language
        self._second_factor = second_factor
        self._confirm_timeout = confirm_timeout
        self._undo_window = undo_window
        self._clock = clock
        self._memory = memory
        self._wall_clock = wall_clock
        self._audit = audit
        self._fast_lane = fast_lane
        self._hints = hint_items(speech_hints)

    async def handle(self, session: Session, text: str) -> Turn:
        try:
            turn = await self._handle(session, text)
        except Exception as err:
            self._write_audit(session, text, None, error=f"{type(err).__name__}: {err}")
            raise
        self._write_audit(session, text, turn)
        return turn

    def use_policy(self, policy: PolicyConfig) -> None:
        """Decide with this policy from now on: the setup saved new roles or risks."""
        self._policy = policy

    def _write_audit(
        self, session: Session, text: str, turn: Turn | None, error: str | None = None
    ) -> None:
        if self._audit is None:
            return
        try:
            entry = turn_entry(
                session,
                text,
                turn,
                at=self._wall_clock().astimezone(),
                language=self.language.code,
                model=self._agent.model,
                error=error,
            )
            self._audit.write(entry)
        except Exception:
            _LOGGER.exception("Audit log line not written")

    async def _handle(self, session: Session, text: str) -> Turn:
        lang = self.language
        text = strip_name(text)
        # A question of the agent is answered by the next sentence, not later.
        asked, session.question = session.question, False
        if not _normalize(text):
            # The name alone: the request comes next. Whatever was waiting
            # for an answer (a confirmation, a question) keeps waiting.
            session.question = asked
            return Turn(lang.listening, awaiting_reply=True)
        pending = session.pending
        if pending is None and not asked and (reply := small_talk(text, lang)) is not None:
            # "Thanks", "ok": nothing to do, and no reason to wait for the agent.
            return Turn(reply)
        # Speech recognition repeating its own hints, on a cough or a noise: nobody
        # said that. A clear yes or no is never one, nor is the answer to a question.
        echo = not asked and parse_yes_no(text, lang) is None and is_hint_echo(text, self._hints)
        if pending is not None:
            session.pending = None
            answer = parse_yes_no(text, lang)
            learned = False
            if answer is None and (meant := self._learned_answer(text, pending)) is not None:
                answer, learned = parse_yes_no(meant, lang), True
            if self._clock() > pending.expires_at:
                self._tell(
                    session, "Cancelled: the user did not confirm in time.", note=pending.note
                )
                if answer is not None or is_doubt(text, lang):
                    # A late yes or no must not be interpreted by the agent.
                    return Turn(lang.expired, pending.plan, pending.decision, kind="confirmation")
            else:
                if answer is not None and pending.unclear and not learned:
                    self._learn_answer(pending.unclear, text)
                if answer is True:
                    self._learn(pending, confirmed=True)
                    return await self._confirmed(session, pending)
                if answer is False:
                    self._learn(pending, confirmed=False)
                    self._tell(session, "Cancelled by the user.", note=pending.note)
                    return Turn(lang.cancelled, pending.plan, pending.decision, kind="confirmation")
                doubt = is_doubt(text, lang)
                # A word or two that is neither yes nor no is most likely a yes or
                # a no misheard ("a zero" for "annulla", "Grazie." made up from a
                # murmur), not a new request: asked once more, it is not lost.
                # The same for an answer that says both yes and no and nothing else,
                # and for one that only repeats the speech hints.
                unclear = (
                    not doubt
                    and not pending.asked_again
                    and (_short(text, lang) or is_contradiction(text, lang) or echo)
                )
                if doubt or unclear:
                    # "Are you sure?" is not a yes: nothing runs, the plan stays
                    # on hold and the question is asked again, plainly.
                    pending.asked_again = pending.asked_again or unclear
                    if unclear:
                        pending.unclear = _normalize(text)
                    turn = Turn("", pending.plan, pending.decision, kind="confirmation")
                    self._ask(session, turn, pending)
                    turn.speech = " ".join(
                        (
                            lang.not_done_yet if doubt else lang.not_understood,
                            f"{pending.description}.",
                            *pending.decision.notices,
                            turn.speech,
                            lang.answer_yes_or_no,
                        )
                    )
                    return turn
                self._tell(
                    session,
                    "Cancelled: the answer to the confirmation was not understood."
                    if echo
                    else "Cancelled: instead of confirming, the user said something else "
                    "(see the message).",
                    note=pending.note,
                )

        if echo:
            # Nothing to do, and nothing for the agent to make sense of.
            return Turn(lang.not_understood)

        if is_undo_request(text, lang):
            return await self._undo(session)

        catalog = self._catalog()
        fast = None
        if self._fast_lane is not None:
            fast = await self._fast_lane.propose(text, catalog)
        if fast is not None and fast.plan is not None:
            plan = fast.plan
            turn = Turn("", plan, fast_lane=fast)
        else:
            reply = await self._agent.respond(
                session.conversation,
                text,
                catalog,
                area=session.area,
                now=self._wall_clock().astimezone(),
            )
            if reply.plan is None:
                speech = reply.text or ""
                # A question waits for the answer: by voice, the microphone reopens.
                # Anywhere in the reply, not only at the end: "Which light? I have…".
                session.question = "?" in speech
                return Turn(speech, agent=reply, fast_lane=fast, awaiting_reply=session.question)
            plan = reply.plan
            turn = Turn("", plan, agent=reply, fast_lane=fast)

        decision = self._evaluate(plan, catalog, session)
        description = describe_plan(plan, catalog, lang)
        turn.decision = decision
        note = None
        if turn.agent is None:
            # The agent did not see the sentence: it is told together with the outcome.
            note = f"the user said “{text}” and I understood it without you. Plan: {description}."

        if decision.outcome is Outcome.DENY:
            self._deny(session, turn, decision, note=note)
        elif decision.outcome is Outcome.CONFIRM_SECOND_FACTOR and self._second_factor is None:
            # A yes could not be enough: better not to ask for it.
            self._no_second_factor(session, turn, note=note)
        elif decision.outcome is Outcome.EXECUTE:
            await self._run(session, turn, catalog, note=note)
        else:
            pending = PendingConfirmation(
                plan,
                decision,
                description,
                0.0,
                note=note,
                corrections=(
                    (*fast.corrections, *fast.learned)
                    if fast is not None and fast.plan is plan
                    else _checked_heard_as(plan, text, catalog)
                ),
            )
            self._ask(session, turn, pending)
            turn.speech = " ".join(
                (*_guesses(plan), f"{description}.", *decision.notices, turn.speech)
            )
        return turn

    def _learn(self, pending: PendingConfirmation, *, confirmed: bool) -> None:
        """What the user's answer says about the names the fast lane guessed."""
        if self._memory is None:
            return
        # Nothing is learned from a plan that needs more than a plain yes.
        learn = confirmed and pending.decision.outcome is Outcome.CONFIRM
        for heard, meant in pending.corrections:
            if learn:
                self._memory.confirm("name", heard, meant)
            elif not confirmed:
                self._memory.deny("name", heard, meant)

    def _learned_answer(self, text: str, pending: PendingConfirmation) -> str | None:
        """What a word not understood meant, if this house's users taught it.

        Only for a plain confirmation: never where a second factor is needed.
        """
        if self._memory is None or pending.decision.outcome is not Outcome.CONFIRM:
            return None
        return self._memory.trusted("answer").get(_normalize(text))

    def _learn_answer(self, unclear: str, clear: str) -> None:
        """An answer not understood, then a clear one: maybe they were the same."""
        if self._memory is not None:
            self._memory.confirm("answer", unclear, _normalize(clear))

    def _ask(self, session: Session, turn: Turn, pending: PendingConfirmation) -> None:
        """Put the plan on hold for confirmation; the question to ask goes in `turn.speech`."""
        pending.expires_at = self._clock() + self._confirm_timeout
        session.pending = pending
        turn.speech = self.language.confirm
        if pending.decision.outcome is Outcome.CONFIRM_SECOND_FACTOR:
            turn.speech = self.language.confirm_second_factor
        turn.awaiting_reply = True

    async def _confirmed(self, session: Session, pending: PendingConfirmation) -> Turn:
        # Between the proposal and the "yes" the house may have changed: everything
        # is checked again, and the stricter of the two decisions applies.
        lang = self.language
        catalog = self._catalog()
        turn = Turn("", pending.plan, pending.decision, kind="confirmation")
        problems = validate_plan(pending.plan, catalog)
        if problems:
            self._tell(
                session,
                "Not executed: the house changed in the meantime (" + "; ".join(problems) + ").",
                note=pending.note,
            )
            turn.speech = lang.house_changed
            return turn
        decision = self._evaluate(pending.plan, catalog, session)
        turn.decision = decision
        if decision.outcome is Outcome.DENY:
            self._deny(session, turn, decision, note=pending.note)
            return turn
        if Outcome.CONFIRM_SECOND_FACTOR in (decision.outcome, pending.decision.outcome):
            if self._second_factor is None:
                self._no_second_factor(session, turn, note=pending.note)
                return turn
            turn.second_factor = await self._second_factor(pending.plan, pending.description)
            if not turn.second_factor:
                self._tell(session, "Not executed: second factor denied.", note=pending.note)
                turn.speech = lang.second_factor_denied
                return turn
        await self._run(session, turn, catalog, undo=pending.undo, note=pending.note)
        return turn

    async def _undo(self, session: Session) -> Turn:
        """Put back what the last command changed.

        The plan goes through the policy like any other: where a command would
        run without asking (a light, when green actions need no confirmation),
        so does its undo; the rest is proposed and waits for a yes.
        """
        lang = self.language
        turn = Turn("", kind="undo")
        last = session.last_execution
        if last is None:
            turn.speech = lang.nothing_to_undo
            return turn
        if self._clock() - last.at > self._undo_window:
            session.last_execution = None
            turn.speech = lang.undo_too_late
            return turn
        catalog = self._catalog()
        restore = restore_plan(last.snapshot, catalog)
        lost = lang.cannot_restore(list(restore.lost)) if restore.lost else ""
        if restore.changed_since:
            lost = " ".join(p for p in (lang.changed_since(list(restore.changed_since)), lost) if p)
        if restore.plan is None:
            session.last_execution = None
            turn.speech = lost or lang.already_restored
            return turn

        plan = restore.plan
        decision = self._evaluate(plan, catalog, session)
        turn.plan, turn.decision = plan, decision
        pending = PendingConfirmation(
            plan, decision, describe_plan(plan, catalog, lang), 0.0, undo=True, note=_UNDO_NOTE
        )
        if decision.outcome is Outcome.DENY:
            self._deny(session, turn, decision, note=pending.note)
            return turn
        if decision.outcome is Outcome.EXECUTE:
            # A command that ran without asking is undone the same way. Asking
            # here would put a spoken yes, the answer most easily misheard,
            # between the user and the correction of a command misheard.
            await self._run(session, turn, catalog, undo=True, note=pending.note)
            turn.speech = " ".join(part for part in (turn.speech, lost) if part)
            return turn
        self._ask(session, turn, pending)
        turn.speech = " ".join(
            part for part in (lang.undo_proposal(pending.description), lost, turn.speech) if part
        )
        return turn

    def _evaluate(self, plan: Plan, catalog: Catalog, session: Session) -> Decision:
        return evaluate(
            plan,
            catalog,
            self._policy,
            session.role,
            language=self.language,
            now=self._wall_clock().time(),
        )

    def _deny(
        self, session: Session, turn: Turn, decision: Decision, *, note: str | None = None
    ) -> None:
        self._tell(
            session, "Denied by the safety policy: " + "; ".join(decision.reasons), note=note
        )
        turn.speech = self.language.denied(decision.reasons[0])

    def _no_second_factor(self, session: Session, turn: Turn, *, note: str | None) -> None:
        self._tell(
            session,
            "Not executed: it needs the second factor, which is not available yet, "
            "so the user's confirmation cannot make it happen.",
            note=note,
        )
        turn.speech = self.language.no_second_factor

    def _tell(self, session: Session, outcome: str, *, note: str | None = None) -> None:
        """Tell the agent the outcome of its plan.

        With `note`, the plan was not its own (an undo, the fast lane): the
        outcome reaches it as a note with the next sentence, after `note`.
        """
        if note is not None:
            session.conversation.add_note(f"{note} {outcome}")
        else:
            session.conversation.record_outcome(outcome)

    async def _run(
        self,
        session: Session,
        turn: Turn,
        catalog: Catalog,
        *,
        undo: bool = False,
        note: str | None = None,
    ) -> None:
        assert turn.plan is not None
        plan = turn.plan
        # The latest state: the agent may have taken a few seconds since the proposal.
        snapshot = take_snapshot(plan, self._catalog())
        report = await self._executor.execute(plan)
        turn.report, turn.executed = report, True
        if report.sent is not None and report.sent < len(plan.actions):
            # Undo only concerns what went out: Bartimaeus did not touch the rest.
            sent = Plan(plan.actions[: report.sent])
            snapshot = snapshot.restricted_to(take_snapshot(sent, self._catalog()))
        # What changes from now on is someone else's doing: undo leaves it alone.
        snapshot = snapshot.observed(self._catalog())
        # An undo is not undone: "undo" said twice does not redo the command.
        session.last_execution = None if undo else LastExecution(plan, snapshot, self._clock())
        problems = report.problems(self.language)
        if report.dry_run:
            # The states do not move: without this the model, seeing the device
            # as before, offers the same command again.
            outcome = DRY_RUN_OUTCOME
        elif not report.worked:
            outcome = "Not executed: " + "; ".join(problems) + "."
        elif problems:
            outcome = "Partly executed: " + "; ".join(problems) + "."
        else:
            outcome = "Executed."
        # What was not observed is kept apart from what was: the agent must not
        # tell the user later that it worked.
        if unverified := report.names([Status.UNVERIFIED]):
            outcome += f" Sent, but the effect cannot be verified: {', '.join(unverified)}."
        if already := report.names([Status.ALREADY]):
            outcome += f" Already as requested, so nothing changed: {', '.join(already)}."
        self._tell(session, outcome, note=note)
        turn.speech = _speech_after(plan, catalog, report, self.language)


def _guesses(plan: Plan) -> list[str]:
    """What was guessed, to be said before the plan: a yes is worth something only
    if the user knows what was guessed ("the only light that is off", "«prendi»
    taken as turn on"), not just which device came out of it."""
    sentences = []
    for guess in plan.assumptions:
        sentence = upper_first(guess.strip())
        sentences.append(sentence if sentence.endswith((".", "!", "?")) else f"{sentence}.")
    return sentences


def _speech_after(plan: Plan, catalog: Catalog, report: ExecutionReport, lang: Language) -> str:
    """What to say after running: what went wrong first, then only what really changed.

    "Done" is said only of the devices seen changing; a command the state
    cannot confirm, or a device that was already as requested, is said as such.
    """
    parts = []
    problems = report.problems(lang)
    changed = [r.entity_id for r in report.results if r.status in CHANGED]
    if problems:
        parts.append(lang.problem(problems))
        if changed:
            parts.append(lang.rest_done(report.names(CHANGED)))
    elif changed:
        # A blind that is still closing is not closed yet: "I'm closing it", not "done".
        moving = [r.entity_id for r in report.results if r.status is Status.MOVING]
        if done := [e for e in changed if e not in moving]:
            parts.append(lang.done(describe_plan(_only(plan, done), catalog, lang, done=True)))
        if moving:
            underway = describe_plan(_only(plan, moving), catalog, lang)
            parts.append(f"{upper_first(underway)}.")
    if unverified := report.names([Status.UNVERIFIED]):
        parts.append(lang.unverified(unverified))
    if already := report.names([Status.ALREADY]):
        parts.append(lang.already(already))
    if not parts:
        parts.append(lang.done(describe_plan(plan, catalog, lang, done=True)))
    parts += [f"{upper_first(note)}." for note in report.notes(lang)]
    return " ".join(parts)


def _only(plan: Plan, entity_ids: Collection[str]) -> Plan:
    """The plan restricted to some entities (e.g. those that really changed)."""
    actions = []
    for action in plan.actions:
        kept = tuple(e for e in action.entity_ids if e in entity_ids)
        if kept:
            actions.append(replace(action, entity_ids=kept))
    return replace(plan, actions=tuple(actions))


def strip_name(text: str) -> str:
    """The sentence without the assistant's name at its start, if it is there.

    One or two short words may come before the name ("ok", "eh", the end of
    the word before the wake word), and it may be split in two ("Barti meus").
    """
    words = text.split()
    for start in range(min(3, len(words))):
        if start and len(_normalize(words[start - 1])) > 3:
            break
        for size in (1, 2):
            if start + size <= len(words) and _is_name("".join(words[start : start + size])):
                return " ".join(words[start + size :]).lstrip(" ,.;:!")
    return text


def _is_name(word: str) -> bool:
    word = _normalize(word).replace(" ", "")
    return any(
        abs(len(word) - len(name)) <= 2
        and difflib.SequenceMatcher(None, word, name).ratio() >= NAME_CLOSE
        for name in ASSISTANT_NAMES
    )


def small_talk(text: str, language: Language) -> str | None:
    """The reply to a sentence that only thanks or acknowledges, or None."""
    return language.small_talk.get(_heard(text, language))


def is_undo_request(text: str, language: Language) -> bool:
    """True if the sentence asks to undo the last command, and nothing else."""
    words = [w for w in _heard(text, language).split() if w not in language.fillers]
    return " ".join(words) in language.undo_phrases


def is_doubt(text: str, language: Language) -> bool:
    """True if the sentence doubts a confirmation or asks to hear it again ("are you sure?")."""
    words = [w for w in _heard(text, language).split() if w not in language.fillers]
    return bool(words) and " ".join(words) in language.doubt_phrases


def _short(text: str, language: Language) -> bool:
    """One or two words, as heard."""
    return len(_heard(text, language).split()) <= 2


def parse_yes_no(text: str, language: Language) -> bool | None:
    """True for a yes, False for a no, None for any other sentence.

    Cautious on purpose: "yes, but only in the kitchen" is not a yes, it is
    a new command. A question is neither: "sure?" doubts the plan, and
    consent must be unequivocal.
    """
    if "?" in text:
        return None
    padded = f" {_heard(text, language)} "
    for phrase, meaning in language.yes_no_phrases.items():
        padded = padded.replace(f" {phrase} ", f" {meaning} ")
    words = padded.split()
    if not words:
        return None
    yes, no, fillers = language.yes_words, language.no_words, language.fillers
    if all(w in yes or w in fillers for w in words) and any(w in yes for w in words):
        return True
    if all(w in no or w in fillers for w in words) and any(w in no for w in words):
        return False
    return None


def is_contradiction(text: str, language: Language) -> bool:
    """True if the sentence is made only of answer words and says both yes and no.

    "Yes, no, cancel, never": nobody answers so. It is what speech recognition
    writes on a cough, out of the words it was told to expect, and it asks for
    nothing. A phrase cut short ("never" for "never mind") counts as an answer
    word. "No, the one in the living room" is not one: it is a new request.
    """
    padded = f" {_heard(text, language)} "
    for phrase, meaning in language.yes_no_phrases.items():
        padded = padded.replace(f" {phrase} ", f" {meaning} ")
    words = padded.split()
    yes, no = language.yes_words, language.no_words
    pieces = {word for phrase in language.yes_no_phrases for word in phrase.split()}
    known = yes | no | language.fillers | pieces
    return (
        all(w in known for w in words)
        and any(w in yes for w in words)
        and any(w in no for w in words)
    )


def hint_items(hints: str | None) -> tuple[tuple[str, ...], ...]:
    """The speech hints one by one, each as its normalized words."""
    pieces = re.split(r"[,.;:!?\n]+", hints or "")
    return tuple(words for piece in pieces if (words := tuple(_normalize(piece).split())))


def is_hint_echo(text: str, hints: Sequence[tuple[str, ...]]) -> bool:
    """True if the sentence only repeats two or more of the speech hints, in their order.

    Whisper, given a list of words to expect, writes a piece of that list on a
    cough: "Yes, no, cancel, never." or "Kitchen, Living room, Garage.". The
    hints may be skipped but not shuffled, and the last one may be cut short.
    One hint alone is not an echo: "Yes." and "Kitchen." are said for real.
    """
    words = tuple(_normalize(text).split())

    @functools.cache
    def fits(at: int, after: int, found: int) -> bool:
        rest = words[at:]
        if not rest:
            return found >= 2
        for index in range(after, len(hints)):
            hint = hints[index]
            if found and len(rest) < len(hint) and hint[: len(rest)] == rest:
                return True
            if rest[: len(hint)] == hint and fits(at + len(hint), index + 1, min(found + 1, 2)):
                return True
        return False

    return bool(words) and fits(0, 0, 0)


def _checked_heard_as(plan: Plan, text: str, catalog: Catalog) -> tuple[tuple[str, str], ...]:
    """The agent's (heard, meant) that hold: heard in the sentence, meant in the
    house's names. Whatever else it wrote is not learned."""
    said = f" {_normalize(text)} "
    names = " | ".join(
        _normalize(name)
        for item in (*catalog.entities.values(), *catalog.areas.values(), *catalog.floors.values())
        for name in (item.name, *item.aliases)
    )
    names = f" {names} "
    checked = []
    for heard, meant in plan.heard_as:
        heard, meant = _normalize(heard), _normalize(meant)
        if heard and meant and heard != meant and f" {heard} " in said and f" {meant} " in names:
            checked.append((heard, meant))
    return tuple(checked)


def _heard(text: str, language: Language) -> str:
    """The sentence normalized, with the fixed words speech recognition gets wrong put right."""
    text = _normalize(text)
    for wrong, right in language.misheard.items():
        text = re.sub(rf"(?<!\S){re.escape(wrong)}(?!\S)", right, text)
    return text


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    letters = "".join(c if c.isalnum() else " " for c in decomposed if not unicodedata.combining(c))
    return " ".join(letters.split())
