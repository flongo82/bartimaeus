"""Fake Home Assistant: speaks the WebSocket protocol with the data of a sample house."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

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
        # What `bartimaeus setup` reads and changes.
        self.user: dict[str, Any] = {
            "id": "u-ada",
            "name": "Ada",
            "is_owner": True,
            "is_admin": True,
        }
        self.users: list[dict[str, Any]] = [
            {"id": "u-ada", "name": "Ada", "is_owner": True, "is_active": True,
             "system_generated": False, "group_ids": ["system-admin"]},
            {"id": "u-bruno", "name": "Bruno", "is_owner": False, "is_active": True,
             "system_generated": False, "group_ids": ["system-users"]},
            {"id": "u-content", "name": "Home Assistant Content", "is_owner": False,
             "is_active": True, "system_generated": True, "group_ids": ["system-read-only"]},
        ]  # fmt: skip
        self.persons: list[dict[str, Any]] = [
            {"id": "ada", "name": "Ada", "user_id": "u-ada"},
            {"id": "bruno", "name": "Bruno", "user_id": "u-bruno"},
            {"id": "cat", "name": "Cat", "user_id": None},
        ]
        self.config_dir = "/config"
        self.location = {"location_name": "Casa", "latitude": 38.2, "longitude": 15.5}
        # Integrations Home Assistant knows (installed), and their config entries.
        self.integrations: set[str] = {"wyoming"}
        self.config_entries: list[dict[str, Any]] = []
        self.flows: dict[str, str] = {}
        # Speech engines: "stt" and "tts" providers, and the voices of each TTS engine.
        self.engines: dict[str, list[dict[str, Any]]] = {"stt": [], "tts": []}
        self.voices: dict[str, list[dict[str, str]]] = {}
        self.preferred_pipeline: str | None = None
        # Hosts its config flows cannot connect to, as from a container with a
        # network of its own: 127.0.0.1 there is the container itself.
        self.unreachable: set[str] = set()
        # HACS's repositories ("full_name", "installed"); None: no HACS.
        self.hacs: list[dict[str, Any]] | None = None
        # HACS refuses the repositories added to it, saying why only in its notifications.
        self.hacs_refuses = False
        # HACS fails to download, with this reason.
        self.hacs_download_error: str | None = None
        # The integration's version, as `manifest/get` says it.
        self.integration_version = "0.2.0"
        self._sockets: list[web.WebSocketResponse] = []

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/api/websocket", self._handle)
        app.router.add_post("/auth/token", self._token)
        app.router.add_get("/auth/providers", self._providers)
        app.router.add_post("/api/config/config_entries/flow", self._flow_start)
        app.router.add_post("/api/config/config_entries/flow/{flow_id}", self._flow_step)
        app.router.add_delete("/api/config/config_entries/flow/{flow_id}", self._flow_delete)
        return app

    async def _providers(self, request: web.Request) -> web.Response:
        return web.json_response({"providers": [{"name": "Home Assistant Local", "id": None,
                                                 "type": "homeassistant"}]})  # fmt: skip

    def _authorized(self, request: web.Request) -> None:
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            raise web.HTTPUnauthorized()

    async def _flow_start(self, request: web.Request) -> web.Response:
        self._authorized(request)
        handler = (await request.json())["handler"]
        if handler not in self.integrations:
            return web.json_response({"message": "Invalid handler specified"}, status=400)
        flow_id = f"flow-{len(self.flows) + 1}"
        self.flows[flow_id] = handler
        return web.json_response(
            {
                "type": "form",
                "flow_id": flow_id,
                "handler": handler,
                "step_id": "user",
                "errors": {},
            }
        )

    async def _flow_step(self, request: web.Request) -> web.Response:
        self._authorized(request)
        flow_id = request.match_info["flow_id"]
        handler = self.flows.pop(flow_id, None)
        if handler is None:
            return web.json_response({"message": "Flow not found"}, status=404)
        data = await request.json()
        self.received.append({"type": "flow", "handler": handler, "data": data})
        host = data.get("host") or urlsplit(str(data.get("url", ""))).hostname
        if host in self.unreachable:
            # The form again, with the error: the flow stays open for another try.
            self.flows[flow_id] = handler
            return web.json_response(
                {"type": "form", "flow_id": flow_id, "errors": {"base": "cannot_connect"}}
            )
        if handler == "bartimaeus" and not str(data.get("url", "")).startswith("http"):
            return web.json_response(
                {"type": "form", "flow_id": "x", "errors": {"url": "invalid_url"}}
            )
        title = {
            "wyoming": {10300: "faster-whisper", 10200: "piper"}.get(data.get("port"), "Wyoming")
        }
        title = title.get(handler, handler.title())
        entry_id = f"entry-{len(self.config_entries) + 1}"
        self.config_entries.append(
            {"entry_id": entry_id, "domain": handler, "title": title, "state": "loaded"}
        )
        if handler == "bartimaeus":
            self.data["entity_registry"].append(
                {"entity_id": "conversation.bartimaeus", "platform": "bartimaeus",
                 "config_entry_id": entry_id}
            )  # fmt: skip
        return web.json_response(
            {"type": "create_entry", "title": title, "result": {"title": title}}
        )

    async def _flow_delete(self, request: web.Request) -> web.Response:
        self.flows.pop(request.match_info["flow_id"], None)
        return web.json_response({})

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
            case "config/entity_registry/get":
                if (details := entity_details(data, message["entity_id"])) is None:
                    raise CommandError("not_found", "Entity not found")
                return details
            case "config/entity_registry/update":
                if entity_details(data, message["entity_id"]) is None:
                    raise CommandError("not_found", "Entity not found")
                changes = {k: v for k, v in message.items() if k not in ("id", "type", "entity_id")}
                data["entity_details"].setdefault(message["entity_id"], {}).update(changes)
                return {"entity_entry": entity_details(data, message["entity_id"])}
            case "homeassistant/expose_entity":
                if not self.admin:
                    raise CommandError("unauthorized", "Unauthorized")
                for entity_id in message["entity_ids"]:
                    for assistant in message["assistants"]:
                        data["exposed"].setdefault(entity_id, {})[assistant] = message[
                            "should_expose"
                        ]
                return None
            case "get_config":
                return {
                    "language": data.get("language", "en"),
                    "version": self.version,
                    "components": data.get("components", []),
                    "config_dir": self.config_dir,
                    **self.location,
                }
            case "auth/current_user":
                return self.user
            case "config/auth/list":
                return self.users
            case "person/list":
                return {"storage": self.persons, "config": []}
            case "hacs/repositories/list":
                if self.hacs is None:
                    raise CommandError("unknown_command", "Unknown command.")
                return self.hacs
            case "hacs/repositories/add":
                if self.hacs is None:
                    raise CommandError("unknown_command", "Unknown command.")
                name = message["repository"].removeprefix("https://github.com/")
                if not self.hacs_refuses and message["category"] == "integration":
                    self.hacs.append(
                        {"id": str(1000 + len(self.hacs)), "full_name": name, "installed": False}
                    )
                return {}
            case "hacs/repository/download":
                if self.hacs is None:
                    raise CommandError("unknown_command", "Unknown command.")
                if self.hacs_download_error is not None:
                    raise CommandError("error", self.hacs_download_error)
                repository = next(r for r in self.hacs if r.get("id") == message["repository"])
                repository["installed"] = True
                repository["pending_upgrade"] = False
                return {}
            case "manifest/get":
                if message["integration"] not in self.integrations:
                    raise CommandError("not_found", "Integration not found")
                return {"domain": message["integration"], "version": self.integration_version}
            case "config_entries/get":
                return [e for e in self.config_entries if e["domain"] == message.get("domain")]
            case "config_entries/delete":
                self.config_entries = [
                    e for e in self.config_entries if e["entry_id"] != message["entry_id"]
                ]
                return {"require_restart": False}
            case "stt/engine/list" | "tts/engine/list":
                return {"providers": self.engines[message["type"].split("/")[0]]}
            case "tts/engine/voices":
                return {"voices": self.voices.get(message["engine_id"], [])}
            case "assist_pipeline/pipeline/create":
                fields = {k: v for k, v in message.items() if k not in ("id", "type")}
                pipeline = {**fields, "id": f"pipeline-{len(data.setdefault('pipelines', [])) + 1}"}
                data["pipelines"].append(pipeline)
                return pipeline
            case "assist_pipeline/pipeline/update":
                for pipeline in data.get("pipelines", []):
                    if pipeline["id"] == message["pipeline_id"]:
                        pipeline.update(
                            {
                                k: v
                                for k, v in message.items()
                                if k not in ("id", "type", "pipeline_id")
                            }
                        )
                        return pipeline
                raise CommandError("not_found", "Pipeline not found")
            case "assist_pipeline/pipeline/set_preferred":
                self.preferred_pipeline = message["pipeline_id"]
                return None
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
                return {
                    "pipelines": data.get("pipelines", []),
                    "preferred_pipeline": self.preferred_pipeline,
                }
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
