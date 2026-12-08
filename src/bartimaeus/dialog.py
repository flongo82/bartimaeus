"""Il dialogo: dalla frase dell'utente alla risposta, passando per piano, policy e conferme.

`Brain` è il punto d'ingresso che useranno sia la chat da terminale sia,
in futuro, l'integrazione con Home Assistant. Le conferme ("sì" / "no") e
la richiesta di annullare l'ultimo comando sono interpretate con regole
fisse, senza LLM. I comandi semplici li riconosce, se c'è, la corsia veloce
(vedi `fast_lane`); tutto il resto va all'agente. Da qualunque parte arrivi,
un piano passa per la stessa policy e le stesse conferme.
"""

from __future__ import annotations

import logging
import time
import unicodedata
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime

from bartimaeus.agent import Agent, AgentReply, Conversation
from bartimaeus.audit import AuditLog, turn_entry
from bartimaeus.execution import WORKED, ExecutionReport, Executor
from bartimaeus.fast_lane import FastLane, FastLaneResult
from bartimaeus.ha.catalog import Catalog
from bartimaeus.plan import Plan, describe_plan, join_names, validate_plan
from bartimaeus.policy import Decision, Outcome, PolicyConfig, evaluate
from bartimaeus.undo import Snapshot, restore_plan, take_snapshot

_LOGGER = logging.getLogger(__name__)

# Chiede un secondo fattore (es. notifica al telefono di un adulto); True se approvato.
SecondFactor = Callable[[Plan, str], Awaitable[bool]]

# Come si chiama l'esito di un turno nel registro e nell'insieme di prove.
OUTCOME_LABELS = {
    Outcome.EXECUTE: "eseguito",
    Outcome.CONFIRM: "conferma",
    Outcome.CONFIRM_SECOND_FACTOR: "conferma_secondo_fattore",
    Outcome.DENY: "nega",
}


@dataclass
class PendingConfirmation:
    plan: Plan
    decision: Decision
    description: str
    expires_at: float
    # True se il piano annulla l'ultimo comando.
    undo: bool = False
    # Se il piano non viene dall'agente: come presentargli l'esito (vedi `_tell`).
    note: str | None = None


@dataclass(frozen=True)
class LastExecution:
    """L'ultimo comando eseguito, con lo stato di prima: serve per annullarlo."""

    plan: Plan
    snapshot: Snapshot
    at: float


@dataclass
class Session:
    """Una conversazione con una persona, da un certo dispositivo."""

    role: str | None = None
    area: str | None = None
    conversation: Conversation = field(default_factory=Conversation)
    pending: PendingConfirmation | None = None
    last_execution: LastExecution | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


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
    # "comando" (frase per l'agente), "conferma" (sì o no a una domanda), "annulla".
    kind: str = "comando"
    report: ExecutionReport | None = None
    # Esito del secondo fattore, se è stato chiesto.
    second_factor: bool | None = None
    # Cosa ha deciso la corsia veloce, se c'è.
    fast_lane: FastLaneResult | None = None

    @property
    def outcome(self) -> str:
        """Esito in una parola: eseguito, fallito, conferma, conferma_secondo_fattore,
        nega, annullato, oppure risposta (nessun piano)."""
        if self.executed:
            return "eseguito" if self.report is None or self.report.worked else "fallito"
        if self.decision is None:
            return "risposta"
        if self.awaiting_reply:
            # Un annulla chiede conferma anche quando la policy direbbe di eseguire.
            if self.decision.outcome is Outcome.EXECUTE:
                return OUTCOME_LABELS[Outcome.CONFIRM]
            return OUTCOME_LABELS[self.decision.outcome]
        if self.decision.outcome is Outcome.DENY:
            return "nega"
        return "annullato"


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
        undo_window: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = datetime.now,
        audit: AuditLog | None = None,
        fast_lane: FastLane | None = None,
    ) -> None:
        self._agent = agent
        self._catalog = catalog
        self._policy = policy
        self._executor = executor
        self._second_factor = second_factor
        self._confirm_timeout = confirm_timeout
        self._undo_window = undo_window
        self._clock = clock
        self._wall_clock = wall_clock
        self._audit = audit
        self._fast_lane = fast_lane

    async def handle(self, session: Session, text: str) -> Turn:
        try:
            turn = await self._handle(session, text)
        except Exception as err:
            self._write_audit(session, text, None, error=f"{type(err).__name__}: {err}")
            raise
        self._write_audit(session, text, turn)
        return turn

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
                model=self._agent.model,
                error=error,
            )
            self._audit.write(entry)
        except Exception:
            _LOGGER.exception("Riga del registro non scritta")

    async def _handle(self, session: Session, text: str) -> Turn:
        pending = session.pending
        if pending is not None:
            session.pending = None
            answer = parse_yes_no(text)
            if self._clock() > pending.expires_at:
                self._tell(
                    session, "Annullato: l'utente non ha confermato in tempo.", note=pending.note
                )
                if answer is not None:
                    # Un sì o un no fuori tempo non va interpretato dall'agente.
                    return Turn(
                        "La richiesta è scaduta, quindi non ho fatto niente. Se vuoi, ripetila.",
                        pending.plan,
                        pending.decision,
                        kind="conferma",
                    )
            else:
                if answer is True:
                    return await self._confirmed(session, pending)
                if answer is False:
                    self._tell(session, "Annullato dall'utente.", note=pending.note)
                    return Turn(
                        "Va bene, non faccio niente.",
                        pending.plan,
                        pending.decision,
                        kind="conferma",
                    )
                self._tell(
                    session,
                    "Annullato: invece di confermare, l'utente ha detto altro (vedi messaggio).",
                    note=pending.note,
                )

        if is_undo_request(text):
            return self._undo(session)

        catalog = self._catalog()
        fast = None
        if self._fast_lane is not None:
            fast = await self._fast_lane.propose(text, catalog)
        if fast is not None and fast.plan is not None:
            plan = fast.plan
            turn = Turn("", plan, fast_lane=fast)
        else:
            reply = await self._agent.respond(
                session.conversation, text, catalog, area=session.area
            )
            if reply.plan is None:
                return Turn(reply.text or "", agent=reply, fast_lane=fast)
            plan = reply.plan
            turn = Turn("", plan, agent=reply, fast_lane=fast)

        decision = self._evaluate(plan, catalog, session)
        description = describe_plan(plan, catalog)
        turn.decision = decision
        note = None
        if turn.agent is None:
            # L'agente non ha visto la frase: gli si racconta insieme all'esito.
            note = (
                f"l'utente ha detto «{text}» e l'ho capito senza di te: "
                f"{description[:1].lower()}{description[1:]}."
            )

        if decision.outcome is Outcome.DENY:
            self._deny(session, turn, decision, note=note)
        elif decision.outcome is Outcome.EXECUTE:
            await self._run(session, turn, catalog, note=note)
        else:
            pending = PendingConfirmation(plan, decision, description, 0.0, note=note)
            self._ask(session, turn, pending)
            turn.speech = f"{description}. {turn.speech}"
        return turn

    def _ask(self, session: Session, turn: Turn, pending: PendingConfirmation) -> None:
        """Mette il piano in attesa di conferma; in `turn.speech` la domanda da fare."""
        pending.expires_at = self._clock() + self._confirm_timeout
        session.pending = pending
        turn.speech = "Confermi?"
        if pending.decision.outcome is Outcome.CONFIRM_SECOND_FACTOR:
            turn.speech = (
                "È un'azione delicata: dopo il tuo sì servirà anche il secondo fattore. Confermi?"
            )
        turn.awaiting_reply = True

    async def _confirmed(self, session: Session, pending: PendingConfirmation) -> Turn:
        # Dalla proposta al "sì" la casa può essere cambiata: si ricontrolla
        # tutto e vale la più severa tra le due decisioni.
        catalog = self._catalog()
        turn = Turn("", pending.plan, pending.decision, kind="conferma")
        problems = validate_plan(pending.plan, catalog)
        if problems:
            self._tell(
                session,
                "Non eseguito: nel frattempo la casa è cambiata (" + "; ".join(problems) + ").",
                note=pending.note,
            )
            turn.speech = "Nel frattempo qualcosa è cambiato in casa, quindi non lo faccio."
            return turn
        decision = self._evaluate(pending.plan, catalog, session)
        turn.decision = decision
        if decision.outcome is Outcome.DENY:
            self._deny(session, turn, decision, note=pending.note)
            return turn
        if Outcome.CONFIRM_SECOND_FACTOR in (decision.outcome, pending.decision.outcome):
            if self._second_factor is None:
                self._tell(
                    session, "Non eseguito: secondo fattore non disponibile.", note=pending.note
                )
                turn.speech = "Il secondo fattore non è ancora disponibile, quindi non lo faccio."
                return turn
            turn.second_factor = await self._second_factor(pending.plan, pending.description)
            if not turn.second_factor:
                self._tell(session, "Non eseguito: secondo fattore negato.", note=pending.note)
                turn.speech = "Il secondo fattore non è stato confermato, quindi non lo faccio."
                return turn
        await self._run(session, turn, catalog, undo=pending.undo, note=pending.note)
        return turn

    def _undo(self, session: Session) -> Turn:
        """Propone il piano che rimette com'era ciò che l'ultimo comando ha cambiato.

        Chiede sempre conferma, anche se la policy lo lascerebbe eseguire.
        """
        turn = Turn("", kind="annulla")
        last = session.last_execution
        if last is None:
            turn.speech = "Non ho niente da annullare."
            return turn
        if self._clock() - last.at > self._undo_window:
            session.last_execution = None
            turn.speech = (
                "È passato troppo tempo dall'ultimo comando, quindi non lo annullo. "
                "Dimmi tu cosa vuoi fare."
            )
            return turn
        catalog = self._catalog()
        restore = restore_plan(last.snapshot, catalog)
        lost = (
            f"Non posso rimettere com'era {join_names(list(restore.lost))}." if restore.lost else ""
        )
        if restore.plan is None:
            session.last_execution = None
            turn.speech = lost or "È già tutto com'era prima."
            return turn

        plan = restore.plan
        decision = self._evaluate(plan, catalog, session)
        turn.plan, turn.decision = plan, decision
        pending = PendingConfirmation(
            plan, decision, describe_plan(plan, catalog), 0.0, undo=True, note=_UNDO_NOTE
        )
        if decision.outcome is Outcome.DENY:
            self._deny(session, turn, decision, note=pending.note)
            return turn
        # Si chiede conferma anche se la policy direbbe di eseguire: `_ask` lo fa
        # sempre, e nel registro resta la decisione vera della policy.
        self._ask(session, turn, pending)
        description = pending.description
        turn.speech = " ".join(
            part
            for part in (
                f"Per annullare l'ultimo comando: {description[:1].lower()}{description[1:]}.",
                lost,
                turn.speech,
            )
            if part
        )
        return turn

    def _evaluate(self, plan: Plan, catalog: Catalog, session: Session) -> Decision:
        return evaluate(plan, catalog, self._policy, session.role, now=self._wall_clock().time())

    def _deny(
        self, session: Session, turn: Turn, decision: Decision, *, note: str | None = None
    ) -> None:
        self._tell(
            session, "Negato dalla policy di sicurezza: " + "; ".join(decision.reasons), note=note
        )
        turn.speech = f"Non posso farlo: {decision.reasons[0]}."

    def _tell(self, session: Session, outcome: str, *, note: str | None = None) -> None:
        """Riferisce all'agente l'esito del suo piano.

        Con `note`, il piano non era suo (un annulla, la corsia veloce): l'esito
        gli arriva come nota alla frase dopo, preceduto da `note`.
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
        # Lo stato più recente: dalla proposta l'agente può averci messo qualche secondo.
        snapshot = take_snapshot(plan, self._catalog())
        report = await self._executor.execute(plan)
        turn.report, turn.executed = report, True
        if report.sent is not None and report.sent < len(plan.actions):
            # Annullare riguarda solo ciò che è partito: il resto non l'ha toccato Bartimaeus.
            sent = Plan(plan.actions[: report.sent])
            snapshot = snapshot.restricted_to(take_snapshot(sent, self._catalog()))
        # Un annulla non si annulla: "annulla" detto due volte non rifà il comando.
        session.last_execution = None if undo else LastExecution(plan, snapshot, self._clock())
        problems = report.problems()
        if report.dry_run:
            outcome = "Eseguito in modalità prova (nessuna azione reale)."
        elif not report.worked:
            outcome = "Non eseguito: " + "; ".join(problems) + "."
        elif problems:
            outcome = "Eseguito in parte: " + "; ".join(problems) + "."
        else:
            outcome = "Eseguito."
        self._tell(session, outcome, note=note)
        turn.speech = _speech_after(plan, catalog, report)


def _speech_after(plan: Plan, catalog: Catalog, report: ExecutionReport) -> str:
    problems = report.problems()
    notes = "".join(f" {_sentence(note)}" for note in report.notes())
    if not problems:
        text = describe_plan(plan, catalog, done=True)
        return f"Fatto: {text[:1].lower()}{text[1:]}.{notes}"
    speech = f"C'è un problema: {'; '.join(problems)}."
    if worked := report.names(WORKED):
        speech += f" Il resto l'ho fatto: {join_names(worked)}."
    return speech + notes


def _sentence(text: str) -> str:
    return f"{text[:1].upper()}{text[1:]}."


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


_UNDO_NOTE = "l'utente ha chiesto di annullare l'ultimo comando."

# Frasi (normalizzate, senza le parole di riempimento) che chiedono di annullare
# l'ultimo comando eseguito.
_UNDO = frozenset(
    {
        "annulla",
        "annulla l ultima azione",
        "annulla l ultimo comando",
        "annulla quello che hai fatto",
        "annulla l ultima cosa",
        "torna indietro",
        "rimetti come prima",
        "rimetti com era",
        "rimetti tutto come prima",
        "rimetti tutto com era",
        "ripristina",
        "ripristina com era",
    }
)


def is_undo_request(text: str) -> bool:
    """True se la frase chiede di annullare l'ultimo comando, e nient'altro."""
    words = [w for w in _normalize(text).split() if w not in _FILLERS]
    return " ".join(words) in _UNDO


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
