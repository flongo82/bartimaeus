"""The conversation agent: every sentence goes to Bartimaeus, which decides what to do."""

from __future__ import annotations

import json
import logging
from typing import Any, Literal, override

from homeassistant.components import conversation
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import intent
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import BartimaeusConfigEntry
from .client import BartimaeusAuthError, BartimaeusError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Said when Bartimaeus cannot be reached, since then it cannot say anything itself.
_UNREACHABLE = {
    "it": "Non riesco a raggiungere Bartimaeus. Riprova tra poco.",
    "en": "I can't reach Bartimaeus. Please try again in a moment.",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BartimaeusConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the conversation agent."""
    async_add_entities([BartimaeusConversationEntity(entry)])


class BartimaeusConversationEntity(
    conversation.ConversationEntity, conversation.AbstractConversationAgent
):
    """Passes each sentence to Bartimaeus and says what it answers."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, entry: BartimaeusConfigEntry) -> None:
        self.entry = entry
        self._attr_unique_id = entry.entry_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Bartimaeus",
            manufacturer="Bartimaeus",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    @override
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Any: Bartimaeus answers in its default language the ones it does not speak."""
        return MATCH_ALL

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        conversation.async_set_agent(self.hass, self.entry, self)

    @override
    async def async_will_remove_from_hass(self) -> None:
        conversation.async_unset_agent(self.hass, self.entry)
        await super().async_will_remove_from_hass()

    @override
    async def _async_handle_message(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
    ) -> conversation.ConversationResult:
        """Ask Bartimaeus. Who speaks is the HA user; Bartimaeus's policy gives the role."""
        payload: dict[str, Any] = {
            "text": user_input.text,
            "conversation_id": chat_log.conversation_id,
            "language": user_input.language,
            "user_id": user_input.context.user_id,
            "device_id": user_input.device_id,
            "area": self._area_name(user_input),
        }
        response = intent.IntentResponse(language=user_input.language)
        listen = False
        try:
            reply = await self.entry.runtime_data.converse(payload)
        except BartimaeusError as err:
            if isinstance(err, BartimaeusAuthError):
                self.entry.async_start_reauth(self.hass)
            _LOGGER.warning("Bartimaeus did not answer: %s", err)
            speech = _UNREACHABLE.get(user_input.language.split("-")[0], _UNREACHABLE["en"])
            response.async_set_error(intent.IntentResponseErrorCode.UNKNOWN, speech)
        else:
            speech = reply["speech"]
            # True when Bartimaeus asked something and waits for the answer.
            listen = reply.get("continue_conversation") is True
            if reply.get("outcome") == "error":
                response.async_set_error(intent.IntentResponseErrorCode.UNKNOWN, speech)
            else:
                # For voice clients (e.g. Ogion): what Bartimaeus decided, and
                # what it waits for. Older versions of Bartimaeus send no "expects".
                # As JSON text: clients such as Home Assistant's Android app read
                # every value of `speech.plain` as a string and drop the whole
                # reply when one is an object.
                extra = {key: reply[key] for key in ("outcome", "expects") if key in reply}
                response.async_set_speech(
                    speech, extra_data=json.dumps(extra, separators=(",", ":")) if extra else None
                )
        chat_log.async_add_assistant_content_without_tools(
            conversation.AssistantContent(agent_id=user_input.agent_id, content=speech)
        )
        return conversation.ConversationResult(
            response=response,
            conversation_id=chat_log.conversation_id,
            continue_conversation=listen,
        )

    def _area_name(self, user_input: conversation.ConversationInput) -> str | None:
        """The room of the satellite or device that heard the sentence, if it has one."""
        devices = dr.async_get(self.hass)
        area_id: str | None = None
        if user_input.satellite_id and (
            satellite := er.async_get(self.hass).async_get(user_input.satellite_id)
        ):
            # An entity's own area wins over its device's, as everywhere in HA.
            area_id = satellite.area_id
            if area_id is None and satellite.device_id:
                device = devices.async_get(satellite.device_id)
                area_id = device.area_id if device else None
        if area_id is None and user_input.device_id:
            device = devices.async_get(user_input.device_id)
            area_id = device.area_id if device else None
        if area_id is None:
            return None
        area = ar.async_get(self.hass).async_get_area(area_id)
        return area.name if area else None
