"""Fake Claude: returns prepared responses and records the requests."""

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
        "domain": domain,
        "service": service,
        "entity_ids": entities,
        "parameters": [{"name": k, "value": v} for k, v in parameters.items()],
    }


def propose(*actions: dict[str, Any], assumptions: tuple[str, ...] = ()) -> SimpleNamespace:
    return tool_use("propose_plan", {"actions": list(actions), "assumptions": list(assumptions)})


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
    """Behaves like `AsyncAnthropic`, as far as the agent needs."""

    def __init__(self, *responses: SimpleNamespace | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> SimpleNamespace:
        # A copy of the list: the agent keeps adding messages after the call.
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        if not self.responses:
            raise AssertionError("FakeClaude: no response prepared for this request")
        next_response = self.responses.pop(0)
        if isinstance(next_response, Exception):
            raise next_response
        return next_response

    async def close(self) -> None:
        pass
