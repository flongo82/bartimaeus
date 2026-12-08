"""Home Assistant finto: parla il protocollo WebSocket con i dati di una casa di esempio."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import WSMsgType, web

TOKEN = "token-di-prova"


class CommandError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def entity_details(data: dict[str, Any], entity_id: str) -> dict[str, Any] | None:
    """Come `config/entity_registry/get_entries`: voce del registro più alias e device_class."""
    entry = next((e for e in data["entity_registry"] if e["entity_id"] == entity_id), None)
    if entry is None:
        return None
    return {
        **entry,
        # Come HA 2026: None sta per "il nome dell'entità".
        "aliases": [None],
        "capabilities": None,
        "device_class": None,
        "original_device_class": None,
        "original_icon": None,
        **data["entity_details"].get(entity_id, {}),
    }


class FakeHomeAssistant:
    def __init__(self, data: dict[str, Any], *, admin: bool = True) -> None:
        self.data = data
        self.admin = admin
        self.version = "2026.11.0"
        self.url = ""
        self.base_url = ""
        self.received: list[dict[str, Any]] = []
        self.subscriptions: dict[int, str] = {}
        # Comandi a cui non risponde mai, per provare i timeout.
        self.silent_commands: set[str] = set()
        # Servizi ("dominio.servizio") che rispondono con un errore.
        self.failing_services: set[str] = set()
        # Frase -> risultato del riconoscitore di Assist; le altre non le riconosce.
        self.recognitions: dict[str, Any] = {}
        # Chiamato a ogni call_service prima di rispondere, es. per mandare eventi.
        self.on_service: Callable[[dict[str, Any]], Awaitable[None]] | None = None
        self._sockets: list[web.WebSocketResponse] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/api/websocket", self._handle)
        return app

    def commands(self, command_type: str) -> list[dict[str, Any]]:
        return [m for m in self.received if m["type"] == command_type]

    async def send_event(self, event_type: str, data: dict[str, Any]) -> None:
        for sub_id, subscribed in list(self.subscriptions.items()):
            if subscribed not in (event_type, "*"):
                continue
            for ws in self._sockets:
                if not ws.closed:
                    await ws.send_json(
                        {
                            "id": sub_id,
                            "type": "event",
                            "event": {"event_type": event_type, "data": data, "origin": "LOCAL"},
                        }
                    )

    async def disconnect_all(self) -> None:
        for ws in self._sockets:
            await ws.close()

    async def _handle(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self._sockets.append(ws)
        await ws.send_json({"type": "auth_required", "ha_version": self.version})
        auth = await ws.receive_json()
        if auth.get("access_token") != TOKEN:
            await ws.send_json(
                {"type": "auth_invalid", "message": "Invalid access token or password"}
            )
            await ws.close()
            return ws
        await ws.send_json({"type": "auth_ok", "ha_version": self.version})
        async for message in ws:
            if message.type is WSMsgType.TEXT:
                await self._handle_command(ws, message.json())
        return ws

    async def _handle_command(self, ws: web.WebSocketResponse, message: dict[str, Any]) -> None:
        self.received.append(message)
        if message["type"] in self.silent_commands:
            return
        if message["type"] == "call_service" and self.on_service is not None:
            await self.on_service(message)
        try:
            result = self._result_for(message)
        except CommandError as err:
            await ws.send_json(
                {
                    "id": message["id"],
                    "type": "result",
                    "success": False,
                    "error": {"code": err.code, "message": err.message},
                }
            )
            return
        await ws.send_json(
            {"id": message["id"], "type": "result", "success": True, "result": result}
        )

    def _result_for(self, message: dict[str, Any]) -> Any:
        data = self.data
        match message["type"]:
            case "config/floor_registry/list":
                return data["floors"]
            case "config/area_registry/list":
                return data["areas"]
            case "config/device_registry/list":
                return data["devices"]
            case "config/entity_registry/list":
                return data["entity_registry"]
            case "config/entity_registry/get_entries":
                return {eid: entity_details(data, eid) for eid in message["entity_ids"]}
            case "get_states":
                return data["states"]
            case "get_services":
                return data["services"]
            case "homeassistant/expose_entity/list":
                if not self.admin:
                    raise CommandError("unauthorized", "Unauthorized")
                return {"exposed_entities": data["exposed"]}
            case "call_service":
                key = f"{message['domain']}.{message['service']}"
                if key in self.failing_services:
                    raise CommandError("home_assistant_error", f"{key} non riuscito")
                return {"context": {"id": "ctx"}, "response": None}
            case "conversation/agent/homeassistant/debug":
                return {"results": [self.recognitions.get(t) for t in message["sentences"]]}
            case "subscribe_events":
                self.subscriptions[message["id"]] = message.get("event_type", "*")
                return None
            case "unsubscribe_events":
                if self.subscriptions.pop(message["subscription"], None) is None:
                    raise CommandError("not_found", "Subscription not found.")
                return None
            case _:
                raise CommandError("unknown_command", "Unknown command.")
