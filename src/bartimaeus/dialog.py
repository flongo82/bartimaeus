"""Il dialogo: dalla frase dell'utente alla risposta, passando per piano, policy e conferme.

`Brain` è il punto d'ingresso che useranno sia la chat da terminale sia,
in futuro, l'integrazione con Home Assistant. Le conferme ("sì" / "no")
sono interpretate con regole fisse, senza LLM.
"""

from __future__ import annotations

import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from bartimaeus.agent import Agent, AgentReply, Conversation
from bartimaeus.ha.catalog import Catalog
from bartimaeus.plan import Plan, describe_plan, validate_plan
from bartimaeus.policy import Decision, Outcome, PolicyConfig, evaluate

# Chiede un secondo fattore (es. notifica al telefono di un adulto); True se approvato.
SecondFactor = Callable[[Plan, str], Awaitable[bool]]


class Executor(Protocol):
    dry_run: bool

    async def execute(self, plan: Plan) -> None: ...


@dataclass
class DryRunExecutor:
    """Non esegue nulla: registra i piani che sarebbero stati eseguiti."""

    dry_run: bool = True
    executed: list[Plan] = field(default_factory=list)

    async def execute(self, plan: Plan) -> None:
        self.executed.append(plan)


@dataclass
class PendingConfirmation:
    plan: Plan
    decision: Decision
    description: str
    expires_at: float


@dataclass
class Session:
    """Una conversazione con una persona, da un certo dispositivo."""

    role: str | None = None
    area: str | None = None
    conversation: Conversation = field(default_factory=Conversation)
    pending: PendingConfirmation | None = None


@dataclass
class Turn:
    """Il risultato di una frase: cosa dire, e cosa è successo."""

    speech: str
    plan: Plan | None = None
    decision: Decision | None = None
    executed: bool = False
    # True se Bartimaeus ha fatto una domanda e aspetta la risposta.
    awaiting_reply: bool = False
    agent: AgentReply | None = None


class Brain:
    def __init__(
        self,
        agent: Agent,
        catalog: Callable[[], Catalog],
        policy: PolicyConfig,
        executor: Executor,
        *,
        second_factor: SecondFactor | None = None,
        confirm_timeout: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = datetime.now,
    ) -> None:
        self._agent = agent
        self._catalog = catalog
        self._policy = policy
        self._executor = executor
        self._second_factor = second_factor
        self._confirm_timeout = confirm_timeout
        self._clock = clock
        self._wall_clock = wall_clock

    async def handle(self, session: Session, text: str) -> Turn:
        pending = session.pending
        if pending is not None:
            session.pending = None
            answer = parse_yes_no(text)
            if self._clock() > pending.expires_at:
                session.conversation.record_outcome(
                    "Annullato: l'utente non ha confermato in tempo."
                )
                if answer is not None:
                    # Un sì o un no fuori tempo non va interpretato dall'agente.
                    return Turn(
                        "La richiesta è scaduta, quindi non ho fatto niente. Se vuoi, ripetila.",
                        pending.plan,
                        pending.decision,
                    )
            else:
                if answer is True:
                    return await self._confirmed(session, pending)
                if answer is False:
                    session.conversation.record_outcome("Annullato dall'utente.")
                    return Turn("Va bene, non faccio niente.", pending.plan, pending.decision)
                session.conversation.record_outcome(
                    "Annullato: invece di confermare, l'utente ha detto altro (vedi messaggio)."
                )

        catalog = self._catalog()
        reply = await self._agent.respond(session.conversation, text, catalog, area=session.area)
        if reply.plan is None:
            return Turn(reply.text or "", agent=reply)

        plan = reply.plan
        decision = self._evaluate(plan, catalog, session)
        description = describe_plan(plan, catalog)
        turn = Turn("", plan, decision, agent=reply)

        if decision.outcome is Outcome.DENY:
            self._deny(session, turn, decision)
        elif decision.outcome is Outcome.EXECUTE:
            await self._run(session, plan)
            turn.speech = _done(plan, catalog)
            turn.executed = True
        else:
            session.pending = PendingConfirmation(
                plan, decision, description, self._clock() + self._confirm_timeout
            )
            question = "Confermi?"
            if decision.outcome is Outcome.CONFIRM_SECOND_FACTOR:
                question = (
                    "È un'azione delicata: dopo il tuo sì servirà anche il secondo fattore. "
                    "Confermi?"
                )
            turn.speech = f"{description}. {question}"
            turn.awaiting_reply = True
        return turn

    async def _confirmed(self, session: Session, pending: PendingConfirmation) -> Turn:
        # Dalla proposta al "sì" la casa può essere cambiata: si ricontrolla
        # tutto e vale la più severa tra le due decisioni.
        catalog = self._catalog()
        turn = Turn("", pending.plan, pending.decision)
        problems = validate_plan(pending.plan, catalog)
        if problems:
            session.conversation.record_outcome(
                "Non eseguito: nel frattempo la casa è cambiata (" + "; ".join(problems) + ")."
            )
            turn.speech = "Nel frattempo qualcosa è cambiato in casa, quindi non lo faccio."
            return turn
        decision = self._evaluate(pending.plan, catalog, session)
        turn.decision = decision
        if decision.outcome is Outcome.DENY:
            self._deny(session, turn, decision)
            return turn
        if Outcome.CONFIRM_SECOND_FACTOR in (decision.outcome, pending.decision.outcome):
            if self._second_factor is None:
                session.conversation.record_outcome(
                    "Non eseguito: secondo fattore non disponibile."
                )
                turn.speech = "Il secondo fattore non è ancora disponibile, quindi non lo faccio."
                return turn
            if not await self._second_factor(pending.plan, pending.description):
                session.conversation.record_outcome("Non eseguito: secondo fattore negato.")
                turn.speech = "Il secondo fattore non è stato confermato, quindi non lo faccio."
                return turn
        await self._run(session, pending.plan)
        turn.speech = _done(pending.plan, catalog)
        turn.executed = True
        return turn

    def _evaluate(self, plan: Plan, catalog: Catalog, session: Session) -> Decision:
        return evaluate(plan, catalog, self._policy, session.role, now=self._wall_clock().time())

    def _deny(self, session: Session, turn: Turn, decision: Decision) -> None:
        session.conversation.record_outcome(
            "Negato dalla policy di sicurezza: " + "; ".join(decision.reasons)
        )
        turn.speech = f"Non posso farlo: {decision.reasons[0]}."

    async def _run(self, session: Session, plan: Plan) -> None:
        await self._executor.execute(plan)
        session.conversation.record_outcome(
            "Eseguito in modalità prova (nessuna azione reale)."
            if self._executor.dry_run
            else "Eseguito."
        )


def _done(plan: Plan, catalog: Catalog) -> str:
    text = describe_plan(plan, catalog, done=True)
    return f"Fatto: {text[:1].lower()}{text[1:]}."


_YES = frozenset(
    "si certo confermo conferma vai ok okay procedi esatto sicuro fallo perfetto".split()
)
_NO = frozenset("no annulla stop niente negativo aspetta".split())
_PHRASES = {
    "va bene": "ok",
    "d accordo": "ok",
    "lascia stare": "no",
    "lascia perdere": "no",
    "non farlo": "no",
    "non lo fare": "no",
    "meglio di no": "no",
}
# Parole che possono accompagnare un sì o un no senza cambiarne il senso.
_FILLERS = frozenset("grazie pure dai per favore bartimeus bartimaeus allora beh".split())


def parse_yes_no(text: str) -> bool | None:
    """True per un sì, False per un no, None per qualsiasi altra frase.

    Prudente di proposito: "sì, ma solo in cucina" non è un sì, è un
    comando nuovo.
    """
    padded = f" {_normalize(text)} "
    for phrase, meaning in _PHRASES.items():
        padded = padded.replace(f" {phrase} ", f" {meaning} ")
    words = padded.split()
    if not words:
        return None
    if all(w in _YES or w in _FILLERS for w in words) and any(w in _YES for w in words):
        return True
    if all(w in _NO or w in _FILLERS for w in words) and any(w in _NO for w in words):
        return False
    return None


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    letters = "".join(c if c.isalnum() else " " for c in decomposed if not unicodedata.combining(c))
    return " ".join(letters.split())
