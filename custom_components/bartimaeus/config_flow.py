"""Setting up Bartimaeus from the UI: the address of `bartimaeus serve` and the secret."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import probatio
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_URL
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType
from yarl import URL

from .client import BartimaeusAuthError, BartimaeusClient, BartimaeusError
from .const import CONF_SECRET, DEFAULT_URL, DOMAIN

_SECRET_FIELD = {
    probatio.Required(probatio.Secret(CONF_SECRET)): TextSelector(
        TextSelectorConfig(type=TextSelectorType.PASSWORD)
    )
}
USER_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_URL, default=DEFAULT_URL): TextSelector(
            TextSelectorConfig(type=TextSelectorType.URL)
        ),
        **_SECRET_FIELD,
    }
)
REAUTH_SCHEMA = probatio.Schema(_SECRET_FIELD)


class BartimaeusConfigFlow(ConfigFlow, domain=DOMAIN):
    """Asks where Bartimaeus is and checks the secret before saving it."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            url = user_input[CONF_URL].strip().rstrip("/")
            secret = user_input[CONF_SECRET].strip()
            errors = await self._check(url, secret)
            if not errors:
                return self.async_create_entry(
                    title="Bartimaeus", data={CONF_URL: url, CONF_SECRET: secret}
                )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                USER_SCHEMA, {CONF_URL: (user_input or {}).get(CONF_URL, DEFAULT_URL)}
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Bartimaeus refused the secret (it was changed there): ask for the new one."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            secret = user_input[CONF_SECRET].strip()
            errors = await self._check(entry.data[CONF_URL], secret)
            if not errors:
                return self.async_update_reload_and_abort(entry, data_updates={CONF_SECRET: secret})
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=REAUTH_SCHEMA, errors=errors
        )

    async def _check(self, url: str, secret: str) -> dict[str, str]:
        parts = URL(url)
        if parts.scheme not in ("http", "https") or not parts.host:
            return {CONF_URL: "invalid_url"}
        client = BartimaeusClient(async_get_clientsession(self.hass), url, secret)
        try:
            status = await client.status()
        except BartimaeusAuthError:
            return {"base": "invalid_auth"}
        except BartimaeusError:
            return {"base": "cannot_connect"}
        if status.get("name") != "bartimaeus":
            return {"base": "not_bartimaeus"}
        return {}
