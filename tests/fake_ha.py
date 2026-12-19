"""Fake Home Assistant: speaks the WebSocket protocol with the data of a sample house."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import WSMsgType, web

TOKEN = "test-token"


class CommandError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def entity_details(data: dict[str, Any], entity_id: str) -> dict[str, Any] | None:
    """Like `config/entity_registry/get_entries`: registry entry plus aliases and device_class."""
    entry = next((e for e in data["entity_registry"] if e["entity_id"] == entity_id), None)
    if entry is None:
        return None
    return {
        **entry,
        # Like HA 2026: None stands for "the entity's name".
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
        # Commands it never answers, to test timeouts.
        self.silent_commands: set[str] = set()
        # Services ("domain.service") that answer with an error.
        self.failing_services: set[str] = set()
        # Sentence -> result of Assist's recognizer; it does not recognize the others.
        self.recognitions: dict[str, Any] = {}
        # Called at every call_service before answering, e.g. to send events.
        self.on_service: Callable[[dict[str, Any]], Awaitable[None]] | None = None
        # True: connections are refused, as while Home Assistant restarts.
        self.refuse = False
        # Sign-in ("Sign in with Home Assistant"): code -> client ID, and
        # refresh token -> client ID. Every access token they give is TOKEN.
        self.auth_codes: dict[str, str] = {}
        self.refresh_tokens: dict[str, str] = {}
        self.token_requests: list[dict[str, str]] = []
        self._sockets: list[web.WebSocketResponse] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/api/websocket", self._handle)
        app.router.add_post("/auth/token", self._token)
        return app

    async def _token(self, request: web.Request) -> web.Response:
        """Like Home Assistant's /auth/token: codes and refresh tokens for access tokens."""
        form = {k: str(v) for k, v in (await request.post()).items()}
        self.token_requests.append(form)
        client_id = form.get("client_id", "")
        match form.get("grant_type"):
            case "authorization_code":
                if self.auth_codes.pop(form.get("code", ""), None) != client_id:
                    return web.json_response(
                        {"error": "invalid_request", "error_description": "Invalid code"},
                        status=400,
                    )
                refresh = f"refresh-{len(self.refresh_tokens) + 1}"
                self.refresh_tokens[refresh] = client_id
                return web.json_response(
                    {
                        "access_token": TOKEN,
                        "token_type": "Bearer",
                        "refresh_token": refresh,
                        "expires_in": 1800,
                    }
                )
            case "refresh_token":
                if self.refresh_tokens.get(form.get("refresh_token", "")) != client_id:
                    return web.json_response({"error": "invalid_grant"}, status=400)
                return web.json_response(
                    {"access_token": TOKEN, "token_type": "Bearer", "expires_in": 1800}
                )
        return web.json_response({"error": "unsupported_grant_type"}, status=400)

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
        if self.refuse:
            raise web.HTTPServiceUnavailable()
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
            case "get_config":
                return {
                    "language": data.get("language", "en"),
                    "version": self.version,
                    "components": data.get("components", []),
                }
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
                    raise CommandError("home_assistant_error", f"{key} failed")
                return {"context": {"id": "ctx"}, "response": None}
            case "assist_pipeline/pipeline/list":
                return {"pipelines": data.get("pipelines", []), "preferred_pipeline": None}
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
