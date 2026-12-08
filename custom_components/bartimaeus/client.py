"""The client of `bartimaeus serve`, where Bartimaeus decides what to do."""

from __future__ import annotations

from typing import Any

import aiohttp

CONVERSATION_PATH = "/api/conversation"
STATUS_PATH = "/api/status"
# Claude takes a few seconds; a confirmed plan with several actions, a few more.
CONVERSATION_TIMEOUT = 60
STATUS_TIMEOUT = 10


class BartimaeusError(Exception):
    """Bartimaeus cannot be reached, or answered something unexpected."""


class BartimaeusAuthError(BartimaeusError):
    """Bartimaeus refused the secret."""


class BartimaeusClient:
    """Sends sentences to Bartimaeus, with the shared secret."""

    def __init__(self, session: aiohttp.ClientSession, url: str, secret: str) -> None:
        self._session = session
        self._url = url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {secret}"}

    async def status(self) -> dict[str, Any]:
        """Name, version, language and dry-run mode: it checks address and secret."""
        return await self._request("GET", STATUS_PATH, timeout=STATUS_TIMEOUT)

    async def converse(self, payload: dict[str, Any]) -> dict[str, Any]:
        """The reply to a sentence: speech, continue_conversation, outcome."""
        reply = await self._request(
            "POST", CONVERSATION_PATH, payload=payload, timeout=CONVERSATION_TIMEOUT
        )
        if not isinstance(reply.get("speech"), str):
            raise BartimaeusError("the reply has no speech")
        return reply

    async def _request(
        self, method: str, path: str, *, timeout: float, payload: Any = None
    ) -> dict[str, Any]:
        try:
            async with self._session.request(
                method,
                self._url + path,
                json=payload,
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=timeout),
                allow_redirects=False,
            ) as response:
                if response.status == 401:
                    raise BartimaeusAuthError("the secret was refused")
                if response.status != 200:
                    raise BartimaeusError(f"HTTP {response.status}")
                data = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise BartimaeusError(str(err) or type(err).__name__) from err
        if not isinstance(data, dict):
            raise BartimaeusError("the reply is not a JSON object")
        return data
