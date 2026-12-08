"""Client per l'API WebSocket di Home Assistant.

Protocollo: https://developers.home-assistant.io/docs/api/websocket
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from collections.abc import Callable
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

EventCallback = Callable[[dict[str, Any]], None]


class HAError(Exception):
    """Errore nella comunicazione con Home Assistant."""


class HAConnectionError(HAError):
    """Connessione impossibile, assente o caduta."""


class HAAuthError(HAError):
    """Home Assistant ha rifiutato il token."""


class HACommandError(HAError):
    """Home Assistant ha risposto con un errore a un comando."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class HAClient:
    """Connessione autenticata a Home Assistant.

    Ogni comando riceve un id; le risposte (`result`) e gli eventi delle
    sottoscrizioni (`event`) vengono smistati da un unico task di lettura.
    """

    def __init__(self, url: str, token: str, *, command_timeout: float = 30.0) -> None:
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
        self._session = aiohttp.ClientSession()
        try:
            # max_msg_size=0: in case grandi la lista degli stati supera i 4 MB predefiniti.
            self._ws = await self._session.ws_connect(self._url, max_msg_size=0, heartbeat=30)
            await self._authenticate()
        except Exception as err:
            await self.close()
            if isinstance(err, aiohttp.ClientError | TimeoutError):
                raise HAConnectionError(f"Impossibile collegarsi a {self._url}: {err}") from err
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

    async def wait_closed(self) -> None:
        """Attende che la connessione si chiuda (per esempio se HA si riavvia)."""
        if self._reader is not None:
            await asyncio.shield(self._reader)

    async def command(self, command_type: str, **payload: Any) -> Any:
        """Invia un comando e restituisce il campo `result` della risposta."""
        return await self._request(next(self._ids), command_type, payload)

    async def subscribe_events(self, event_type: str, callback: EventCallback) -> int:
        """Sottoscrive un tipo di evento; restituisce l'id della sottoscrizione."""
        msg_id = next(self._ids)
        # Registrata prima dell'invio, così nessun evento arriva senza destinatario.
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
            raise HAConnectionError("Non collegato a Home Assistant")
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = future
        try:
            await self._ws.send_json({"id": msg_id, "type": command_type, **payload})
            return await asyncio.wait_for(future, self._command_timeout)
        except TimeoutError as err:
            raise HAError(f"Nessuna risposta da Home Assistant a {command_type!r}") from err
        except (aiohttp.ClientError, ConnectionError) as err:
            # La connessione si è chiusa mentre si inviava il comando.
            raise HAConnectionError(f"Connessione con Home Assistant interrotta: {err}") from err
        finally:
            self._pending.pop(msg_id, None)

    async def _authenticate(self) -> None:
        assert self._ws is not None
        message = await self._receive_json()
        if message.get("type") != "auth_required":
            raise HAError(f"Risposta inattesa da Home Assistant: {message.get('type')!r}")
        await self._ws.send_json({"type": "auth", "access_token": self._token})
        message = await self._receive_json()
        if message.get("type") == "auth_invalid":
            raise HAAuthError(f"Token rifiutato: {message.get('message', 'token non valido')}")
        if message.get("type") != "auth_ok":
            raise HAError(f"Risposta inattesa da Home Assistant: {message.get('type')!r}")
        self.ha_version = message.get("ha_version")

    async def _receive_json(self) -> dict[str, Any]:
        assert self._ws is not None
        message = await asyncio.wait_for(self._ws.receive(), self._command_timeout)
        if message.type is not aiohttp.WSMsgType.TEXT:
            raise HAConnectionError(
                f"Connessione chiusa durante l'autenticazione ({message.type.name})"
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
                    _LOGGER.warning("Messaggio non valido da Home Assistant, ignorato")
                    continue
                # HA può raggruppare più messaggi in una lista.
                for item in payload if isinstance(payload, list) else [payload]:
                    self._dispatch(item)
        finally:
            error = HAConnectionError("Connessione con Home Assistant chiusa")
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
                _LOGGER.exception("Errore nella gestione di un evento di Home Assistant")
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
