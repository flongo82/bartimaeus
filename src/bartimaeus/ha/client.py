"""Client for Home Assistant's WebSocket API.

Protocol: https://developers.home-assistant.io/docs/api/websocket
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from collections.abc import Callable
from typing import Any, Protocol

import aiohttp

_LOGGER = logging.getLogger(__name__)

EventCallback = Callable[[dict[str, Any]], None]


class TokenSource(Protocol):
    """Where the access token comes from: one fixed, or renewed from a sign-in."""

    async def access_token(self) -> str: ...


class HAError(Exception):
    """Error while talking to Home Assistant."""


class HAConnectionError(HAError):
    """Connection impossible, missing or dropped."""


class HAAuthError(HAError):
    """Home Assistant rejected the token."""


class HACommandError(HAError):
    """Home Assistant answered a command with an error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class HAClient:
    """Authenticated connection to Home Assistant.

    Each command gets an id; the answers (`result`) and the subscriptions'
    events (`event`) are dispatched by a single reader task.

    The token is a long-lived one, or a `TokenSource` that gives a fresh one at
    every connection (see `bartimaeus.ha.auth`).
    """

    def __init__(
        self, url: str, token: str | TokenSource, *, command_timeout: float = 30.0
    ) -> None:
        self._url = url
        self._token = token
        self._command_timeout = command_timeout
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader: asyncio.Task[None] | None = None
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._subscriptions: dict[int, EventCallback] = {}
        self.ha_version: str | None = None

    async def __aenter__(self) -> HAClient:
        await self.connect()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._ws.closed

    async def connect(self) -> None:
        # Before connecting: Home Assistant waits only a few seconds for the token.
        token = self._token if isinstance(self._token, str) else await self._token.access_token()
        self._session = aiohttp.ClientSession()
        try:
            # max_msg_size=0: in big houses the list of states exceeds the default 4 MB.
            self._ws = await self._session.ws_connect(self._url, max_msg_size=0, heartbeat=30)
            await self._authenticate(token)
        except Exception as err:
            await self.close()
            if isinstance(err, aiohttp.ClientError | TimeoutError):
                raise HAConnectionError(f"Cannot connect to {self._url}: {err}") from err
            raise
        self._reader = asyncio.create_task(self._read_loop())

    async def close(self) -> None:
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
        if self._reader is not None:
            await asyncio.gather(self._reader, return_exceptions=True)
        if self._session is not None:
            await self._session.close()
        self._ws = self._reader = self._session = None

    async def reconnect(self) -> None:
        """Connect again, after the connection closed or to replace it.

        The subscriptions belonged to the old connection: whoever needs them
        subscribes again.
        """
        await self.close()
        self._subscriptions.clear()
        await self.connect()

    async def wait_closed(self) -> None:
        """Wait for the connection to close (for example when HA restarts)."""
        if self._reader is not None:
            await asyncio.shield(self._reader)

    async def command(self, command_type: str, **payload: Any) -> Any:
        """Send a command and return the `result` field of the answer."""
        return await self._request(next(self._ids), command_type, payload)

    async def subscribe_events(self, event_type: str, callback: EventCallback) -> int:
        """Subscribe to an event type; return the subscription's id."""
        msg_id = next(self._ids)
        # Registered before sending, so no event arrives without a recipient.
        self._subscriptions[msg_id] = callback
        try:
            await self._request(msg_id, "subscribe_events", {"event_type": event_type})
        except BaseException:
            self._subscriptions.pop(msg_id, None)
            raise
        return msg_id

    async def unsubscribe(self, subscription_id: int) -> None:
        self._subscriptions.pop(subscription_id, None)
        if self.connected:
            await self.command("unsubscribe_events", subscription=subscription_id)

    async def _request(self, msg_id: int, command_type: str, payload: dict[str, Any]) -> Any:
        if self._ws is None or self._ws.closed:
            raise HAConnectionError("Not connected to Home Assistant")
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = future
        try:
            await self._ws.send_json({"id": msg_id, "type": command_type, **payload})
            return await asyncio.wait_for(future, self._command_timeout)
        except TimeoutError as err:
            raise HAError(f"No answer from Home Assistant to {command_type!r}") from err
        except (aiohttp.ClientError, ConnectionError) as err:
            # The connection closed while the command was being sent.
            raise HAConnectionError(f"Connection to Home Assistant lost: {err}") from err
        finally:
            self._pending.pop(msg_id, None)

    async def _authenticate(self, token: str) -> None:
        assert self._ws is not None
        message = await self._receive_json()
        if message.get("type") != "auth_required":
            raise HAError(f"Unexpected answer from Home Assistant: {message.get('type')!r}")
        await self._ws.send_json({"type": "auth", "access_token": token})
        message = await self._receive_json()
        if message.get("type") == "auth_invalid":
            raise HAAuthError(f"Token rejected: {message.get('message', 'invalid token')}")
        if message.get("type") != "auth_ok":
            raise HAError(f"Unexpected answer from Home Assistant: {message.get('type')!r}")
        self.ha_version = message.get("ha_version")

    async def _receive_json(self) -> dict[str, Any]:
        assert self._ws is not None
        message = await asyncio.wait_for(self._ws.receive(), self._command_timeout)
        if message.type is not aiohttp.WSMsgType.TEXT:
            raise HAConnectionError(
                f"Connection closed during authentication ({message.type.name})"
            )
        return json.loads(message.data)

    async def _read_loop(self) -> None:
        assert self._ws is not None
        try:
            async for message in self._ws:
                if message.type is not aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    payload = json.loads(message.data)
                except ValueError:
                    _LOGGER.warning("Invalid message from Home Assistant, ignored")
                    continue
                # HA can group several messages into a list.
                for item in payload if isinstance(payload, list) else [payload]:
                    self._dispatch(item)
        finally:
            error = HAConnectionError("Connection to Home Assistant closed")
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(error)
            self._pending.clear()

    def _dispatch(self, message: dict[str, Any]) -> None:
        msg_id = message.get("id")
        kind = message.get("type")
        if kind == "event":
            callback = self._subscriptions.get(msg_id)
            if callback is None:
                return
            try:
                callback(message["event"])
            except Exception:
                _LOGGER.exception("Error while handling a Home Assistant event")
        elif kind == "result":
            future = self._pending.get(msg_id)
            if future is None or future.done():
                return
            if message.get("success"):
                future.set_result(message.get("result"))
            else:
                error = message.get("error") or {}
                future.set_exception(
                    HACommandError(error.get("code", "unknown_error"), error.get("message", ""))
                )
