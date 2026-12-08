"""Bartimaeus for Home Assistant: a conversation agent for Assist.

The integration decides nothing. It passes each sentence, with who said it
and from which room, to `bartimaeus serve`, where plan, safety policy and
confirmations live, and gives back what to say. Bartimaeus acts on the
house through its own connection to Home Assistant.
"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_URL, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .client import BartimaeusAuthError, BartimaeusClient, BartimaeusError
from .const import CONF_SECRET

_LOGGER = logging.getLogger(__name__)

PLATFORMS = (Platform.CONVERSATION,)

type BartimaeusConfigEntry = ConfigEntry[BartimaeusClient]


async def async_setup_entry(hass: HomeAssistant, entry: BartimaeusConfigEntry) -> None:
    """Set up Bartimaeus from a config entry."""
    client = BartimaeusClient(
        async_get_clientsession(hass), entry.data[CONF_URL], entry.data[CONF_SECRET]
    )
    try:
        await client.status()
    except BartimaeusAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except BartimaeusError as err:
        # The agent is set up anyway: when Bartimaeus is not running, whoever
        # speaks hears that it cannot be reached, instead of a missing agent.
        _LOGGER.warning("Bartimaeus does not answer at %s: %s", entry.data[CONF_URL], err)
    entry.runtime_data = client
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)


async def async_unload_entry(hass: HomeAssistant, entry: BartimaeusConfigEntry) -> None:
    """Unload Bartimaeus."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
