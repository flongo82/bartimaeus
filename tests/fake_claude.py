"""Claude finto: restituisce risposte preparate e registra le richieste."""

from __future__ import annotations

import itertools
from types import SimpleNamespace
from typing import Any

_ids = itertools.count(1)


def text(content: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=content)


def tool_use(name: str, arguments: dict[str, Any], tool_id: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        type="tool_use", id=tool_id or f"toolu_{next(_ids)}", name=name, input=arguments
    )


def action(domain: str, service: str, entities: list[str], **parameters: Any) -> dict[str, Any]:
    return {
        "dominio": domain,
        "servizio": service,
        "entita": entities,
        "parametri": [{"nome": k, "valore": v} for k, v in parameters.items()],
    }


def propose(*actions: dict[str, Any], assumptions: tuple[str, ...] = ()) -> SimpleNamespace:
    return tool_use("proponi_piano", {"azioni": list(actions), "assunzioni": list(assumptions)})


def response(*content: SimpleNamespace, stop_reason: str | None = None) -> SimpleNamespace:
    if stop_reason is None:
        stop_reason = "tool_use" if any(b.type == "tool_use" for b in content) else "end_turn"
    return SimpleNamespace(
        content=list(content),
        stop_reason=stop_reason,
        usage=SimpleNamespace(
            input_tokens=120,
            output_tokens=30,
            cache_read_input_tokens=4000,
            cache_creation_input_tokens=0,
        ),
    )


class FakeClaude:
    """Si comporta come `AsyncAnthropic` per quel che serve all'agente."""

    def __init__(self, *responses: SimpleNamespace | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> SimpleNamespace:
        # Copia della lista: l'agente continua ad aggiungere messaggi dopo la chiamata.
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        if not self.responses:
            raise AssertionError("FakeClaude: nessuna risposta preparata per questa richiesta")
        next_response = self.responses.pop(0)
        if isinstance(next_response, Exception):
            raise next_response
        return next_response

    async def close(self) -> None:
        pass
