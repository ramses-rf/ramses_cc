"""Event platform for RAMSES RF."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime as dt, timedelta as td
from enum import StrEnum
from re import Pattern
from typing import TYPE_CHECKING, Any, Final

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import (
    AddConfigEntryEntitiesCallback,
)
from homeassistant.helpers.event import async_track_time_interval

from ramses_rf.messages import Message
from ramses_tx.dtos import PacketDTO
from ramses_tx.exceptions import PacketInvalid

from .api import (
    get_active_hgi_id,
    get_discovery_metadata,
    get_options,
    get_pool_status,
    get_schema,
)
from .const import (
    CHANGE_EVENT_UNIQUE_ID,
    CONF_ADVANCED_FEATURES,
    CONF_MESSAGE_EVENTS,
    CONF_SCHEMA,
    DOMAIN,
)
from .typing import RamsesConfigEntry

if TYPE_CHECKING:
    from .coordinator import RamsesCoordinator

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES: Final = 0

# How often to look for changes; what changes in between is one event.
CHANGE_CHECK_INTERVAL: Final = td(seconds=5)
EVENT_CHANGED: Final = "changed"

# Metadata that is written again and again without anything changing
_VOLATILE_METADATA: Final = ("last_orphaned_log", "last_weak_signal_log")
# Their text holds ages and signal levels, so only their presence counts
_PRESENCE_METADATA: Final = ("orphaned", "weak_signal")
# The rest of a pool status is counters and times
_POOL_KEYS: Final = (
    "child_id",
    "hgi_id",
    "connected",
    "availability",
    "accepted",
)


@dataclass(frozen=True, kw_only=True, slots=True)
class RamsesEventData:
    """Class to hold RamsesEvent data."""

    type: str
    device_id: str | None
    dtm: str | None
    src: str | None
    dst: str | None
    verb: str | None
    code: str | None
    payload: str | None
    packet: str | None


class RamsesEventType(StrEnum):
    """Create ramses_cc event type enum."""

    LEARN = f"{DOMAIN}_learn"
    REGEX = f"{DOMAIN}_regex_match"


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: RamsesConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Event setup for RAMSES RF entry system-wide events."""
    coordinator = config_entry.runtime_data

    # get regex from config flow
    features: dict[str, Any] = config_entry.options.get(
        CONF_ADVANCED_FEATURES, {}
    )
    if message_events := features.get(CONF_MESSAGE_EVENTS):
        message_events_regex = re.compile(message_events)
    else:
        message_events_regex = None

    async_add_entities(
        [
            RamsesLearnEvent(
                coordinator,
                hass,
                data={"type": RamsesEventType.LEARN},
            ),
            RamsesRegexEvent(
                coordinator,
                hass,
                data={"type": RamsesEventType.REGEX},
                regex=message_events_regex,
            ),
            RamsesChangeEvent(coordinator),
        ]
    )


class RamsesEvent(EventEntity):
    """Representation of a RAMSES RF event."""

    _attr_has_entity_name = True
    _attr_event_types = [
        RamsesEventType.LEARN,
        RamsesEventType.REGEX,
    ]

    def __init__(
        self,
        coordinator: RamsesCoordinator,
        hass: HomeAssistant,
        data: dict[str, Any],
        event_callback: Any,
    ) -> None:
        """Initialize the event entity."""
        self._coordinator: RamsesCoordinator = coordinator
        self._hass = hass
        self._type: str = data["type"]
        self._data = data
        self._event_callback = event_callback
        self._remove: Callable[[], None] | None = None
        super().__init__()
        _LOGGER.debug("RamsesEvent init completed for %s", self._type)

    def update_data(self, data: dict[str, Any]) -> None:
        """Update the event from async_process_msg()."""
        if self._type == data["type"]:
            self._data = data
            self._async_handle_event(self._type)
        else:
            warn_text = (
                f"Cannot change event type {self._type} to: {data['type']}"
            )
            _LOGGER.warning(warn_text)
            raise HomeAssistantError(warn_text)

    @callback
    def _async_handle_event(self, event: str) -> None:
        """Handle the RAMSES event."""
        _LOGGER.debug("handle_event %s, data: %s", self._type, self._data)
        self._trigger_event(
            event
            # no extra attributes required for the regex event
        )
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Register callbacks with coordinator and store result for removal."""
        if self._coordinator.client:
            await super().async_added_to_hass()
            _LOGGER.debug("RamsesEvent added_to_hass completed")
            self._remove = self._coordinator.client.add_msg_handler(
                self._event_callback
            )

    async def async_will_remove_from_hass(self) -> None:
        """Deregister callbacks with the coordinator."""
        if self._coordinator.client and self._remove is not None:
            self._remove()
        await super().async_will_remove_from_hass()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the integration-specific state attributes.

        :return: A dictionary of state attributes.
        """
        return {"type": self._type, "data": self._data}


class RamsesLearnEvent(RamsesEvent):
    """Representation of a RAMSES RF Learn event."""

    _attr_event_types = [
        RamsesEventType.LEARN,
    ]

    def __init__(
        self,
        coordinator: RamsesCoordinator,
        hass: HomeAssistant,
        data: dict[str, Any],
    ) -> None:
        """Initialize the event.

        :param coordinator: The data update coordinator for the integration.
        :param hass: The Home Assistant instance.
        :param data: Supporting data to send with the event
        """
        self._type = RamsesEventType.LEARN
        self._attr_unique_id = "learn_event"
        self._attr_translation_key = "ramses_cc_learn_event"

        @callback
        def async_process_msg(
            dto: PacketDTO, *args: Any, **kwargs: Any
        ) -> None:
            """Process a message from the event bus and pass it on."""
            try:
                msg = Message(dto)
            except PacketInvalid:
                return

            if (
                coordinator.learn_device_id is not None
                and coordinator.learn_device_id == msg.src.id
            ):
                event_data = {
                    "type": RamsesEventType.LEARN,
                    "src": msg.src.id,
                    "code": str(msg.code),
                    "packet": repr(msg),
                }
                self.update_data(event_data)

        super().__init__(
            coordinator, hass, data, event_callback=async_process_msg
        )


class RamsesRegexEvent(RamsesEvent):
    """Representation of a RAMSES RF Regex Match event."""

    _attr_event_types = [
        RamsesEventType.REGEX,
    ]

    def __init__(
        self,
        coordinator: RamsesCoordinator,
        hass: HomeAssistant,
        data: dict[str, Any],
        regex: Pattern[str] | None = None,
    ) -> None:
        """Initialize the event.

        :param coordinator: The data update coordinator for the integration.
        :param hass: The Home Assistant instance.
        :param data: Supporting data to send with the event
        :param regex: The regular expression to match against
        """
        self.regex = regex
        self._type = RamsesEventType.REGEX
        self._attr_unique_id = "regex_event"
        self._attr_translation_key = "ramses_cc_regex_event"

        @callback
        def async_process_msg(
            dto: PacketDTO, *args: Any, **kwargs: Any
        ) -> None:
            """Process a message from the event bus and pass it on."""
            try:
                msg = Message(dto)
            except PacketInvalid:
                return

            # async_dispatcher_send(
            #     self._hass, f"{SIGNAL_UPDATE}_{msg.src.id}"
            # )
            # if msg.dst and msg.dst.id != msg.src.id:
            #     async_dispatcher_send(
            #         self._hass, f"{SIGNAL_UPDATE}_{msg.dst.id}"
            #     )

            # filter msg by advanced_config regex, fire an event if a match
            if regex and regex.search(f"{msg!r}"):
                # Convert payload to a JSON-serializable form — some
                # payload dataclasses contain bytes fields (e.g. 10E0
                # info_bytes) which HA can't serialize.
                payload = msg.payload
                if isinstance(payload, dict):
                    payload = {
                        k: v.hex() if isinstance(v, bytes) else v
                        for k, v in payload.items()
                    }
                elif isinstance(payload, bytes):
                    payload = payload.hex()
                event_data = {
                    "type": RamsesEventType.REGEX,
                    "device_id": msg.src.id,
                    "dtm": msg.dtm.isoformat(),
                    "src": msg.src.id,
                    "dst": msg.dst.id,
                    "verb": msg.verb,
                    "code": str(msg.code),
                    "payload": payload,
                    "packet": repr(msg),
                }
                self.update_data(event_data)

        super().__init__(
            coordinator, hass, data, event_callback=async_process_msg
        )


def _snapshot(coordinator: RamsesCoordinator) -> dict[str, str]:
    """Return a comparable form of what each change category covers."""
    options = get_options(coordinator)
    options.pop(CONF_SCHEMA, None)

    discovery = get_discovery_metadata(coordinator)
    for meta in discovery.values():
        for key in _VOLATILE_METADATA:
            meta.pop(key, None)
        for key in _PRESENCE_METADATA:
            meta[key] = meta.get(key) is not None

    gateway = [
        get_active_hgi_id(coordinator),
        [
            {key: child.get(key) for key in _POOL_KEYS}
            for child in get_pool_status(coordinator)
        ],
    ]

    parts = {
        "schema": get_schema(coordinator),
        "options": options,
        "discovery": discovery,
        "gateway": gateway,
    }
    return {
        category: json.dumps(value, sort_keys=True, default=str)
        for category, value in parts.items()
    }


class RamsesChangeEvent(EventEntity):
    """Tell that something changed, and in which category.

    The event carries no details: consumers read again through
    :mod:`.api`.  A reload of the config entry is not an event, as the
    entity is made anew by it.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_event_types = [EVENT_CHANGED]
    _attr_translation_key = "ramses_cc_changes_event"
    _attr_unique_id = CHANGE_EVENT_UNIQUE_ID

    def __init__(self, coordinator: RamsesCoordinator) -> None:
        """Initialize the event.

        :param coordinator: The data update coordinator for the integration.
        :type coordinator: RamsesCoordinator
        """
        self._coordinator = coordinator
        self._known: dict[str, str] = {}

    async def async_added_to_hass(self) -> None:
        """Take the first snapshot and start comparing with it."""
        await super().async_added_to_hass()
        self._known = _snapshot(self._coordinator)
        self.async_on_remove(
            async_track_time_interval(
                self.hass, self._async_check, CHANGE_CHECK_INTERVAL
            )
        )

    @callback
    def _async_check(self, _now: dt) -> None:
        """Fire one event for all that changed since the last check."""
        known, self._known = self._known, _snapshot(self._coordinator)
        changed = [
            category
            for category, value in self._known.items()
            if value != known.get(category)
        ]
        if not changed:
            return
        self._trigger_event(EVENT_CHANGED, {"categories": changed})
        self.async_write_ha_state()
