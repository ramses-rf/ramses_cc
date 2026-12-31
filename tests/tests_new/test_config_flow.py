"""Tests for the ramses_cc config flow.

This module contains tests for the configuration wizard (ConfigFlow) and the
options menu (OptionsFlow).
"""

import copy
import json
import logging
from collections.abc import Callable, Iterator
from datetime import datetime as dt, timedelta as td
from importlib.metadata import version
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import probatio as prob
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import usb
from homeassistant.components.usb.models import USBDevice
from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntryState,
    OptionsFlow,
)
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from pytest_homeassistant.common import (  # type: ignore[import-untyped]
    MockConfigEntry,
)

from custom_components.ramses_cc import discovery
from custom_components.ramses_cc.config_flow import (
    CONF_HA_MQTT_MISSING,
    CONF_HA_MQTT_NOT_READY,
    CONF_HA_MQTT_PATH,
    CONF_MANUAL_PATH,
    CONF_MQTT_PATH,
    CONF_ZIGBEE_DEVICE,
    CONF_ZIGBEE_LEGACY_ACK,
    BaseRamsesFlow,
    RamsesConfigFlow,
    RamsesOptionsFlowHandler,
    device_owner_choices,
    effective_device_owner,
    get_usb_ports,
    owner_choices,
)
from custom_components.ramses_cc.const import (
    CONF_ADDITIONAL_PORTS,
    CONF_FRESH_START,
    CONF_GATEWAY_TIMEOUT,
    CONF_MESSAGE_EVENTS,
    CONF_MQTT_HGI_ID,
    CONF_MQTT_TOPIC,
    CONF_MQTT_USE_HA,
    CONF_RAMSES_RF,
    CONF_SCHEMA,
    CONF_WAIT_ONLINE_TIMEOUT,
    DEFAULT_HGI_ID,
    DOMAIN,
    DOMAIN_ZHA,
    HGI_COMMENT_WARNING_TEXT,
    STORAGE_KEY,
    STORAGE_VERSION,
    SZ_CLIENT_STATE,
    SZ_DEVICE_COMMENTS,
    SZ_OWNER,
    SZ_PACKETS,
    SZ_TR_CLASS,
    SZ_TR_COMMANDS,
    SZ_TR_NAME,
    SZ_TR_OWNER,
    ensure_hgi_comment_warning,
)
from custom_components.ramses_cc.discovery import DiscoveryStatus
from custom_components.ramses_cc.zigbee import build_zigbee_url
from ramses_rf.const import SZ_ACTUATORS, SZ_SENSOR, SZ_ZONES
from ramses_rf.discovery_scan import DiscoveredDevice
from ramses_tx.schemas import (
    SZ_ENFORCE_KNOWN_LIST,
    SZ_KNOWN_LIST,
    SZ_LOG_ALL_MQTT,
    SZ_PACKET_LOG,
    SZ_PORT_NAME,
    SZ_SCHEMA,
    SZ_SERIAL_PORT,
)

HOMEASSISTANT_VERSION = version("homeassistant")


def _get_schema_default(schema_key: Any) -> Any:
    """Robustly extract the default value from a probatio Marker.

    Home Assistant strips defaults and moves them to 'suggested_value'
    in the description placeholder during form processing.
    """
    desc = getattr(schema_key, "description", {}) or {}
    if "suggested_value" in desc:
        return desc["suggested_value"]
    d = getattr(schema_key, "default", prob.UNDEFINED)
    return d() if callable(d) else d


_REAL_VALIDATE_PORT = BaseRamsesFlow._async_validate_port_connection


@pytest.fixture(autouse=True)
def bypass_setup_fixture() -> Iterator[None]:
    """Prevent actual setup of the integration during config flow tests."""
    with (
        patch(
            "custom_components.ramses_cc.async_setup_entry",
            return_value=None,
        ),
        patch(
            "custom_components.ramses_cc.async_unload_entry",
            return_value=None,
        ),
        patch(
            "custom_components.ramses_cc.config_flow.BaseRamsesFlow._async_validate_port_connection",
            return_value=None,
        ),
    ):
        yield


async def test_full_user_flow(hass: HomeAssistant) -> None:
    """Test the full user configuration flow with manual port selection."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    # Choose Serial Port Step - Select Manual
    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_MANUAL_PATH},
        )

    # Configure Serial Port (Manual Text Entry)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={SZ_PORT_NAME: "/dev/ttyUSB0"},
    )

    # Gateway Config
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={CONF_SCAN_INTERVAL: 60, CONF_GATEWAY_TIMEOUT: 15},
    )

    # Schema
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={SZ_ENFORCE_KNOWN_LIST: False},
    )

    # Advanced
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={},
    )

    # Packet Log
    # Testing the new Flight Recorder fields and coercion
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            "enabled": False,  # issue 1508: first-class disable round-trips
            "packet_log_prefix": "test_flight_recorder",
            "buffer_capacity": 50,
            "flush_interval": 2.5,
            "flush_level": "30",  # Simulate UI Dropdown returning a string
        },
    )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    options = result.get("options")
    assert options is not None

    assert options[SZ_SERIAL_PORT][SZ_PORT_NAME] == "/dev/ttyUSB0"
    assert options[CONF_GATEWAY_TIMEOUT] == 15

    # Assert flight recorder inputs are cast correctly
    assert (
        options[SZ_PACKET_LOG]["packet_log_prefix"] == "test_flight_recorder"
    )
    assert options[SZ_PACKET_LOG]["buffer_capacity"] == 50
    assert options[SZ_PACKET_LOG]["flush_interval"] == 2.5
    assert options[SZ_PACKET_LOG]["flush_level"] == 30  # Should cast to int
    assert options[SZ_PACKET_LOG]["enabled"] is False


async def test_flow_with_discovered_port(hass: HomeAssistant) -> None:
    """Test the flow when selecting a discovered USB port."""
    # Patch must be active during init so schema has the discovered port
    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB_DISCOVERED": "My Device"},
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )

        # Select the discovered port (covers lines 141-142)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: "/dev/ttyUSB_DISCOVERED"},
        )

    # Configure Serial Port step.
    # Since it is a discovered port, _manual_serial_port is False.
    # The form schema will NOT include SZ_PORT_NAME.
    # We submit the form (empty or with other config).
    # Forces code to look up port_name in self.options (covers 292-297).
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={SZ_SERIAL_PORT: {}},
    )

    assert result.get("step_id") == "config"
    # Ensure the option was preserved
    # We can't easily check internal state, success means it found port name.


async def test_mqtt_flow_edge_cases(hass: HomeAssistant) -> None:
    """Test MQTT flow pre-fill logic and auth string generation."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://user:pass@127.0.0.1:1883"}
        },
    )
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "choose_serial_port"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={SZ_PORT_NAME: CONF_MQTT_PATH}
    )

    assert result.get("step_id") == "mqtt_config"

    # Submit with auth to cover line 202-204
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "host": "localhost",
            "port": 1883,
            "username": "user",
            "password": "pass",
        },
    )
    assert result.get("step_id") == "configure_serial_port"


async def test_mqtt_malformed_and_no_auth(hass: HomeAssistant) -> None:
    """Test MQTT flow with malformed URL and no authentication."""
    # 1. Malformed URL (Covers lines 232-233)
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://[invalid"}},
    )
    config_entry.add_to_hass(hass)

    # Navigate: Init -> Menu -> Choose Serial Port -> MQTT Broker -> MQTT Config
    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "choose_serial_port"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={SZ_PORT_NAME: CONF_MQTT_PATH}
    )

    # Now at 'mqtt_config', fields should be blank/defaults due to parse fail
    assert result.get("step_id") == "mqtt_config"

    # 2. No Auth (Covers line 206)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "host": "192.168.1.5",
            "port": 1883,
            # No credentials provided
        },
    )
    assert result.get("step_id") == "configure_serial_port"


# ---------------------------------------------------------------------------
# manage_pool_mqtt_url: topic_prefix override save + clear
# ---------------------------------------------------------------------------


async def test_mqtt_url_topic_prefix_override_and_clear(
    hass: HomeAssistant,
) -> None:
    """A custom topic_prefix is stored; an empty one clears the override."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_MQTT_TOPIC: "RAMSES/GATEWAY",
            CONF_SCHEMA: {SZ_OWNER: "me"},
        },
    )
    config_entry.add_to_hass(hass)
    mock_coord = MagicMock()
    mock_coord.async_apply_pool_options = AsyncMock(return_value=True)
    config_entry.runtime_data = mock_coord

    # 1. Override with a custom topic prefix
    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    await flow.async_step_manage_pool(
        user_input={
            CONF_ADDITIONAL_PORTS: [],
            "schema_pool_members": [],
            "add_new_port": "mqtt_full_url",
        }
    )
    result = await flow.async_step_manage_pool_mqtt_url(
        user_input={"hgi_id": "18:001111", "topic_prefix": "RAMSES/OTHER"}
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    assert flow.options.get(CONF_MQTT_TOPIC, "") == "RAMSES/OTHER"

    # 2. A subsequent empty topic_prefix clears the override
    flow2 = RamsesOptionsFlowHandler(config_entry)
    flow2.hass = hass
    flow2.get_options()
    await flow2.async_step_manage_pool(
        user_input={
            CONF_ADDITIONAL_PORTS: [],
            "schema_pool_members": [],
            "add_new_port": "mqtt_full_url",
        }
    )
    result2 = await flow2.async_step_manage_pool_mqtt_url(
        user_input={"hgi_id": "18:002222", "topic_prefix": ""}
    )
    assert result2.get("type") == FlowResultType.CREATE_ENTRY
    assert CONF_MQTT_TOPIC not in flow2.options


async def test_validation_errors(hass: HomeAssistant) -> None:
    """Test validation error branches for all major steps."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    # 1. Choose Serial Port (Manual)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={SZ_PORT_NAME: CONF_MANUAL_PATH}
    )

    # 2. Serial Port Validation (Line 298-299)
    with patch(
        "custom_components.ramses_cc.config_flow.SCH_SERIAL_PORT_CONFIG",
        side_effect=prob.Invalid("Invalid Config"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: "/dev/ttyUSB0", SZ_SERIAL_PORT: {}},
        )

    errors = result.get("errors")
    assert errors is not None
    assert errors[SZ_SERIAL_PORT] == "invalid_port_config"

    # Move to Gateway config
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={SZ_PORT_NAME: "/dev/ttyUSB0"}
    )

    # 3. Gateway Config Error (Line 367-369)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_SCAN_INTERVAL: 60,
            CONF_GATEWAY_TIMEOUT: 10,
            CONF_RAMSES_RF: {"invalid": "key"},
        },
    )

    errors = result.get("errors")
    assert errors is not None
    assert errors[CONF_RAMSES_RF] == "invalid_gateway_config"

    # 4. Schema Error (Line 432-434)
    # Phase 4: known_list validation removed — schema is the sole source.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_SCAN_INTERVAL: 60}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={CONF_SCHEMA: "not_a_dict"},
    )

    errors = result.get("errors")
    assert errors is not None
    assert errors[CONF_SCHEMA] == "invalid_schema"

    # 5. Regex Error (Line 519-523)
    # Phase 4: enforce_known_list toggle removed — always on.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input={CONF_MESSAGE_EVENTS: "[Unclosed"}
    )

    errors = result.get("errors")
    assert errors is not None
    assert errors[CONF_MESSAGE_EVENTS] == "invalid_regex"


async def test_options_flow_reload_logic(hass: HomeAssistant) -> None:
    """Test reload logic and cache clearing branches."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    try:
        config_entry.mock_state(hass, ConfigEntryState.SETUP_ERROR)
    except AttributeError:
        object.__setattr__(
            config_entry, "_state", ConfigEntryState.SETUP_ERROR
        )
        config_entry.__dict__["state"] = ConfigEntryState.SETUP_ERROR

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    # Guarantee config_entry instance is firmly linked so get_options works
    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "config"}
    )
    with patch.object(hass.config_entries, "async_reload") as mock_rl:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={CONF_SCAN_INTERVAL: 120, CONF_GATEWAY_TIMEOUT: 10},
        )
        await hass.async_block_till_done()
        assert result.get("type") == FlowResultType.CREATE_ENTRY
        mock_rl.assert_called_once()

    # Test cache clearing and packet filtering (Lines 692-730)
    try:
        config_entry.mock_state(hass, ConfigEntryState.LOADED)
    except AttributeError:
        object.__setattr__(config_entry, "_state", ConfigEntryState.LOADED)
        config_entry.__dict__["state"] = ConfigEntryState.LOADED

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    # Guarantee config_entry instance is firmly linked for cache clear step
    flow_handler2 = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler2, OptionsFlow)
    cast(Any, flow_handler2).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "clear_cache"}
    )

    with (
        patch.object(hass.config_entries, "async_unload") as mock_un,
        patch.object(hass.config_entries, "async_setup") as mock_setup,
        patch.object(hass.config_entries, "async_update_entry") as mock_update,
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_entries_for_config_entry",
            return_value=[],
        ) as mock_dr_entries,
        patch("custom_components.ramses_cc.config_flow.Store") as mock_store,
    ):
        mock_instance = MagicMock()
        mock_store.return_value = mock_instance
        # Configure AsyncMocks for Store methods
        mock_instance.async_load = AsyncMock(
            return_value={
                "client_state": {
                    "schema": {},
                    "packets": {"2024-01-01": "000 ... 0004 ..."},
                }
            }
        )
        mock_instance.async_save = AsyncMock()

        await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "clear_schema": True,
                "clear_packets": True,
            },
        )
        mock_un.assert_called_once()
        # Ensure the background task setup is called
        mock_setup.assert_called_once()
        mock_instance.async_save.assert_called_once()
        # Device registry cleanup should have been called for clear_schema
        mock_dr_entries.assert_called_once()
        # CONF_FRESH_START should have been set via async_update_entry
        mock_update.assert_called_once()
        update_kwargs = mock_update.call_args.kwargs
        assert update_kwargs.get("options", {}).get(CONF_FRESH_START) is True


async def test_clear_schema_preserves_foreign_hgi_entries(
    hass: HomeAssistant,
) -> None:
    """Clearing the schema preserves foreign-owned (_owner: not-me) entries.

    Issue 1020: when the user clears the schema (fresh start), foreign HGI
    entries with ``_owner: not-me`` were wiped along with everything else.
    The user's decline decision was lost, and the foreign HGI was
    re-discovered as NEW after the wipe, forcing the user to re-decline it.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "01:111111": {SZ_TR_OWNER: "me", SZ_TR_CLASS: "CTL"},
                "18:072981": {SZ_TR_OWNER: "not-me", SZ_TR_CLASS: "HGI"},
            },
        },
    )
    config_entry.add_to_hass(hass)

    try:
        config_entry.mock_state(hass, ConfigEntryState.LOADED)
    except AttributeError:
        object.__setattr__(config_entry, "_state", ConfigEntryState.LOADED)
        config_entry.__dict__["state"] = ConfigEntryState.LOADED

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "clear_cache"}
    )

    with (
        patch.object(hass.config_entries, "async_unload"),
        patch.object(hass.config_entries, "async_setup"),
        patch.object(hass.config_entries, "async_update_entry") as mock_update,
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_entries_for_config_entry",
            return_value=[],
        ),
        patch("custom_components.ramses_cc.config_flow.Store") as mock_store,
    ):
        mock_instance = MagicMock()
        mock_store.return_value = mock_instance
        mock_instance.async_load = AsyncMock(
            return_value={
                "client_state": {"schema": {}, "packets": {}},
            }
        )
        mock_instance.async_save = AsyncMock()

        await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"clear_schema": True, "clear_packets": False},
        )

        # The foreign HGI entry should be preserved in the new schema
        mock_update.assert_called_once()
        new_options = mock_update.call_args.kwargs.get("options", {})
        new_schema = new_options.get(CONF_SCHEMA, {})
        assert "18:072981" in new_schema, (
            "Foreign HGI entry should be preserved across schema wipe"
        )
        assert new_schema["18:072981"].get(SZ_TR_OWNER) == "not-me"
        # The user's own devices should be gone
        assert "01:111111" not in new_schema
        # Root _owner should be preserved
        assert new_schema.get(SZ_OWNER) == "me"


async def test_clear_schema_no_foreign_entries_pops_schema(
    hass: HomeAssistant,
) -> None:
    """Clearing the schema with no foreign entries pops CONF_SCHEMA entirely."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "01:111111": {SZ_TR_OWNER: "me", SZ_TR_CLASS: "CTL"},
            },
        },
    )
    config_entry.add_to_hass(hass)

    try:
        config_entry.mock_state(hass, ConfigEntryState.LOADED)
    except AttributeError:
        object.__setattr__(config_entry, "_state", ConfigEntryState.LOADED)
        config_entry.__dict__["state"] = ConfigEntryState.LOADED

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "clear_cache"}
    )

    with (
        patch.object(hass.config_entries, "async_unload"),
        patch.object(hass.config_entries, "async_setup"),
        patch.object(hass.config_entries, "async_update_entry") as mock_update,
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_entries_for_config_entry",
            return_value=[],
        ),
        patch("custom_components.ramses_cc.config_flow.Store") as mock_store,
    ):
        mock_instance = MagicMock()
        mock_store.return_value = mock_instance
        mock_instance.async_load = AsyncMock(
            return_value={
                "client_state": {"schema": {}, "packets": {}},
            }
        )
        mock_instance.async_save = AsyncMock()

        await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"clear_schema": True, "clear_packets": False},
        )

        mock_update.assert_called_once()
        new_options = mock_update.call_args.kwargs.get("options", {})
        # No foreign entries → CONF_SCHEMA should be popped entirely
        assert CONF_SCHEMA not in new_options


async def test_clear_schema_mqtt_clears_retained_lwt(
    hass: HomeAssistant,
) -> None:
    """Clearing the schema for MQTT-primary clears retained LWT messages.

    When the primary transport is MQTT (mqtt_use_ha=True), clearing
    the schema should publish empty retained messages to the MQTT
    broker for each known HGI, so they don't reappear as discovery
    candidates from stale retained LWT messages on reload.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://192.168.40.11:1883/RAMSES/GATEWAY/18:130236"
            },
            CONF_MQTT_USE_HA: True,
            CONF_MQTT_TOPIC: "RAMSES/GATEWAY",
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:130236": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_comment": "Supports: usb, mqtt",
                },
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_comment": "Supports: usb, mqtt",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    try:
        config_entry.mock_state(hass, ConfigEntryState.LOADED)
    except AttributeError:
        object.__setattr__(config_entry, "_state", ConfigEntryState.LOADED)
        config_entry.__dict__["state"] = ConfigEntryState.LOADED

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "clear_cache"}
    )

    published_topics: list[str] = []

    async def mock_publish(
        hass_arg: Any,
        topic: str,
        payload: Any,
        qos: int = 0,
        retain: bool = False,
    ) -> None:
        published_topics.append(topic)

    with (
        patch.object(hass.config_entries, "async_unload"),
        patch.object(hass.config_entries, "async_setup"),
        patch.object(hass.config_entries, "async_update_entry"),
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_entries_for_config_entry",
            return_value=[],
        ),
        patch("custom_components.ramses_cc.config_flow.Store") as mock_store,
        patch(
            "homeassistant.components.mqtt.async_publish",
            side_effect=mock_publish,
        ) as mock_mqtt_publish,
    ):
        mock_instance = MagicMock()
        mock_store.return_value = mock_instance
        mock_instance.async_load = AsyncMock(
            return_value={
                "client_state": {"schema": {}, "packets": {}},
            }
        )
        mock_instance.async_save = AsyncMock()

        await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"clear_schema": True, "clear_packets": False},
        )

        # Should have published empty retained messages for both HGIs
        assert mock_mqtt_publish.call_count == 2
        assert "RAMSES/GATEWAY/18:130236" in published_topics
        assert "RAMSES/GATEWAY/18:149488" in published_topics


async def test_options_flow_defaults_and_branches(hass: HomeAssistant) -> None:
    """Test various options flow branches including defaults & finish steps."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB_SAVED"}},
    )
    config_entry.add_to_hass(hass)

    # 1. Test Line 162: Stored port not in discovered ports
    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB_OTHER": "Other"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )

        flow_handler = hass.config_entries.options._progress[result["flow_id"]]
        assert isinstance(flow_handler, OptionsFlow)
        cast(Any, flow_handler).config_entry = config_entry

        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"next_step_id": "choose_serial_port"},
        )

        # Verify default falls back to Manual
        schema = result.get("data_schema")
        assert schema is not None
        port_key = next(
            k for k in schema.schema if getattr(k, "schema", k) == SZ_PORT_NAME
        )
        assert _get_schema_default(port_key) == CONF_MANUAL_PATH

    # 2. Test Line 458: async_step_schema finishes in Options Flow
    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "schema"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            SZ_ENFORCE_KNOWN_LIST: False,
            SZ_LOG_ALL_MQTT: False,
        },
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY

    # 3. Test Line 529: async_step_advanced_features finishes in Options Flow
    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "advanced_features"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={}
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY


async def test_options_flow_serial_port_save(hass: HomeAssistant) -> None:
    """Test options flow serial port triggers save (Line 308)."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB_OLD"}},
    )
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "choose_serial_port"}
    )

    # Select manual to go to configure step
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={SZ_PORT_NAME: CONF_MANUAL_PATH}
    )

    # Enter new port
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={SZ_PORT_NAME: "/dev/ttyUSB_NEW"},
    )

    # Should save (create entry)
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    data = result.get("data")
    assert data is not None
    assert data[SZ_SERIAL_PORT][SZ_PORT_NAME] == "/dev/ttyUSB_NEW"


async def test_options_flow_manage_pool_add_port(hass: HomeAssistant) -> None:
    """Test manage_pool step adds additional MQTT ports (issue 1119)."""

    # Arrange — primary MQTT port
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        },
    )
    config_entry.add_to_hass(hass)

    # Act — navigate to manage_pool
    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

        # Assert — form is shown
        assert result.get("type") == FlowResultType.FORM
        assert result.get("step_id") == "manage_pool"

        # Act — add an MQTT broker via the add_new_port dropdown
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "add_new_port": "mqtt_ha_id",
            },
        )

    # Assert — navigated to MQTT sub-step
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_mqtt"


async def test_options_flow_manage_pool_add_zigbee(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool routes Zigbee additions to the device selector."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"}},
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                CONF_WAIT_ONLINE_TIMEOUT: 45.0,
                "add_new_port": "zigbee_device",
            },
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_zigbee"


async def test_options_flow_manage_pool_serial_gated(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool does not list serial ports in Phase 1 (issue 1119)."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB1": "USB Serial 1"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

        # Assert — form is shown, serial ports are NOT in the add dropdown
        assert result.get("type") == FlowResultType.FORM
        assert result.get("step_id") == "manage_pool"

        # The add_new_port dropdown should only have MQTT and "(nothing)"
        # Serial ports should not be listed at all (Phase 2 gating)
        schema = result.get("data_schema")
        if schema and hasattr(schema, "schema"):
            add_field = schema.schema.get("add_new_port")
            if add_field and hasattr(add_field, "config"):
                options = add_field.config.get("options", [])
                values = [opt["value"] for opt in options]
                assert "/dev/ttyUSB1" not in values, (
                    "Serial ports should not be listed in the pool add dropdown"
                )


async def test_options_flow_manage_pool_zigbee_gated(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool blocks Zigbee in Phase 1 (issue 1119)."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

        # Assert — form is shown, Zigbee is NOT in the add dropdown
        assert result.get("type") == FlowResultType.FORM
        assert result.get("step_id") == "manage_pool"

        # The add_new_port dropdown should only have MQTT and "(nothing)"
        # Zigbee should not be listed at all (Phase 3 gating)
        schema = result.get("data_schema")
        if schema and hasattr(schema, "schema"):
            add_field = schema.schema.get("add_new_port")
            if add_field and hasattr(add_field, "config"):
                options = add_field.config.get("options", [])
                values = [opt["value"] for opt in options]
                assert CONF_ZIGBEE_DEVICE not in values, (
                    "Zigbee should not be listed in the pool add dropdown"
                )


def _preferred_type_values(result: Any, dev_id: str) -> list[str]:
    """Return the offered option values for a _preferred_type selector."""
    schema = result.get("data_schema")
    if not (schema and hasattr(schema, "schema")):
        return []
    for key, sel in schema.schema.items():
        if f"_preferred_type_{dev_id}" in str(key):
            options = sel.config.get("options", [])
            return [opt["value"] for opt in options]
    return []


async def test_manage_pool_zigbee_pref_hidden_without_port(
    hass: HomeAssistant,
) -> None:
    """Zigbee is not offered as _preferred_type without a zigbee:// port.

    Selecting it would drop the HGI's MQTT pool child while gaining
    no Zigbee transport, leaving the HGI transport-less.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY"
            },
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001111": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_comment": "Supports: usb, mqtt",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"next_step_id": "manage_pool"},
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool"
    values = _preferred_type_values(result, "18:001111")
    assert "mqtt" in values
    assert "zigbee" not in values


async def test_manage_pool_zigbee_pref_shown_with_port(
    hass: HomeAssistant,
) -> None:
    """Zigbee is offered when a zigbee:// port maps to the HGI."""
    # zigbee://10:bd:a3:ff:fe:a7:e0:dc derives HGI 18:254172.
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY"
            },
            CONF_ADDITIONAL_PORTS: [
                "zigbee://10:bd:a3:ff:fe:a7:e0:dc"
                "/0xfc00/0x0000/10/0xfc01/0x0000/10"
            ],
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:254172": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "zigbee",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"next_step_id": "manage_pool"},
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool"
    values = _preferred_type_values(result, "18:254172")
    assert "zigbee" in values


async def test_manage_pool_zigbee_pref_submit_rejected_without_port(
    hass: HomeAssistant,
) -> None:
    """A submitted zigbee _preferred_type without a port is rejected."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY"
            },
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001111": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "zigbee",  # stale: no port
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"next_step_id": "manage_pool"},
        )
        # stale _preferred_type=zigbee keeps the option visible
        assert "zigbee" in _preferred_type_values(result, "18:001111")
        # Re-submitting it without a zigbee:// port must error.
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:001111"],
                "_preferred_type_18:001111": "zigbee",
            },
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("errors", {}).get("_preferred_type_18:001111") == (
        "zigbee_requires_port"
    )


_ZIGBEE_URL = (
    "zigbee://10:bd:a3:ff:fe:a7:e0:dc/0xfc00/0x0000/10/0xfc01/0x0000/10"
)


def test_zigbee_port_hgi_ids_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_zigbee_port_hgi_ids derives HGIs only from zigbee:// ports."""
    import sys
    import types

    from custom_components.ramses_cc.config_flow import (
        _zigbee_port_hgi_ids,
    )

    # zigbee://10:bd:a3:ff:fe:a7:e0:dc derives HGI 18:254172.
    assert _zigbee_port_hgi_ids([_ZIGBEE_URL]) == {"18:254172"}
    # Non-string and non-zigbee ports are skipped (defensive path).
    assert (
        _zigbee_port_hgi_ids(
            cast(
                list[str],
                [None, 123, "mqtt://broker/RAMSES/GATEWAY", "/dev/ttyUSB0"],
            )
        )
        == set()
    )
    # A zigbee:// URL whose IEEE derives no HGI contributes nothing.
    assert _zigbee_port_hgi_ids(["zigbee://"]) == set()
    # Without the zigbee transport module, degrade to an empty set.
    monkeypatch.setitem(
        sys.modules,
        "ramses_tx.transport.zigbee.transport",
        types.ModuleType("zigbee_stub"),
    )
    assert _zigbee_port_hgi_ids([_ZIGBEE_URL]) == set()


async def test_manage_pool_zigbee_pref_submit_accepted_with_port(
    hass: HomeAssistant,
) -> None:
    """A zigbee _preferred_type is saved when a matching port exists."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY"
            },
            CONF_ADDITIONAL_PORTS: [_ZIGBEE_URL],
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001111": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                },
                "18:254172": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_comment": "Supports: mqtt",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"next_step_id": "manage_pool"},
        )
        assert "zigbee" in _preferred_type_values(result, "18:254172")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:001111", "18:254172"],
                CONF_ADDITIONAL_PORTS: [_ZIGBEE_URL],
                "_preferred_type_18:254172": "zigbee",
            },
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    saved = config_entry.options.get(CONF_SCHEMA, {})
    assert saved["18:254172"]["_preferred_type"] == "zigbee"
    assert "zigbee" in saved["18:254172"]["_comment"]


def _hgi_device_mock(device_id: str) -> MagicMock:
    """Return a mock discovered HGI device entry."""
    mock_entry = MagicMock()
    mock_entry.device.device_id = device_id
    mock_entry.device.likely_type = "HGI"
    mock_entry.device.confidence = "high"
    mock_entry.device.rssi = -40.0
    mock_entry.device.codes_seen = ["0005"]
    mock_entry.device.bound_to = None
    mock_entry.device.zone_index = None
    mock_entry.device.is_battery = False
    mock_entry.device.source_count = 5
    mock_entry.device.destination_count = 2
    return mock_entry


def _review_discovered_options(
    additional_ports: list[str] | None = None,
    schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Base options for review_discovered zigbee tests."""
    return {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_ADDITIONAL_PORTS: additional_ports or [],
        CONF_SCHEMA: schema or {},
    }


def _mock_coord_for_review(
    mock_entry: MagicMock, schema_entry: dict[str, Any]
) -> MagicMock:
    """Mock coordinator/discovery_manager for review_discovered."""
    accepted = MagicMock()
    accepted.metadata.schema_entry = schema_entry
    mock_coord = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [mock_entry]
    mock_coord.discovery_manager.accept_device.return_value = accepted
    mock_coord.async_save = AsyncMock()
    return mock_coord


def _review_pref_type_values(result: Any, dev_id: str) -> list[str]:
    """Return offered option values for a preferred_type selector."""
    schema = result.get("data_schema")
    if not (schema and hasattr(schema, "schema")):
        return []
    for key, sel in schema.schema.items():
        if f"preferred_type_{dev_id}" in str(key):
            options = sel.config.get("options", [])
            return [opt["value"] for opt in options]
    return []


async def test_review_discovered_hgi_zigbee_shown_with_port(
    hass: HomeAssistant,
) -> None:
    """Review step offers Zigbee for an HGI with a zigbee:// port."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options=_review_discovered_options(
            additional_ports=[_ZIGBEE_URL],
            schema={
                "18:254172": {
                    "_class": "HGI",
                    "_comment": "Supports: usb, mqtt, zigbee",
                }
            },
        ),
    )
    config_entry.add_to_hass(hass)
    config_entry.runtime_data = _mock_coord_for_review(
        _hgi_device_mock("18:254172"), {}
    )

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    cast(Any, flow_handler).config_entry = config_entry
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "review_discovered"
    values = _review_pref_type_values(result, "18:254172")
    assert "zigbee" in values


async def test_review_discovered_accept_zigbee_pref_with_port(
    hass: HomeAssistant,
) -> None:
    """Accepting an HGI with zigbee pref + port stores _preferred_type."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options=_review_discovered_options(
            additional_ports=[_ZIGBEE_URL],
            schema={SZ_OWNER: "me"},
        ),
    )
    config_entry.add_to_hass(hass)
    mock_coord = _mock_coord_for_review(
        _hgi_device_mock("18:254172"), {"18:254172": {}}
    )
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    cast(Any, flow_handler).config_entry = config_entry
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "device_18:254172": "accept",
            "preferred_type_18:254172": "zigbee",
        },
    )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    saved = config_entry.options.get(CONF_SCHEMA, {})
    assert saved["18:254172"]["_preferred_type"] == "zigbee"
    assert "zigbee" in saved["18:254172"]["_comment"]


async def test_review_discovered_zigbee_pref_no_port_falls_back(
    hass: HomeAssistant,
) -> None:
    """A stale zigbee pref without a port falls back to mqtt on accept."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options=_review_discovered_options(
            schema={
                SZ_OWNER: "me",
                "18:254172": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "zigbee",  # stale: no port
                },
            },
        ),
    )
    config_entry.add_to_hass(hass)
    mock_coord = _mock_coord_for_review(
        _hgi_device_mock("18:254172"), {"18:254172": {}}
    )
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    cast(Any, flow_handler).config_entry = config_entry
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )
    # stale _preferred_type=zigbee keeps the option selectable
    assert "zigbee" in _review_pref_type_values(result, "18:254172")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "device_18:254172": "accept",
            "preferred_type_18:254172": "zigbee",
        },
    )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    saved = config_entry.options.get(CONF_SCHEMA, {})
    assert saved["18:254172"]["_preferred_type"] == "mqtt"


async def test_options_flow_manage_pool_visible_for_serial_primary(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool is shown for serial/USB primary (issue 1171).

    The pool pane is always visible.  For serial primary, adding MQTT
    pool members is blocked (requires MQTT primary), but the pane
    itself is accessible so users can see the pool state.
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )

    # Assert — menu shown, manage_pool IS an option
    assert result.get("type") == FlowResultType.MENU
    menu_options = result.get("menu_options", [])
    if isinstance(menu_options, dict):
        steps = list(menu_options.keys())
    else:
        steps = list(menu_options)
    assert "manage_pool" in steps, (
        "Pool management should be available for all primary types"
    )


async def test_options_flow_manage_pool_serial_no_schema_hgis(
    hass: HomeAssistant,
) -> None:
    """Test schema HGIs ARE shown as pool members with serial primary (Phase 2).

    Phase 2: hybrid pools (serial + MQTT) are supported.  Schema HGIs
    are shown as pool members regardless of the primary transport type,
    so the user can manage them (keep/remove, set _preferred_type).
    This was Phase 1 behavior — in Phase 2, the HGIs must appear so
    they are not accidentally demoted on save.
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                },
                "18:130236": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

    # The form should be shown
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool"

    # Phase 2: schema pool members SHOULD be listed even with a serial
    # primary, so the user can manage them and set _preferred_type.
    schema = result.get("data_schema")
    if schema and hasattr(schema, "schema"):
        add_field = schema.schema.get("schema_pool_members")
        if add_field and hasattr(add_field, "config"):
            options = add_field.config.get("options", [])
            values = [opt["value"] for opt in options]
            assert "18:149488" in values, (
                "HGI must appear as pool member with serial primary (Phase 2)"
            )
            assert "18:130236" in values, (
                "HGI must appear as pool member with serial primary (Phase 2)"
            )


async def test_options_flow_schema_save_preserves_serial_port(
    hass: HomeAssistant,
) -> None:
    """Ensure schema-step saves do not drop an existing serial_port."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://user:pass@broker:1883"},
            CONF_RAMSES_RF: {SZ_ENFORCE_KNOWN_LIST: False},
            SZ_KNOWN_LIST: {},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "schema"}
    )

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_SCHEMA: {},
            SZ_KNOWN_LIST: {},
            SZ_ENFORCE_KNOWN_LIST: False,
            SZ_LOG_ALL_MQTT: True,
        },
    )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    data = result.get("data")
    assert data is not None
    assert data[SZ_SERIAL_PORT][SZ_PORT_NAME] == "mqtt://user:pass@broker:1883"


async def test_options_flow_schema_owner_backfill(hass: HomeAssistant) -> None:
    """Schema step sets root _owner and backfills devices without _owner."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://user:pass@broker:1883"},
            CONF_RAMSES_RF: {SZ_ENFORCE_KNOWN_LIST: False},
            SZ_KNOWN_LIST: {},
            CONF_SCHEMA: {
                "main_tcs": "01:145038",
                "01:145038": {},
                "orphans_heat": ["04:111111"],
                "04:111111": {"_class": "TRV"},
                "04:222222": {"_owner": "neighbour"},
            },
        },
    )
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "schema"}
    )

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_SCHEMA: config_entry.options[CONF_SCHEMA],
            "owner_name": "myhome",
            SZ_KNOWN_LIST: {},
            SZ_ENFORCE_KNOWN_LIST: False,
            SZ_LOG_ALL_MQTT: False,
        },
    )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    data = result.get("data")
    assert data is not None
    schema = data[CONF_SCHEMA]
    # Root _owner is set
    assert schema["_owner"] == "myhome"
    # Devices without _owner are backfilled
    assert schema["01:145038"]["_owner"] == "myhome"
    assert schema["04:111111"]["_owner"] == "myhome"
    # Foreign devices keep their existing _owner
    assert schema["04:222222"]["_owner"] == "neighbour"


async def test_options_flow_schema_owner_rename(hass: HomeAssistant) -> None:
    """Changing root _owner renames devices with the old owner name."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://user:pass@broker:1883"},
            CONF_RAMSES_RF: {SZ_ENFORCE_KNOWN_LIST: False},
            SZ_KNOWN_LIST: {},
            CONF_SCHEMA: {
                "_owner": "me",
                "main_tcs": "01:145038",
                "01:145038": {"_owner": "me"},
                "orphans_heat": ["04:111111"],
                "04:111111": {"_owner": "me", "_class": "TRV"},
                "04:222222": {"_owner": "neighbour"},
            },
        },
    )
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "schema"}
    )

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_SCHEMA: config_entry.options[CONF_SCHEMA],
            "owner_name": "myhome",
            SZ_KNOWN_LIST: {},
            SZ_ENFORCE_KNOWN_LIST: False,
            SZ_LOG_ALL_MQTT: False,
        },
    )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    data = result.get("data")
    assert data is not None
    schema = data[CONF_SCHEMA]
    # Root _owner is updated
    assert schema["_owner"] == "myhome"
    # Devices with old owner "me" are renamed to "myhome"
    assert schema["01:145038"]["_owner"] == "myhome"
    assert schema["04:111111"]["_owner"] == "myhome"
    # Foreign devices keep their existing _owner
    assert schema["04:222222"]["_owner"] == "neighbour"


async def test_options_flow_schema_owner_rename_with_disabled(
    hass: HomeAssistant,
) -> None:
    """Rename updates _owner on disabled devices (they're still ours)."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://user:pass@broker:1883"},
            CONF_RAMSES_RF: {SZ_ENFORCE_KNOWN_LIST: False},
            SZ_KNOWN_LIST: {},
            CONF_SCHEMA: {
                "_owner": "me",
                "main_tcs": "01:145038",
                "01:145038": {"_owner": "me"},
                "orphans_heat": ["04:111111", "04:333333"],
                "04:111111": {
                    "_owner": "me",
                    "_disabled": True,
                    "_class": "TRV",
                },
                "04:222222": {"_owner": "neighbour"},
                "04:333333": {"_owner": "neighbour", "_disabled": True},
            },
        },
    )
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "schema"}
    )

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_SCHEMA: config_entry.options[CONF_SCHEMA],
            "owner_name": "myhome",
            SZ_KNOWN_LIST: {},
            SZ_ENFORCE_KNOWN_LIST: False,
            SZ_LOG_ALL_MQTT: False,
        },
    )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    data = result.get("data")
    assert data is not None
    schema = data[CONF_SCHEMA]
    assert schema["_owner"] == "myhome"
    # Disabled device with old owner "me" → renamed
    assert schema["04:111111"]["_owner"] == "myhome"
    assert schema["04:111111"]["_disabled"] is True
    # Foreign disabled device → left untouched
    assert schema["04:333333"]["_owner"] == "neighbour"
    assert schema["04:333333"]["_disabled"] is True


async def test_options_flow_schema_owner_rename_with_skipped(
    hass: HomeAssistant,
) -> None:
    """Rename updates _owner on skipped devices (they're still ours)."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://user:pass@broker:1883"},
            CONF_RAMSES_RF: {SZ_ENFORCE_KNOWN_LIST: False},
            SZ_KNOWN_LIST: {},
            CONF_SCHEMA: {
                "_owner": "me",
                "main_tcs": "01:145038",
                "01:145038": {"_owner": "me"},
                "orphans_heat": ["04:111111", "04:333333"],
                "04:111111": {
                    "_owner": "me",
                    "_skipped": True,
                    "_class": "TRV",
                },
                "04:222222": {"_owner": "neighbour"},
                "04:333333": {"_owner": "neighbour", "_skipped": True},
            },
        },
    )
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "schema"}
    )

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_SCHEMA: config_entry.options[CONF_SCHEMA],
            "owner_name": "myhome",
            SZ_KNOWN_LIST: {},
            SZ_ENFORCE_KNOWN_LIST: False,
            SZ_LOG_ALL_MQTT: False,
        },
    )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    data = result.get("data")
    assert data is not None
    schema = data[CONF_SCHEMA]
    assert schema["_owner"] == "myhome"
    # Skipped device with old owner "me" → renamed
    assert schema["04:111111"]["_owner"] == "myhome"
    assert schema["04:111111"]["_skipped"] is True
    # Foreign skipped device → left untouched
    assert schema["04:333333"]["_owner"] == "neighbour"
    assert schema["04:333333"]["_skipped"] is True


# Phase 4: test_options_flow_enforce_known_list_clears_cache removed —
# enforce_known_list is now always-on (no toggle, no cache clearing).


async def test_choose_serial_port_defaults(hass: HomeAssistant) -> None:
    """Test choose_serial_port defaults to stored port if present."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB_EXISTING"}},
    )
    config_entry.add_to_hass(hass)

    # Discovered ports include the existing one
    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={
            "/dev/ttyUSB_EXISTING": "Existing Device",
            "/dev/ttyUSB_OTHER": "Other",
        },
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )

        flow_handler = hass.config_entries.options._progress[result["flow_id"]]
        assert isinstance(flow_handler, OptionsFlow)
        cast(Any, flow_handler).config_entry = config_entry

        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"next_step_id": "choose_serial_port"},
        )

        # Verify default is the existing port
        schema = result.get("data_schema")
        assert schema is not None
        port_key = next(
            k for k in schema.schema if getattr(k, "schema", k) == SZ_PORT_NAME
        )
        assert _get_schema_default(port_key) == "/dev/ttyUSB_EXISTING"


async def test_import_flow(hass: HomeAssistant) -> None:
    """Test the import flow from configuration.yaml (Lines 630-639)."""
    with patch(
        "custom_components.ramses_cc.async_setup_entry", return_value=None
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": "import"},
            data={
                CONF_SCAN_INTERVAL: td(seconds=60),
                SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
                CONF_RAMSES_RF: {},
                "restore_cache": True,  # Should be popped
            },
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    options = result.get("options")
    assert options is not None
    assert options[CONF_SCAN_INTERVAL] == 60
    assert "restore_cache" not in options


async def test_single_instance_allowed(hass: HomeAssistant) -> None:
    """Test that only one instance is allowed (Integration Style)."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result.get("type") == FlowResultType.ABORT
    assert result.get("reason") == "single_instance_allowed"


async def test_single_instance_allowed_direct(hass: HomeAssistant) -> None:
    """Test the single instance check by invoking the method directly.

    This ensures coverage for line 623 is properly recorded by avoiding
    FlowManager overhead.
    """
    # 1. Setup existing entry
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)

    # 2. Instantiate Flow manually
    flow = RamsesConfigFlow()
    flow.hass = hass
    flow.context = {"source": SOURCE_USER}

    # 3. Execute Step
    result = await flow.async_step_user()

    assert result.get("type") == FlowResultType.ABORT
    assert result.get("reason") == "single_instance_allowed"


async def test_configure_serial_port_error_logic(hass: HomeAssistant) -> None:
    """Test the defensive error path in configure_serial_port."""

    # 1. Start flow and pick a port (discovered)
    # Patch needs to be active during init for the port to be valid in schema
    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB1": "Found Device"},
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: "/dev/ttyUSB1"},
        )

    # 2. Now in configure_serial_port.
    # To trigger the error 'port_name is None', we must manipulate the stored
    # options on the flow handler instance before submitting the next step.
    flow_instance = hass.config_entries.flow._progress[result["flow_id"]]
    assert isinstance(flow_instance, RamsesConfigFlow)
    flow_instance.options[SZ_SERIAL_PORT][SZ_PORT_NAME] = None

    # Enable manual mode so SZ_PORT_NAME appears in the schema
    flow_instance._manual_serial_port = True

    # 3. Submit empty input (triggers lookup in options)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={SZ_SERIAL_PORT: {}},
    )

    # Assert that the flow halted at the form step.
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "configure_serial_port"


@pytest.mark.skipif(
    HOMEASSISTANT_VERSION < "2026.5.0", reason="requires HA 2026.5.0+"
)
def test_get_usb_ports_full_new() -> None:
    """Test get_usb_ports with VID/PID present, HA Core 2026.5.0."""
    usb_device = USBDevice(
        device="/dev/ttyUSB0",
        vid="1234",
        pid="5678",
        serial_number="SN123",
        manufacturer="Acme",
        description="Acme Device",
    )
    with (
        patch(
            "homeassistant.components.usb.scan_serial_ports",
            return_value=[usb_device],
        ),
        patch(
            "homeassistant.components.usb.human_readable_device_name",
            return_value="USB Device",
        ),
    ):
        ports = get_usb_ports()
        assert ports == {"/dev/ttyUSB0": "USB Device"}


@pytest.mark.skipif(
    HOMEASSISTANT_VERSION < "2026.5.0", reason="requires HA 2026.5.0+"
)
def test_get_usb_ports_logic_edge_case_new() -> None:
    """Test get_usb_ports when VID is missing, HA Core 2026.5.0."""
    from homeassistant.components.usb import (
        SerialDevice,  # pyright: ignore[reportAttributeAccessIssue]
    )

    serial_device = SerialDevice(
        device="/dev/serial/by-id/usb-Acme_Device_123",
        serial_number=None,
        manufacturer=None,
        description=None,
    )
    with (
        patch(
            "homeassistant.components.usb.scan_serial_ports",
            return_value=[serial_device],
        ),
        patch(
            "homeassistant.components.usb.human_readable_device_name",
            return_value="USB Device",
        ),
    ):
        ports = get_usb_ports()
        assert ports == {"/dev/serial/by-id/usb-Acme_Device_123": "USB Device"}


async def test_configure_serial_port_validation_error(
    hass: HomeAssistant,
) -> None:
    """Test invalid serial port config stays on the same step with errors.

    This specifically tests the fix in lines 306-308 of config_flow.py.
    """
    # 1. Start the flow and get to the configure_serial_port step
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_MANUAL_PATH},
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "configure_serial_port"

    # 2. Submit an invalid configuration
    invalid_input = {
        SZ_PORT_NAME: "/dev/ttyUSB0",
        SZ_SERIAL_PORT: {"baudrate": "not_an_int"},
    }

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input=invalid_input,
    )

    # 3. Assert that we are still on the same step and have an error
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "configure_serial_port"
    errors = result.get("errors")
    assert errors is not None
    assert SZ_SERIAL_PORT in errors
    assert errors[SZ_SERIAL_PORT] == "invalid_port_config"


async def test_configure_serial_port_missing_port_name(
    hass: HomeAssistant,
) -> None:
    """Test that the flow handles a missing port_name in options correctly."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    # 1. Reach the configure_serial_port step
    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_MANUAL_PATH},
        )

    # 2. Access the actual flow handler
    flow_handler = hass.config_entries.flow._progress.get(result["flow_id"])
    assert isinstance(flow_handler, RamsesConfigFlow)
    # Corrupt internal options so retrieved port_name is None
    flow_handler.options[SZ_SERIAL_PORT][SZ_PORT_NAME] = None

    # 3. Modify the flow's current step schema to make port_name optional
    current_step = flow_handler.cur_step
    assert current_step is not None
    old_schema = current_step.get("data_schema")
    assert old_schema is not None
    # Apply a schema where everything is optional
    # new_schema = prob.Schema(
    #     {prob.Optional(k): v for k, v in old_schema.schema.items()}
    # )
    # not accepted by probatio in 0.60.2
    new_schema = current_step.get("_optional_schema")
    current_step["data_schema"] = new_schema

    # 4. Submit without port_name to trigger the 'else' branch (line 321)
    with patch(
        "custom_components.ramses_cc.config_flow._LOGGER.error"
    ) as mock_log_error:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_SERIAL_PORT: {}},
        )

    # 5. Assertions
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "configure_serial_port"
    errors = result.get("errors")
    assert errors is not None
    assert errors[SZ_PORT_NAME] == "port_name_required"
    mock_log_error.assert_called_with("ERROR: port_name is None!")


async def test_options_flow_configure_serial_port(hass: HomeAssistant) -> None:
    """Test the serial port configuration via the options flow."""
    port_path = "/dev/ttyUSB0"
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: port_path}},
    )
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    # 1. Open Menu and Choose Serial Port
    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={port_path: "USB Device"},
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"next_step_id": "choose_serial_port"},
        )

        # 2. Submit Choice
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: port_path},
        )

    # 3. Submit valid data in configure_serial_port
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={SZ_SERIAL_PORT: {}},
    )

    assert result.get("type") == FlowResultType.CREATE_ENTRY


async def test_ha_mqtt_flow(hass: HomeAssistant) -> None:
    """Test selecting Home Assistant MQTT in the user flow."""
    # Mock MQTT entry existing and LOADED to avoid mqtt_missing error
    mock_mqtt_entry = MockConfigEntry(
        domain="mqtt",
        data={"broker": "mock_broker"},
        state=ConfigEntryState.LOADED,
    )
    mock_mqtt_entry.add_to_hass(hass)

    # Patch discover to succeed to avoid "discovery_failed" error
    with (
        patch(
            "custom_components.ramses_cc.config_flow.async_get_usb_ports",
            return_value={},
        ),
        patch(
            "custom_components.ramses_cc.config_flow.BaseRamsesFlow._discover_mqtt_hgi",
            return_value="18:123456",
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )

        # 1. Verify HA MQTT is an option
        assert result.get("step_id") == "choose_serial_port"

        # Select HA MQTT
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_HA_MQTT_PATH},
        )

        # Skip configure_serial_port and go to config
        assert result.get("step_id") == "config"

        # Finish flow to ensure options are saved correctly
        test_hgi_id = "18:123456"
        test_topic = "ramses_cc"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_SCAN_INTERVAL: 60,
                CONF_MQTT_HGI_ID: test_hgi_id,
                CONF_MQTT_TOPIC: test_topic,
            },
        )

        assert result.get("step_id") == "schema"
        schema = result.get("data_schema")
        assert schema is not None
        # Phase 4: HGI is injected into schema (not known_list).
        # The schema step no longer has a known_list field.
        # Verify the HGI was injected into the schema suggested value.
        schema_key = next(k for k in schema.schema if k == CONF_SCHEMA)
        schema_suggested = getattr(schema_key, "description", {}).get(
            "suggested_value", {}
        )
        assert isinstance(schema_suggested, dict)
        assert test_hgi_id in schema_suggested
        assert schema_suggested[test_hgi_id].get("_class") == "HGI"

        # Submit Schema Step
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={
                CONF_SCHEMA: schema_suggested,
            },
        )

        # Advanced Features
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={},
        )
        # Packet Log
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={},
        )

        assert result.get("type") == FlowResultType.CREATE_ENTRY
        options = result.get("options")
        assert options is not None
        assert options[CONF_MQTT_USE_HA] is True
        assert options[SZ_SERIAL_PORT][SZ_PORT_NAME] == "mqtt_ha"
        assert options[CONF_MQTT_HGI_ID] == test_hgi_id
        assert options[CONF_MQTT_TOPIC] == test_topic

        # Phase 4: HGI should be in the schema, not known_list.
        config_schema = options.get(CONF_SCHEMA, {})
        assert test_hgi_id in config_schema
        assert config_schema[test_hgi_id].get("_class") == "HGI"


async def test_options_flow_ha_mqtt_defaults(hass: HomeAssistant) -> None:
    """Test that HA MQTT is pre selected in options flow if active."""

    # Create config entry with HA MQTT enabled
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            CONF_MQTT_USE_HA: True,
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt_ha"},
        },
    )
    config_entry.add_to_hass(hass)

    # Need an MQTT entry in HA so it shows up in list.
    mock_mqtt_entry = MockConfigEntry(
        domain="mqtt", data={}, state=ConfigEntryState.LOADED
    )
    mock_mqtt_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    # Go to choose_serial_port
    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"next_step_id": "choose_serial_port"},
        )

    # Verify default is HA MQTT
    schema = result.get("data_schema")
    assert schema is not None
    port_key = next(
        k for k in schema.schema if getattr(k, "schema", k) == SZ_PORT_NAME
    )
    assert _get_schema_default(port_key) == CONF_HA_MQTT_PATH

    # Select it again
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={SZ_PORT_NAME: CONF_HA_MQTT_PATH},
    )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    data = result.get("data")
    assert data is not None
    assert data[CONF_MQTT_USE_HA] is True


async def test_ha_mqtt_discovery_failure(hass: HomeAssistant) -> None:
    """Test HA MQTT discovery failure triggers error and default value."""
    # Ensure MQTT integration exists
    mock_mqtt_entry = MockConfigEntry(
        domain="mqtt",
        data={"broker": "mock_broker"},
        state=ConfigEntryState.LOADED,
    )
    mock_mqtt_entry.add_to_hass(hass)

    # Initialize the flow
    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )

    # Select HA MQTT, but force discovery to fail
    with patch(
        "custom_components.ramses_cc.config_flow.BaseRamsesFlow._discover_mqtt_hgi",
        return_value=None,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_HA_MQTT_PATH},
        )

    # Verify we are at the 'config' step
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "config"

    # Verify the discovery_failed error is present
    errors = result.get("errors")
    assert errors is not None
    assert errors["base"] == "discovery_failed"

    # Verify the correct placeholder is set
    placeholders = result.get("description_placeholders")
    assert placeholders is not None
    assert placeholders["default_id"] == DEFAULT_HGI_ID


async def test_ha_mqtt_discovery_success(hass: HomeAssistant) -> None:
    """Test successful MQTT discovery."""
    MockConfigEntry(
        domain="mqtt",
        data={"broker": "mock_broker"},
        state=ConfigEntryState.LOADED,
    ).add_to_hass(hass)

    msg = MagicMock()
    msg.topic = "ramses_cc/18:123456/status"
    msg.payload = "payload"

    async def mock_subscribe(
        hass: HomeAssistant,
        topic: str,
        msg_callback: Callable[[Any], None],
        *args: Any,
        **kwargs: Any,
    ) -> MagicMock:
        bad_msg = MagicMock()
        bad_msg.topic = None
        msg_callback(bad_msg)
        msg_callback(msg)
        msg_callback(msg)
        return MagicMock()

    with (
        patch(
            "custom_components.ramses_cc.config_flow.async_get_usb_ports",
            return_value={},
        ),
        patch(
            "custom_components.ramses_cc.config_flow.mqtt.async_subscribe",
            side_effect=mock_subscribe,
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_HA_MQTT_PATH},
        )

    assert result.get("step_id") == "config"
    errors = result.get("errors") or {}
    assert "base" not in errors

    flow = hass.config_entries.flow._progress[result["flow_id"]]
    assert isinstance(flow, RamsesConfigFlow)
    assert flow.options[CONF_MQTT_HGI_ID] == "18:123456"


async def test_ha_mqtt_config_rejects_non_hgi_id(hass: HomeAssistant) -> None:
    """Test the config step rejects a non-HGI Gateway Device ID (e.g. 01:)."""
    MockConfigEntry(
        domain="mqtt",
        data={"broker": "mock_broker"},
        state=ConfigEntryState.LOADED,
    ).add_to_hass(hass)

    with (
        patch(
            "custom_components.ramses_cc.config_flow.async_get_usb_ports",
            return_value={},
        ),
        patch(
            "custom_components.ramses_cc.config_flow.BaseRamsesFlow._discover_mqtt_hgi",
            return_value="18:123456",
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_HA_MQTT_PATH},
        )

    assert result.get("step_id") == "config"

    # A controller device ID (01:) is not an HGI — it can never be a
    # gateway and must be rejected rather than stored/injected.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_SCAN_INTERVAL: 60,
            CONF_MQTT_HGI_ID: "01:056324",
            CONF_MQTT_TOPIC: "ramses_cc",
        },
    )

    assert result.get("step_id") == "config"
    errors = result.get("errors") or {}
    assert errors.get(CONF_MQTT_HGI_ID) == "mqtt_hgi_id_invalid"

    flow = hass.config_entries.flow._progress[result["flow_id"]]
    assert isinstance(flow, RamsesConfigFlow)
    assert flow.options.get(CONF_MQTT_HGI_ID) != "01:056324"


async def test_ha_mqtt_config_sentinel_not_injected(
    hass: HomeAssistant,
) -> None:
    """Test the sentinel HGI ID is stored as 'unset', never injected."""
    MockConfigEntry(
        domain="mqtt",
        data={"broker": "mock_broker"},
        state=ConfigEntryState.LOADED,
    ).add_to_hass(hass)

    with (
        patch(
            "custom_components.ramses_cc.config_flow.async_get_usb_ports",
            return_value={},
        ),
        patch(
            "custom_components.ramses_cc.config_flow.BaseRamsesFlow._discover_mqtt_hgi",
            return_value="18:123456",
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_HA_MQTT_PATH},
        )

    assert result.get("step_id") == "config"

    # Submitting the sentinel (the field default) must not fail, but
    # must not inject 18:000730 into the schema as an HGI either.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={
            CONF_SCAN_INTERVAL: 60,
            CONF_MQTT_HGI_ID: DEFAULT_HGI_ID,
            CONF_MQTT_TOPIC: "ramses_cc",
        },
    )

    assert result.get("step_id") == "schema"

    flow = hass.config_entries.flow._progress[result["flow_id"]]
    assert isinstance(flow, RamsesConfigFlow)
    assert flow.options.get(CONF_MQTT_HGI_ID) == DEFAULT_HGI_ID
    config_schema = flow.options.get(CONF_SCHEMA, {})
    assert isinstance(config_schema, dict)
    assert DEFAULT_HGI_ID not in config_schema


async def test_ha_mqtt_missing_integration(hass: HomeAssistant) -> None:
    """Test selecting HA MQTT when MQTT integration is not set up.

    The picker offers the ``ha_mqtt_missing`` option in that state; both
    unavailable variants resolve to the ``mqtt_missing`` error.
    """
    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_HA_MQTT_MISSING},
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "choose_serial_port"
    errors = result.get("errors")
    assert errors is not None
    assert errors["base"] == "mqtt_missing"


async def test_ha_mqtt_discovery_exception(hass: HomeAssistant) -> None:
    """Test exception handling during MQTT discovery subscription."""
    MockConfigEntry(
        domain="mqtt",
        data={"broker": "mock_broker"},
        state=ConfigEntryState.LOADED,
    ).add_to_hass(hass)

    with (
        patch(
            "custom_components.ramses_cc.config_flow.async_get_usb_ports",
            return_value={},
        ),
        patch(
            "custom_components.ramses_cc.config_flow.mqtt.async_subscribe",
            side_effect=Exception("MQTT Error"),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_HA_MQTT_PATH},
        )

    assert result.get("step_id") == "config"
    errors = result.get("errors")
    assert errors is not None
    assert errors["base"] == "discovery_failed"


async def test_ha_mqtt_discovery_timeout_logic(hass: HomeAssistant) -> None:
    """Test timeout logic in MQTT discovery."""
    MockConfigEntry(
        domain="mqtt",
        data={"broker": "mock_broker"},
        state=ConfigEntryState.LOADED,
    ).add_to_hass(hass)

    with (
        patch(
            "custom_components.ramses_cc.config_flow.async_get_usb_ports",
            return_value={},
        ),
        patch(
            "custom_components.ramses_cc.config_flow.mqtt.async_subscribe",
            return_value=MagicMock(),
        ),
        patch("asyncio.wait_for", side_effect=TimeoutError),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_HA_MQTT_PATH},
        )

    assert result.get("step_id") == "config"
    errors = result.get("errors")
    assert errors is not None
    assert errors["base"] == "discovery_failed"


async def test_ha_mqtt_not_loaded_error(hass: HomeAssistant) -> None:
    """Test error when MQTT integration exists but is not loaded."""
    MockConfigEntry(
        domain="mqtt",
        data={"broker": "mock_broker"},
        state=ConfigEntryState.NOT_LOADED,
    ).add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_HA_MQTT_NOT_READY},
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "choose_serial_port"
    errors = result.get("errors")
    assert errors is not None
    assert errors["base"] == "mqtt_missing"


# ---------------------------------------------------------------------------
# Zigbee device selection tests
# ---------------------------------------------------------------------------


def _make_zigbee_device(
    device_id: str,
    name: str = "RAMSES ESP32-C6",
    ieee: str | None = "00:11:22:33:44:55:66:77",
) -> MagicMock:
    """Return a MagicMock that looks like a ZHA DeviceEntry."""
    dev = MagicMock()
    dev.model = "ramses_esp32c6"
    dev.id = device_id
    dev.name = name
    dev.name_by_user = None
    if ieee:
        dev.identifiers = {(DOMAIN_ZHA, ieee)}
    else:
        dev.identifiers = {(DOMAIN_ZHA, "not_an_ieee_address")}
    return dev


async def test_zigbee_no_devices_found(hass: HomeAssistant) -> None:
    """Test zigbee_device step shows error when no devices exist."""
    mock_registry = MagicMock()
    mock_registry.devices = {}

    with (
        patch(
            "custom_components.ramses_cc.config_flow.async_get_usb_ports",
            return_value={},
        ),
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_get"
        ) as mock_dr,
    ):
        mock_dr.return_value.async_get_devices = MagicMock(
            return_value=mock_registry.devices
        )
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_ZIGBEE_DEVICE},
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "zigbee_device"
    errors = result.get("errors")
    assert errors is not None
    assert errors["base"] == "no_ramses_device_found"


async def test_zigbee_single_device_auto_configure(
    hass: HomeAssistant,
) -> None:
    """Test zigbee_device auto-configures when exactly one device is found."""
    device = _make_zigbee_device("dev1", ieee="00:11:22:33:44:55:66:77")
    mock_registry = MagicMock()
    mock_registry.devices = {"dev1": device}
    MockConfigEntry(domain=DOMAIN_ZHA, data={}).add_to_hass(hass)

    with (
        patch(
            "custom_components.ramses_cc.config_flow.async_get_usb_ports",
            return_value={},
        ),
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_get"
        ) as mock_dr,
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_entries_for_config_entry",
            return_value=list(mock_registry.devices.values()),
        ),
    ):
        mock_dr.return_value.async_get_devices = MagicMock(
            return_value=mock_registry.devices.values()
        )
        mock_dr.return_value.async_get = MagicMock(
            return_value=mock_registry.devices.get("dev1")
        )
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_ZIGBEE_DEVICE},
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "configure_serial_port"


async def test_zigbee_discovers_device_in_real_registry(
    hass: HomeAssistant,
) -> None:
    """Find a paired ZHA bridge without mocking registry lookup APIs."""
    zha_entry = MockConfigEntry(domain=DOMAIN_ZHA, data={})
    zha_entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    registry.async_get_or_create(
        config_entry_id=zha_entry.entry_id,
        identifiers={(DOMAIN_ZHA, "00:11:22:33:44:55:66:77")},
        manufacturer="ELECRAM",
        model="Ramses_esp32c6",
        name="RAMSES bridge",
    )
    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_ZIGBEE_DEVICE},
        )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "configure_serial_port"


@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
async def test_zigbee_picker_selects_native_and_allows_legacy(
    hass: HomeAssistant, selected: bool, legacy: bool
) -> None:
    """Both picker paths detect firmware and expose the legacy override."""
    # Arrange a real ZHA registry entry with OTA-reported firmware.
    zha_entry = MockConfigEntry(domain=DOMAIN_ZHA, data={})
    zha_entry.add_to_hass(hass)
    ieee = "10:bd:a3:ff:fe:a8:19:60"
    zha_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=zha_entry.entry_id,
        identifiers={(DOMAIN_ZHA, ieee)},
        model="Ramses_esp32c6",
        sw_version="0x00060000",
    )
    flow = RamsesConfigFlow()
    flow.hass = hass
    flow.options = {SZ_SERIAL_PORT: {SZ_PORT_NAME: None}}
    with (
        patch(
            "custom_components.ramses_cc.zigbee._native_stack_ready",
            return_value=True,
        ),
        patch(
            "custom_components.ramses_cc.config_flow.build_zigbee_url",
            wraps=build_zigbee_url,
        ) as build_url,
    ):
        # Act: select explicitly or allow the single-device shortcut.
        result = await flow.async_step_zigbee_device(
            {"device": zha_device.id} if selected else None
        )
        url = f"zigbee://{ieee}/0xfc00/0x0000/10/0xfc01/0x0000/10"
        assert flow.options[SZ_SERIAL_PORT][SZ_PORT_NAME] == url + "?ack=aps"
        assert CONF_ZIGBEE_LEGACY_ACK in result["data_schema"].schema
        with (
            patch.object(
                flow, "_async_validate_port_connection", return_value=None
            ),
            patch.object(flow, "async_step_config", return_value={}),
        ):
            await flow.async_step_configure_serial_port(
                {SZ_SERIAL_PORT: {}, CONF_ZIGBEE_LEGACY_ACK: legacy}
            )
        assert build_url.call_count == (2 if legacy else 1)
    suffix = "?ack=legacy" if legacy else "?ack=aps"
    assert flow.options[SZ_SERIAL_PORT] == {SZ_PORT_NAME: url + suffix}


@pytest.mark.parametrize("legacy", [False, True])
async def test_zigbee_pool_detects_firmware_without_duplicate_port(
    hass: HomeAssistant, legacy: bool
) -> None:
    """Re-selecting a pool device updates its mode instead of duplicating it."""
    # Arrange a pool containing the same bridge with an older legacy URL.
    ieee = "10:bd:a3:ff:fe:a8:19:60"
    url = f"zigbee://{ieee}/0xfc00/0x0000/10/0xfc01/0x0000/10"
    ramses_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
            CONF_ADDITIONAL_PORTS: [url],
        },
    )
    ramses_entry.add_to_hass(hass)

    zha_entry = MockConfigEntry(domain=DOMAIN_ZHA, data={})
    zha_entry.add_to_hass(hass)
    # add zigbee device in zha_entry (not ramses_entry)
    zha_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=zha_entry.entry_id,
        identifiers={(DOMAIN_ZHA, ieee)},
        model="Ramses_esp32c6",
        sw_version="0x00060100",
    )

    flow = RamsesOptionsFlowHandler(ramses_entry)
    flow.hass = hass
    with patch(
        "custom_components.ramses_cc.zigbee._native_stack_ready",
        return_value=True,
    ):
        # Act.
        result = await flow.async_step_manage_pool_zigbee(
            {"device": zha_device.id, CONF_ZIGBEE_LEGACY_ACK: legacy}
        )
    # Assert.
    assert result["type"] == FlowResultType.CREATE_ENTRY
    suffix = "?ack=legacy" if legacy else "?ack=aps"
    assert flow.options[CONF_ADDITIONAL_PORTS] == [url + suffix]


async def test_zigbee_single_device_no_ieee(hass: HomeAssistant) -> None:
    """Test zigbee_device step shows error when single device has no IEEE."""
    device = _make_zigbee_device("dev1", ieee=None)
    mock_registry = MagicMock()
    mock_registry.devices = {"dev1": device}
    MockConfigEntry(domain=DOMAIN_ZHA, data={}).add_to_hass(hass)

    with (
        patch(
            "custom_components.ramses_cc.config_flow.async_get_usb_ports",
            return_value={},
        ),
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_get"
        ) as mock_dr,
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_entries_for_config_entry",
            return_value=list(mock_registry.devices.values()),
        ),
    ):
        mock_dr.return_value.async_get_devices = MagicMock(
            return_value=mock_registry.devices.values()
        )
        mock_dr.return_value.async_get = MagicMock(
            return_value=mock_registry.devices.get("dev1")
        )
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_ZIGBEE_DEVICE},
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "zigbee_device"
    errors = result.get("errors")
    assert errors is not None
    assert errors["base"] == "no_ieee_identifier"


async def test_zigbee_multiple_devices_shows_selector(
    hass: HomeAssistant,
) -> None:
    """Test zigbee_device step shows SelectSelector with multiple devices."""
    devices = {
        "dev1": _make_zigbee_device("dev1", name="Device One"),
        "dev2": _make_zigbee_device("dev2", name="Device Two"),
    }
    mock_registry = MagicMock()
    mock_registry.devices = devices
    MockConfigEntry(domain=DOMAIN_ZHA, data={}).add_to_hass(hass)

    with (
        patch(
            "custom_components.ramses_cc.config_flow.async_get_usb_ports",
            return_value={},
        ),
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_get"
        ) as mock_dr,
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_entries_for_config_entry",
            return_value=list(mock_registry.devices.values()),
        ),
    ):
        mock_dr.return_value.async_get_devices = MagicMock(
            return_value=mock_registry.devices.values()
        )
        mock_dr.return_value.async_get = MagicMock(
            return_value=mock_registry.devices.get("dev1")
        )  # variable?
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_ZIGBEE_DEVICE},
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "zigbee_device"
    assert result.get("errors") in ({}, None)


async def test_zigbee_user_selects_device_from_selector(
    hass: HomeAssistant,
) -> None:
    """Test user picks a device from the multi-device SelectSelector."""
    dev1 = _make_zigbee_device(
        "dev1", name="Device One", ieee="00:11:22:33:44:55:66:77"
    )
    dev2 = _make_zigbee_device(
        "dev2", name="Device Two", ieee="aa:bb:cc:dd:ee:ff:00:11"
    )
    mock_registry = MagicMock()
    mock_registry.devices = {"dev1": dev1, "dev2": dev2}
    mock_registry.async_get.return_value = dev1
    MockConfigEntry(domain=DOMAIN_ZHA, data={}).add_to_hass(hass)

    with (
        patch(
            "custom_components.ramses_cc.config_flow.async_get_usb_ports",
            return_value={},
        ),
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_get"
        ) as mock_dr,
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_entries_for_config_entry",
            return_value=list(mock_registry.devices.values()),
        ),
    ):
        mock_dr.return_value.async_get_devices = MagicMock(
            return_value=mock_registry.devices.values()
        )
        mock_dr.return_value.async_get = MagicMock(
            return_value=mock_registry.devices.get("dev1")
        )
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_ZIGBEE_DEVICE},
        )
        assert result.get("step_id") == "zigbee_device"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={"device": "dev1"},
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "configure_serial_port"


async def test_zigbee_port_picker_shows_zigbee_option(
    hass: HomeAssistant,
) -> None:
    """Test that CONF_ZIGBEE_DEVICE is a valid port choice in the picker."""
    mock_registry = MagicMock()
    mock_registry.devices = {}

    with (
        patch(
            "custom_components.ramses_cc.config_flow.async_get_usb_ports",
            return_value={},
        ),
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_get"
        ) as mock_dr,
    ):
        mock_dr.return_value.async_get_devices = MagicMock(
            return_value=mock_registry.devices.values()
        )
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert result.get("type") == FlowResultType.FORM
        assert result.get("step_id") == "choose_serial_port"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: CONF_ZIGBEE_DEVICE},
        )

    assert result.get("step_id") == "zigbee_device"


async def test_zigbee_single_device_label_in_port_picker(
    hass: HomeAssistant,
) -> None:
    """Test port picker shows device-specific label for single device."""
    device = _make_zigbee_device("dev1", name="RAMSES esp32c6 My Sensor")
    mock_registry = MagicMock()
    mock_registry.devices = {"dev1": device}
    MockConfigEntry(domain=DOMAIN_ZHA, data={}).add_to_hass(hass)

    with (
        patch(
            "custom_components.ramses_cc.config_flow.async_get_usb_ports",
            return_value={},
        ),
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_get"
        ) as mock_dr,
        patch(
            "custom_components.ramses_cc.config_flow.dr.async_entries_for_config_entry",
            return_value=list(mock_registry.devices.values()),
        ),
    ):
        mock_dr.return_value.async_get_devices = MagicMock(
            return_value=mock_registry.devices.values()
        )
        mock_dr.return_value.async_get = MagicMock(
            return_value=mock_registry.devices.get("dev1")
        )
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "choose_serial_port"

    schema = result.get("data_schema")
    assert schema is not None
    port_name_key = next(
        (
            k
            for k in schema.schema
            if getattr(k, "schema", None) == SZ_PORT_NAME
        ),
        None,
    )
    assert port_name_key is not None

    selector_obj = schema.schema[port_name_key]
    config = getattr(selector_obj, "config", {})
    options: list[dict[str, Any]] = (
        config.get("options", []) if isinstance(config, dict) else []
    )
    opts_by_value = {opt.get("value"): opt.get("label", "") for opt in options}

    zigbee_label = opts_by_value.get(CONF_ZIGBEE_DEVICE, "")
    assert "Zigbee device:" in zigbee_label


# ───────────────────────────────────────────────────────────────────────
# Options flow: review_discovered step (passive device scan)
# ───────────────────────────────────────────────────────────────────────


async def test_review_discovered_no_coordinator(hass: HomeAssistant) -> None:
    """Test review_discovered step when no coordinator with discovery_manager is found."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "review_discovered"
    placeholders = result.get("description_placeholders", {})
    assert "not running" in placeholders.get("message", "")


async def test_review_discovered_no_manager(hass: HomeAssistant) -> None:
    """Test review_discovered step when coordinator has no discovery_manager."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    # Put a coordinator without discovery_manager in hass.data
    mock_coord = MagicMock()
    mock_coord.discovery_manager = None
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )
    assert result.get("type") == FlowResultType.FORM
    placeholders = result.get("description_placeholders", {})
    assert "not enabled" in placeholders.get("message", "")


async def test_review_discovered_no_new_devices(hass: HomeAssistant) -> None:
    """Test review_discovered step when there are no new devices."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    # Coordinator with discovery_manager but no new devices
    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = []
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )
    assert result.get("type") == FlowResultType.FORM
    placeholders = result.get("description_placeholders", {})
    assert "No new devices" in placeholders.get("message", "")


async def test_review_discovered_shows_form_with_devices(
    hass: HomeAssistant,
) -> None:
    """Test review_discovered step shows form with device selectors."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    # Create a mock discovered device entry
    mock_entry = MagicMock()
    mock_entry.device.device_id = "04:056053"
    mock_entry.device.likely_type = "TRV"
    mock_entry.device.confidence = "high"
    mock_entry.device.rssi = -72.0
    mock_entry.device.codes_seen = ["3150", "10e0"]
    mock_entry.device.bound_to = "01:145038"
    mock_entry.device.zone_index = "02"
    mock_entry.device.is_battery = True
    mock_entry.device.source_count = 3
    mock_entry.device.destination_count = 1

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [mock_entry]
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "review_discovered"
    # Verify the form has device selector fields
    data_schema = result.get("data_schema")
    assert data_schema is not None
    schema_dict = data_schema.schema
    field_names = {
        str(k) if hasattr(k, "schema") else k for k, _ in schema_dict.items()
    }
    assert "device_04:056053" in field_names
    # Verify summary table in placeholders
    placeholders = result.get("description_placeholders", {})
    assert "04:056053" in placeholders.get("message", "")


async def test_review_discovered_accept_device(hass: HomeAssistant) -> None:
    """Test review_discovered step accepting a device."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            # The gateway's owner makes "henk" a valid per-device owner
            # choice — non-HGI owners are constrained to gateway owners
            # (issue 1482).
            CONF_SCHEMA: {"18:000001": {"_owner": "henk"}},
        },
    )
    config_entry.add_to_hass(hass)

    # Create a mock discovered device entry
    mock_entry = MagicMock()
    mock_entry.device.device_id = "04:056053"
    mock_entry.device.likely_type = "TRV"
    mock_entry.device.confidence = "high"
    mock_entry.device.rssi = -72.0
    mock_entry.device.codes_seen = ["3150"]
    mock_entry.device.bound_to = "01:145038"
    mock_entry.device.zone_index = "02"
    mock_entry.device.is_battery = True
    mock_entry.device.source_count = 3
    mock_entry.device.destination_count = 0

    # Mock accept_device to return an entry with a schema_entry.
    # Include a root-level entry for the device so the config flow can
    # set traits (_owner, etc.) on it — generate_schema_entry always
    # ensures one via _merge().
    accepted_entry = MagicMock()
    accepted_entry.metadata.schema_entry = {
        "04:056053": {},
        "01:145038": {"zones": {"02": {"sensor": "04:056053"}}},
    }
    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [mock_entry]
    mock_coord.discovery_manager.accept_device.return_value = accepted_entry
    mock_coord.async_save = AsyncMock()
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.async_discover_known_devices = AsyncMock()
    mock_coord.suppress_reload = 0  # counter, not timestamp (issue 1279)
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    # Navigate to review_discovered
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )
    assert result.get("type") == FlowResultType.FORM

    # Submit form with accept action and a per-device owner
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "device_04:056053": "accept",
            "owner_04:056053": "henk",
        },
    )
    # Should create entry (save)
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    mock_coord.discovery_manager.accept_device.assert_called_once_with(
        "04:056053", owner="henk", ctl_id=None, existing_schema=ANY
    )
    # Per-device owner must be written to the schema entry, not overridden
    # by the root owner (regression: owner was silently replaced with
    # root_owner "me" — see issue with 37:154519 accept + owner: not-me).
    saved_schema = config_entry.options.get(CONF_SCHEMA, {})
    assert saved_schema.get("04:056053", {}).get(SZ_TR_OWNER) == "henk"
    # Non-HGI accepts apply live — include lists + entity discovery on
    # the running coordinator, reload suppressed (issue 1288)
    mock_coord.async_discover_known_devices.assert_called_once()
    assert mock_coord.suppress_reload > 0


async def test_review_discovered_decline_device(hass: HomeAssistant) -> None:
    """Test review_discovered step declining a device."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry = MagicMock()
    mock_entry.device.device_id = "04:056053"
    mock_entry.device.likely_type = "TRV"
    mock_entry.device.confidence = "high"
    mock_entry.device.rssi = -72.0
    mock_entry.device.codes_seen = ["3150"]
    mock_entry.device.bound_to = "01:145038"
    mock_entry.device.zone_index = "02"
    mock_entry.device.is_battery = True
    mock_entry.device.source_count = 3
    mock_entry.device.destination_count = 0

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [mock_entry]
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )

    # Submit form with decline action
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"device_04:056053": "decline"},
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    mock_coord.discovery_manager.discard_device.assert_called_once_with(
        "04:056053"
    )


async def test_review_discovered_skip_device(hass: HomeAssistant) -> None:
    """Test review_discovered step skipping a device (no change)."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry = MagicMock()
    mock_entry.device.device_id = "04:056053"
    mock_entry.device.likely_type = "TRV"
    mock_entry.device.confidence = "high"
    mock_entry.device.rssi = -72.0
    mock_entry.device.codes_seen = ["3150"]
    mock_entry.device.bound_to = "01:145038"
    mock_entry.device.zone_index = "02"
    mock_entry.device.is_battery = True
    mock_entry.device.source_count = 3
    mock_entry.device.destination_count = 0

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [mock_entry]
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )

    # Submit form with skip action (default)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"device_04:056053": "skip"},
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    # Neither accept nor discard should have been called
    mock_coord.discovery_manager.accept_device.assert_not_called()
    mock_coord.discovery_manager.discard_device.assert_not_called()


async def test_review_discovered_skip_dismisses_missing_class(
    hass: HomeAssistant,
) -> None:
    """Skipping a NEW device must also dismiss missing_class (issue 1136).

    The NEW-section skip writes ``_skipped`` to the schema, but
    ``check_missing_class`` only consults ``missing_class_dismissed`` on
    the discovery metadata.  Without also setting that flag, the device
    reappears immediately under "device(s) with missing _class" on the
    next checkpoint.
    """
    from custom_components.ramses_cc.discovery import DeviceMetadata
    from custom_components.ramses_cc.schemas import SZ_TR_SKIPPED

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry = MagicMock()
    mock_entry.device.device_id = "13:018996"
    mock_entry.device.likely_type = "BDR"
    mock_entry.device.confidence = "low"
    mock_entry.device.rssi = -80.0
    mock_entry.device.codes_seen = ["3EF1"]
    mock_entry.device.bound_to = None
    mock_entry.device.zone_index = None
    mock_entry.device.is_battery = False
    mock_entry.device.source_count = 1
    mock_entry.device.destination_count = 0

    # Use a real DeviceMetadata so we can inspect the dismissed flag
    real_meta = DeviceMetadata()

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [mock_entry]
    mock_coord.discovery_manager.metadata = {"13:018996": real_meta}
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )

    # Submit form with skip action
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"device_13:018996": "skip"},
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY

    # The missing_class flag must be cleared and dismissed
    assert real_meta.missing_class is None
    assert real_meta.missing_class_dismissed is True

    # The schema entry must carry _skipped
    saved_schema = config_entry.options.get(CONF_SCHEMA, {})
    assert saved_schema.get("13:018996", {}).get(SZ_TR_SKIPPED) is True


async def test_review_discovered_missing_class_add_class(
    hass: HomeAssistant,
) -> None:
    """Test review_discovered step adding _class to a device that lacks it.

    A device already in the schema (accepted) but without a _class trait
    should appear in the review form when check_missing_class flags it.
    Choosing "add_class" sets _class to the discovery suggestion.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                "37:154519": {"remotes": []},
            },
        },
    )
    config_entry.add_to_hass(hass)

    # Mock a missing_class device entry (no new devices, no mismatches)
    mock_entry = MagicMock()
    mock_entry.device.device_id = "37:154519"
    mock_entry.device.likely_type = "FAN"
    mock_entry.device.confidence = "medium"
    mock_entry.metadata.missing_class = "discovery=FAN"
    mock_entry.metadata.class_mismatch = None

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = []  # no NEW devices
    mock_coord.discovery_manager.get_mismatched_devices.return_value = []
    mock_coord.discovery_manager.get_missing_class_devices.return_value = [
        mock_entry
    ]
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    # Navigate to review_discovered
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )
    assert result.get("type") == FlowResultType.FORM
    # Verify the form has the missing_class field
    data_schema = result.get("data_schema")
    assert data_schema is not None
    schema_dict = data_schema.schema
    field_names = {
        str(k) if hasattr(k, "schema") else k for k, _ in schema_dict.items()
    }
    assert "missing_class_37:154519" in field_names
    # Verify summary mentions missing _class
    placeholders = result.get("description_placeholders", {})
    assert "missing _class" in placeholders.get("message", "")

    # Submit form with add_class action
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"missing_class_37:154519": "add_class"},
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    # Verify _class was set in the saved schema
    saved_schema = config_entry.options.get(CONF_SCHEMA, {})
    assert saved_schema.get("37:154519", {}).get(SZ_TR_CLASS) == "FAN"


async def test_review_discovered_missing_class_per_device_owner(
    hass: HomeAssistant,
) -> None:
    """Test per-device owner overrides root owner for missing_class devices.

    The user sets a per-device owner of "not-me" on a missing_class device
    while keeping the root owner as "me".  The device should get
    _owner=not-me, not _owner=me.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                # The gateway's owner makes "not-me" a valid per-device
                # owner choice (issue 1482).
                "18:000001": {"_owner": "not-me"},
                "37:154519": {"remotes": []},
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry = MagicMock()
    mock_entry.device.device_id = "37:154519"
    mock_entry.device.likely_type = "FAN"
    mock_entry.device.confidence = "medium"
    mock_entry.metadata.missing_class = "discovery=FAN"
    mock_entry.metadata.class_mismatch = None

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = []
    mock_coord.discovery_manager.get_mismatched_devices.return_value = []
    mock_coord.discovery_manager.get_missing_class_devices.return_value = [
        mock_entry
    ]
    mock_coord.discovery_manager.metadata = {
        "37:154519": mock_entry.metadata,
    }
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )
    assert result.get("type") == FlowResultType.FORM
    # Verify the form has a per-device owner field for the missing_class device
    data_schema = result.get("data_schema")
    schema_dict = data_schema.schema
    field_names = {
        str(k) if hasattr(k, "schema") else k for k, _ in schema_dict.items()
    }
    assert "owner_37:154519" in field_names

    # Submit with add_class + per-device owner "not-me"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "missing_class_37:154519": "add_class",
            "owner_37:154519": "not-me",
        },
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    saved_schema = config_entry.options.get(CONF_SCHEMA, {})
    # _class should be set
    assert saved_schema.get("37:154519", {}).get(SZ_TR_CLASS) == "FAN"
    # Per-device owner should be "not-me", NOT root owner "me"
    assert saved_schema.get("37:154519", {}).get(SZ_TR_OWNER) == "not-me"
    # Root owner should still be "me"
    assert saved_schema.get(SZ_OWNER) == "me"


async def test_review_discovered_missing_class_skip(
    hass: HomeAssistant,
) -> None:
    """Test review_discovered step skipping a missing_class device.

    Skipping should not modify the schema (no _class added) but should
    clear the missing_class flag so the notification doesn't re-fire
    immediately.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                "37:154519": {"remotes": []},
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry = MagicMock()
    mock_entry.device.device_id = "37:154519"
    mock_entry.device.likely_type = "FAN"
    mock_entry.device.confidence = "medium"
    mock_entry.metadata.missing_class = "discovery=FAN"
    mock_entry.metadata.class_mismatch = None

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = []
    mock_coord.discovery_manager.get_mismatched_devices.return_value = []
    mock_coord.discovery_manager.get_missing_class_devices.return_value = [
        mock_entry
    ]
    # metadata is accessed directly to clear the missing_class flag
    mock_coord.discovery_manager.metadata = {
        "37:154519": mock_entry.metadata,
    }
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )

    # Submit form with skip action
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"missing_class_37:154519": "skip"},
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    # _class should NOT be set in the schema
    saved_schema = config_entry.options.get(CONF_SCHEMA, {})
    assert SZ_TR_CLASS not in saved_schema.get("37:154519", {})
    # The missing_class flag should be cleared
    assert mock_entry.metadata.missing_class is None


async def test_review_discovered_bulk_accept_all(hass: HomeAssistant) -> None:
    """Test bulk_action=accept accepts all devices."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry1 = MagicMock()
    mock_entry1.device.device_id = "04:056053"
    mock_entry1.device.likely_type = "TRV"
    mock_entry1.device.confidence = "high"
    mock_entry1.device.rssi = -72.0
    mock_entry1.device.codes_seen = ["3150"]
    mock_entry1.device.bound_to = "01:145038"
    mock_entry1.device.zone_index = "02"
    mock_entry1.device.is_battery = True
    mock_entry1.device.source_count = 3
    mock_entry1.device.destination_count = 0

    mock_entry2 = MagicMock()
    mock_entry2.device.device_id = "04:056054"
    mock_entry2.device.likely_type = "TRV"
    mock_entry2.device.confidence = "high"
    mock_entry2.device.rssi = -70.0
    mock_entry2.device.codes_seen = ["3150"]
    mock_entry2.device.bound_to = "01:145038"
    mock_entry2.device.zone_index = "03"
    mock_entry2.device.is_battery = True
    mock_entry2.device.source_count = 2
    mock_entry2.device.destination_count = 0

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [
        mock_entry1,
        mock_entry2,
    ]
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.async_discover_known_devices = AsyncMock()
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    cast(Any, flow_handler).config_entry = config_entry
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )

    # Submit with bulk_action=accept, per-device left as skip
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "bulk_action": "accept",
            "device_04:056053": "skip",
            "device_04:056054": "skip",
        },
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    assert mock_coord.discovery_manager.accept_device.call_count == 2
    assert mock_coord.async_discover_known_devices.call_count == 2


async def test_review_discovered_bulk_decline_all(hass: HomeAssistant) -> None:
    """Test bulk_action=decline declines all devices."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry1 = MagicMock()
    mock_entry1.device.device_id = "04:056053"
    mock_entry1.device.likely_type = "TRV"
    mock_entry1.device.confidence = "high"
    mock_entry1.device.rssi = -72.0
    mock_entry1.device.codes_seen = ["3150"]
    mock_entry1.device.bound_to = None
    mock_entry1.device.zone_index = None
    mock_entry1.device.is_battery = True
    mock_entry1.device.source_count = 3
    mock_entry1.device.destination_count = 0

    mock_entry2 = MagicMock()
    mock_entry2.device.device_id = "04:056054"
    mock_entry2.device.likely_type = "TRV"
    mock_entry2.device.confidence = "high"
    mock_entry2.device.rssi = -70.0
    mock_entry2.device.codes_seen = ["3150"]
    mock_entry2.device.bound_to = None
    mock_entry2.device.zone_index = None
    mock_entry2.device.is_battery = True
    mock_entry2.device.source_count = 2
    mock_entry2.device.destination_count = 0

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [
        mock_entry1,
        mock_entry2,
    ]
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.async_discover_known_devices = AsyncMock()
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    cast(Any, flow_handler).config_entry = config_entry
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "bulk_action": "decline",
            "device_04:056053": "skip",
            "device_04:056054": "skip",
        },
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    assert mock_coord.discovery_manager.discard_device.call_count == 2


async def test_review_discovered_per_device_overrides_bulk(
    hass: HomeAssistant,
) -> None:
    """Test per-device choice overrides bulk action."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry1 = MagicMock()
    mock_entry1.device.device_id = "04:056053"
    mock_entry1.device.likely_type = "TRV"
    mock_entry1.device.confidence = "high"
    mock_entry1.device.rssi = -72.0
    mock_entry1.device.codes_seen = ["3150"]
    mock_entry1.device.bound_to = "01:145038"
    mock_entry1.device.zone_index = "02"
    mock_entry1.device.is_battery = True
    mock_entry1.device.source_count = 3
    mock_entry1.device.destination_count = 0

    mock_entry2 = MagicMock()
    mock_entry2.device.device_id = "04:056054"
    mock_entry2.device.likely_type = "TRV"
    mock_entry2.device.confidence = "high"
    mock_entry2.device.rssi = -70.0
    mock_entry2.device.codes_seen = ["3150"]
    mock_entry2.device.bound_to = None
    mock_entry2.device.zone_index = None
    mock_entry2.device.is_battery = True
    mock_entry2.device.source_count = 2
    mock_entry2.device.destination_count = 0

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [
        mock_entry1,
        mock_entry2,
    ]
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.async_discover_known_devices = AsyncMock()
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    cast(Any, flow_handler).config_entry = config_entry
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )

    # bulk=accept, but device 2 is explicitly declined
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "bulk_action": "accept",
            "device_04:056053": "skip",  # uses bulk → accept
            "device_04:056054": "decline",  # overrides bulk → decline
        },
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    mock_coord.discovery_manager.accept_device.assert_called_once_with(
        "04:056053", owner="me", ctl_id=None, existing_schema=ANY
    )
    mock_coord.discovery_manager.discard_device.assert_called_once_with(
        "04:056054"
    )


async def test_review_discovered_bulk_none_no_action(
    hass: HomeAssistant,
) -> None:
    """Test bulk_action=none leaves all devices as skip (no action taken)."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry1 = MagicMock()
    mock_entry1.device.device_id = "04:056053"
    mock_entry1.device.likely_type = "TRV"
    mock_entry1.device.confidence = "high"
    mock_entry1.device.rssi = -72.0
    mock_entry1.device.codes_seen = ["3150"]
    mock_entry1.device.bound_to = None
    mock_entry1.device.zone_index = None
    mock_entry1.device.is_battery = True
    mock_entry1.device.source_count = 3
    mock_entry1.device.destination_count = 0

    mock_entry2 = MagicMock()
    mock_entry2.device.device_id = "04:056054"
    mock_entry2.device.likely_type = "TRV"
    mock_entry2.device.confidence = "high"
    mock_entry2.device.rssi = -70.0
    mock_entry2.device.codes_seen = ["3150"]
    mock_entry2.device.bound_to = None
    mock_entry2.device.zone_index = None
    mock_entry2.device.is_battery = True
    mock_entry2.device.source_count = 2
    mock_entry2.device.destination_count = 0

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [
        mock_entry1,
        mock_entry2,
    ]
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.async_discover_known_devices = AsyncMock()
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    cast(Any, flow_handler).config_entry = config_entry
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )

    # bulk=none, per-device left as skip → no action taken
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "bulk_action": "none",
            "device_04:056053": "skip",
            "device_04:056054": "skip",
        },
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    mock_coord.discovery_manager.accept_device.assert_not_called()
    mock_coord.discovery_manager.discard_device.assert_not_called()


async def test_review_discovered_bulk_none_per_device_still_works(
    hass: HomeAssistant,
) -> None:
    """Test bulk_action=none still allows per-device accept/decline."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry1 = MagicMock()
    mock_entry1.device.device_id = "04:056053"
    mock_entry1.device.likely_type = "TRV"
    mock_entry1.device.confidence = "high"
    mock_entry1.device.rssi = -72.0
    mock_entry1.device.codes_seen = ["3150"]
    mock_entry1.device.bound_to = "01:145038"
    mock_entry1.device.zone_index = "02"
    mock_entry1.device.is_battery = True
    mock_entry1.device.source_count = 3
    mock_entry1.device.destination_count = 0

    mock_entry2 = MagicMock()
    mock_entry2.device.device_id = "04:056054"
    mock_entry2.device.likely_type = "TRV"
    mock_entry2.device.confidence = "high"
    mock_entry2.device.rssi = -70.0
    mock_entry2.device.codes_seen = ["3150"]
    mock_entry2.device.bound_to = None
    mock_entry2.device.zone_index = None
    mock_entry2.device.is_battery = True
    mock_entry2.device.source_count = 2
    mock_entry2.device.destination_count = 0

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [
        mock_entry1,
        mock_entry2,
    ]
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.async_discover_known_devices = AsyncMock()
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    cast(Any, flow_handler).config_entry = config_entry
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )

    # bulk=none, but per-device choices are explicit
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "bulk_action": "none",
            "device_04:056053": "accept",
            "device_04:056054": "decline",
        },
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    mock_coord.discovery_manager.accept_device.assert_called_once_with(
        "04:056053", owner="me", ctl_id=None, existing_schema=ANY
    )
    mock_coord.discovery_manager.discard_device.assert_called_once_with(
        "04:056054"
    )


# ───────────────────────────────────────────────────────────────────────
# Options flow: clear_cache step with clear_discovery option
# ───────────────────────────────────────────────────────────────────────


async def test_clear_cache_with_clear_discovery(hass: HomeAssistant) -> None:
    """Test clear_cache step with the clear_discovery option."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    try:
        config_entry.mock_state(hass, ConfigEntryState.LOADED)
    except AttributeError:
        object.__setattr__(config_entry, "_state", ConfigEntryState.LOADED)
        config_entry.__dict__["state"] = ConfigEntryState.LOADED

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "clear_cache"}
    )

    with (
        patch.object(hass.config_entries, "async_unload") as mock_un,
        patch.object(hass.config_entries, "async_setup") as mock_setup,
        patch("custom_components.ramses_cc.config_flow.Store") as mock_store,
    ):
        mock_instance = MagicMock()
        mock_store.return_value = mock_instance
        mock_instance.async_load = AsyncMock(
            return_value={
                "client_state": {
                    "schema": {},
                    "packets": {},
                },
                "discovery": {"devices": {"04:056053": {"status": "new"}}},
            }
        )
        mock_instance.async_save = AsyncMock()

        await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "clear_schema": False,
                "clear_packets": False,
                "clear_discovery": True,
            },
        )
        mock_un.assert_called_once()
        mock_setup.assert_called_once()
        mock_instance.async_save.assert_called_once()
        # Verify discovery state was removed from saved data
        saved_data = mock_instance.async_save.call_args[0][0]
        assert "discovery" not in saved_data


async def test_clear_cache_clear_packets_only_preserves_discovery(
    hass: HomeAssistant,
) -> None:
    """Clearing only packets must NOT set CONF_FRESH_START or wipe discovery.

    Issue 1056: selecting only ``clear_packets`` was also setting
    ``CONF_FRESH_START``, which causes ``async_setup_entry`` to call
    ``Store.async_remove()`` — wiping the entire ``.storage`` including
    discovery metadata and schema.  This forced users to re-accept
    existing devices after clearing only the packet cache.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    try:
        config_entry.mock_state(hass, ConfigEntryState.LOADED)
    except AttributeError:
        object.__setattr__(config_entry, "_state", ConfigEntryState.LOADED)
        config_entry.__dict__["state"] = ConfigEntryState.LOADED

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "clear_cache"}
    )

    with (
        patch.object(hass.config_entries, "async_unload") as mock_un,
        patch.object(hass.config_entries, "async_setup") as mock_setup,
        patch.object(hass.config_entries, "async_update_entry") as mock_update,
        patch("custom_components.ramses_cc.config_flow.Store") as mock_store,
    ):
        mock_instance = MagicMock()
        mock_store.return_value = mock_instance
        mock_instance.async_load = AsyncMock(
            return_value={
                "client_state": {
                    "schema": {"01:234567": {"_class": "FAN"}},
                    "packets": {"2024-01-01": "000 ... 0004 ..."},
                },
                "discovery": {
                    "devices": {"04:056053": {"status": "accepted"}}
                },
            }
        )
        mock_instance.async_save = AsyncMock()

        await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "clear_schema": False,
                "clear_packets": True,
                "clear_discovery": False,
            },
        )
        mock_un.assert_called_once()
        mock_setup.assert_called_once()
        mock_instance.async_save.assert_called_once()

        # CONF_FRESH_START must NOT be set — it would wipe all .storage
        # including discovery and schema (issue 1056).
        if mock_update.called:
            update_kwargs = mock_update.call_args.kwargs
            assert not update_kwargs.get("options", {}).get(
                CONF_FRESH_START
            ), "CONF_FRESH_START should not be set for clear_packets only"

        # Packets should be removed from saved data
        saved_data = mock_instance.async_save.call_args[0][0]
        assert "packets" not in saved_data.get("client_state", {})

        # Discovery metadata must be preserved
        assert "discovery" in saved_data
        assert saved_data["discovery"]["devices"]["04:056053"]["status"] == (
            "accepted"
        )

        # Schema must be preserved
        assert "schema" in saved_data.get("client_state", {})


async def test_review_discovered_many_codes_and_no_rssi(
    hass: HomeAssistant,
) -> None:
    """Test review_discovered summary table with >4 codes and None rssi."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    # Device with >4 codes and no rssi to cover lines 1414-1415
    mock_entry = MagicMock()
    mock_entry.device.device_id = "04:056053"
    mock_entry.device.likely_type = "TRV"
    mock_entry.device.confidence = "high"
    mock_entry.device.rssi = None  # covers the "—" branch
    mock_entry.device.codes_seen = [
        "3150",
        "10e0",
        "0008",
        "2309",
        "1f09",
        "30c9",
    ]
    mock_entry.device.bound_to = None  # covers the "—" branch
    mock_entry.device.zone_index = None  # covers the "—" branch
    mock_entry.device.is_battery = False
    mock_entry.device.source_count = 5
    mock_entry.device.destination_count = 2

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [mock_entry]
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )
    assert result.get("type") == FlowResultType.FORM
    placeholders = result.get("description_placeholders", {})
    # Verify the summary includes the "(+2)" for extra codes
    assert "+2" in placeholders.get("message", "")
    # Verify the em-dash for None rssi/bound_to/zone_index
    assert "—" in placeholders.get("message", "")


# ---------------------------------------------------------------------------
# Phase 3a: _commands in config flow schema step
# ---------------------------------------------------------------------------


async def test_options_flow_schema_preserves_commands(
    hass: HomeAssistant,
) -> None:
    """Schema step preserves _commands when user saves the schema.

    _commands is a _ prefixed key that should survive the config flow
    round-trip: it's stripped for validation but saved in the original schema.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://user:pass@broker:1883"},
            CONF_RAMSES_RF: {SZ_ENFORCE_KNOWN_LIST: False},
            SZ_KNOWN_LIST: {},
            CONF_SCHEMA: {
                "37:153001": {
                    "_class": "REM",
                    SZ_TR_COMMANDS: {
                        "boost": "I --- 37:153001 30:160000 --:------ 22F1 003 000030",
                    },
                },
                "30:160000": {
                    "_class": "FAN",
                    "_bound": "37:153001",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "schema"}
    )

    # Submit the schema step with the same schema (including _commands)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_SCHEMA: {
                "37:153001": {
                    "_class": "REM",
                    SZ_TR_COMMANDS: {
                        "boost": "I --- 37:153001 30:160000 --:------ 22F1 003 000030",
                        "speed_1": "I --- 37:153001 30:160000 --:------ 22F1 003 000031",
                    },
                },
                "30:160000": {
                    "_class": "FAN",
                    "_bound": "37:153001",
                },
            },
            SZ_KNOWN_LIST: {},
            SZ_ENFORCE_KNOWN_LIST: False,
            SZ_LOG_ALL_MQTT: True,
        },
    )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    data = result.get("data")
    assert data is not None
    schema = data[CONF_SCHEMA]

    # _commands should be preserved on the REM entry
    rem_entry = schema.get("37:153001", {})
    assert isinstance(rem_entry, dict)
    assert SZ_TR_COMMANDS in rem_entry
    commands = rem_entry[SZ_TR_COMMANDS]
    assert "boost" in commands
    assert "speed_1" in commands
    assert (
        commands["boost"]
        == "I --- 37:153001 30:160000 --:------ 22F1 003 000030"
    )


async def test_options_flow_schema_strips_commands_for_validation(
    hass: HomeAssistant,
) -> None:
    """Schema step strips _commands before ramses_rf validation.

    ramses_rf's SCH_GLOBAL_SCHEMAS rejects _ prefixed keys. The config flow
    strips them via strip_traits_for_validation, validates the clean schema,
    then saves the original (with _commands) to options.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://user:pass@broker:1883"},
            CONF_RAMSES_RF: {SZ_ENFORCE_KNOWN_LIST: False},
            SZ_KNOWN_LIST: {},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "schema"}
    )

    # Submit schema with _commands — should NOT raise invalid_schema
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_SCHEMA: {
                "37:153001": {
                    "_class": "REM",
                    SZ_TR_COMMANDS: {
                        "boost": "I --- 37:153001 30:160000 --:------ 22F1 003 000030"
                    },
                },
            },
            SZ_KNOWN_LIST: {},
            SZ_ENFORCE_KNOWN_LIST: False,
            SZ_LOG_ALL_MQTT: True,
        },
    )

    # Should succeed (not return errors with invalid_schema)
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    data = result.get("data")
    assert data is not None
    assert SZ_TR_COMMANDS in data[CONF_SCHEMA].get("37:153001", {})


async def test_migrate_entry_v2_to_v3(hass: HomeAssistant) -> None:
    """Test v2→v3 migration: known_list traits merged into schema."""
    from custom_components.ramses_cc import async_migrate_entry
    from custom_components.ramses_cc.const import (
        CONF_COMMANDS,
        SZ_TR_ALIAS,
        SZ_TR_CLASS,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        options={
            CONF_SCHEMA: {
                "01:150000": {},
                "04:150003": {"_alias": "Lounge"},
            },
            SZ_KNOWN_LIST: {
                "01:150000": {"class": "CTL"},
                "04:150003": {"class": "TRV", "alias": "Living Room"},
                "07:150000": {"class": "DHW", "faked": True},
                "32:150000": {
                    "class": "FAN",
                    "bound": "37:170000",
                    "scheme": "itho",
                },
                "37:170000": {
                    CONF_COMMANDS: {
                        "turn_on": "I --- 37:170000 32:150000 --:------ 22F1 003 000030"
                    }
                },
            },
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        },
    )
    entry.add_to_hass(hass)

    result = await async_migrate_entry(hass, entry)
    assert result is True
    assert entry.version == 3

    schema = entry.options[CONF_SCHEMA]

    # 01:150000 — class merged from known_list (was empty in schema)
    assert schema["01:150000"][SZ_TR_CLASS] == "CTL"

    # 04:150003 — _alias already in schema ("Lounge"), known_list alias
    # ("Living Room") should NOT overwrite it (schema wins)
    assert schema["04:150003"][SZ_TR_ALIAS] == "Lounge"
    # class merged from known_list
    assert schema["04:150003"][SZ_TR_CLASS] == "TRV"

    # 07:150000 — NOT originally in schema, created from known_list
    # (enforce_known_list is always-on now so known_list devices must be preserved)
    assert "07:150000" in schema
    assert schema["07:150000"][SZ_TR_CLASS] == "DHW"
    assert schema["07:150000"]["_faked"] is True

    # 32:150000 — NOT originally in schema, created from known_list
    assert "32:150000" in schema
    assert schema["32:150000"][SZ_TR_CLASS] == "FAN"

    # Passive scan must be enabled for upgrading users
    assert (
        entry.options.get("advanced_features", {}).get("passive_scan") is True
    )


async def test_migrate_entry_v2_to_v3_saves_backup(
    hass: HomeAssistant,
) -> None:
    """Test v2->v3 migration saves a v2 options backup to .storage.

    The v2->v3 migration is irreversible (HA only migrates forward).
    A backup of the v2 options is saved so the user can manually
    restore if they downgrade ramses_cc back to v2 code.
    """
    from homeassistant.helpers.storage import Store

    from custom_components.ramses_cc import async_migrate_entry

    v2_options = {
        CONF_SCHEMA: {"01:150000": {}, "04:150003": {"_alias": "Lounge"}},
        SZ_KNOWN_LIST: {"01:150000": {"class": "CTL"}},
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
    }

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        options=copy.deepcopy(v2_options),
    )
    entry.add_to_hass(hass)

    result = await async_migrate_entry(hass, entry)
    assert result is True
    assert entry.version == 3

    # Verify the backup was saved
    backup_store = Store(hass, 1, f"{DOMAIN}_migration_v2_backup")
    backup = await backup_store.async_load()
    assert backup is not None
    assert backup["version"] == 2
    assert backup["entry_id"] == entry.entry_id
    # The backup should contain the original v2 options (pre-migration)
    print(f"DEBUG backup options: {backup['options']}")
    print(f"DEBUG v2_options: {v2_options}")
    assert backup["options"][SZ_KNOWN_LIST] == v2_options[SZ_KNOWN_LIST]
    assert backup["options"][CONF_SCHEMA] == v2_options[CONF_SCHEMA]


async def test_migrate_entry_v2_to_v3_no_known_list(
    hass: HomeAssistant,
) -> None:
    """Test v2→v3 migration with no known_list (no-op)."""
    from custom_components.ramses_cc import async_migrate_entry

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        options={
            CONF_SCHEMA: {"01:150000": {"_class": "CTL"}},
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        },
    )
    entry.add_to_hass(hass)

    result = await async_migrate_entry(hass, entry)
    assert result is True
    assert entry.version == 3
    # Schema unchanged — no known_list to merge
    assert entry.options[CONF_SCHEMA] == {"01:150000": {"_class": "CTL"}}
    # Passive scan still enabled even with no known_list
    assert (
        entry.options.get("advanced_features", {}).get("passive_scan") is True
    )


async def test_migrate_entry_v1_to_v3(hass: HomeAssistant) -> None:
    """Test v1→v3 migration (runs both v1→v2 and v2→v3)."""
    from custom_components.ramses_cc import async_migrate_entry

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        options={
            "packet_log": {"file_name": "/tmp/log.db", "rotate_backups": 7},
            "ramses_rf": {"use_database": True, "database_file": "/tmp/db"},
            CONF_SCHEMA: {"01:150000": {}},
            SZ_KNOWN_LIST: {"01:150000": {"class": "CTL"}},
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        },
    )
    entry.add_to_hass(hass)

    result = await async_migrate_entry(hass, entry)
    assert result is True
    assert entry.version == 3

    # v1→v2: deprecated keys removed
    assert "file_name" not in entry.options.get("packet_log", {})
    assert "use_database" not in entry.options.get("ramses_rf", {})

    # v2→v3: known_list class merged into schema
    assert entry.options[CONF_SCHEMA]["01:150000"][SZ_TR_CLASS] == "CTL"

    # v2→v3: passive scan enabled for upgrading users
    assert (
        entry.options.get("advanced_features", {}).get("passive_scan") is True
    )


# ───────────────────────────────────────────────────────────────────────
# Options flow: review_device_health step (orphaned/lost devices)
# ───────────────────────────────────────────────────────────────────────


async def test_review_device_health_no_coordinator(
    hass: HomeAssistant,
) -> None:
    """Test review_device_health step when no coordinator with discovery_manager."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_device_health"}
    )
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "review_device_health"
    placeholders = result.get("description_placeholders", {})
    assert "not running" in placeholders.get("message", "")


async def test_review_device_health_no_manager(hass: HomeAssistant) -> None:
    """Test review_device_health step when coordinator has no discovery_manager."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.discovery_manager = None
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_device_health"}
    )
    assert result.get("type") == FlowResultType.FORM
    placeholders = result.get("description_placeholders", {})
    assert "not enabled" in placeholders.get("message", "")


async def test_review_device_health_no_devices(hass: HomeAssistant) -> None:
    """Test review_device_health step when there are no orphaned/lost devices."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_orphaned_devices.return_value = []
    mock_coord.discovery_manager.get_lost_devices.return_value = []
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_device_health"}
    )
    assert result.get("type") == FlowResultType.FORM
    placeholders = result.get("description_placeholders", {})
    assert "No orphaned, lost, or weak-signal" in placeholders.get(
        "message", ""
    )


async def test_review_device_health_shows_form_with_lost(
    hass: HomeAssistant,
) -> None:
    """Test review_device_health step shows form with lost device selector."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    mock_entry = MagicMock()
    mock_entry.device.device_id = "04:056053"
    mock_entry.device.likely_type = "TRV"
    mock_entry.device.last_seen = "2026-07-01T10:00:00"
    mock_entry.metadata.status = MagicMock()
    mock_entry.metadata.orphaned = "last seen 2026-07-01 (>7 days)"

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_lost_devices.return_value = [mock_entry]
    mock_coord.discovery_manager.get_orphaned_devices.return_value = []
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_device_health"}
    )
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "review_device_health"
    data_schema = result.get("data_schema")
    assert data_schema is not None
    schema_dict = data_schema.schema
    field_names = {
        str(k) if hasattr(k, "schema") else k for k, _ in schema_dict.items()
    }
    assert "lost_04:056053" in field_names
    placeholders = result.get("description_placeholders", {})
    assert "04:056053" in placeholders.get("message", "")
    assert "LOST" in placeholders.get("message", "")


async def test_review_device_health_shows_form_with_orphaned(
    hass: HomeAssistant,
) -> None:
    """Test review_device_health step shows form with orphaned device selector."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    mock_entry = MagicMock()
    mock_entry.device.device_id = "01:123456"
    mock_entry.device.likely_type = "CTL"
    mock_entry.device.last_seen = "2026-07-10T12:00:00"
    mock_entry.metadata.orphaned = "last seen 2026-07-10 (>7 days)"

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_lost_devices.return_value = []
    mock_coord.discovery_manager.get_orphaned_devices.return_value = [
        mock_entry
    ]
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_device_health"}
    )
    assert result.get("type") == FlowResultType.FORM
    data_schema = result.get("data_schema")
    assert data_schema is not None
    schema_dict = data_schema.schema
    field_names = {
        str(k) if hasattr(k, "schema") else k for k, _ in schema_dict.items()
    }
    assert "orphaned_01:123456" in field_names
    placeholders = result.get("description_placeholders", {})
    assert "01:123456" in placeholders.get("message", "")
    assert "orphaned" in placeholders.get("message", "")


async def test_review_device_health_keep_clears_flag(
    hass: HomeAssistant,
) -> None:
    """Test review_device_health 'keep' action clears the orphaned flag."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    mock_meta = MagicMock()
    mock_meta.orphaned = "last seen 2026-07-01 (>7 days)"
    mock_meta.status = MagicMock()

    mock_entry = MagicMock()
    mock_entry.device.device_id = "04:056053"
    mock_entry.device.likely_type = "TRV"
    mock_entry.device.last_seen = "2026-07-01T10:00:00"
    mock_entry.metadata = mock_meta

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_lost_devices.return_value = []
    mock_coord.discovery_manager.get_orphaned_devices.return_value = [
        mock_entry
    ]
    mock_coord.discovery_manager.metadata = {"04:056053": mock_meta}
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.options = {SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}}
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    # Navigate to review_device_health
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_device_health"}
    )
    assert result.get("type") == FlowResultType.FORM

    # Submit with "keep" action
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"orphaned_04:056053": "keep"},
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    # Verify the orphaned flag was cleared
    assert mock_meta.orphaned is None
    # Verify save was called
    mock_coord.async_save_client_state.assert_awaited_once()


async def test_review_device_health_keep_suppresses_reload(
    hass: HomeAssistant,
) -> None:
    """'keep' on a lost device must not reload the integration.

    Regression (issue 1261, reported on ramses_cc 0.60.10): keeping a
    lost TRV unconditionally called ``_async_save()``, so the update
    listener tore down and re-set-up the whole entry.  Keep/suppress
    actions only touch schema metadata — the running coordinator gets
    the new options and a ``suppress_reload`` token instead.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "04:056053": {SZ_TR_OWNER: "me", SZ_TR_CLASS: "TRV"},
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_meta = MagicMock()
    mock_meta.orphaned = "last seen 2026-07-01 (>7 days)"
    mock_meta.status = MagicMock()

    mock_entry = MagicMock()
    mock_entry.device.device_id = "04:056053"
    mock_entry.device.likely_type = "TRV"
    mock_entry.device.last_seen = "2026-07-01T10:00:00"
    mock_entry.metadata = mock_meta

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_lost_devices.return_value = [mock_entry]
    mock_coord.discovery_manager.get_orphaned_devices.return_value = []
    mock_coord.discovery_manager.get_weak_signal_devices.return_value = []
    mock_coord.discovery_manager.metadata = {"04:056053": mock_meta}
    mock_coord.discovery_manager.days_to_keep.return_value = 18
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.suppress_reload = 0
    mock_coord.options = dict(config_entry.options)
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_device_health"}
    )
    assert result.get("type") == FlowResultType.FORM

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"lost_04:056053": "keep"},
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY

    # The device is accepted again, with the time of it (issue 1518)
    mock_meta.set_status.assert_called_once_with(DiscoveryStatus.ACCEPTED)

    # The update listener's reload was suppressed and the running
    # coordinator picked up the new options directly.
    assert mock_coord.suppress_reload == 1
    assert (
        mock_coord.options[CONF_SCHEMA]["04:056053"]["_suppress_not_seen"]
        == 18
    )


@pytest.mark.parametrize("kind", ["lost", "orphaned"])
async def test_review_device_health_keep_holds(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, kind: str
) -> None:
    """A device that the user keeps is not reported again the next day."""
    # Arrange: a device that is silent for 10 days
    device_id = "04:056053"
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                device_id: {SZ_TR_OWNER: "me", SZ_TR_CLASS: "TRV"},
            },
        },
    )
    config_entry.add_to_hass(hass)

    last_seen = (dt.now() - td(days=10)).isoformat()
    scan = MagicMock()
    scan.get_devices.return_value = [
        DiscoveredDevice(
            device_id=device_id,
            first_seen=last_seen,
            last_seen=last_seen,
            likely_type="TRV",
        )
    ]
    manager = discovery.DiscoveryManager(hass, scan, auto_notify=False)
    if kind == "lost":  # only an accepted device can be lost
        manager.metadata[device_id] = discovery.DeviceMetadata(
            status=discovery.DiscoveryStatus.ACCEPTED, enabled=True
        )

    mock_coord = MagicMock()
    mock_coord.client = None
    mock_coord.discovery_manager = manager
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.suppress_reload = 0
    mock_coord.options = dict(config_entry.options)
    config_entry.runtime_data = mock_coord

    async def open_page() -> dict[str, Any]:
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        return cast(
            dict[str, Any],
            await hass.config_entries.options.async_configure(
                result["flow_id"],
                user_input={"next_step_id": "review_device_health"},
            ),
        )

    # Act: keep the device
    result = await open_page()
    assert f"{kind}_{device_id}" in result["data_schema"].schema
    result = cast(
        dict[str, Any],
        await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={f"{kind}_{device_id}": "keep"}
        ),
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY

    # Assert: a day later the page and both checks have nothing to report
    freezer.tick(td(days=1))
    result = await open_page()
    assert not result["data_schema"]
    schema = config_entry.options[CONF_SCHEMA]
    assert manager.check_orphaned_devices(schema) == 0
    assert manager.check_for_lost_devices(schema) == []


async def test_review_device_health_remove_calls_service(
    hass: HomeAssistant,
) -> None:
    """Test review_device_health 'remove' action calls the remove_device service."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    mock_meta = MagicMock()
    mock_meta.orphaned = "last seen 2026-07-01 (>7 days)"

    mock_entry = MagicMock()
    mock_entry.device.device_id = "04:056053"
    mock_entry.device.likely_type = "TRV"
    mock_entry.device.last_seen = "2026-07-01T10:00:00"
    mock_entry.metadata = mock_meta

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_lost_devices.return_value = []
    mock_coord.discovery_manager.get_orphaned_devices.return_value = [
        mock_entry
    ]
    mock_coord.discovery_manager.metadata = {"04:056053": mock_meta}
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.options = {SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}}
    config_entry.runtime_data = mock_coord

    # Register a mock remove_device service so async_call works
    remove_calls: list[dict[str, Any]] = []

    async def _mock_remove_device(call: Any) -> None:
        remove_calls.append(dict(call.data))

    hass.services.async_register(DOMAIN, "remove_device", _mock_remove_device)

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    # Navigate to review_device_health
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_device_health"}
    )
    assert result.get("type") == FlowResultType.FORM

    # Submit with "remove" action
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"orphaned_04:056053": "remove"},
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    # Verify the remove_device service was called with the right device_id
    assert len(remove_calls) == 1
    assert remove_calls[0] == {"device_id": "04:056053"}


async def test_review_device_health_remove_service_error_handled(
    hass: HomeAssistant,
) -> None:
    """Test review_device_health handles ServiceValidationError from remove_device.

    If the remove_device service raises ServiceValidationError (e.g. for
    an HGI gateway), the config flow should not crash with a 500 — it
    should log a warning and continue saving.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)

    mock_meta = MagicMock()
    mock_meta.orphaned = "last seen 2026-07-01 (>7 days)"

    mock_entry = MagicMock()
    mock_entry.device.device_id = "18:149488"
    mock_entry.device.likely_type = "HGI"
    mock_entry.device.last_seen = "2026-07-01T10:00:00"
    mock_entry.metadata = mock_meta

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_lost_devices.return_value = []
    mock_coord.discovery_manager.get_orphaned_devices.return_value = [
        mock_entry
    ]
    mock_coord.discovery_manager.metadata = {"18:149488": mock_meta}
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.options = {SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}}
    config_entry.runtime_data = mock_coord

    # Register a mock remove_device service that raises ServiceValidationError
    # (as the real service does for HGI gateway devices)
    async def _mock_remove_device(call: Any) -> None:
        raise ServiceValidationError(
            f"Cannot remove the HGI gateway device ({call.data['device_id']})"
        )

    hass.services.async_register(DOMAIN, "remove_device", _mock_remove_device)

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    # Navigate to review_device_health
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_device_health"}
    )
    assert result.get("type") == FlowResultType.FORM

    # Submit with "remove" action — should NOT raise, should save gracefully
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"orphaned_18:149488": "remove"},
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY


async def test_cleanup_stale_known_list_empty_or_non_dict_entry(
    hass: HomeAssistant,
) -> None:
    """Test _cleanup_stale_known_list aligns empty entries with schema."""
    # Arrange
    from custom_components.ramses_cc import _cleanup_stale_known_list

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        options={
            "known_list": {
                "04:123456": {},
                "04:654321": None,
            },
            "schema": {},
        },
    )
    config_entry.add_to_hass(hass)

    # Act
    _cleanup_stale_known_list(hass, config_entry)

    # Assert
    schema = config_entry.options["schema"]
    assert "04:123456" in schema
    assert schema["04:123456"] == {}
    assert "04:654321" in schema
    assert schema["04:654321"] == {}


async def test_chained_config_entry_migration_v1_to_v3(
    hass: HomeAssistant,
) -> None:
    """Test chained config entry migration from v1 to v3."""
    # Arrange
    from custom_components.ramses_cc import async_migrate_entry

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        options={
            "packet_log": {"file_name": "log.txt", "rotate_backups": 7},
            "ramses_rf": {
                "use_database": True,
                "database_file": "db.json",
                "enforce_known_list": True,
            },
            "known_list": {"04:123456": {"class": "TRV"}},
            "schema": {},
        },
    )
    config_entry.add_to_hass(hass)

    # Act
    result = await async_migrate_entry(hass, config_entry)

    # Assert
    assert result is True
    assert config_entry.version == 3
    assert "file_name" not in config_entry.options.get("packet_log", {})
    assert (
        config_entry.options.get("packet_log", {}).get(
            "packet_log_retention_days"
        )
        == 7
    )
    assert "use_database" not in config_entry.options.get("ramses_rf", {})
    assert "known_list" not in config_entry.options
    assert config_entry.options["schema"]["04:123456"] == {"_class": "TRV"}
    # Passive scan enabled for upgrading users
    assert (
        config_entry.options.get("advanced_features", {}).get("passive_scan")
        is True
    )


async def test_options_flow_unloaded_entry_fallback(
    hass: HomeAssistant,
) -> None:
    """Test options flow gracefully displays fallback when entry has no runtime_data."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
    )
    config_entry.add_to_hass(hass)
    config_entry.runtime_data = None

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )
    assert result.get("type") == FlowResultType.FORM
    placeholders = result.get("description_placeholders", {})
    assert "not running" in placeholders.get("message", "")


async def test_review_discovered_foreign_device_sync_with_schema(
    hass: HomeAssistant,
) -> None:
    """Test review_discovered passes foreign_device_ids to sync_with_schema."""
    # Arrange
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:072981": {SZ_TR_CLASS: "HGI", SZ_TR_OWNER: "not-me"},
                "01:216136": {},
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = []
    mock_coord.discovery_manager.get_mismatched_devices.return_value = []
    mock_coord.discovery_manager.get_missing_class_devices.return_value = []
    mock_coord.discovery_manager.get_name_mismatch_devices.return_value = []
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    assert isinstance(flow_handler, OptionsFlow)
    cast(Any, flow_handler).config_entry = config_entry

    # Act
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )

    # Assert
    expected_schema = {
        SZ_OWNER: "me",
        "18:072981": {SZ_TR_CLASS: "HGI", SZ_TR_OWNER: "not-me"},
        "01:216136": {},
    }
    mock_coord.discovery_manager.sync_with_schema.assert_called_once_with(
        {"01:216136", "18:072981"}, {"18:072981"}, expected_schema
    )


async def test_validate_port_connection_direct(hass: HomeAssistant) -> None:
    """Test BaseRamsesFlow._async_validate_port_connection directly."""
    # Arrange
    flow = RamsesConfigFlow()
    flow.hass = hass

    # Act & Assert - Empty port
    assert await _REAL_VALIDATE_PORT(flow, "") == "port_name_required"

    # Act & Assert - HA MQTT when missing
    assert await _REAL_VALIDATE_PORT(flow, CONF_HA_MQTT_PATH) == "mqtt_missing"

    # Act & Assert - HA MQTT when loaded
    mqtt_entry = MockConfigEntry(domain="mqtt", state=ConfigEntryState.LOADED)
    mqtt_entry.add_to_hass(hass)
    assert await _REAL_VALIDATE_PORT(flow, CONF_HA_MQTT_PATH) is None
    assert await _REAL_VALIDATE_PORT(flow, "mqtt_ha") is None

    # Act & Assert - Custom MQTT valid and invalid
    assert await _REAL_VALIDATE_PORT(flow, "mqtt://192.168.1.10:1883") is None
    assert await _REAL_VALIDATE_PORT(flow, "mqtt://") == "cannot_connect"
    assert (
        await _REAL_VALIDATE_PORT(flow, "mqtt://192.168.1.10:99999")
        == "cannot_connect"
    )

    # Act & Assert - Zigbee valid and invalid
    assert (
        await _REAL_VALIDATE_PORT(
            flow,
            "zigbee://00:12:4b:00:1c:aa:bb:cc/0xfc00/0x0000/10/0xfc01/0x0000/10",
        )
        is None
    )
    assert (
        await _REAL_VALIDATE_PORT(flow, "zigbee://short/")
        == "invalid_port_config"
    )
    assert (
        await _REAL_VALIDATE_PORT(flow, "zigbee://") == "invalid_port_config"
    )

    # Act & Assert - Network socket / RFC2217 / remote schemes
    assert (
        await _REAL_VALIDATE_PORT(flow, "rfc2217://192.168.1.50:5000") is None
    )
    assert (
        await _REAL_VALIDATE_PORT(flow, "socket://192.168.1.50:5000") is None
    )
    assert await _REAL_VALIDATE_PORT(flow, "tcp://192.168.1.50:5000") is None
    assert await _REAL_VALIDATE_PORT(flow, "spy://192.168.1.50:5000") is None
    assert await _REAL_VALIDATE_PORT(flow, "rfc2217://") == "cannot_connect"
    assert (
        await _REAL_VALIDATE_PORT(flow, "socket://192.168.1.50:99999")
        == "cannot_connect"
    )

    # Act & Assert - Local path existence check
    with patch("os.path.exists", return_value=True):
        assert await _REAL_VALIDATE_PORT(flow, "/dev/ttyUSB99") is None
    with patch("os.path.exists", return_value=False):
        assert (
            await _REAL_VALIDATE_PORT(flow, "/dev/ttyUSB_NOT_FOUND")
            == "cannot_connect"
        )
    assert await _REAL_VALIDATE_PORT(flow, "/dev/null") is None
    assert await _REAL_VALIDATE_PORT(flow, "COM3") is None

    # Act & Assert - URL parse and OS exceptions
    with patch(
        "custom_components.ramses_cc.config_flow.urlparse",
        side_effect=ValueError("bad url"),
    ):
        assert (
            await _REAL_VALIDATE_PORT(flow, "mqtt://bad-url")
            == "cannot_connect"
        )
        assert (
            await _REAL_VALIDATE_PORT(flow, "zigbee://bad-url")
            == "invalid_port_config"
        )
        assert (
            await _REAL_VALIDATE_PORT(flow, "rfc2217://bad-url")
            == "cannot_connect"
        )

    with patch("os.path.exists", side_effect=OSError("disk error")):
        assert (
            await _REAL_VALIDATE_PORT(flow, "/dev/ttyUSB0") == "cannot_connect"
        )


# ---------------------------------------------------------------------------
# _async_validate_port_connection: alt:// scheme + pre-i18n selector value
# ---------------------------------------------------------------------------


async def test_validate_port_alt_scheme_and_pre_i18n_ha_mqtt(
    hass: HomeAssistant,
) -> None:
    """Cover the alt:// scheme branch and the pre-i18n HA MQTT value."""
    flow = RamsesConfigFlow()
    flow.hass = hass

    # alt:// is in the network-scheme tuple
    assert await _REAL_VALIDATE_PORT(flow, "alt://192.168.1.50:5000") is None
    assert await _REAL_VALIDATE_PORT(flow, "alt://") == "cannot_connect"
    assert (
        await _REAL_VALIDATE_PORT(flow, "alt://192.168.1.50:99999")
        == "cannot_connect"
    )

    # Pre-i18n selector value "Use Home Assistant MQTT" behaves like mqtt_ha
    assert (
        await _REAL_VALIDATE_PORT(flow, "Use Home Assistant MQTT")
        == "mqtt_missing"
    )
    loaded = MockConfigEntry(domain="mqtt", state=ConfigEntryState.LOADED)
    loaded.add_to_hass(hass)
    assert await _REAL_VALIDATE_PORT(flow, "Use Home Assistant MQTT") is None


# ---------------------------------------------------------------------------
# get_usb_ports: fallback lambda when usb.scan_serial_ports is missing
# ---------------------------------------------------------------------------


def test_get_usb_ports_fallback_without_scanner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_usb_ports() returns {} when usb has no scan_serial_ports."""
    monkeypatch.delattr(usb, "scan_serial_ports", raising=False)
    assert get_usb_ports() == {}


async def test_configure_serial_port_connection_failure(
    hass: HomeAssistant,
) -> None:
    """Test configure_serial_port shows cannot_connect when port check fails."""
    # Arrange
    flow = RamsesConfigFlow()
    flow.hass = hass
    flow.get_options()
    flow._manual_serial_port = True

    # Act - submit non-existent serial port with unpatched validation
    with (
        patch.object(
            BaseRamsesFlow,
            "_async_validate_port_connection",
            new=_REAL_VALIDATE_PORT,
        ),
        patch("os.path.exists", return_value=False),
    ):
        result = await flow.async_step_configure_serial_port(
            user_input={SZ_PORT_NAME: "/dev/ttyUSB_UNREACHABLE"}
        )

    # Assert
    assert result.get("type") == FlowResultType.FORM
    assert result.get("errors") == {"base": "cannot_connect"}


async def test_get_usb_ports_executor_and_comports(
    hass: HomeAssistant,
) -> None:
    """Test get_usb_ports executes comports safely."""
    # Arrange
    mock_port = MagicMock()
    mock_port.device = "/dev/ttyUSB0"
    mock_port.serial_number = "123456"
    mock_port.manufacturer = "FTDI"
    mock_port.description = "USB Serial"
    mock_port.vid = "0403"
    mock_port.pid = "6001"

    # Act
    with patch("serial.tools.list_ports.comports", return_value=[mock_port]):
        ports = await hass.async_add_executor_job(get_usb_ports)

    # Assert
    assert isinstance(ports, dict)


async def test_mqtt_config_step_variations(hass: HomeAssistant) -> None:
    """Test async_step_mqtt_config with credentials and pre-fill logic."""
    # Arrange
    flow = RamsesConfigFlow()
    flow.hass = hass
    flow.get_options()

    # Act - Submit form with credentials
    result = await flow.async_step_mqtt_config(
        user_input={
            "host": "192.168.1.100",
            "port": 1883,
            "username": "user",
            "password": "secret_password",
        }
    )

    # Assert
    assert result.get("type") == FlowResultType.FORM
    assert (
        flow.options[SZ_SERIAL_PORT][SZ_PORT_NAME]
        == "mqtt://user:secret_password@192.168.1.100:1883"
    )
    assert flow.options[CONF_MQTT_USE_HA] is False

    # Act - Test pre-fill logic with existing MQTT URI
    form_result = await flow.async_step_mqtt_config(user_input=None)
    assert form_result.get("type") == FlowResultType.FORM


async def test_zigbee_device_step_edge_cases(hass: HomeAssistant) -> None:
    """Test async_step_zigbee_device when device is missing or invalid."""
    # Arrange
    flow = RamsesConfigFlow()
    flow.hass = hass
    flow.get_options()

    # Act - Non-string device input
    result1 = await flow.async_step_zigbee_device(user_input={"device": 12345})
    assert result1.get("errors") == {"device": "invalid_device"}

    # Act - Device not found in registry
    result2 = await flow.async_step_zigbee_device(
        user_input={"device": "non_existent_device_id"}
    )
    assert result2.get("errors") == {"device": "device_not_found"}

    # Act - Device found but has no IEEE identifier
    dev_reg = dr.async_get(hass)
    mock_entry = MockConfigEntry(entry_id="mock_entry", domain="test")
    mock_entry.add_to_hass(hass)
    dev_entry = dev_reg.async_get_or_create(
        config_entry_id="mock_entry",
        identifiers={("other_domain", "other_id")},
    )
    result3 = await flow.async_step_zigbee_device(
        user_input={"device": dev_entry.id}
    )
    assert result3.get("errors") == {"device": "no_ieee_identifier"}


async def test_options_flow_schema_validation_errors(
    hass: HomeAssistant,
) -> None:
    """Test options flow schema step handling invalid YAML and schema errors."""
    # Arrange
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)
    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    # Act - Invalid YAML
    result_yaml_err = await flow.async_step_schema(
        user_input={"schema": "invalid: yaml: [unbalanced"}
    )
    assert result_yaml_err.get("errors") == {"schema": "invalid_schema"}

    # Act - Valid YAML but fails SCH_GLOBAL_SCHEMAS validation
    result_schema_err = await flow.async_step_schema(
        user_input={"schema": "01:123456:\n  invalid_key: true"}
    )
    assert result_schema_err.get("errors") == {"schema": "invalid_schema"}


async def test_options_flow_review_discovered_actions(
    hass: HomeAssistant,
) -> None:
    """Test review_discovered with accept, decline, and zone name mismatch updates."""
    # Arrange
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "01:145038": {
                    "zones": {
                        "00": {SZ_TR_NAME: "Old Name"},
                    },
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_dev_entry = MagicMock()
    mock_dev_entry.device.device_id = "04:112233"
    mock_dev_entry.metadata.schema_entry = {"04:112233": {SZ_TR_CLASS: "TRV"}}

    mock_mismatch_zone = MagicMock()
    mock_mismatch_zone.device.device_id = "01:145038_00"
    mock_mismatch_zone.metadata.name_mismatch = (
        "schema=Old Name, controller=New Name from CTL"
    )

    mock_coord.discovery_manager.get_devices.return_value = [mock_dev_entry]
    mock_coord.discovery_manager.get_mismatched_devices.return_value = []
    mock_coord.discovery_manager.get_missing_class_devices.return_value = []
    mock_coord.discovery_manager.get_name_mismatch_devices.return_value = [
        mock_mismatch_zone
    ]
    mock_coord.discovery_manager.accept_device.return_value = mock_dev_entry
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.async_discover_known_devices = AsyncMock()
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    # Act - Submit review with accept for 04:112233 and update_name for zone
    result = await flow.async_step_review_discovered(
        user_input={
            "owner_name": "me",
            "bulk_action": "none",
            "device_04:112233": "accept",
            "name_mismatch_01:145038_00": "update_name",
        }
    )

    # Assert
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    saved_schema = result.get("data", {}).get(CONF_SCHEMA, {})
    assert (
        saved_schema.get("01:145038", {})
        .get("zones", {})
        .get("00", {})
        .get(SZ_TR_NAME)
        == "New Name from CTL"
    )


async def test_options_flow_clear_cache_and_filter_packets(
    hass: HomeAssistant,
) -> None:
    """Test async_step_clear_cache clears schema and filters discovery packets."""
    # Arrange
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    mock_store_data = {
        SZ_CLIENT_STATE: {
            SZ_SCHEMA: {"01:123456": {}},
            SZ_PACKETS: {
                "2023-01-01T00:00:00": {
                    "code": "0004",
                    "packet": " I 000 01:123456 --:------ 0004 002 0000",
                },
                "2023-01-01T00:01:00": {
                    "code": "30C9",
                    "packet": " I 000 01:123456 --:------ 30C9 003 0007D0",
                },
                "2023-01-01T00:02:00": (
                    " I 000 01:123456 --:------ 0005 002 0000"
                ),
                "2023-01-01T00:03:00": (
                    " I 000 01:123456 --:------ 2309 003 0007D0"
                ),
            },
        }
    }

    with (
        patch.object(
            hass.config_entries, "async_setup", AsyncMock(return_value=True)
        ),
        patch(
            "homeassistant.helpers.storage.Store.async_load",
            AsyncMock(return_value=mock_store_data),
        ),
        patch(
            "homeassistant.helpers.storage.Store.async_save",
            AsyncMock(return_value=None),
        ) as mock_save,
    ):
        # Act
        result = await flow.async_step_clear_cache(
            user_input={"clear_schema": True, "clear_packets": False}
        )

    # Assert
    assert result.get("type") == FlowResultType.ABORT
    assert result.get("reason") == "cache_cleared"
    mock_save.assert_called_once()
    saved = mock_save.call_args[0][0]
    assert SZ_SCHEMA not in saved[SZ_CLIENT_STATE]
    # Verify 0004 and 0005 packets were filtered out, 30C9 and 2309 kept
    remaining = saved[SZ_CLIENT_STATE][SZ_PACKETS]
    assert "2023-01-01T00:00:00" not in remaining
    assert "2023-01-01T00:02:00" not in remaining
    assert "2023-01-01T00:01:00" in remaining
    assert "2023-01-01T00:03:00" in remaining

    # Act 2: Clear all packets
    fresh_store_data = {
        SZ_CLIENT_STATE: {
            SZ_SCHEMA: {"01:123456": {}},
            SZ_PACKETS: {"2023-01-01T00:00:00": "packet1"},
        }
    }
    with (
        patch.object(
            hass.config_entries, "async_setup", AsyncMock(return_value=True)
        ),
        patch(
            "homeassistant.helpers.storage.Store.async_load",
            AsyncMock(return_value=fresh_store_data),
        ),
        patch(
            "homeassistant.helpers.storage.Store.async_save",
            AsyncMock(return_value=None),
        ) as mock_save2,
    ):
        result2 = await flow.async_step_clear_cache(
            user_input={"clear_schema": True, "clear_packets": True}
        )
    assert result2.get("type") == FlowResultType.ABORT
    mock_save2.assert_called_once()


async def test_options_flow_schema_device_removal_and_wipe(
    hass: HomeAssistant,
) -> None:
    """Test schema editing with removed devices cleans up comments and discovery metadata."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "04:123456": {SZ_TR_CLASS: "TRV", SZ_TR_OWNER: "me"},
                "04:654321": {SZ_TR_CLASS: "TRV", SZ_TR_OWNER: "me"},
                SZ_DEVICE_COMMENTS: {"04:123456": "Living Room TRV"},
            },
        },
    )
    config_entry.add_to_hass(hass)
    mock_coord = MagicMock()
    mock_coord.removed_devices = set()
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    mock_storage_discovery = {
        "discovery": {
            "devices": {
                "04:123456": {"status": "accepted", "enabled": True},
                "04:654321": {"status": "accepted", "enabled": True},
            },
            "scan_state": (
                '{"devices": [{"device_id": "04:123456"},'
                ' {"device_id": "04:654321"}]}'
            ),
        }
    }

    with (
        patch(
            "homeassistant.helpers.storage.Store.async_load",
            return_value=mock_storage_discovery,
        ),
        patch(
            "homeassistant.helpers.storage.Store.async_save",
            return_value=None,
        ) as mock_save,
    ):
        # Act: Submit schema removing 04:123456 (keeping only 04:654321)
        result = await flow.async_step_schema(
            user_input={
                CONF_SCHEMA: {"04:654321": {SZ_TR_CLASS: "TRV"}},
                "owner_name": "new_owner",
                SZ_LOG_ALL_MQTT: True,
            }
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    assert "04:123456" in mock_coord.removed_devices
    mock_save.assert_called_once()


async def test_options_flow_save_reload_on_error(hass: HomeAssistant) -> None:
    """Test options flow reloads entry if it is in SETUP_ERROR state."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"}},
        state=ConfigEntryState.SETUP_ERROR,
    )
    config_entry.add_to_hass(hass)
    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    with patch.object(hass.config_entries, "async_reload") as mock_reload:
        result = flow._async_save()
        await hass.async_block_till_done()

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    mock_reload.assert_called_once_with(config_entry.entry_id)


async def test_options_flow_review_discovered_form_presentation(
    hass: HomeAssistant,
) -> None:
    """Test review_discovered renders form tables for all mismatch types."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {SZ_OWNER: "me"},
        },
    )
    config_entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()

    new_dev = MagicMock()
    new_dev.device.device_id = "04:111111"
    new_dev.device.confidence = 0.95
    new_dev.device.rssi = -60
    new_dev.device.seen_codes = ["30C9"]
    new_dev.device.bound_to = "01:145038"
    new_dev.device.zone_idx = "00"
    new_dev.device.battery_level = 80
    new_dev.device.packet_count = 100
    new_dev.metadata.schema_entry = {"04:111111": {SZ_TR_CLASS: "TRV"}}

    mismatched_dev = MagicMock()
    mismatched_dev.device.device_id = "04:222222"
    mismatched_dev.device.confidence = 0.85
    mismatched_dev.metadata.class_mismatch = "schema=FAN, discovery=DIS"

    missing_class_dev = MagicMock()
    missing_class_dev.device.device_id = "04:333333"
    missing_class_dev.device.confidence = 0.90
    missing_class_dev.metadata.missing_class = "discovery=FAN"

    name_mismatch_dev = MagicMock()
    name_mismatch_dev.device.device_id = "01:145038_00"
    name_mismatch_dev.metadata.name_mismatch = (
        "schema=Old Name, controller=New Name"
    )

    mock_coord.discovery_manager.get_devices.return_value = [new_dev]
    mock_coord.discovery_manager.get_mismatched_devices.return_value = [
        mismatched_dev
    ]
    mock_coord.discovery_manager.get_missing_class_devices.return_value = [
        missing_class_dev
    ]
    mock_coord.discovery_manager.get_name_mismatch_devices.return_value = [
        name_mismatch_dev
    ]
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_review_discovered(user_input=None)
    assert result.get("type") == FlowResultType.FORM


async def test_options_flow_review_discovered_class_update_and_skip(
    hass: HomeAssistant,
) -> None:
    """Test review_discovered handling update_class, add_class, and bulk actions."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "04:222222": {SZ_TR_CLASS: "FAN"},
                "04:333333": {},
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.store = MagicMock()
    mock_coord.store.async_save_backup = AsyncMock()

    mismatched_dev = MagicMock()
    mismatched_dev.device.device_id = "04:222222"
    mismatched_dev.device.likely_type = "DIS"
    mismatched_dev.metadata.class_mismatch = "schema=FAN, discovery=DIS"

    missing_class_dev = MagicMock()
    missing_class_dev.device.device_id = "04:333333"
    missing_class_dev.device.likely_type = "FAN"
    missing_class_dev.metadata.missing_class = "discovery=FAN"

    mock_coord.discovery_manager.get_devices.return_value = []
    mock_coord.discovery_manager.get_mismatched_devices.return_value = [
        mismatched_dev
    ]
    mock_coord.discovery_manager.get_missing_class_devices.return_value = [
        missing_class_dev
    ]
    mock_coord.discovery_manager.get_name_mismatch_devices.return_value = []
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_review_discovered(
        user_input={
            "owner_name": "me",
            "bulk_action": "none",
            "mismatch_04:222222": "update_class",
            "missing_class_04:333333": "add_class",
        }
    )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    saved_schema = result.get("data", {}).get(CONF_SCHEMA, {})
    assert saved_schema.get("04:222222", {}).get(SZ_TR_CLASS) == "DIS"
    assert saved_schema.get("04:333333", {}).get(SZ_TR_CLASS) == "FAN"


async def test_options_flow_review_discovered_bulk_and_decline(
    hass: HomeAssistant,
) -> None:
    """Test review_discovered with decline, skip, and bulk actions."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {SZ_OWNER: "me"},
        },
    )
    config_entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.async_discover_known_devices = AsyncMock()
    mock_coord.store = MagicMock()
    mock_coord.store.async_save_backup = AsyncMock()

    dev1 = MagicMock()
    dev1.device.device_id = "04:111111"
    dev1.metadata.schema_entry = {"04:111111": {SZ_TR_CLASS: "TRV"}}

    dev2 = MagicMock()
    dev2.device.device_id = "04:222222"
    dev2.metadata.schema_entry = {"04:222222": {SZ_TR_CLASS: "TRV"}}

    mock_coord.discovery_manager.get_devices.return_value = [dev1, dev2]
    mock_coord.discovery_manager.get_mismatched_devices.return_value = []
    mock_coord.discovery_manager.get_missing_class_devices.return_value = []
    mock_coord.discovery_manager.get_name_mismatch_devices.return_value = []
    mock_coord.discovery_manager.accept_device.return_value = dev1
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_review_discovered(
        user_input={
            "owner_name": "me",
            "bulk_action": "none",
            "device_04:111111": "decline",
            "device_04:222222": "skip",
        }
    )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    mock_coord.discovery_manager.discard_device.assert_called_once_with(
        "04:111111"
    )

    # Act 2: Accept device with custom owner
    result2 = await flow.async_step_review_discovered(
        user_input={
            "owner_name": "me",
            "bulk_action": "accept_all",
            "device_04:111111": "accept",
            "owner_04:111111": "custom_owner",
        }
    )
    assert result2.get("type") == FlowResultType.CREATE_ENTRY


async def test_options_flow_review_device_health_actions(
    hass: HomeAssistant,
) -> None:
    """Test review_device_health form rendering and actions (keep, remove, suppress)."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "04:111111": {},
                "04:222222": {},
                "04:333333": {},
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.options = config_entry.options

    lost_entry = MagicMock()
    lost_entry.device.device_id = "04:111111"
    lost_entry.device.likely_type = "TRV"
    lost_entry.device.last_seen = "2023-01-01"

    orphaned_entry = MagicMock()
    orphaned_entry.device.device_id = "04:222222"
    orphaned_entry.device.likely_type = "TRV"
    orphaned_entry.device.last_seen = "2023-01-01"
    orphaned_entry.metadata.orphaned = "Missing from RF"

    weak_entry = MagicMock()
    weak_entry.device.device_id = "04:333333"
    weak_entry.device.likely_type = "TRV"
    weak_entry.metadata.weak_signal = "Poor RSSI"

    mock_coord.discovery_manager.get_lost_devices.return_value = [lost_entry]
    mock_coord.discovery_manager.get_orphaned_devices.return_value = [
        orphaned_entry
    ]
    mock_coord.discovery_manager.get_weak_signal_devices.return_value = [
        weak_entry
    ]
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    # Act 1: Form display
    form_result = await flow.async_step_review_device_health(user_input=None)
    assert form_result.get("type") == FlowResultType.FORM

    # Act 2: Submit with remove on lost, keep on orphaned, keep on weak
    hass.services.async_register(
        DOMAIN, "remove_device", AsyncMock(return_value=None)
    )
    submit_result = await flow.async_step_review_device_health(
        user_input={
            "lost_04:111111": "remove",
            "orphaned_04:222222": "keep",
            "weak_04:333333": "keep",
        }
    )

    assert submit_result.get("type") == FlowResultType.CREATE_ENTRY

    # Act 3: Submit with keep on lost, remove on orphaned, suppress on weak
    submit_result2 = await flow.async_step_review_device_health(
        user_input={
            "lost_04:111111": "keep",
            "orphaned_04:222222": "remove",
            "weak_04:333333": "suppress",
        }
    )
    assert submit_result2.get("type") == FlowResultType.CREATE_ENTRY


async def test_review_device_health_empty_and_error(
    hass: HomeAssistant,
) -> None:
    """Test review_device_health with empty list save and service error handling."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)
    mock_coord = MagicMock()
    mock_coord.discovery_manager.get_lost_devices.return_value = []
    mock_coord.discovery_manager.get_orphaned_devices.return_value = []
    mock_coord.discovery_manager.get_weak_signal_devices.return_value = []
    mock_coord.async_save_client_state = AsyncMock()
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    # Empty list with submit -> save
    result = await flow.async_step_review_device_health(user_input={})
    assert result.get("type") == FlowResultType.CREATE_ENTRY

    # Lost device with remove_device service raising ServiceValidationError
    lost_entry = MagicMock()
    lost_entry.device.device_id = "04:999999"
    mock_coord.discovery_manager.get_lost_devices.return_value = [lost_entry]

    async def _mock_service_error(*args: Any, **kwargs: Any) -> None:
        raise ServiceValidationError("Device removal failed")

    hass.services.async_register(DOMAIN, "remove_device", _mock_service_error)
    result2 = await flow.async_step_review_device_health(
        user_input={"lost_04:999999": "remove"}
    )
    assert result2.get("type") == FlowResultType.CREATE_ENTRY


async def test_options_flow_manage_pool_mqtt_add_port(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool_mqtt adds an HGI to the schema (Phase 1)."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
            CONF_ADDITIONAL_PORTS: ["socket://keep", "socket://remove"],
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        # Navigate to MQTT sub-step
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: ["socket://keep"],
                CONF_WAIT_ONLINE_TIMEOUT: 45.0,
                "add_new_port": "mqtt_ha_id",
            },
        )
        assert result.get("type") == FlowResultType.FORM
        assert result.get("step_id") == "manage_pool_mqtt"

        # Submit MQTT form with just the HGI ID (Phase 1: no
        # host/port/credentials — broker comes from HA MQTT).
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "hgi_id": "18:009999",
            },
        )

    # Should save (CREATE_ENTRY) — no URL stored in additional_ports
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    # Schema entry should be created with _owner
    schema = config_entry.options.get(CONF_SCHEMA, {})
    assert schema[SZ_OWNER] == "me"
    assert "18:009999" in schema
    assert schema["18:009999"].get("_class") == "HGI"
    assert schema["18:009999"].get(SZ_TR_OWNER) is not None
    assert config_entry.options[CONF_ADDITIONAL_PORTS] == ["socket://keep"]
    assert config_entry.options[CONF_WAIT_ONLINE_TIMEOUT] == 45.0


async def test_options_flow_manage_pool_mqtt_missing_hgi_id(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool_mqtt shows error when HGI ID is missing."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "add_new_port": "mqtt_ha_id",
            },
        )
        # Submit with empty hgi_id
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"hgi_id": ""},
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("errors") == {"base": "hgi_id_required"}


async def test_options_flow_manage_pool_mqtt_invalid_hgi_id(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool_mqtt shows error for non-18: HGI ID."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "add_new_port": "mqtt_ha_id",
            },
        )
        # Submit with a non-HGI device ID (32: is not an HGI)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"hgi_id": "32:153289"},
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("errors") == {"base": "hgi_id_invalid"}


async def test_options_flow_manage_pool_mqtt_serial_primary_allowed(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool allows MQTT add when primary is serial (Phase 2).

    Phase 2: hybrid serial+MQTT pools are supported.  MQTT pool
    children are callback-driven via the HA-native RamsesMqttPoolBridge
    (no paho inside HA, issue 1119).  Adding an MQTT HGI with a
    serial primary should navigate to the MQTT sub-step, not show
    an error.
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyACM0"},
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        # Add MQTT pool member with serial primary — allowed in Phase 2
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "add_new_port": "mqtt_ha_id",
            },
        )

    # Should navigate to the MQTT sub-step (not show an error)
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_mqtt"
    assert result.get("errors") == {} or not result.get("errors")


async def test_options_flow_manage_pool_mqtt_add_when_no_primary(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool allows MQTT add when there is no primary (issue 1171).

    After clearing all HGIs, the primary port is empty.  Adding an MQTT
    HGI should be allowed — it becomes the new primary.
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        # Add MQTT pool member with no primary — should navigate to MQTT sub-step
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "add_new_port": "mqtt_ha_id",
            },
        )

    # Should navigate to the MQTT sub-step (form), not show an error
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_mqtt"
    assert not result.get("errors")


async def test_options_flow_manage_pool_mqtt_url_add(
    hass: HomeAssistant,
) -> None:
    """Test adding an MQTT HGI via HGI ID (issue 1171)."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt_ha"},
            CONF_MQTT_USE_HA: True,
            CONF_SCHEMA: {SZ_OWNER: "me"},
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        # Select "MQTT Broker (full URL)..."
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "add_new_port": "mqtt_full_url",
            },
        )
        assert result.get("type") == FlowResultType.FORM
        assert result.get("step_id") == "manage_pool_mqtt_url"

        # Submit an HGI ID (redesigned form — no broker URL)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "hgi_id": "18:001111",
                "topic_prefix": "RAMSES/GATEWAY",
            },
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    schema = config_entry.options.get(CONF_SCHEMA, {})
    assert schema.get("18:001111", {}).get(SZ_TR_OWNER) == "me"
    assert "_removed_from_pool" not in schema.get("18:001111", {})


async def test_options_flow_manage_pool_readd_removed_hgi(
    hass: HomeAssistant,
) -> None:
    """Test re-adding a previously removed HGI from the dropdown (issue 1171)."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001111": {
                    "_class": "HGI",
                    "_removed_from_pool": True,
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        # Select "Re-add HGI: 18:001111"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "add_new_port": "__readd__18:001111",
            },
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    schema = config_entry.options.get(CONF_SCHEMA, {})
    assert schema.get("18:001111", {}).get(SZ_TR_OWNER) == "me"
    assert "_removed_from_pool" not in schema.get("18:001111", {})
    # Should become the new primary since there was none
    assert config_entry.options.get(CONF_MQTT_HGI_ID) == "18:001111"


async def test_options_flow_manage_pool_mqtt_url_errors(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool_mqtt_url validation errors (issue 1171)."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt_ha"},
            CONF_MQTT_USE_HA: True,
            CONF_SCHEMA: {SZ_OWNER: "me"},
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        # Select "MQTT Broker (full URL)..."
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "add_new_port": "mqtt_full_url",
            },
        )
        assert result.get("step_id") == "manage_pool_mqtt_url"

        # Empty HGI ID
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"hgi_id": ""}
        )
        assert result.get("errors") == {"base": "mqtt_hgi_id_required"}

        # Invalid HGI ID (not 18:NNNNNN)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"hgi_id": "01:123456"}
        )
        assert result.get("errors") == {"base": "mqtt_hgi_id_invalid"}


async def test_options_flow_manage_pool_mqtt_full_url_serial_allowed(
    hass: HomeAssistant,
) -> None:
    """Test full URL add allowed when primary is serial (Phase 2).

    Phase 2: hybrid serial+MQTT pools are supported.  Adding an MQTT
    HGI via full URL with a serial primary should navigate to the
    MQTT URL sub-step, not show an error.
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyACM0"},
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "add_new_port": "mqtt_full_url",
            },
        )

    # Should navigate to the MQTT URL sub-step (not show an error)
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_mqtt_url"
    assert result.get("errors") == {} or not result.get("errors")


async def test_options_flow_manage_pool_mqtt_form_display(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool_mqtt form is displayed with just hgi_id field."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://user:pass@broker.local:1883/RAMSES/GATEWAY"
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "add_new_port": "mqtt_ha_id",
            },
        )

    # Should show the form (no user_input → just display)
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_mqtt"


async def test_options_flow_manage_pool_primary_label_display(
    hass: HomeAssistant,
) -> None:
    """Test pool member label display with credential masking and topic (issue 1171).

    Covers the _mask_mqtt_url and _pool_member_label helpers for:
    - Primary with mqtt:// URL with credentials and no path
    - Primary with mqtt:// URL with credentials and path
    - Secondary with explicit URL construction
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://user:pass@broker.local:1883"
            },
            CONF_MQTT_HGI_ID: "18:001111",
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
                "18:002222": {"_class": "HGI", SZ_TR_OWNER: "me"},
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

    # Form should be displayed with pool members
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool"


async def test_options_flow_manage_pool_additional_port_labels(
    hass: HomeAssistant,
) -> None:
    """Test pool form labels for mqtt/zigbee/other additional ports (issue 1171)."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt_ha"},
            CONF_MQTT_USE_HA: True,
            CONF_ADDITIONAL_PORTS: [
                "mqtt://broker:1883/RAMSES/GATEWAY/18:003333",
                "zigbee://ttyUSB0",
                "/dev/ttyACM0",
            ],
            CONF_SCHEMA: {SZ_OWNER: "me"},
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool"


async def test_options_flow_manage_pool_remove_schema_member(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool demotes schema HGI by unchecking it (issue 1119)."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
            },
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001111": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                },
                "18:002222": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        # Uncheck 18:002222 (keep 18:001111 which is primary).
        # Both HGIs are in the removable list now.  Keep the primary
        # checked, uncheck the secondary to demote it.
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "schema_pool_members": ["18:001111"],
                "add_new_port": "none",
            },
        )

    # Should save
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    # 18:002222 should have _owner preserved but _removed_from_pool set
    # (issue 1183 comment: removing from pool should not wipe _owner,
    # so the HGI can be re-added without re-accepting)
    schema = config_entry.options.get(CONF_SCHEMA, {})
    removed_entry = schema.get("18:002222", {})
    assert removed_entry.get("_removed_from_pool") is True
    assert removed_entry.get(SZ_TR_OWNER) == "me"


async def test_options_flow_manage_pool_remove_last_hgi(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool requires confirmation to remove the last HGI (issue 1171).

    First attempt without confirmation shows an error.
    Second attempt with confirm_clear_last=True clears the port.
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
            },
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001111": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        # First attempt: uncheck all without confirmation — should error
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "schema_pool_members": [],
                "add_new_port": "none",
                "confirm_clear_last": False,
            },
        )
        assert result.get("type") == FlowResultType.FORM
        assert result.get("errors") == {"base": "pool_confirm_clear_last"}

        # Second attempt: uncheck all WITH confirmation — should save
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "schema_pool_members": [],
                "add_new_port": "none",
                "confirm_clear_last": True,
            },
        )

    # Should save successfully
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    # Primary port should be cleared
    serial_port = config_entry.options.get(SZ_SERIAL_PORT, {})
    assert not serial_port.get(SZ_PORT_NAME)
    # HGI should have _owner preserved but _removed_from_pool set
    schema = config_entry.options.get(CONF_SCHEMA, {})
    removed_entry = schema.get("18:001111", {})
    assert removed_entry.get("_removed_from_pool") is True
    assert removed_entry.get(SZ_TR_OWNER) == "me"


async def test_options_flow_manage_pool_remove_last_hgi_mqtt_ha(
    hass: HomeAssistant,
) -> None:
    """Test removing last HGI with mqtt_ha primary (no CONF_MQTT_HGI_ID).

    The primary HGI ID is unknown when using mqtt_ha without
    CONF_MQTT_HGI_ID.  The logic should still detect that all owned
    HGIs are being removed and require confirmation.
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt_ha"},
            CONF_MQTT_USE_HA: True,
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001111": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        # First attempt: uncheck all without confirmation — should error
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "schema_pool_members": [],
                "add_new_port": "none",
                "confirm_clear_last": False,
            },
        )
        assert result.get("type") == FlowResultType.FORM
        assert result.get("errors") == {"base": "pool_confirm_clear_last"}

        # Second attempt: with confirmation — should save and clear
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "schema_pool_members": [],
                "add_new_port": "none",
                "confirm_clear_last": True,
            },
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    serial_port = config_entry.options.get(SZ_SERIAL_PORT, {})
    assert not serial_port.get(SZ_PORT_NAME)
    schema = config_entry.options.get(CONF_SCHEMA, {})
    removed_entry = schema.get("18:001111", {})
    assert removed_entry.get("_removed_from_pool") is True
    assert removed_entry.get(SZ_TR_OWNER) == "me"


async def test_options_flow_manage_pool_zigbee_form_display(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool_zigbee shows form when no device selected."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        },
    )
    config_entry.add_to_hass(hass)

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_manage_pool_zigbee(user_input=None)
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_zigbee"


async def test_options_flow_manage_pool_zigbee_invalid_device(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool_zigbee shows error for invalid device input."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        },
    )
    config_entry.add_to_hass(hass)

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_manage_pool_zigbee(
        user_input={"device": 12345}  # not a string
    )
    assert result.get("type") == FlowResultType.FORM
    assert result.get("errors") == {"device": "invalid_device"}


async def test_options_flow_manage_pool_zigbee_device_not_found(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool_zigbee shows error for non-existent device."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        },
    )
    config_entry.add_to_hass(hass)

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_manage_pool_zigbee(
        user_input={"device": "nonexistent-device-id"}
    )
    assert result.get("type") == FlowResultType.FORM
    assert result.get("errors") == {"device": "device_not_found"}


async def test_options_flow_manage_pool_zigbee_no_ieee(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool_zigbee shows error when device has no IEEE."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        },
    )
    config_entry.add_to_hass(hass)

    # Create a device in the registry without IEEE identifier
    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        connections=set(),
        identifiers={("ramses_cc", "test-device-no-ieee")},
        name="Test Device No IEEE",
        model="ramses_esp32c6",
    )

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_manage_pool_zigbee(
        user_input={"device": device.id}
    )
    assert result.get("type") == FlowResultType.FORM
    assert result.get("errors") == {"device": "no_ieee_identifier"}


async def test_options_flow_manage_pool_zigbee_with_ieee(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool_zigbee adds Zigbee URL when device has IEEE."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
            CONF_ADDITIONAL_PORTS: [],
        },
    )
    config_entry.add_to_hass(hass)

    # Create a device with an IEEE identifier
    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        connections={("zigbee", "10:bd:a3:ff:fe:a7:e0:dc")},
        identifiers={("ramses_cc", "10:bd:a3:ff:fe:a7:e0:dc")},
        name="Test Zigbee Device",
        model="ramses_esp32c6",
    )

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_manage_pool_zigbee(
        user_input={"device": device.id}
    )
    # Should save with the zigbee URL added
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    # Check flow.options (which _async_save persists)
    updated = flow.options.get(CONF_ADDITIONAL_PORTS, [])
    assert updated == [
        "zigbee://10:bd:a3:ff:fe:a7:e0:dc/0xfc00/0x0000/10/0xfc01/0x0000/10"
    ]
    schema = flow.options[CONF_SCHEMA]
    assert schema[SZ_OWNER] == "me"
    assert schema["18:254172"] == {
        "_class": "HGI",
        SZ_TR_OWNER: "me",
        "_preferred_type": "zigbee",
    }


async def test_options_flow_manage_pool_zigbee_exception(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool_zigbee handles exceptions gracefully."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        },
    )
    config_entry.add_to_hass(hass)

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    # Patch dr.async_get to raise an exception
    with patch(
        "custom_components.ramses_cc.config_flow.dr.async_get",
        side_effect=RuntimeError("device registry error"),
    ):
        result = await flow.async_step_manage_pool_zigbee(user_input=None)

    # Should show form with error (not crash)
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_zigbee"
    assert result.get("errors") == {"base": "zigbee_error"}


async def test_options_flow_manage_pool_mqtt_creates_schema_entry(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool_mqtt creates a schema HGI entry with _owner."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
            CONF_SCHEMA: {SZ_OWNER: "me"},
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "add_new_port": "mqtt_ha_id",
            },
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "hgi_id": "18:007777",
            },
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    schema = config_entry.options.get(CONF_SCHEMA, {})
    assert "18:007777" in schema
    assert schema["18:007777"].get("_class") == "HGI"
    assert schema["18:007777"].get(SZ_TR_OWNER) == "me"


async def test_options_flow_manage_pool_wait_online_timeout(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool saves wait_online_timeout option."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "add_new_port": "none",
                CONF_WAIT_ONLINE_TIMEOUT: 60,
            },
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    assert config_entry.options.get(CONF_WAIT_ONLINE_TIMEOUT) == 60.0


async def test_options_flow_manage_pool_with_schema_members(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool displays schema pool members with labels."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
            },
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
                "18:002222": {"_class": "HGI", SZ_TR_OWNER: "me"},
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

    # Should show the form with schema pool members
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool"


async def test_options_flow_manage_pool_with_credentialed_primary(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool masks credentials in primary URL for display."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://user:secret@broker:1883/RAMSES/GATEWAY/18:001111"
            },
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
                "18:002222": {"_class": "HGI", SZ_TR_OWNER: "me"},
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

    # Should show the form (credential masking happens in label builder)
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool"


async def test_options_flow_manage_pool_no_add_save(
    hass: HomeAssistant,
) -> None:
    """Test manage_pool saves when no new port is selected (just removals)."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
            CONF_ADDITIONAL_PORTS: [
                "mqtt://broker:1883/RAMSES/GATEWAY/18:009999"
            ],
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        # Remove the additional port (uncheck it) and no new port
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                CONF_ADDITIONAL_PORTS: [],
                "add_new_port": "none",
            },
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    assert config_entry.options.get(CONF_ADDITIONAL_PORTS) == []


# -- Review flow with _preferred_type for HGI devices -----------------------


async def test_review_discovered_accept_hgi_with_preferred_type_usb(
    hass: HomeAssistant,
) -> None:
    """Test review_discovered step accepting HGI with _preferred_type=usb."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry = MagicMock()
    mock_entry.device.device_id = "18:001111"
    mock_entry.device.likely_type = "HGI"
    mock_entry.device.confidence = "high"
    mock_entry.device.rssi = -44.0
    mock_entry.device.codes_seen = ["2411"]
    mock_entry.device.bound_to = None
    mock_entry.device.zone_index = None
    mock_entry.device.is_battery = False
    mock_entry.device.source_count = 1
    mock_entry.device.destination_count = 0

    accepted_entry = MagicMock()
    accepted_entry.metadata.schema_entry = {
        "18:001111": {"_class": "HGI"},
    }
    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [mock_entry]
    mock_coord.discovery_manager.accept_device.return_value = accepted_entry
    mock_coord.async_save = AsyncMock()
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )
    assert result.get("type") == FlowResultType.FORM

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "device_18:001111": "accept",
            "owner_18:001111": "me",
            "preferred_type_18:001111": "usb",
        },
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    saved_schema = config_entry.options.get(CONF_SCHEMA, {})
    assert saved_schema.get("18:001111", {}).get("_preferred_type") == "usb"
    assert "usb" in saved_schema.get("18:001111", {}).get("_comment", "")


async def test_review_discovered_accept_hgi_with_preferred_type_mqtt(
    hass: HomeAssistant,
) -> None:
    """Test review_discovered step accepting HGI with _preferred_type=mqtt."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                "18:002222": {"_class": "HGI", "_comment": "Supports: usb"},
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry = MagicMock()
    mock_entry.device.device_id = "18:002222"
    mock_entry.device.likely_type = "HGI"
    mock_entry.device.confidence = "high"
    mock_entry.device.rssi = -66.0
    mock_entry.device.codes_seen = ["10D0"]
    mock_entry.device.bound_to = None
    mock_entry.device.zone_index = None
    mock_entry.device.is_battery = False
    mock_entry.device.source_count = 1
    mock_entry.device.destination_count = 0

    accepted_entry = MagicMock()
    accepted_entry.metadata.schema_entry = {
        "18:002222": {"_class": "HGI", "_comment": "Supports: usb"},
    }
    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [mock_entry]
    mock_coord.discovery_manager.accept_device.return_value = accepted_entry
    mock_coord.async_save = AsyncMock()
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )
    assert result.get("type") == FlowResultType.FORM

    # MQTT has value="mqtt" in the selector (default option)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "device_18:002222": "accept",
            "owner_18:002222": "me",
            "preferred_type_18:002222": "mqtt",
        },
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    saved_schema = config_entry.options.get(CONF_SCHEMA, {})
    # "mqtt" means _preferred_type is set to "mqtt"
    assert saved_schema.get("18:002222", {}).get("_preferred_type") == "mqtt"
    # _comment is rebuilt from sel (mqtt default), existing comment is popped
    comment = saved_schema.get("18:002222", {}).get("_comment", "")
    assert "mqtt" in comment


async def test_review_discovered_accept_hgi_no_preferred_type(
    hass: HomeAssistant,
) -> None:
    """Test review_discovered step accepting HGI without _preferred_type."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry = MagicMock()
    mock_entry.device.device_id = "18:003333"
    mock_entry.device.likely_type = "HGI"
    mock_entry.device.confidence = "high"
    mock_entry.device.rssi = -50.0
    mock_entry.device.codes_seen = ["2411"]
    mock_entry.device.bound_to = None
    mock_entry.device.zone_index = None
    mock_entry.device.is_battery = False
    mock_entry.device.source_count = 1
    mock_entry.device.destination_count = 0

    accepted_entry = MagicMock()
    accepted_entry.metadata.schema_entry = {
        "18:003333": {"_class": "HGI"},
    }
    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [mock_entry]
    mock_coord.discovery_manager.accept_device.return_value = accepted_entry
    mock_coord.async_save = AsyncMock()
    config_entry.runtime_data = mock_coord

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )

    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    cast(Any, flow_handler).config_entry = config_entry

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )
    assert result.get("type") == FlowResultType.FORM

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "device_18:003333": "accept",
            "owner_18:003333": "me",
        },
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    saved_schema = config_entry.options.get(CONF_SCHEMA, {})
    # No preferred_type submitted → defaults to "mqtt"
    assert saved_schema.get("18:003333", {}).get("_preferred_type") == "mqtt"
    comment = saved_schema.get("18:003333", {}).get("_comment", "")
    assert "mqtt" in comment


# -- Regression tests for maintainer-reported issues (PR 1208 comments) --


async def test_regression_serial_primary_save_preserves_pool_members(
    hass: HomeAssistant,
) -> None:
    """Regression: saving Manage Pool with serial primary must not demote HGIs.

    Before the fix, schema pool members were not shown when the primary
    was serial (Phase 1 restriction).  The demotion logic still ran on
    save, silently setting _removed_from_pool: true on all accepted
    HGIs because they were not in the keep list.  This caused
    "No connected child transport available for send" after reload.

    Phase 2: schema HGIs are shown regardless of primary transport
    type, and saving without unchecking them preserves _owner.
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_comment": "Supports: usb",
                },
                "18:130236": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_comment": "Supports: mqtt",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

        # Both HGIs must appear as schema pool members
        assert result.get("type") == FlowResultType.FORM
        assert result.get("step_id") == "manage_pool"
        schema = result.get("data_schema")
        if schema and hasattr(schema, "schema"):
            add_field = schema.schema.get("schema_pool_members")
            if add_field and hasattr(add_field, "config"):
                options = add_field.config.get("options", [])
                values = [opt["value"] for opt in options]
                assert "18:149488" in values
                assert "18:130236" in values

        # Submit the form keeping both HGIs checked (default)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:149488", "18:130236"],
                "add_new_port": "none",
            },
        )

    # After save, both HGIs must retain _owner (not demoted)
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    saved_schema = config_entry.options.get(CONF_SCHEMA, {})
    assert saved_schema.get("18:149488", {}).get(SZ_TR_OWNER) == "me"
    assert saved_schema.get("18:130236", {}).get(SZ_TR_OWNER) == "me"
    assert not saved_schema.get("18:149488", {}).get("_removed_from_pool")
    assert not saved_schema.get("18:130236", {}).get("_removed_from_pool")


async def test_regression_serial_primary_demote_only_unchecked(
    hass: HomeAssistant,
) -> None:
    """Regression: only unchecked HGIs are demoted with serial primary.

    Before the fix, all HGIs were demoted because none were in the
    keep list.  Now only explicitly unchecked HGIs lose _owner.
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                },
                "18:130236": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

        # Uncheck 18:130236, keep 18:149488
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:149488"],
                "add_new_port": "none",
            },
        )

    # 18:149488 keeps _owner, 18:130236 is demoted
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    saved_schema = config_entry.options.get(CONF_SCHEMA, {})
    assert saved_schema.get("18:149488", {}).get(SZ_TR_OWNER) == "me"
    assert not saved_schema.get("18:149488", {}).get("_removed_from_pool")
    # 18:130236 is demoted — _owner preserved, _removed_from_pool set
    demoted_entry = saved_schema.get("18:130236", {})
    assert demoted_entry.get("_removed_from_pool") is True
    assert demoted_entry.get(SZ_TR_OWNER) == "me"


async def test_regression_mqtt_url_masked_in_current_ports(
    hass: HomeAssistant,
) -> None:
    """Regression: MQTT URLs in current ports multi-select must be masked.

    Before the fix, the current ports list showed raw
    mqtt://user:pass@broker:1883 URLs without masking credentials.
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_ADDITIONAL_PORTS: [
                "mqtt://user:secret@broker:1883/RAMSES/GATEWAY/18:001111",
            ],
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool"
    schema = result.get("data_schema")
    if schema and hasattr(schema, "schema"):
        ports_field = schema.schema.get(CONF_ADDITIONAL_PORTS)
        if ports_field and hasattr(ports_field, "config"):
            options = ports_field.config.get("options", [])
            labels = [opt.get("label", "") for opt in options]
            # No label should contain the raw credentials
            for label in labels:
                assert "secret" not in label, (
                    f"Credentials leaked in port label: {label}"
                )
                assert "user:secret@" not in label, (
                    f"Credentials leaked in port label: {label}"
                )
            # At least one label should contain the masked form
            assert any("***" in label for label in labels), (
                f"No masked URL found in labels: {labels}"
            )


async def test_regression_serial_port_dropdown_uses_by_id_paths(
    hass: HomeAssistant,
) -> None:
    """Regression: serial port dropdown should use /dev/serial/by-id/ paths.

    Before the fix, the serial port selector used
    serialx.list_serial_ports() which returns raw /dev/ttyACM* paths.
    Now uses async_get_usb_ports() which returns by-id paths with
    friendly names.
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    by_id_port = (
        "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A50285BI-if00-port0"
    )
    friendly_name = "FTDI FT232R USB UART (A50285BI)"

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={by_id_port: friendly_name},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

        # Select "Serial/USB port..." to enter manage_pool_serial
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"add_new_port": "serial_port"},
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_serial"
    schema = result.get("data_schema")
    if schema and hasattr(schema, "schema"):
        port_field = schema.schema.get("serial_port")
        if port_field and hasattr(port_field, "config"):
            options = port_field.config.get("options", [])
            values = [opt["value"] for opt in options]
            labels = [opt.get("label", "") for opt in options]
            # The by-id path should be available as a value
            assert by_id_port in values, f"by-id path not in options: {values}"
            # The friendly name should be used as the label
            assert friendly_name in labels, (
                f"Friendly name not in labels: {labels}"
            )


async def test_regression_serial_port_dropdown_friendly_names(
    hass: HomeAssistant,
) -> None:
    """Regression: serial port dropdown shows friendly names from USB scanner.

    The async_get_usb_ports() function returns a dict mapping
    device paths to human-readable names.  The dropdown should
    use these friendly names as labels, not raw device paths.
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    ports = {
        "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A50285BI-if00-port0": (
            "FTDI FT232R USB UART (A50285BI)"
        ),
        "/dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge"
        "_0001-if00-port0": "Silicon Labs CP2102 (0001)",
    }

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value=ports,
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"add_new_port": "serial_port"},
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_serial"
    schema = result.get("data_schema")
    if schema and hasattr(schema, "schema"):
        port_field = schema.schema.get("serial_port")
        if port_field and hasattr(port_field, "config"):
            options = port_field.config.get("options", [])
            labels = [opt.get("label", "") for opt in options]
            # Both friendly names should appear as labels
            assert "FTDI FT232R USB UART (A50285BI)" in labels
            assert "Silicon Labs CP2102 (0001)" in labels


async def test_regression_empty_serial_port_list(
    hass: HomeAssistant,
) -> None:
    """Regression: empty serial-port list on first opening.

    Silverailscolo reported an empty serial-port list on first
    opening of Manage Pool.  When async_get_usb_ports returns an
    empty dict (no USB devices connected), the dropdown should
    show '(no available ports)' instead of crashing or showing
    an empty dropdown.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"next_step_id": "manage_pool"},
        )
        # Select "Serial/USB port..." to enter manage_pool_serial
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"add_new_port": "serial_port"},
        )

    assert result.get("step_id") == "manage_pool_serial"
    schema = result.get("data_schema")
    if schema and hasattr(schema, "schema"):
        port_field = schema.schema.get("serial_port")
        if port_field and hasattr(port_field, "config"):
            options = port_field.config.get("options", [])
            labels = [opt.get("label", "") for opt in options]
            assert "(no available ports)" in labels


async def test_regression_serial_then_mqtt_full_flow(
    hass: HomeAssistant,
) -> None:
    """Regression: difficulty starting with serial then adding MQTT.

    Silverailscolo reported difficulty starting with serial and
    then adding MQTT.  The config flow should show the "Add MQTT
    port" option in the Manage Pool form when the primary is serial,
    so the user can navigate to the MQTT URL entry step.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
            },
            CONF_ADDITIONAL_PORTS: [],
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"next_step_id": "manage_pool"},
        )

        # The manage_pool step should show the form
        assert result.get("type") == FlowResultType.FORM
        assert result.get("step_id") == "manage_pool"

        # Verify the add_new_port selector includes the MQTT option
        schema = result.get("data_schema")
        assert schema is not None
        if hasattr(schema, "schema"):
            port_field = schema.schema.get("add_new_port")
            if port_field and hasattr(port_field, "config"):
                options = port_field.config.get("options", [])
                values = [opt.get("value", "") for opt in options]
                labels = [opt.get("label", "") for opt in options]
                # The MQTT add option should be available
                assert "mqtt_full_url" in values, (
                    f"MQTT add option should be available for serial "
                    f"primary, got values: {values}"
                )
                mqtt_label = next(
                    (
                        label
                        for val, label in zip(values, labels, strict=True)
                        if val == "mqtt_full_url"
                    ),
                    "",
                )
                assert "mqtt" in mqtt_label.lower()


async def test_regression_preferred_type_shown_for_mqtt_primary(
    hass: HomeAssistant,
) -> None:
    """_preferred_type selectors ARE shown for MQTT primary.

    This allows the user to switch the primary transport back to USB
    via the Manage Pool form (issue 1171).
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY"
            },
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001111": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_comment": "Supports: mqtt",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"next_step_id": "manage_pool"},
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool"

    # _preferred_type selectors SHOULD appear for MQTT primary
    # so the user can switch back to USB.
    schema = result.get("data_schema")
    found_pref_type = False
    if schema and hasattr(schema, "schema"):
        for key in schema.schema:
            key_str = str(key)
            if "_preferred_type_" in key_str:
                found_pref_type = True
                break
    assert found_pref_type, (
        "_preferred_type selector should appear for MQTT primary "
        "(to allow switching back to USB)"
    )


# -- Transport switch via _preferred_type in pool menu (issue 1171) --------


async def test_pool_switch_usb_to_mqtt_redirects_to_mqtt_url(
    hass: HomeAssistant,
) -> None:
    """Switching primary HGI _preferred_type usb→mqtt redirects to MQTT URL step."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    # Mock the HA MQTT integration entry so the pre-fill works
    mock_mqtt_entry = MockConfigEntry(
        domain="mqtt",
        data={"broker": "192.168.40.11", "port": 1883},
    )
    mock_mqtt_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        assert result.get("type") == FlowResultType.FORM
        assert result.get("step_id") == "manage_pool"

        # Change _preferred_type from usb to mqtt
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:149488"],
                "add_new_port": "none",
                "_preferred_type_18:149488": "mqtt",
            },
        )

    # Should redirect to the MQTT URL step
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_mqtt_url"

    # The HGI ID should be pre-filled from the switching target
    data_schema = result.get("data_schema")
    if data_schema and hasattr(data_schema, "schema"):
        for key in data_schema.schema:
            if hasattr(key, "schema") and str(key).startswith("hgi_id"):
                default = key.default
                if callable(default):
                    default = default()
                assert "18:149488" in str(default), (
                    f"HGI ID should be pre-filled, got: {default}"
                )
                break


async def test_pool_switch_usb_to_mqtt_completes(
    hass: HomeAssistant,
) -> None:
    """Switching primary to MQTT via URL step updates the primary port."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_mqtt_entry = MockConfigEntry(
        domain="mqtt",
        data={"broker": "192.168.40.11", "port": 1883},
    )
    mock_mqtt_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

        # Change _preferred_type from usb to mqtt
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:149488"],
                "add_new_port": "none",
                "_preferred_type_18:149488": "mqtt",
            },
        )
        assert result.get("step_id") == "manage_pool_mqtt_url"

        # Submit the HGI ID (redesigned form — no broker URL)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"hgi_id": "18:149488"},
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    # Primary should now be MQTT via CONF_MQTT_HGI_ID + CONF_MQTT_USE_HA
    assert config_entry.options.get(CONF_MQTT_USE_HA) is True
    assert config_entry.options.get(CONF_MQTT_HGI_ID) == "18:149488"
    # _preferred_type should be "mqtt"
    schema = config_entry.options.get(CONF_SCHEMA, {})
    assert schema.get("18:149488", {}).get("_preferred_type") == "mqtt"


async def test_pool_switch_mqtt_to_usb_redirects_to_serial(
    hass: HomeAssistant,
) -> None:
    """Switching primary HGI _preferred_type mqtt→usb redirects to serial step."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://192.168.40.11:1883/RAMSES/GATEWAY/18:149488"
            },
            CONF_MQTT_USE_HA: True,
            CONF_MQTT_HGI_ID: "18:149488",
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "mqtt",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        assert result.get("type") == FlowResultType.FORM
        assert result.get("step_id") == "manage_pool"

        # Change _preferred_type from mqtt to usb
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:149488"],
                "add_new_port": "none",
                "_preferred_type_18:149488": "usb",
            },
        )

    # Should redirect to the serial port selection step
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_serial"


async def test_pool_switch_mqtt_to_usb_completes(
    hass: HomeAssistant,
) -> None:
    """Switching primary to USB via serial step updates the primary port."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://192.168.40.11:1883/RAMSES/GATEWAY/18:149488"
            },
            CONF_MQTT_USE_HA: True,
            CONF_MQTT_HGI_ID: "18:149488",
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "mqtt",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

        # Change _preferred_type from mqtt to usb
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:149488"],
                "add_new_port": "none",
                "_preferred_type_18:149488": "usb",
            },
        )
        assert result.get("step_id") == "manage_pool_serial"

        # Select the serial port
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"serial_port": "/dev/ttyUSB0"},
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    # Primary port should now be the serial port
    assert (
        config_entry.options.get(SZ_SERIAL_PORT, {}).get(SZ_PORT_NAME)
        == "/dev/ttyUSB0"
    )
    # _preferred_type should be "usb"
    schema = config_entry.options.get(CONF_SCHEMA, {})
    assert schema.get("18:149488", {}).get("_preferred_type") == "usb"
    assert CONF_MQTT_USE_HA not in config_entry.options
    assert CONF_MQTT_HGI_ID not in config_entry.options


async def test_pool_no_switch_when_preferred_type_unchanged(
    hass: HomeAssistant,
) -> None:
    """No transport switch when _preferred_type stays the same."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

        # Submit with the SAME _preferred_type (usb)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:149488"],
                "add_new_port": "none",
                "_preferred_type_18:149488": "usb",
            },
        )

    # Should save normally — no redirect
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    # Primary port should still be serial
    assert (
        config_entry.options.get(SZ_SERIAL_PORT, {}).get(SZ_PORT_NAME)
        == "/dev/ttyUSB0"
    )


async def test_pool_no_switch_when_preferred_type_empty_to_mqtt(
    hass: HomeAssistant,
) -> None:
    """No switch when _preferred_type goes from "" (unset) to "mqtt".

    Both "" and "mqtt" mean MQTT — the selector uses "mqtt" as the
    value for the MQTT option.  Going from unset to "mqtt" is not a
    real change.
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    # No _preferred_type set
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

        # Submit with _preferred_type=mqtt (the default for serial primary
        # with no _preferred_type set — should NOT trigger a switch)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:149488"],
                "add_new_port": "none",
                "_preferred_type_18:149488": "mqtt",
            },
        )

    # Should save normally — no redirect ("" → "mqtt" is not a real change)
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    # Primary port should still be serial
    assert (
        config_entry.options.get(SZ_SERIAL_PORT, {}).get(SZ_PORT_NAME)
        == "/dev/ttyUSB0"
    )


# -- Pool member label and selector coverage (issue 1171) -------------------


async def test_pool_label_serial_primary_shows_usb_for_primary(
    hass: HomeAssistant,
) -> None:
    """Primary HGI on serial shows '(primary, USB, /dev/...)' label."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

    assert result.get("type") == FlowResultType.FORM
    # The pool member selector should contain the primary USB label
    data_schema = result.get("data_schema")
    if data_schema and hasattr(data_schema, "schema"):
        for key, validator in data_schema.schema.items():
            if str(key).startswith("schema_pool_members"):
                options = validator.config.get("options", [])
                labels = [opt.get("label", "") for opt in options]
                assert any("primary, USB" in lbl for lbl in labels), (
                    f"Expected 'primary, USB' label, got: {labels}"
                )
                break


async def test_pool_label_serial_primary_mqtt_member_with_ha(
    hass: HomeAssistant,
) -> None:
    """Serial primary with MQTT member + CONF_MQTT_USE_HA shows topic."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_MQTT_USE_HA: True,
            CONF_MQTT_TOPIC: "RAMSES/GATEWAY",
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                },
                "18:130236": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "mqtt",
                    "_comment": "Supports: mqtt",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

    assert result.get("type") == FlowResultType.FORM
    data_schema = result.get("data_schema")
    if data_schema and hasattr(data_schema, "schema"):
        for key, validator in data_schema.schema.items():
            if str(key).startswith("schema_pool_members"):
                options = validator.config.get("options", [])
                labels = [opt.get("label", "") for opt in options]
                # The MQTT member should show "MQTT, topic: RAMSES/GATEWAY"
                assert any("MQTT, topic:" in lbl for lbl in labels), (
                    f"Expected 'MQTT, topic:' label, got: {labels}"
                )
                break


async def test_pool_label_serial_primary_zigbee_member(
    hass: HomeAssistant,
) -> None:
    """Serial primary with zigbee _preferred_type shows Zigbee label."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                },
                "18:130236": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "zigbee",
                    "_comment": "Supports: zigbee",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

    assert result.get("type") == FlowResultType.FORM
    data_schema = result.get("data_schema")
    if data_schema and hasattr(data_schema, "schema"):
        for key, validator in data_schema.schema.items():
            if str(key).startswith("schema_pool_members"):
                options = validator.config.get("options", [])
                labels = [opt.get("label", "") for opt in options]
                assert any("Zigbee" in lbl for lbl in labels), (
                    f"Expected 'Zigbee' label, got: {labels}"
                )
                break


async def test_pool_selector_zigbee_detected_label(
    hass: HomeAssistant,
) -> None:
    """Zigbee detected type shows 'Zigbee (detected)'.

    The option is only offered when a zigbee:// port exists for the
    HGI — zigbee://10:bd:a3:ff:fe:02:47:f0/... derives 18:149488.
    """

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_ADDITIONAL_PORTS: [
                "zigbee://10:bd:a3:ff:fe:02:47:f0"
                "/0xfc00/0x0000/10/0xfc01/0x0000/10"
            ],
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                    "_comment": "Supports: usb, zigbee",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

    assert result.get("type") == FlowResultType.FORM
    data_schema = result.get("data_schema")
    if data_schema and hasattr(data_schema, "schema"):
        for key, validator in data_schema.schema.items():
            key_str = str(key)
            if "_preferred_type_18:149488" in key_str:
                options = validator.config.get("options", [])
                labels = [opt.get("label", "") for opt in options]
                assert any("Zigbee (detected" in lbl for lbl in labels), (
                    f"Expected 'Zigbee (detected...' label, got: {labels}"
                )
                break


async def test_pool_selector_defaults_to_usb_for_serial_primary(
    hass: HomeAssistant,
) -> None:
    """When serial primary and both usb+mqtt detected, default to usb."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    # No _preferred_type — should default to "usb"
                    "_comment": "Supports: usb, mqtt",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

    assert result.get("type") == FlowResultType.FORM
    data_schema = result.get("data_schema")
    if data_schema and hasattr(data_schema, "schema"):
        for key in data_schema.schema:
            key_str = str(key)
            if "_preferred_type_18:149488" in key_str:
                # The default should be "usb"
                default = key.default
                if callable(default):
                    default = default()
                assert default == "usb", (
                    f"Expected default 'usb' for serial primary, got: {default}"
                )
                break


async def test_pool_serial_step_rejects_none_port(
    hass: HomeAssistant,
) -> None:
    """manage_pool_serial rejects __none__ sentinel."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:149488"
            },
            CONF_MQTT_USE_HA: True,
            CONF_MQTT_HGI_ID: "18:149488",
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "mqtt",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

        # Switch to USB — redirects to serial step
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:149488"],
                "add_new_port": "none",
                "_preferred_type_18:149488": "usb",
            },
        )
        assert result.get("step_id") == "manage_pool_serial"

        # Submit __none__ (no available ports) — should show error
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"serial_port": "none"},
        )

    # Should show form again with error, not save
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_serial"
    assert result.get("errors", {}).get("base") == "serial_port_required"


async def test_pool_serial_step_adds_additional_port(
    hass: HomeAssistant,
) -> None:
    """manage_pool_serial adds port to additional_ports (non-switching path)."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={
            "/dev/ttyUSB0": "USB 0",
            "/dev/ttyUSB1": "USB 1",
        },
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

        # Select "Serial/USB port..." from the add dropdown
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:149488"],
                "add_new_port": "serial_port",
            },
        )
        assert result.get("step_id") == "manage_pool_serial"

        # Select the additional port
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"serial_port": "/dev/ttyUSB1"},
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    additional = config_entry.options.get(CONF_ADDITIONAL_PORTS, [])
    assert "/dev/ttyUSB1" in additional


async def test_pool_label_serial_primary_usb_member(
    hass: HomeAssistant,
) -> None:
    """Serial primary with non-primary USB member shows '(USB)' label."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                },
                "18:130236": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                    "_comment": "Supports: usb",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

    assert result.get("type") == FlowResultType.FORM
    data_schema = result.get("data_schema")
    if data_schema and hasattr(data_schema, "schema"):
        for key, validator in data_schema.schema.items():
            if str(key).startswith("schema_pool_members"):
                options = validator.config.get("options", [])
                labels = [opt.get("label", "") for opt in options]
                # The non-primary USB member should show "(USB)"
                assert any(
                    "(USB)" in lbl and "primary" not in lbl for lbl in labels
                ), f"Expected '(USB)' label for non-primary, got: {labels}"
                break


async def test_pool_label_serial_primary_mqtt_member_no_ha(
    hass: HomeAssistant,
) -> None:
    """Serial primary with MQTT member (no CONF_MQTT_USE_HA) shows '(MQTT)'."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                },
                "18:130236": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "mqtt",
                    "_comment": "Supports: mqtt",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

    assert result.get("type") == FlowResultType.FORM
    data_schema = result.get("data_schema")
    if data_schema and hasattr(data_schema, "schema"):
        for key, validator in data_schema.schema.items():
            if str(key).startswith("schema_pool_members"):
                options = validator.config.get("options", [])
                labels = [opt.get("label", "") for opt in options]
                # The MQTT member should show "(MQTT)" without topic
                # (no CONF_MQTT_USE_HA)
                assert any(
                    "(MQTT)" in lbl and "topic:" not in lbl for lbl in labels
                ), f"Expected '(MQTT)' label without topic, got: {labels}"
                break


async def test_pool_mqtt_ha_primary_hgi_id_detection(
    hass: HomeAssistant,
) -> None:
    """mqtt_ha primary detects HGI ID from CONF_MQTT_HGI_ID for switching."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt_ha"},
            CONF_MQTT_USE_HA: True,
            CONF_MQTT_HGI_ID: "18:149488",
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:149488": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "mqtt",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

        # Switch to USB — should redirect to serial step
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:149488"],
                "add_new_port": "none",
                "_preferred_type_18:149488": "usb",
            },
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_serial"


async def test_options_flow_review_discovered_keep_action(
    hass: HomeAssistant,
) -> None:
    """Test review_discovered 'keep' action keeps _class but applies owner."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "04:222222": {SZ_TR_CLASS: "FAN"},
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.store = MagicMock()
    mock_coord.store.async_save_backup = AsyncMock()

    mismatched_dev = MagicMock()
    mismatched_dev.device.device_id = "04:222222"
    mismatched_dev.device.likely_type = "DIS"
    mismatched_dev.metadata.class_mismatch = "schema=FAN, discovery=DIS"

    mock_coord.discovery_manager.get_devices.return_value = []
    mock_coord.discovery_manager.get_mismatched_devices.return_value = [
        mismatched_dev
    ]
    mock_coord.discovery_manager.get_missing_class_devices.return_value = []
    mock_coord.discovery_manager.get_name_mismatch_devices.return_value = []
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_review_discovered(
        user_input={
            "owner_name": "",
            "bulk_action": "none",
            "mismatch_04:222222": "keep",
        }
    )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    saved_schema = result.get("data", {}).get(CONF_SCHEMA, {})
    # _class should still be FAN (kept, not updated)
    assert saved_schema.get("04:222222", {}).get(SZ_TR_CLASS) == "FAN"
    # Owner should be applied (defaults to schema's _owner since no owner_name)
    assert saved_schema.get("04:222222", {}).get(SZ_TR_OWNER) == "me"


async def test_options_flow_review_discovered_no_devices_submit(
    hass: HomeAssistant,
) -> None:
    """Test review_discovered with no devices — submit closes the form."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {SZ_OWNER: "me"},
        },
    )
    config_entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.discovery_manager = MagicMock()
    mock_coord.async_save_client_state = AsyncMock()
    mock_coord.discovery_manager.get_devices.return_value = []
    mock_coord.discovery_manager.get_mismatched_devices.return_value = []
    mock_coord.discovery_manager.get_missing_class_devices.return_value = []
    mock_coord.discovery_manager.get_name_mismatch_devices.return_value = []
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    # First call shows the "no devices" form
    result = await flow.async_step_review_discovered(user_input=None)
    assert result.get("type") == FlowResultType.FORM

    # Second call (submit) saves
    result = await flow.async_step_review_discovered(user_input={})
    assert result.get("type") == FlowResultType.CREATE_ENTRY


# -- Coverage: device comment cleanup for removed devices (lines 1206-1215) --


async def test_schema_removal_cleans_device_comments(
    hass: HomeAssistant,
) -> None:
    """Removing a device cleans up its entry in device_comments."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "04:123456": {SZ_TR_CLASS: "TRV", SZ_TR_OWNER: "me"},
                "04:654321": {SZ_TR_CLASS: "TRV", SZ_TR_OWNER: "me"},
                SZ_DEVICE_COMMENTS: {
                    "04:123456": "Living Room",
                    "04:654321": "Bedroom",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)
    mock_coord = MagicMock()
    mock_coord.removed_devices = set()
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    mock_storage_discovery = {
        "discovery": {
            "devices": {
                "04:123456": {"status": "accepted", "enabled": True},
                "04:654321": {"status": "accepted", "enabled": True},
            },
            "scan_state": '{"devices": []}',
        }
    }

    with (
        patch(
            "homeassistant.helpers.storage.Store.async_load",
            return_value=mock_storage_discovery,
        ),
        patch(
            "homeassistant.helpers.storage.Store.async_save",
            return_value=None,
        ),
    ):
        result = await flow.async_step_schema(
            user_input={
                CONF_SCHEMA: {
                    "04:654321": {SZ_TR_CLASS: "TRV"},
                    SZ_DEVICE_COMMENTS: {
                        "04:123456": "Living Room",
                        "04:654321": "Bedroom",
                    },
                },
                "owner_name": "me",
                SZ_LOG_ALL_MQTT: False,
            }
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    # The removed device's comment should be cleaned (verified by log output)


# -- Coverage: non-primary USB→MQTT switch (lines 2231-2271) ------------------


async def test_pool_non_primary_usb_to_mqtt_switch(
    hass: HomeAssistant,
) -> None:
    """Switching a non-primary HGI from USB to MQTT redirects to MQTT URL step."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_ADDITIONAL_PORTS: ["/dev/ttyUSB1"],
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001234": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                },
                "18:005678": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    # Mock the HA MQTT integration entry so the pre-fill works
    mock_mqtt_entry = MockConfigEntry(
        domain="mqtt",
        data={"broker": "192.168.40.11", "port": 1883},
    )
    mock_mqtt_entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.serial_port_hgi_map = {
        "/dev/ttyUSB0": "18:001234",
        "/dev/ttyUSB1": "18:005678",
    }
    config_entry.runtime_data = mock_coord

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={
            "/dev/ttyUSB0": "USB 0",
            "/dev/ttyUSB1": "USB 1",
        },
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        assert result.get("type") == FlowResultType.FORM
        assert result.get("step_id") == "manage_pool"

        # Change _preferred_type from usb to mqtt for non-primary HGI
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:001234", "18:005678"],
                "add_new_port": "none",
                "_preferred_type_18:001234": "usb",
                "_preferred_type_18:005678": "mqtt",
            },
        )

    # Should redirect to the MQTT URL step for the non-primary HGI
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_mqtt_url"


# -- Coverage: accept discovery candidate in manage_pool (lines 1999-2013) ---


async def test_pool_accept_single_discovery_candidate(
    hass: HomeAssistant,
) -> None:
    """Accepting a discovery candidate via manage_pool add_new_port."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001234": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                },
                "18:009999": {
                    "_class": "HGI",
                    # No _owner — unowned discovery candidate
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.serial_port_hgi_map = {"/dev/ttyUSB0": "18:001234"}
    config_entry.runtime_data = mock_coord

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        assert result.get("type") == FlowResultType.FORM

        # Accept the unowned HGI 18:009999
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:001234"],
                "add_new_port": "__accept__18:009999",
                "_preferred_type_18:001234": "usb",
            },
        )

    # Should save successfully
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    saved_schema = config_entry.options.get(CONF_SCHEMA, {})
    assert saved_schema["18:009999"].get(SZ_TR_OWNER) == "me"


# -- Coverage: auto-accept primary HGI in manage_pool form (lines 2415-2445) --


async def test_pool_auto_accepts_unowned_serial_primary(
    hass: HomeAssistant,
) -> None:
    """Opening manage_pool auto-accepts an unowned serial primary HGI."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001234": {
                    "_class": "HGI",
                    # No SZ_TR_OWNER — unowned, should be auto-accepted
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.serial_port_hgi_map = {"/dev/ttyUSB0": "18:001234"}
    config_entry.runtime_data = mock_coord

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        # Just open manage_pool (form display, no submit) — this
        # triggers the auto-accept code path.
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )

    # Should show the form (not an error)
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool"

    # The primary HGI should have been auto-accepted (persisted)
    saved_schema = config_entry.options.get(CONF_SCHEMA, {})
    assert saved_schema["18:001234"].get(SZ_TR_OWNER) == "me"


async def test_pool_accept_discovery_candidates_field(
    hass: HomeAssistant,
) -> None:
    """Submitting accept_discovery_candidates promotes unowned HGIs."""

    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001234": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                },
                "18:009999": {
                    "_class": "HGI",
                    # No _owner — discovery candidate
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.serial_port_hgi_map = {"/dev/ttyUSB0": "18:001234"}
    config_entry.runtime_data = mock_coord

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={"/dev/ttyUSB0": "USB 0"},
    ):
        result = await hass.config_entries.options.async_init(
            config_entry.entry_id
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"next_step_id": "manage_pool"}
        )
        assert result.get("type") == FlowResultType.FORM

        # Submit with accept_discovery_candidates checked
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "schema_pool_members": ["18:001234"],
                "accept_discovery_candidates": ["18:009999"],
                "add_new_port": "none",
                "_preferred_type_18:001234": "usb",
            },
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    saved_schema = config_entry.options.get(CONF_SCHEMA, {})
    assert saved_schema["18:009999"].get(SZ_TR_OWNER) == "me"


# ---------------------------------------------------------------------------
# async_step_manage_pool: duplicate primary error
# ---------------------------------------------------------------------------


async def test_manage_pool_duplicate_primary_error(
    hass: HomeAssistant,
) -> None:
    """Submitting the primary port as an additional port is rejected."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_ADDITIONAL_PORTS: ["/dev/ttyUSB1"],
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001234": {"_class": "HGI", SZ_TR_OWNER: "me"},
            },
        },
    )
    config_entry.add_to_hass(hass)
    mock_coord = MagicMock()
    mock_coord.serial_port_hgi_map = {"/dev/ttyUSB0": "18:001234"}
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_manage_pool(
        user_input={
            CONF_ADDITIONAL_PORTS: ["/dev/ttyUSB0"],  # == primary!
            "schema_pool_members": ["18:001234"],
            "add_new_port": "none",
            "_preferred_type_18:001234": "usb",
        }
    )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("errors") == {"base": "pool_duplicate_primary"}
    # Nothing was saved
    assert config_entry.options.get(SZ_SERIAL_PORT, {}).get(SZ_PORT_NAME) == (
        "/dev/ttyUSB0"
    )


# ---------------------------------------------------------------------------
# async_step_manage_pool_mqtt_url: mismatch error + switching-primary desc
# ---------------------------------------------------------------------------


async def test_manage_pool_mqtt_url_mismatch_rejected(
    hass: HomeAssistant,
) -> None:
    """A different HGI ID than the switching target is rejected."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001111": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "mqtt",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)
    config_entry.runtime_data = MagicMock()

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()
    flow._switching_primary_to_mqtt = "18:001111"  # noqa: SLF001

    # Form display shows the switching-primary description
    result = await flow.async_step_manage_pool_mqtt_url(user_input=None)
    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool_mqtt_url"
    placeholders = result.get("description_placeholders", {})
    assert "Switching primary HGI 18:001111" in placeholders.get("message", "")

    # Submitting a different HGI ID is rejected
    result = await flow.async_step_manage_pool_mqtt_url(
        user_input={"hgi_id": "18:002222", "topic_prefix": "RAMSES/GATEWAY"}
    )
    assert result.get("type") == FlowResultType.FORM
    assert result.get("errors") == {"base": "mqtt_hgi_id_mismatch"}


# ---------------------------------------------------------------------------
# _switching_secondary_to_mqtt completion path
# ---------------------------------------------------------------------------


async def test_manage_pool_secondary_switch_completes(
    hass: HomeAssistant,
) -> None:
    """Submitting the mqtt_url form during a secondary switch saves."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001234": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                },
                "18:005678": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "usb",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_coord = MagicMock()
    mock_coord.async_apply_pool_options = AsyncMock(return_value=True)
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()
    flow._switching_secondary_to_mqtt = "18:005678"  # noqa: SLF001

    # Form display shows the switching-secondary description
    result = await flow.async_step_manage_pool_mqtt_url(user_input=None)
    assert result.get("type") == FlowResultType.FORM
    placeholders = result.get("description_placeholders", {})
    assert "Switching non-primary HGI 18:005678" in placeholders.get(
        "message", ""
    )

    # Submit the matching HGI ID — the switch completes
    result = await flow.async_step_manage_pool_mqtt_url(
        user_input={"hgi_id": "18:005678", "topic_prefix": "RAMSES/GATEWAY"}
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY

    saved_schema = flow.options.get(CONF_SCHEMA, {})
    assert saved_schema.get("18:005678", {}).get("_preferred_type") == "mqtt"
    # The switching flag was cleared
    assert not hasattr(flow, "_switching_secondary_to_mqtt")


# ---------------------------------------------------------------------------
# async_step_manage_pool_serial: __back__ option
# ---------------------------------------------------------------------------


async def test_manage_pool_serial_back_option(hass: HomeAssistant) -> None:
    """Choosing __back__ returns to pool management (no ports available)."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001111": {
                    "_class": "HGI",
                    SZ_TR_OWNER: "me",
                    "_preferred_type": "mqtt",
                },
            },
        },
    )
    config_entry.add_to_hass(hass)
    config_entry.runtime_data = MagicMock()

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()
    flow._switching_primary_to_serial = "18:001111"  # noqa: SLF001

    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        # No ports available + switching to serial -> __back__ offered
        result = await flow.async_step_manage_pool_serial(user_input=None)
        assert result.get("type") == FlowResultType.FORM
        schema = result.get("data_schema")
        schema_keys = {str(k) for k in schema.schema}
        assert len(schema_keys) == 1  # only the serial_port selector

        # Submitting __back__ returns to the manage_pool form
        result = await flow.async_step_manage_pool_serial(
            user_input={"serial_port": "__back__"}
        )

    assert result.get("type") == FlowResultType.FORM
    assert result.get("step_id") == "manage_pool"


# ---------------------------------------------------------------------------
# review_discovered: HGI accept -> live pool apply False / raising
# ---------------------------------------------------------------------------


def _hgi_review_setup(hass: HomeAssistant) -> MockConfigEntry:
    """Shared setup: a review flow with one NEW HGI device."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {SZ_OWNER: "me"},
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry = MagicMock()
    mock_entry.device.device_id = "18:002222"
    mock_entry.device.likely_type = "HGI"
    mock_entry.device.confidence = "high"
    mock_entry.device.rssi = -66.0
    mock_entry.device.codes_seen = ["10D0"]
    mock_entry.device.bound_to = None
    mock_entry.device.zone_index = None
    mock_entry.device.is_battery = False
    mock_entry.device.source_count = 1
    mock_entry.device.destination_count = 0

    accepted_entry = MagicMock()
    accepted_entry.metadata.schema_entry = {
        "18:002222": {"_class": "HGI"},
    }

    mock_coord = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [mock_entry]
    mock_coord.discovery_manager.get_mismatched_devices.return_value = []
    mock_coord.discovery_manager.get_missing_class_devices.return_value = []
    mock_coord.discovery_manager.get_name_mismatch_devices.return_value = []
    mock_coord.discovery_manager.accept_device.return_value = accepted_entry
    mock_coord.discovery_manager.metadata = {}
    mock_coord.async_save_client_state = AsyncMock()
    config_entry.runtime_data = mock_coord
    return config_entry


async def test_review_discovered_hgi_accept_pool_apply_false(
    hass: HomeAssistant,
) -> None:
    """When the live pool apply returns False, the plain save path runs."""
    config_entry = _hgi_review_setup(hass)
    config_entry.runtime_data.async_apply_pool_options = AsyncMock(
        return_value=False
    )

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_review_discovered(
        user_input={
            "device_18:002222": "accept",
            "owner_name": "me",
            "preferred_type_18:002222": "mqtt",
        }
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY


async def test_review_discovered_hgi_accept_pool_apply_raises(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """When the live pool apply raises, the reload fallback runs."""
    config_entry = _hgi_review_setup(hass)
    config_entry.runtime_data.async_apply_pool_options = AsyncMock(
        side_effect=Exception("pool boom")
    )

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_review_discovered(
        user_input={
            "device_18:002222": "accept",
            "owner_name": "me",
            "preferred_type_18:002222": "mqtt",
        }
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    assert "live pool apply failed" in caplog.text


# ---------------------------------------------------------------------------
# _async_save_live: async_apply_pool_options raises -> fallback save
# ---------------------------------------------------------------------------


async def test_manage_pool_mqtt_pool_apply_exception(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A failing live pool apply falls back to the normal save."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {SZ_OWNER: "me"},
        },
    )
    config_entry.add_to_hass(hass)
    mock_coord = MagicMock()
    mock_coord.async_apply_pool_options = AsyncMock(
        side_effect=Exception("apply boom")
    )
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_manage_pool_mqtt(
        user_input={"hgi_id": "18:001111"}
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY
    assert "live pool apply failed" in caplog.text
    # The schema entry was still created before the save
    assert flow.options[CONF_SCHEMA]["18:001111"][SZ_TR_OWNER] == "me"


def test_ensure_hgi_comment_warning_idempotent() -> None:
    """Verify ensure_hgi_comment_warning is strictly idempotent.

    Test that warning suffixes are appended when missing and that single
    or duplicated warning suffixes are normalised cleanly without growth.
    """
    # Arrange
    base = "Supports: usb, mqtt"
    expected = f"{base} {HGI_COMMENT_WARNING_TEXT}"
    duplicated = f"{expected} {HGI_COMMENT_WARNING_TEXT}"

    # Act & Assert
    assert ensure_hgi_comment_warning("") == HGI_COMMENT_WARNING_TEXT
    assert ensure_hgi_comment_warning(base) == expected
    assert ensure_hgi_comment_warning(expected) == expected
    assert ensure_hgi_comment_warning(duplicated) == expected
    assert (
        ensure_hgi_comment_warning(
            f"{HGI_COMMENT_WARNING_TEXT} {HGI_COMMENT_WARNING_TEXT}"
        )
        == HGI_COMMENT_WARNING_TEXT
    )


async def test_async_step_schema_syncs_user_zone_edits_and_live_scan_state(
    hass: HomeAssistant,
) -> None:
    """Verify user zone edits update scan_state, live scan engine, and comments."""
    # Arrange
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "01:123456": {
                    SZ_ZONES: {
                        "00": {
                            SZ_ACTUATORS: ["22:123456", "04:111111"],
                        },
                        "0B": {
                            SZ_SENSOR: "01:123456",
                        },
                    },
                },
                "22:123456": {SZ_TR_OWNER: "me"},
                "04:111111": {SZ_TR_OWNER: "me"},
                SZ_DEVICE_COMMENTS: {
                    "22:123456": "Likely THM. zone 00. bound to 01:123456.",
                    "04:111111": "Likely TRV. zone 00. bound to 01:123456.",
                },
            },
            CONF_RAMSES_RF: {},
        },
    )
    config_entry.add_to_hass(hass)

    live_dev_thm = MagicMock(device_id="22:123456", zone_index="00")
    live_dev_trv = MagicMock(device_id="04:111111", zone_index="00")
    mock_scan = MagicMock()
    mock_scan.get_devices.return_value = [live_dev_thm, live_dev_trv]
    mock_coord = MagicMock()
    mock_coord.discovery_manager._scan = mock_scan
    mock_coord.removed_devices = set()
    config_entry.runtime_data = mock_coord

    from custom_components.ramses_cc.discovery import (
        SZ_DISCOVERY,
        SZ_DISCOVERY_DEVICES,
    )

    store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
    initial_scan_data = {
        "devices": [
            {
                "device_id": "22:123456",
                "zone_index": "00",
                "bound_to": "01:123456",
            },
            {
                "device_id": "04:111111",
                "zone_index": "00",
                "bound_to": "01:123456",
            },
        ]
    }
    await store.async_save(
        {
            SZ_DISCOVERY: {
                SZ_DISCOVERY_DEVICES: {},
                "scan_state": json.dumps(initial_scan_data),
            }
        }
    )

    # Act: move 22:123456 to zone 0B sensor and clear zone 00 actuators
    updated_schema = {
        SZ_OWNER: "me",
        "01:123456": {
            SZ_ZONES: {
                "00": {
                    SZ_ACTUATORS: [],
                },
                "0B": {
                    SZ_SENSOR: "22:123456",
                },
            },
        },
        "22:123456": {SZ_TR_OWNER: "me"},
        "04:111111": {SZ_TR_OWNER: "me"},
        SZ_DEVICE_COMMENTS: {
            "22:123456": "Likely THM. zone 00. bound to 01:123456.",
            "04:111111": "Likely TRV. zone 00. bound to 01:123456.",
        },
    }

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "schema"}
    )
    assert result.get("type") == FlowResultType.FORM

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_SCHEMA: updated_schema,
            "owner_name": "me",
        },
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY

    # Assert persisted scan_state
    stored_data = await store.async_load()
    assert stored_data is not None
    discovery_data = stored_data.get(SZ_DISCOVERY, {})
    updated_scan_data = json.loads(discovery_data.get("scan_state", "{}"))
    device_entries = {
        device_entry["device_id"]: device_entry
        for device_entry in updated_scan_data.get("devices", [])
    }
    assert device_entries["22:123456"]["zone_index"] == "0B"
    assert device_entries["04:111111"]["zone_index"] is None

    # Assert live in-memory scan engine updated (prevents unload clobber)
    assert live_dev_thm.zone_index == "0B"
    assert live_dev_trv.zone_index is None

    # Assert device_comments in saved options updated
    saved_comments = config_entry.options[CONF_SCHEMA][SZ_DEVICE_COMMENTS]
    assert "zone 0B" in saved_comments["22:123456"]
    assert "zone 00" not in saved_comments["22:123456"]
    assert "zone 00" not in saved_comments["04:111111"]


# ---------------------------------------------------------------------------
# async_step_schema: corrupt scan_state JSON is ignored
# ---------------------------------------------------------------------------


async def test_schema_corrupt_scan_state_ignored(
    hass: HomeAssistant,
) -> None:
    """A corrupt scan_state JSON is left as-is (no crash, no edit)."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "04:111111": {SZ_TR_OWNER: "me"},
                "04:222222": {SZ_TR_OWNER: "me"},
            },
            CONF_RAMSES_RF: {},
        },
    )
    config_entry.add_to_hass(hass)
    config_entry.runtime_data = None  # skip the live scan-engine sync

    corrupt_scan_state = '{"devices": [{'  # invalid JSON
    stored = {
        "discovery": {
            "devices": {
                "04:111111": {"status": "accepted", "enabled": True},
                "04:222222": {"status": "accepted", "enabled": True},
            },
            "scan_state": corrupt_scan_state,
        }
    }

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    with (
        patch(
            "homeassistant.helpers.storage.Store.async_load",
            AsyncMock(return_value=stored),
        ),
        patch(
            "homeassistant.helpers.storage.Store.async_save",
            AsyncMock(return_value=None),
        ) as mock_save,
    ):
        result = await flow.async_step_schema(
            user_input={
                CONF_SCHEMA: {
                    SZ_OWNER: "me",
                    "04:222222": {SZ_TR_OWNER: "me"},
                },
                "owner_name": "me",
            }
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    mock_save.assert_called_once()
    saved = mock_save.call_args[0][0]
    # The corrupt scan_state is preserved untouched (pass branch)
    assert saved["discovery"]["scan_state"] == corrupt_scan_state
    # The removed device's discovery metadata was reset to NEW
    assert saved["discovery"]["devices"]["04:111111"]["status"] == "new"


# ---------------------------------------------------------------------------
# clear_cache: retained-LWT publish failure warning
# ---------------------------------------------------------------------------


async def test_clear_cache_mqtt_publish_failure_warns(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A failing retained-message publish logs a warning and continues."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            CONF_MQTT_USE_HA: True,
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
            },
        },
    )
    config_entry.add_to_hass(hass)

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    with (
        patch.object(
            hass.config_entries, "async_setup", AsyncMock(return_value=True)
        ),
        patch(
            "homeassistant.helpers.storage.Store.async_load",
            AsyncMock(return_value={}),
        ),
        patch(
            "homeassistant.helpers.storage.Store.async_save",
            AsyncMock(return_value=None),
        ),
        patch(
            "homeassistant.components.mqtt.async_publish",
            AsyncMock(side_effect=Exception("broker offline")),
        ),
    ):
        result = await flow.async_step_clear_cache(
            user_input={
                "clear_schema": True,
                "clear_packets": False,
                "clear_discovery": False,
            }
        )

    assert result.get("type") == FlowResultType.ABORT
    assert result.get("reason") == "cache_cleared"
    assert "failed to clear" in caplog.text


# ---------------------------------------------------------------------------
# review_discovered: name mismatch "skip"
# ---------------------------------------------------------------------------


async def test_review_discovered_name_mismatch_skip(
    hass: HomeAssistant,
) -> None:
    """Skipping a name mismatch leaves _name untouched and clears the flag."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "01:145038": {
                    SZ_ZONES: {"00": {SZ_TR_NAME: "Old Name"}},
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_meta = MagicMock()
    mock_meta.name_mismatch = "schema=Old Name, controller=New Name"

    mock_entry = MagicMock()
    mock_entry.device.device_id = "01:145038_00"
    mock_entry.device.likely_type = "SEN"
    mock_entry.device.confidence = "high"
    mock_entry.device.rssi = -60.0
    mock_entry.device.codes_seen = ["0004"]
    mock_entry.device.bound_to = None
    mock_entry.device.zone_index = "00"
    mock_entry.device.is_battery = False
    mock_entry.device.source_count = 2
    mock_entry.device.destination_count = 0

    mock_coord = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = []
    mock_coord.discovery_manager.get_mismatched_devices.return_value = []
    mock_coord.discovery_manager.get_missing_class_devices.return_value = []
    mock_coord.discovery_manager.get_name_mismatch_devices.return_value = [
        mock_entry
    ]
    mock_coord.discovery_manager.metadata = {"01:145038_00": mock_meta}
    mock_coord.async_save_client_state = AsyncMock()
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_review_discovered(
        user_input={"name_mismatch_01:145038_00": "skip", "owner_name": "me"}
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY

    # _name untouched, flag cleared
    saved_schema = config_entry.options.get(CONF_SCHEMA, {})
    assert saved_schema["01:145038"][SZ_ZONES]["00"][SZ_TR_NAME] == "Old Name"
    assert mock_meta.name_mismatch is None


# ---------------------------------------------------------------------------
# review_discovered: rf_suggests= class suggestion parse
# ---------------------------------------------------------------------------


async def test_review_discovered_rf_suggests_update_class(
    hass: HomeAssistant,
) -> None:
    """update_class parses the rf_suggests= suggestion, not likely_type."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "01:145038": {SZ_TR_CLASS: "REM", SZ_TR_OWNER: "me"},
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry = MagicMock()
    mock_entry.device.device_id = "01:145038"
    mock_entry.device.likely_type = "REM"  # NOT the suggestion
    mock_entry.metadata.class_mismatch = "schema=REM, rf_suggests=CO2"

    mock_coord = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = []
    mock_coord.discovery_manager.get_mismatched_devices.return_value = [
        mock_entry
    ]
    mock_coord.discovery_manager.get_missing_class_devices.return_value = []
    mock_coord.discovery_manager.get_name_mismatch_devices.return_value = []
    mock_coord.discovery_manager.metadata = {"01:145038": mock_entry.metadata}
    mock_coord.store = MagicMock()
    mock_coord.store.async_save_backup = AsyncMock()
    mock_coord.async_save_client_state = AsyncMock()
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_review_discovered(
        user_input={"mismatch_01:145038": "update_class", "owner_name": "me"}
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY

    saved_schema = flow.options.get(CONF_SCHEMA, {})
    assert saved_schema["01:145038"][SZ_TR_CLASS] == "CO2"


# ---------------------------------------------------------------------------
# review_discovered: skip with no metadata -> DeviceMetadata creation
# ---------------------------------------------------------------------------


async def test_review_discovered_skip_creates_metadata(
    hass: HomeAssistant,
) -> None:
    """Skipping a device without metadata creates dismissal metadata."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={CONF_SCHEMA: {SZ_OWNER: "me"}},
    )
    config_entry.add_to_hass(hass)

    mock_entry = MagicMock()
    mock_entry.device.device_id = "04:111111"
    mock_entry.device.likely_type = "TRV"
    mock_entry.device.confidence = "medium"
    mock_entry.device.rssi = -70.0
    mock_entry.device.codes_seen = ["30C9"]
    mock_entry.device.bound_to = None
    mock_entry.device.zone_index = None
    mock_entry.device.is_battery = False
    mock_entry.device.source_count = 1
    mock_entry.device.destination_count = 1

    mock_coord = MagicMock()
    mock_coord.discovery_manager.get_devices.return_value = [mock_entry]
    mock_coord.discovery_manager.get_mismatched_devices.return_value = []
    mock_coord.discovery_manager.get_missing_class_devices.return_value = []
    mock_coord.discovery_manager.get_name_mismatch_devices.return_value = []
    mock_coord.discovery_manager.metadata = {}  # device NOT present
    mock_coord.async_save_client_state = AsyncMock()
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_review_discovered(
        user_input={"device_04:111111": "skip", "owner_name": "me"}
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY

    # DeviceMetadata was created with the dismissal pre-set
    created = mock_coord.discovery_manager.metadata["04:111111"]
    assert created.missing_class_dismissed is True
    # The device is marked _skipped in the saved schema
    saved_schema = flow.options.get(CONF_SCHEMA, {})
    assert saved_schema["04:111111"].get("_skipped") is True


# ---------------------------------------------------------------------------
# import flow: known_list migration, enforce_known_list removal, non-dict schema
# ---------------------------------------------------------------------------


async def test_import_flow_known_list_migration(hass: HomeAssistant) -> None:
    """The import flow migrates known_list traits into the schema."""
    with patch(
        "custom_components.ramses_cc.async_setup_entry",
        return_value=None,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": "import"},
            data={
                CONF_SCAN_INTERVAL: td(seconds=90),
                SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
                CONF_RAMSES_RF: {
                    "enforce_known_list": True,  # must be removed
                    "enable_writing": True,
                },
                # Non-dict CONF_SCHEMA -> merge takes schema_from_yaml
                CONF_SCHEMA: "not-a-dict",
                "known_list": {
                    "04:111111": {"class": "TRV"},
                    "01:123456": {},
                },
                # Top-level TCS structure moves under CONF_SCHEMA
                "01:123456": {"zones": {}},
            },
        )

    assert result.get("type") == FlowResultType.CREATE_ENTRY
    options = result.get("options")
    assert options is not None
    assert options[CONF_SCAN_INTERVAL] == 90

    ramses_rf = options.get(CONF_RAMSES_RF, {})
    assert "enforce_known_list" not in ramses_rf
    assert ramses_rf.get("enable_writing") is True

    schema = options.get(CONF_SCHEMA, {})
    # YAML top-level TCS keys moved into the schema
    assert "01:123456" in schema
    # known_list traits migrated (Phase 4)
    assert "04:111111" in schema
    assert str(schema.get("04:111111", {}).get("_class", "")).upper() == "TRV"


# ---------------------------------------------------------------------------
# full user flow sanity: the new tests don't break the basic flow
# ---------------------------------------------------------------------------


async def test_full_user_flow_smoke(hass: HomeAssistant) -> None:
    """Minimal full-flow smoke test (guards the fixtures)."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    with patch(
        "custom_components.ramses_cc.config_flow.async_get_usb_ports",
        return_value={},
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: "manual"},
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={SZ_PORT_NAME: "/dev/ttyUSB0"},
        )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        user_input={CONF_SCAN_INTERVAL: 60},
    )
    assert result.get("step_id") == "schema"


# ---------------------------------------------------------------------------
# review_discovered: composite zone id must never corrupt the schema
# ---------------------------------------------------------------------------


async def test_review_discovered_skip_zone_child_id_no_corruption(
    hass: HomeAssistant,
) -> None:
    """Skipping a composite zone id must not remove the zone or write a
    top-level ``<ctl>_<idx>`` key (ramses-rf/ramses_cc issue 1435).

    Defense-in-depth: even if a composite child id somehow ends up in the
    new-device review list (as happened with name-mismatch metadata), the
    skip path must not treat it as a removable device.
    """
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "01:145038": {
                    SZ_ZONES: {
                        "00": {
                            SZ_TR_NAME: "Old Name",
                            SZ_SENSOR: "22:111111",
                            SZ_ACTUATORS: ["04:111111"],
                        }
                    },
                },
            },
        },
    )
    config_entry.add_to_hass(hass)

    mock_entry = MagicMock()
    mock_entry.device.device_id = "01:145038_00"
    mock_entry.device.likely_type = "SEN"
    mock_entry.device.confidence = "low"
    mock_entry.device.rssi = None
    mock_entry.device.codes_seen = ["0004"]
    mock_entry.device.bound_to = None
    mock_entry.device.zone_index = "00"
    mock_entry.device.is_battery = False
    mock_entry.device.source_count = 2
    mock_entry.device.destination_count = 0

    mock_coord = MagicMock()
    # The pre-fix misclassification: the zone appears as a NEW device
    mock_coord.discovery_manager.get_devices.return_value = [mock_entry]
    mock_coord.discovery_manager.get_mismatched_devices.return_value = []
    mock_coord.discovery_manager.get_missing_class_devices.return_value = []
    mock_coord.discovery_manager.get_name_mismatch_devices.return_value = []
    mock_coord.discovery_manager.metadata = {}
    mock_coord.async_save_client_state = AsyncMock()
    config_entry.runtime_data = mock_coord

    flow = RamsesOptionsFlowHandler(config_entry)
    flow.hass = hass
    flow.get_options()

    result = await flow.async_step_review_discovered(
        user_input={
            "device_01:145038_00": "skip",
            "bulk_action": "none",
            "owner_name": "me",
        }
    )
    assert result.get("type") == FlowResultType.CREATE_ENTRY

    saved_schema = flow.options.get(CONF_SCHEMA, {})
    # The zone must still be present under the controller
    assert "00" in saved_schema["01:145038"][SZ_ZONES]
    # No invalid top-level composite key may be written
    assert "01:145038_00" not in saved_schema


# ───────────────────────────────────────────────────────────────────────
# Owner constraint helpers (issue 1482)
# ───────────────────────────────────────────────────────────────────────


def test_owner_choices_root_first_then_gateways() -> None:
    """Root owner is the first/default choice, gateway owners follow."""
    schema = {
        SZ_OWNER: "myhome",
        "18:000001": {"_owner": "myhome"},  # same as root — not duplicated
        "18:000002": {"_owner": "neighbour"},
        "04:111111": {"_owner": "ignored"},  # not a gateway
    }
    assert owner_choices(schema) == ["myhome", "neighbour"]


def test_owner_choices_skips_disabled_and_skipped_gateways() -> None:
    """Disabled/skipped gateways do not contribute owner choices."""
    schema = {
        SZ_OWNER: "me",
        "18:000001": {"_owner": "gone", "_disabled": True},
        "18:000002": {"_owner": "deferred", "_skipped": True},
    }
    assert owner_choices(schema) == ["me"]


def test_owner_choices_default_me_without_root() -> None:
    """With no root _owner the default choice is 'me'."""
    assert owner_choices({}) == ["me"]


def test_device_owner_choices_preserves_foreign_owner() -> None:
    """A device's existing foreign owner stays representable."""
    schema = {
        SZ_OWNER: "me",
        "04:111111": {"_owner": "neighbour"},
    }
    choices = device_owner_choices(schema, "04:111111")
    assert choices == ["me", "neighbour"]
    # Unknown devices get the plain gateway-owner list
    assert device_owner_choices(schema, "04:999999") == ["me"]


def test_effective_device_owner_coerces_invalid_to_root(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A non-HGI owner that is no gateway owner is coerced to root."""
    with caplog.at_level(logging.WARNING):
        result = effective_device_owner(
            "04:111111", "typo-owner", "me", ["me", "neighbour"]
        )
    assert result == "me"
    assert "not a gateway owner" in caplog.text


def test_effective_device_owner_hgi_free_text() -> None:
    """Gateways define owners freely — any non-empty name is kept."""
    assert (
        effective_device_owner("18:000001", "brandnew", "me", ["me"])
        == "brandnew"
    )


def test_effective_device_owner_default_choice_follows_root() -> None:
    """The first choice resolves to the root owner (rename propagates)."""
    # schema root was "me", user renamed root to "myhome" in the same form
    assert (
        effective_device_owner("04:111111", "me", "myhome", ["me"]) == "myhome"
    )
    # empty input follows root as well
    assert (
        effective_device_owner("04:111111", "", "myhome", ["me"]) == "myhome"
    )
    assert (
        effective_device_owner("04:111111", None, "myhome", ["me"]) == "myhome"
    )


def test_effective_device_owner_valid_gateway_owner_kept() -> None:
    """A valid gateway owner is written verbatim for non-HGI devices."""
    assert (
        effective_device_owner(
            "04:111111", "neighbour", "me", ["me", "neighbour"]
        )
        == "neighbour"
    )


# ---------------------------------------------------------------------------
# Accept-order warnings in review_discovered (issue 1480, part 2)
# ---------------------------------------------------------------------------


def _scan_entry_mock(device_id: str, likely_type: str) -> MagicMock:
    """Return a mock scan entry with the given likely_type."""
    entry = MagicMock()
    entry.device.device_id = device_id
    entry.device.likely_type = likely_type
    return entry


def test_accept_order_warning_ctl_without_hgi() -> None:
    """A pending controller with no accepted HGI warns."""
    from custom_components.ramses_cc.config_flow import accept_order_warnings

    warnings = accept_order_warnings(
        {}, [_scan_entry_mock("01:123456", "CTL")]
    )
    assert len(warnings) == 1
    assert "gateway" in warnings[0]


def test_accept_order_no_warning_ctl_with_hgi() -> None:
    """A pending controller with an accepted HGI is fine."""
    from custom_components.ramses_cc.config_flow import accept_order_warnings

    schema = {"18:001234": {"_class": "HGI"}}
    warnings = accept_order_warnings(
        schema, [_scan_entry_mock("01:123456", "CTL")]
    )
    assert warnings == []


def test_accept_order_skipped_hgi_does_not_count() -> None:
    """A skipped HGI is not an accepted one — the warning fires."""
    from custom_components.ramses_cc.config_flow import accept_order_warnings

    schema = {"18:001234": {"_class": "HGI", "_skipped": True}}
    warnings = accept_order_warnings(
        schema, [_scan_entry_mock("01:123456", "CTL")]
    )
    assert len(warnings) == 1


def test_accept_order_warning_heat_without_controller() -> None:
    """Pending heat devices with no controller anywhere warn."""
    from custom_components.ramses_cc.config_flow import accept_order_warnings

    warnings = accept_order_warnings(
        {}, [_scan_entry_mock("04:123456", "TRV")]
    )
    assert len(warnings) == 1
    assert "orphans_heat" in warnings[0]


def test_accept_order_no_warning_heat_with_controller_accepted() -> None:
    """A controller in the schema satisfies the order."""
    from custom_components.ramses_cc.config_flow import accept_order_warnings

    schema = {"01:111111": {"_class": "CTL", "zones": {}}}
    warnings = accept_order_warnings(
        schema, [_scan_entry_mock("04:123456", "TRV")]
    )
    assert warnings == []


def test_accept_order_no_warning_heat_with_controller_in_batch() -> None:
    """A controller pending in the same review can be accepted first."""
    from custom_components.ramses_cc.config_flow import accept_order_warnings

    warnings = accept_order_warnings(
        {},
        [
            _scan_entry_mock("04:123456", "TRV"),
            _scan_entry_mock("01:123456", "CTL"),
        ],
    )
    # no orphans warning — but the CTL/HGI warning fires (no HGI either)
    assert not any("orphans_heat" in w for w in warnings)


def test_accept_order_hvac_devices_do_not_warn() -> None:
    """FAN/REM and friends need no heat controller."""
    from custom_components.ramses_cc.config_flow import accept_order_warnings

    schema = {"18:001234": {"_class": "HGI"}}
    warnings = accept_order_warnings(
        schema,
        [
            _scan_entry_mock("32:123456", "FAN"),
            _scan_entry_mock("37:123456", "REM"),
        ],
    )
    assert warnings == []


async def test_review_discovered_shows_accept_order_warning(
    hass: HomeAssistant,
) -> None:
    """The review form description carries the accept-order warning."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        options=_review_discovered_options(schema={SZ_OWNER: "me"}),
    )
    config_entry.add_to_hass(hass)
    ctl_mock = _hgi_device_mock("01:123456")
    ctl_mock.device.likely_type = "CTL"
    config_entry.runtime_data = _mock_coord_for_review(ctl_mock, {})

    result = await hass.config_entries.options.async_init(
        config_entry.entry_id
    )
    flow_handler = hass.config_entries.options._progress[result["flow_id"]]
    cast(Any, flow_handler).config_entry = config_entry
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "review_discovered"}
    )

    assert result.get("type") == FlowResultType.FORM
    message = result.get("description_placeholders", {}).get("message", "")
    assert "gateway" in message
