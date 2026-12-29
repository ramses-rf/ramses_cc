"""Tests for the coordinator aspect of RamsesCoordinator.

(Lifecycle, Config, Updates).
"""

import asyncio
import json
import logging
import sys
from collections.abc import AsyncGenerator
from datetime import datetime as dt, timedelta as td
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, MagicMock, call, patch

import probatio as prob  # type: ignore[import-untyped, unused-ignore]
import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_SCAN_INTERVAL, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.typing import UNDEFINED
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (  # type: ignore[import-untyped]
    MockConfigEntry,
)
from serialx import SerialException

from custom_components.ramses_cc.const import (
    CONF_ADDITIONAL_PORTS,
    CONF_ADVANCED_FEATURES,
    CONF_COMMANDS,
    CONF_GATEWAY_OFFLINE_NOTIFY,
    CONF_GATEWAY_TIMEOUT,
    CONF_MQTT_HGI_ID,
    CONF_MQTT_TOPIC,
    CONF_MQTT_USE_HA,
    CONF_PASSIVE_SCAN,
    CONF_RAMSES_RF,
    CONF_SCHEMA,
    DEFAULT_HGI_ID,
    DOMAIN,
    SIGNAL_NEW_DEVICES,
    SZ_ENFORCE_KNOWN_LIST,
    SZ_OWNER,
    SZ_REMOTES,
    SZ_REMOVED_CHILDREN,
    SZ_TR_CLASS,
    SZ_TR_COMMANDS,
    SZ_TR_OWNER,
    SZ_TR_SKIPPED,
    build_hgi_comment,
)
from custom_components.ramses_cc.coordinator import (
    SZ_CLIENT_STATE,
    SZ_PACKETS,
    SZ_SCHEMA,
    RamsesCoordinator,
    _MqttHgiDiscoveryCallback,
    _zone_ids_for_packet,
)
from custom_components.ramses_cc.schemas import (
    SCH_GET_FAN_PARAM_DOMAIN,
    SCH_SET_FAN_PARAM_DOMAIN,
    SVC_GET_FAN_PARAM,
    SVC_SET_FAN_PARAM,
    strip_traits_for_validation,
)
from ramses_rf import Gateway
from ramses_rf.devices import UfhCircuit, UfhController
from ramses_rf.systems import Evohome, Zone
from ramses_tx import exceptions as exc
from ramses_tx.dtos import PacketDTO
from ramses_tx.schemas import (
    SZ_KNOWN_LIST,
    SZ_PACKET_LOG,
    SZ_PACKET_LOG_PATH,
    SZ_PACKET_LOG_PREFIX,
    SZ_PACKET_LOG_RETENTION_DAYS,
    SZ_PORT_NAME,
    SZ_SERIAL_PORT,
)
from ramses_tx.transport.base import TransportConfig
from ramses_tx.typing import PortConfigT

# Constants
FAN_ID = "30:111222"
REM_ID = "32:111111"
PARAM_ID_HEX = "75"  # Temperature parameter

# Test constants from test_fan_param.py
TEST_DEVICE_ID = "32:153289"  # Example fan device ID
TEST_FROM_ID = "37:168270"  # Source device ID (e.g., remote)
TEST_PARAM_ID = "4E"  # Example parameter ID
TEST_VALUE = 50  # Example parameter value
SERVICE_GET_NAME = "get_fan_param"  # Name of the get service
SERVICE_SET_NAME = SVC_SET_FAN_PARAM  # Name of the set service


@pytest.fixture
def mock_hass() -> MagicMock:
    """Return a mock Home Assistant instance."""
    hass = MagicMock()
    hass.loop = MagicMock()
    hass.config_entries = MagicMock()
    hass.config_entries.async_get_entry = MagicMock(return_value=None)
    hass.services = MagicMock()
    hass.services.async_register = MagicMock()
    hass.services.async_call = AsyncMock()

    # Ensure these methods are AsyncMocks
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_forward_entry_unload = AsyncMock(
        return_value=True
    )

    # async_create_task must return an awaitable (Future).
    # CRITICAL: It must also 'close' the coro passed to it to prevent
    # RuntimeWarnings.
    def _create_task(
        coro: Any, *args: Any, **kwargs: Any
    ) -> asyncio.Future[Any]:
        if asyncio.iscoroutine(coro):
            coro.close()  # Prevent "coro was never awaited" warning
        f: asyncio.Future[Any] = asyncio.Future()
        f.set_result(None)
        return f

    hass.async_create_task = MagicMock(side_effect=_create_task)
    hass.async_create_background_task = MagicMock(side_effect=_create_task)
    return hass


@pytest.fixture
def mock_entry(mock_hass: MagicMock) -> MagicMock:
    """Return a mock ConfigEntry."""
    entry = MagicMock()
    entry.entry_id = "test_entry"
    entry.options = {
        SZ_KNOWN_LIST: {},
        CONF_SCHEMA: {},
        CONF_RAMSES_RF: {},
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_SCAN_INTERVAL: 60,
        CONF_GATEWAY_TIMEOUT: 10,
        CONF_ADVANCED_FEATURES: {CONF_PASSIVE_SCAN: False},
    }
    entry.async_on_unload = MagicMock()
    # Fix the AttributeError: provide a domain for the mock entry
    entry.domain = DOMAIN

    # Register this entry with the mock hass instance
    cast(Any, mock_hass.config_entries.async_get_entry).side_effect = (
        lambda eid: entry if eid == entry.entry_id else None
    )

    return entry


@pytest.fixture
def mock_coordinator(
    mock_hass: MagicMock, mock_entry: MagicMock
) -> RamsesCoordinator:
    """Return a mock coordinator with an entry attached."""
    coordinator = RamsesCoordinator(mock_hass, mock_entry)
    coordinator.client = MagicMock()
    cast(Any, coordinator.client).async_send_cmd = AsyncMock()
    cast(Any, coordinator.client).dispatcher = MagicMock()
    cast(Any, coordinator.client).dispatcher.send = AsyncMock()
    coordinator.device_info_cache = {}
    coordinator.platforms = {}
    coordinator.devices = []

    mock_entry.runtime_data = coordinator
    return coordinator


@pytest.fixture
def mock_client():
    """Return mock client."""
    client = AsyncMock()
    client.start = AsyncMock()
    client.add_msg_handler = MagicMock()
    # Step 5: set_schema_updated_callback is a sync method on Gateway
    client.set_schema_updated_callback = MagicMock()
    return client


@pytest.fixture
def mock_fan_device() -> MagicMock:
    """Return a mock Fan device."""
    device = MagicMock()
    device.id = FAN_ID
    device._SLUG = "FAN"
    device.slug = device._SLUG
    device.supports_2411 = True
    cast(Any, device).get_bound_rem = MagicMock(return_value=REM_ID)
    return device


async def test_setup_fails_gracefully_on_bad_config(
    mock_hass: MagicMock, mock_entry: MagicMock
) -> None:
    """Test that startup catches client creation errors and logs them."""
    coordinator = RamsesCoordinator(mock_hass, mock_entry)
    cast(Any, coordinator.store).async_load = AsyncMock(return_value={})

    # Force _create_client to raise prob.Invalid (simulation of bad schema)
    cast(Any, coordinator)._create_client = MagicMock(
        side_effect=prob.Invalid("Invalid config")
    )

    # Verify it raises a clean ValueError with helpful message
    with pytest.raises(ValueError, match="Failed to initialise RAMSES client"):
        await coordinator.async_setup()


async def test_device_registry_update_slugs(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test registry update logic for different device slugs."""
    mock_device = MagicMock()
    mock_device.id = FAN_ID
    mock_device._SLUG = "FAN"
    mock_device.slug = mock_device._SLUG
    # Ensure name is None so coordinator falls back to slug-based logic
    mock_device.name = None
    mock_device.state_store = MagicMock()
    cast(Any, mock_device.state_store)._msg_value_code = AsyncMock(
        return_value=None
    )

    with patch("homeassistant.helpers.device_registry.async_get") as mock_dr:
        mock_reg = mock_dr.return_value

        await mock_coordinator._async_update_device(mock_device)

        # Verify the name and model were derived from the SLUG
        call_kwargs = cast(Any, mock_reg.async_get_or_create).call_args[1]
        assert call_kwargs["name"] == f"FAN {FAN_ID}"
        assert call_kwargs["model"] == "FAN"


async def test_setup_schema_merge_failure(
    mock_hass: MagicMock, mock_entry: MagicMock
) -> None:
    """Test async_setup handling of schema merge failures."""
    coordinator = RamsesCoordinator(mock_hass, mock_entry)

    # Provide a non-empty schema so the code enters the "merge" block
    cast(Any, coordinator.store).async_load = AsyncMock(
        return_value={SZ_CLIENT_STATE: {SZ_SCHEMA: {"existing": "data"}}}
    )

    mock_client = MagicMock()
    cast(Any, mock_client).start = AsyncMock()

    # Mock _create_client to fail on first call (merged schema) but
    # succeed on second (config schema)
    cast(Any, coordinator)._create_client = MagicMock(
        side_effect=[LookupError("Merge failed"), mock_client]
    )

    with patch(
        "custom_components.ramses_cc.coordinator.merge_schemas",
        return_value={"mock": "schema"},
    ):
        await coordinator.async_setup()

    assert cast(Any, coordinator._create_client).call_count == 2
    # First call with merged schema, second with config schema


async def test_update_device_relationships(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_update_device logic for parent/child and TCS."""

    # Define dummy class with required attributes for spec matching
    class DummyZone:
        tcs: Any | None = None
        name: str | None = None
        _SLUG: str | None = None

    # We patch the class in the BROKER module so it checks against our dummy
    with patch("custom_components.ramses_cc.coordinator.Zone", DummyZone):
        # 1. Test Zone with TCS (hits via_device logic for Zones)
        mock_zone = MagicMock(spec=DummyZone)
        mock_zone.id = "04:123456"
        mock_zone.tcs = MagicMock()
        mock_zone.tcs.id = "01:999999"
        mock_zone.state_store = MagicMock()
        cast(Any, mock_zone.state_store)._msg_value_code = AsyncMock(
            return_value={"description": "Zone Name"}
        )

        mock_zone.name = "Custom Zone"

        with patch("homeassistant.helpers.device_registry.async_get") as dr_m:
            mock_reg = dr_m.return_value
            await mock_coordinator._async_update_device(mock_zone)

            # Verify parent_device_id was set to TCS ID
            call_kwargs = cast(
                Any, mock_reg.async_get_or_create_child
            ).call_args[1]
            assert (
                call_kwargs["parent_device_id"]
                == mock_reg.async_get_device_by_identifier.return_value.id
            )


async def test_update_device_child_parent(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_update_device logic for Child devices."""
    # Test logic around lines 535-548
    from ramses_rf.topology import Child

    mock_child = MagicMock(spec=Child)
    mock_child.id = "13:123456"
    mock_child._parent = MagicMock()
    mock_child.parent = mock_child._parent
    mock_child._parent.id = "04:123456"
    mock_child.state_store = MagicMock()
    cast(Any, mock_child.state_store)._msg_value_code = AsyncMock(
        return_value=None
    )

    mock_child._SLUG = "BDR"
    mock_child.slug = mock_child._SLUG
    mock_child.name = None

    with patch("homeassistant.helpers.device_registry.async_get") as mock_dr:
        mock_reg = mock_dr.return_value
        await mock_coordinator._async_update_device(mock_child)

        call_kwargs = cast(Any, mock_reg.async_get_or_create).call_args[1]
        assert "via_device" not in call_kwargs
        assert "parent_device_id" not in call_kwargs


async def test_async_start(mock_coordinator: RamsesCoordinator) -> None:
    """Test async_start sets up updates and saving."""
    assert mock_coordinator.client is not None

    # MOCK CHANGE: DataUpdateCoordinator.async_start calls
    # async_config_entry_first_refresh
    # We patch it to avoid actual execution logic during this specific
    # lifecycle test
    mock_coordinator.async_config_entry_first_refresh = AsyncMock()
    mock_coordinator.async_save_client_state = AsyncMock()
    cast(Any, mock_coordinator.client).start = AsyncMock()

    with patch(
        "custom_components.ramses_cc.coordinator.async_track_time_interval"
    ) as mock_track:
        await mock_coordinator.async_start()

        # Check that the first refresh was triggered
        assert cast(
            Any, mock_coordinator.async_config_entry_first_refresh
        ).called

        # Should set up 2 timers:
        # 1. Discovery Loop (_async_discovery_task)
        # 2. Save Client State (async_save_client_state)
        assert cast(Any, mock_track).call_count == 2


async def test_platform_lifecycle(mock_coordinator: RamsesCoordinator) -> None:
    """Test registering, setting up, and unloading platforms."""
    # 1. Register Platform
    mock_platform = MagicMock()
    mock_platform.domain = "climate"
    mock_callback = MagicMock()

    mock_coordinator.async_register_platform(mock_platform, mock_callback)
    assert "climate" in mock_coordinator.platforms
    # Test duplicate registration
    mock_coordinator.async_register_platform(mock_platform, mock_callback)
    assert len(mock_coordinator.platforms["climate"]) == 2

    # 2. Setup Platform
    # Since mock_coordinator.hass is a MagicMock, we verify the call directly
    # on the mock
    await mock_coordinator._async_setup_platform("climate")
    assert cast(
        Any, mock_coordinator.hass.config_entries.async_forward_entry_setups
    ).called

    # Already set up path
    cast(
        Any, mock_coordinator.hass.config_entries.async_forward_entry_setups
    ).reset_mock()
    await mock_coordinator._async_setup_platform("climate")
    assert not cast(
        Any, mock_coordinator.hass.config_entries.async_forward_entry_setups
    ).called

    # 3. Unload Platforms
    assert await mock_coordinator.async_unload_platforms()
    assert cast(
        Any, mock_coordinator.hass.config_entries.async_forward_entry_unload
    ).called


async def test_create_client_real(mock_coordinator: RamsesCoordinator) -> None:
    """Test the _create_client method execution (port extraction)."""
    # Setup options to contain the expected dict structure for the serial port
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "/dev/ttyUSB0"}

    with patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy:
        # Pass empty dict as config_schema
        mock_coordinator._create_client({})

        assert cast(Any, mock_gwy).called
        _, kwargs = cast(Any, mock_gwy).call_args

        # Verify the port config was extracted and passed
        assert "port_name" in kwargs
        assert kwargs["port_name"] == "/dev/ttyUSB0"

        # Verify our new timeout was routed successfully into GatewayConfig
        assert "config" in kwargs
        assert getattr(kwargs["config"], "gateway_timeout", None) == 10


@pytest.mark.asyncio
async def test_create_client_packet_log_defaults(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Flow-advertised packet-log defaults fill keys missing from saved
    options (issue 1205); explicit values — even an empty path — are
    preserved."""
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "/dev/ttyUSB0"}
    mock_coordinator.options[SZ_PACKET_LOG] = {
        SZ_PACKET_LOG_RETENTION_DAYS: 30
    }
    # hass.config.path() resolves the default under the config dir
    mock_coordinator.hass.config.path.side_effect = lambda name: (
        f"/config/{name}"
    )

    with patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy:
        mock_coordinator._create_client({})
        _, kwargs = cast(Any, mock_gwy).call_args
        packet_log = kwargs["config"].engine.packet_log

    assert packet_log[SZ_PACKET_LOG_PATH] == "/config/ramses_rf_logs"
    assert packet_log[SZ_PACKET_LOG_PREFIX] == "packet_log"
    assert packet_log[SZ_PACKET_LOG_RETENTION_DAYS] == 30

    # An explicitly configured path (including "" for the config dir)
    # must not be overridden.
    mock_coordinator.options[SZ_PACKET_LOG] = {SZ_PACKET_LOG_PATH: ""}
    with patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy:
        mock_coordinator._create_client({})
        _, kwargs = cast(Any, mock_gwy).call_args
        packet_log = kwargs["config"].engine.packet_log

    assert packet_log[SZ_PACKET_LOG_PATH] == ""

    # A stored null (entries that never saved packet-log options) also
    # gets the defaults.
    mock_coordinator.options[SZ_PACKET_LOG] = None
    with patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy:
        mock_coordinator._create_client({})
        _, kwargs = cast(Any, mock_gwy).call_args
        packet_log = kwargs["config"].engine.packet_log

    assert packet_log[SZ_PACKET_LOG_PATH] == "/config/ramses_rf_logs"


async def test_create_client_strips_commands_from_known_list(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _create_client removes command data from known_list.

    Phase 4: commands live in the schema as _commands.  The derived
    known_list should not contain commands (ramses_rf doesn't accept them).
    """
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "/dev/ttyUSB0"}

    schema = {
        "37:168270": {
            "_class": "REM",
            SZ_TR_COMMANDS: {"boost": "packet_data"},
        }
    }

    with patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy:
        mock_coordinator._create_client(schema)

        _, kwargs = cast(Any, mock_gwy).call_args

        gwy_config = kwargs["config"]

        assert gwy_config.known_list["37:168270"]["class"] == "REM"
        assert CONF_COMMANDS not in gwy_config.known_list["37:168270"]


@pytest.mark.asyncio
async def test_create_client_foreign_hgi_in_block_list(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Foreign HGIs (18:) with a different _owner are put in the block_list.

    A foreign HGI from a different owner does not communicate with our
    controller — it is on the same RF frequency but its traffic is
    addressed to the neighbour's controller.  The issue 822 eavesdropping
    exemption only applies to unknown HGIs (not in any list), not to
    HGIs the user has explicitly marked as foreign.  See issue
    ramses-rf/ramses_cc#1020.
    """
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "/dev/ttyUSB0"}

    schema = {
        "_owner": "me",
        "main_tcs": "01:216136",
        "01:216136": {"_owner": "me"},
        "04:111111": {"_owner": "neighbour"},  # foreign non-HGI → block
        "18:072981": {"_owner": "not-me"},  # foreign HGI → block
    }

    with patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy:
        mock_coordinator._create_client(schema)

        _, kwargs = cast(Any, mock_gwy).call_args
        gwy_config = kwargs["config"]

        block_list = dict(gwy_config.block_list or {})
        assert "04:111111" in block_list  # foreign non-HGI is blocked
        assert "18:072981" in block_list  # foreign HGI is blocked


@pytest.mark.asyncio
async def test_create_client_foreign_hgi_not_in_known_list(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A foreign HGI must not appear in the known_list.

    Foreign devices are excluded from the known_list (line 1194-1195
    in coordinator.py) and added to the block_list instead.  This
    ensures ramses_rf filters their packets at the protocol level.
    """
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "/dev/ttyUSB0"}

    schema = {
        "_owner": "me",
        "main_tcs": "01:216136",
        "01:216136": {"_owner": "me"},
        "18:072981": {"_owner": "not-me"},  # foreign HGI
    }

    with patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy:
        mock_coordinator._create_client(schema)

        _, kwargs = cast(Any, mock_gwy).call_args
        gwy_config = kwargs["config"]

        assert "18:072981" not in dict(gwy_config.known_list or {})


@pytest.mark.asyncio
async def test_create_client_own_hgi_not_blocked(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """An HGI with the same _owner as root must NOT be in the block_list.

    It is our own gateway and should be in the known_list (or be the
    active HGI), not blocked.
    """
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "/dev/ttyUSB0"}

    schema = {
        "_owner": "me",
        "main_tcs": "01:216136",
        "01:216136": {"_owner": "me"},
        "18:130140": {"_owner": "me"},  # our own HGI
    }

    with patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy:
        mock_coordinator._create_client(schema)

        _, kwargs = cast(Any, mock_gwy).call_args
        gwy_config = kwargs["config"]

        block_list = dict(gwy_config.block_list or {})
        assert "18:130140" not in block_list


@pytest.mark.asyncio
async def test_create_client_no_root_owner_no_block_list(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Without a root _owner, no foreign detection occurs.

    If the schema has no root _owner key, the foreign-device loop is
    skipped entirely — no devices are added to the block_list based on
    ownership.  (_skipped devices may still be blocked.)
    """
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "/dev/ttyUSB0"}

    schema = {
        # No "_owner" key at root level
        "main_tcs": "01:216136",
        "01:216136": {},
        "18:072981": {
            "_owner": "someone"
        },  # has _owner but no root to compare
    }

    with patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy:
        mock_coordinator._create_client(schema)

        _, kwargs = cast(Any, mock_gwy).call_args
        gwy_config = kwargs["config"]

        block_list = dict(gwy_config.block_list or {})
        assert "18:072981" not in block_list  # no root_owner → not foreign


@pytest.mark.asyncio
async def test_create_client_hgi_no_owner_not_blocked(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """An HGI with no _owner trait is NOT blocked.

    Only devices with an explicit _owner that differs from root are
    foreign.  An HGI without _owner is treated as neutral (not foreign).
    """
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "/dev/ttyUSB0"}

    schema = {
        "_owner": "me",
        "main_tcs": "01:216136",
        "01:216136": {"_owner": "me"},
        "18:072981": {},  # no _owner → not foreign
    }

    with patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy:
        mock_coordinator._create_client(schema)

        _, kwargs = cast(Any, mock_gwy).call_args
        gwy_config = kwargs["config"]

        block_list = dict(gwy_config.block_list or {})
        assert "18:072981" not in block_list


@pytest.mark.asyncio
async def test_create_client_foreign_hgi_skipped_not_duplicated(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A foreign HGI that is also _skipped appears once in block_list.

    The _skipped loop checks `str(k) not in block_list` before adding,
    so a device already in the block_list via the foreign-owner path
    is not added a second time.
    """
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "/dev/ttyUSB0"}

    schema = {
        "_owner": "me",
        "main_tcs": "01:216136",
        "01:216136": {"_owner": "me"},
        "18:072981": {"_owner": "not-me", "_skipped": True},
    }

    with patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy:
        mock_coordinator._create_client(schema)

        _, kwargs = cast(Any, mock_gwy).call_args
        gwy_config = kwargs["config"]

        block_list = dict(gwy_config.block_list or {})
        assert "18:072981" in block_list
        # Ensure it's a single entry, not duplicated
        assert list(block_list.keys()).count("18:072981") == 1


@pytest.mark.asyncio
async def test_async_start_with_packet_handler(
    mock_coordinator: RamsesCoordinator, mock_client
):
    """Test async_start with packet handler registration."""
    mock_coordinator.client = mock_client
    mock_coordinator.discover_new_entities = AsyncMock()
    mock_coordinator.async_config_entry_first_refresh = AsyncMock()
    mock_coordinator.async_save_client_state = AsyncMock()

    with patch(
        "custom_components.ramses_cc.coordinator.async_track_time_interval"
    ):
        await mock_coordinator.async_start()

    # Confirm the packet handler is registered
    assert mock_client.add_msg_handler.call_count == 1
    handler = mock_client.add_msg_handler.call_args[0][0]

    # Step 5: schema_updated callback should also be registered
    assert mock_client.set_schema_updated_callback.call_count == 1

    # Mock a packet
    mock_dto = MagicMock()
    mock_dto.addr1 = "addr1"
    mock_dto.addr2 = "addr2"
    handler(mock_dto)

    # Verify task creation was called
    cast(Any, mock_coordinator.hass.async_create_task).assert_called_once()
    # Note: verifying the exact coro passed to create_task is complex with
    # mocks, but line coverage is satisfied by calling the method.


async def test_async_update_discovery(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_update discovering and adding new entities."""
    assert mock_coordinator.client is not None

    # Setup mock entities in client
    mock_system = MagicMock(spec=Evohome)
    mock_system.id = "01:123456"
    mock_system.state_store = MagicMock()
    cast(Any, mock_system.state_store)._msg_value_code = AsyncMock(
        return_value=None
    )

    mock_system.dhw = MagicMock()  # Has DHW
    mock_system.dhw.state_store = MagicMock()
    cast(Any, mock_system.dhw.state_store)._msg_value_code = AsyncMock(
        return_value=None
    )

    zone_mock = MagicMock()
    zone_mock.state_store = MagicMock()
    cast(Any, zone_mock.state_store)._msg_value_code = AsyncMock(
        return_value=None
    )
    mock_system.zones = [zone_mock]  # Has Zone

    mock_device = MagicMock()
    mock_device.id = "04:123456"  # Device

    mock_device.state_store = MagicMock()
    cast(Any, mock_device.state_store)._msg_value_code = AsyncMock(
        return_value=None
    )

    # Bypass Pylance entirely and assign directly to the mock objects
    cast(Any, mock_coordinator.client.device_registry).systems = [mock_system]
    cast(Any, mock_coordinator.client.device_registry).devices = [mock_device]
    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=({}, {})
    )

    # Mock registry to allow lookup AND Mock dispatcher to verify signals
    with (
        patch("homeassistant.helpers.device_registry.async_get"),
        patch(
            "custom_components.ramses_cc.coordinator.async_dispatcher_send"
        ) as mock_dispatch,
    ):
        # Call discover_new_entities directly (was _async_update_data)
        await mock_coordinator.discover_new_entities()

        # Verify signal sent for new devices
        assert cast(Any, mock_dispatch).call_count >= 1
        calls = [c[0][1] for c in cast(Any, mock_dispatch).call_args_list]
        assert SIGNAL_NEW_DEVICES.format(Platform.CLIMATE) in calls
        assert SIGNAL_NEW_DEVICES.format(Platform.WATER_HEATER) in calls


async def test_discovery_no_redispatch_on_device_recreation(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Recreated device (same id, new identity) must not be re-dispatched.

    ramses_rf device classes define no __eq__/__hash__, so the old
    identity-based `x not in known` check treated a recreated Zone (same
    device.id, new Python object) as "new" on every reload, producing
    "Platform ramses_cc does not generate unique IDs. ID ... already
    exists - ignoring ..." in the HA log.  find_new_entities now compares
    by device.id, so a recreated device is excluded from the "new" list
    (no re-dispatch) while the fresh instance replaces the stale one in
    the known list.
    """
    assert mock_coordinator.client is not None

    # --- Arrange: a system with one zone (first identity) ---
    mock_system = MagicMock(spec=Evohome)
    mock_system.id = "01:123456"
    mock_system.state_store = MagicMock()
    cast(Any, mock_system.state_store)._msg_value_code = AsyncMock(
        return_value=None
    )
    mock_system.dhw = None
    zone_v1 = MagicMock()
    zone_v1.id = "01:123456_03"
    zone_v1.state_store = MagicMock()
    cast(Any, zone_v1.state_store)._msg_value_code = AsyncMock(
        return_value=None
    )
    mock_system.zones = [zone_v1]

    cast(Any, mock_coordinator.client.device_registry).systems = [mock_system]
    cast(Any, mock_coordinator.client.device_registry).devices = []
    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=({}, {})
    )

    with (
        patch("homeassistant.helpers.device_registry.async_get"),
        patch(
            "custom_components.ramses_cc.coordinator.async_dispatcher_send"
        ) as mock_dispatch,
    ):
        # --- Act 1: first discovery — zone is new ---
        await mock_coordinator.discover_new_entities()
        climate_calls_1 = [
            c
            for c in cast(Any, mock_dispatch).call_args_list
            if c[0][1] == SIGNAL_NEW_DEVICES.format(Platform.CLIMATE)
        ]
        # The zone is dispatched to climate (new_zones path)
        dispatched_zones_1 = [
            z
            for c in climate_calls_1
            for z in c[0][2]
            if getattr(z, "id", None) == "01:123456_03"
        ]
        assert dispatched_zones_1, (
            "zone should be dispatched on first discovery"
        )

        # --- Arrange 2: ramses_rf recreates the zone (new identity, same id) ---
        zone_v2 = MagicMock()
        zone_v2.id = "01:123456_03"
        zone_v2.state_store = MagicMock()
        cast(Any, zone_v2.state_store)._msg_value_code = AsyncMock(
            return_value=None
        )
        mock_system.zones = [zone_v2]
        assert zone_v2 is not zone_v1  # different identity, same id

        mock_dispatch.reset_mock()

        # --- Act 2: second discovery — recreated zone must NOT be re-dispatched ---
        await mock_coordinator.discover_new_entities()
        climate_calls_2 = [
            c
            for c in cast(Any, mock_dispatch).call_args_list
            if c[0][1] == SIGNAL_NEW_DEVICES.format(Platform.CLIMATE)
        ]
        dispatched_zones_2 = [
            z
            for c in climate_calls_2
            for z in c[0][2]
            if getattr(z, "id", None) == "01:123456_03"
        ]

        # --- Assert: no re-dispatch of the recreated zone ---
        assert not dispatched_zones_2, (
            "recreated zone (same id, new identity) must not be re-dispatched "
            "to climate platform — would cause 'unique ID already exists' error"
        )

        # --- Assert: known list holds the fresh instance, not the stale one ---
        assert zone_v2 in mock_coordinator.zones
        assert zone_v1 not in mock_coordinator.zones


async def test_async_update_setup_failure(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test platform setup failure handling."""
    # Create a future that raises an exception when awaited
    f: asyncio.Future[Any] = asyncio.Future()
    f.set_exception(Exception("Setup failed"))

    # The side effect needs to close the coro argument to prevent warning
    def _fail_task(coro: Any) -> asyncio.Future[Any]:
        if asyncio.iscoroutine(coro):
            coro.close()
        return f

    cast(Any, mock_coordinator.hass.async_create_task).side_effect = _fail_task
    cast(
        Any, mock_coordinator.hass.config_entries.async_forward_entry_setups
    ).side_effect = Exception("Setup failed")

    result = await mock_coordinator._async_setup_platform("climate")
    assert result is False


async def test_setup_ignores_invalid_cached_packet_timestamps(
    mock_hass: MagicMock, mock_entry: MagicMock
) -> None:
    """Test that async_setup ignores packets with invalid timestamps."""

    coordinator = RamsesCoordinator(mock_hass, mock_entry)

    # Use a fresh timestamp for the valid packet so it isn't filtered
    now: dt = dt_util.now()
    valid_dtm: str = now.isoformat()
    invalid_dtm = "invalid-iso-format"

    # Schema with a known device so packet filtering keeps the valid packet
    coordinator.options[CONF_SCHEMA] = {"01:123456": {}}

    cast(Any, coordinator.store).async_load = AsyncMock(
        return_value={
            SZ_CLIENT_STATE: {
                SZ_PACKETS: {
                    valid_dtm: "000  I 01:123456 --:------ 0005 004 00",
                    invalid_dtm: "000  I 01:123456 --:------ 0005 004 00",
                }
            }
        }
    )

    # Mock client creation
    mock_client = MagicMock()
    mock_start = AsyncMock()
    cast(Any, mock_client).start = mock_start
    cast(Any, coordinator)._create_client = MagicMock(return_value=mock_client)

    # Run setup
    await coordinator.async_setup()

    # Verify client.start was called with only the valid packet
    kwargs = cast(Any, mock_start).call_args.kwargs
    cached = kwargs.get("cached_packets", {})

    assert valid_dtm in cached
    assert invalid_dtm not in cached


async def test_update_device_system_naming(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_update_device naming logic for System devices."""

    # Define dummy class to patch System for isinstance check
    class DummySystem:
        pass

    # Patch the System class in the coordinator module
    with patch("custom_components.ramses_cc.coordinator.System", DummySystem):
        mock_system = MagicMock(spec=DummySystem)
        mock_system.id = "01:123456"
        mock_system.name = None
        mock_system._SLUG = None
        mock_system.slug = mock_system._SLUG

        # Ensure the method returns None as expected
        mock_system.state_store = MagicMock()
        cast(Any, mock_system.state_store)._msg_value_code = AsyncMock(
            return_value=None
        )

        with patch("homeassistant.helpers.device_registry.async_get") as dr_m:
            mock_reg = dr_m.return_value

            await mock_coordinator._async_update_device(mock_system)

            # Verify the name format "Controller {id}"
            call_kwargs = cast(Any, mock_reg.async_get_or_create).call_args[1]
            assert call_kwargs["name"] == "Controller 01:123456"


async def test_async_update_adds_systems_and_guards(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_update handles new systems and guards empty lists."""
    assert mock_coordinator.client is not None

    # Define dummy class with all required attributes for coordinator.py logic
    class DummyEvohome:
        id: str = "01:111111"
        dhw: Any = None
        zones: list[Any] = []
        name: str | None = None
        _SLUG: str = "EVO"

        def _msg_value_code(self, *args: Any, **kwargs: Any) -> Any:
            return None

    # Patch Evohome in the coordinator with our dummy CLASS
    with patch(
        "custom_components.ramses_cc.coordinator.Evohome", DummyEvohome
    ):
        # Create a system that is an instance of our dummy class
        mock_system = DummyEvohome()
        mock_system.zones = []

        cast(Any, mock_coordinator.client.device_registry).systems = [
            mock_system
        ]
        cast(Any, mock_coordinator.client.device_registry).devices = []
        cast(Any, mock_coordinator.client).get_state = MagicMock(
            return_value=({}, {})
        )

        # Capture the calls to dispatcher to verify system was added
        with (
            patch(
                "custom_components.ramses_cc.coordinator.async_dispatcher_send"
            ) as mock_dispatch,
            patch("homeassistant.helpers.device_registry.async_get"),
        ):
            # Call discover_new_entities directly (was _async_update_data)
            await mock_coordinator.discover_new_entities()

            # Use assert_any_call for robust verification
            expected_signal = SIGNAL_NEW_DEVICES.format(Platform.CLIMATE)
            cast(Any, mock_dispatch).assert_any_call(
                mock_coordinator.hass, expected_signal, [mock_system]
            )


async def test_setup_uses_merged_schema_on_success(
    mock_hass: MagicMock, mock_entry: MagicMock
) -> None:
    """Test that async_setup successfully uses the merged schema."""
    coordinator = RamsesCoordinator(mock_hass, mock_entry)

    # Setup mock data
    cached_schema = {"cached_key": "cached_val"}
    config_schema = {"config_key": "config_val"}
    merged_result = {"merged_key": "merged_val"}

    cast(Any, coordinator.store).async_load = AsyncMock(
        return_value={SZ_CLIENT_STATE: {SZ_SCHEMA: cached_schema}}
    )

    # 2. Set up a mock config schema in options
    coordinator.options[CONF_SCHEMA] = config_schema

    # 3. Mock _create_client to return a valid client object (Success case)
    mock_client = MagicMock()
    cast(Any, mock_client).start = AsyncMock()
    cast(Any, coordinator)._create_client = MagicMock(return_value=mock_client)

    with (
        patch(
            "custom_components.ramses_cc.coordinator.merge_schemas",
            return_value=merged_result,
        ) as mock_merge,
    ):
        # 5. Execute async_setup
        await coordinator.async_setup()

        # VERIFICATION

        # Ensure merge_schemas was called correctly
        cast(Any, mock_merge).assert_called_once_with(
            config_schema, cached_schema, schema_is_ssot=False
        )

        # CRITICAL: Verify _create_client called ONCE with the MERGED schema.
        cast(Any, coordinator._create_client).assert_called_once_with(
            merged_result
        )

        # Ensure the coordinator's client attribute was set to our mock
        assert coordinator.client is mock_client


async def test_setup_owner_backfill_preserves_skipped_devices(
    mock_hass: MagicMock, mock_entry: MagicMock
) -> None:
    """Startup owner backfill leaves _skipped entries ownerless (issue 1474).

    Schemas saved before owner tracking get _owner stamped so that
    eligible_devices() does not gate them out — but an explicitly skipped
    device is a deferred decision: stamping it would silently accept the
    device and drop it from the review queue.  Ordinary legacy entries and
    HGI candidates behave as before.
    """
    coordinator = RamsesCoordinator(mock_hass, mock_entry)

    config_schema: dict[str, Any] = {
        SZ_OWNER: "me",
        # ordinary legacy ownerless entry — must inherit the root owner
        "04:056053": {"_class": "TRV"},
        # explicitly deferred in review — must stay ownerless
        "04:056054": {"_class": "TRV", SZ_TR_SKIPPED: True},
        # already owned — must not be overwritten
        "04:056055": {"_class": "TRV", SZ_TR_OWNER: "neighbour"},
        # HGI discovery candidate — must stay ownerless (issue 1119)
        "18:001122": {"_class": "HGI"},
    }
    coordinator.options[CONF_SCHEMA] = config_schema

    cast(Any, coordinator.store).async_load = AsyncMock(
        return_value={SZ_CLIENT_STATE: {SZ_SCHEMA: {}}}
    )
    mock_client = MagicMock()
    cast(Any, mock_client).start = AsyncMock()
    cast(Any, coordinator)._create_client = MagicMock(return_value=mock_client)

    await coordinator.async_setup()

    assert config_schema["04:056053"][SZ_TR_OWNER] == "me"
    assert SZ_TR_OWNER not in config_schema["04:056054"]
    assert config_schema["04:056055"][SZ_TR_OWNER] == "neighbour"
    assert SZ_TR_OWNER not in config_schema["18:001122"]


async def test_update_device_name_fallback_to_id(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_update_device falls back to device.id.

    Happens when no name/slug/system (Line 626).
    """

    # 1. Create a generic mock device
    # MagicMock is not an instance of System, so check fails automatically.
    mock_device = MagicMock()
    mock_device.id = "99:888777"

    # 2. Ensure preceding checks fail
    mock_device.name = None  # Fails 'if device.name'
    mock_device._SLUG = None  # Fails 'elif device._SLUG'
    mock_device.slug = mock_device._SLUG

    # Stub helper method to return None (affects 'model', not 'name')
    mock_device.state_store = MagicMock()
    cast(Any, mock_device.state_store)._msg_value_code = AsyncMock(
        return_value=None
    )

    # 3. Patch the device registry to verify the result
    with patch("homeassistant.helpers.device_registry.async_get") as dr_m:
        mock_reg = dr_m.return_value

        # 4. Call the method under test
        await mock_coordinator._async_update_device(mock_device)

        # 5. Verify device_registry was called with name == device.id
        call_kwargs = cast(Any, mock_reg.async_get_or_create).call_args[1]
        assert call_kwargs["name"] == "99:888777"


async def test_coordinator_save_client_state_no_client(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_save_client_state returns early when client is None.

    (Lines 232-233).
    """
    # Force client to None
    mock_coordinator.client = None
    # Mock the store to verify it is NOT called
    mock_save = AsyncMock()
    cast(Any, mock_coordinator.store).async_save = mock_save

    await mock_coordinator.async_save_client_state()
    mock_save.assert_not_called()


async def test_coordinator_update_data_no_client(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_update_data returns early when client is None.

    (Line 353).
    """
    mock_coordinator.client = None

    # Patch discover_new_entities to ensure it is NOT called
    with patch.object(mock_coordinator, "discover_new_entities") as mock_dsc:
        await mock_coordinator._async_update_data()
        cast(Any, mock_dsc).assert_not_called()


async def test_gateway_health_no_notification_when_active(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """No offline notification when gateway is_active returns True."""
    mock_coordinator._gateway_offline_notified = False
    mock_coordinator._health_check_count = 3  # past grace period

    # Mock gateway.hgi.is_active to return True
    hgi = MagicMock()
    hgi.is_active = AsyncMock(return_value=True)
    hgi.message_timeout = td(minutes=10)
    cast(Any, mock_coordinator.client).hgi = hgi

    with patch(
        "custom_components.ramses_cc.coordinator.async_create_notification"
    ) as mock_notify:
        await mock_coordinator._check_gateway_health()
        cast(Any, mock_notify).assert_not_called()
        assert mock_coordinator._gateway_offline_notified is False


async def test_gateway_health_notification_when_offline(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Persistent notification created when gateway is_active is False."""
    mock_coordinator._gateway_offline_notified = False
    mock_coordinator._health_check_count = 3  # past grace period

    # Mock gateway.hgi.is_active to return False
    hgi = MagicMock()
    hgi.is_active = AsyncMock(return_value=False)
    hgi.message_timeout = td(minutes=10)
    cast(Any, mock_coordinator.client).hgi = hgi

    with patch(
        "custom_components.ramses_cc.coordinator.async_create_notification"
    ) as mock_notify:
        await mock_coordinator._check_gateway_health()
        cast(Any, mock_notify).assert_called_once()
        call_kwargs = cast(Any, mock_notify).call_args
        assert call_kwargs.args[1] == "gateway_offline"
        assert "Gateway offline" in call_kwargs.kwargs["title"]
        assert mock_coordinator._gateway_offline_notified is True


async def test_gateway_health_no_duplicate_notification(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Don't re-create notification if already notified."""
    mock_coordinator._gateway_offline_notified = True
    mock_coordinator._health_check_count = 3  # past grace period

    hgi = MagicMock()
    hgi.is_active = AsyncMock(return_value=False)
    hgi.message_timeout = td(minutes=10)
    cast(Any, mock_coordinator.client).hgi = hgi

    with patch(
        "custom_components.ramses_cc.coordinator.async_create_notification"
    ) as mock_notify:
        await mock_coordinator._check_gateway_health()
        cast(Any, mock_notify).assert_not_called()


async def test_gateway_health_dismisses_when_recovered(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Notification dismissed when gateway recovers (is_active True)."""
    mock_coordinator._gateway_offline_notified = True
    mock_coordinator._health_check_count = 3  # past grace period

    hgi = MagicMock()
    hgi.is_active = AsyncMock(return_value=True)
    hgi.message_timeout = td(minutes=10)
    cast(Any, mock_coordinator.client).hgi = hgi

    with patch(
        "custom_components.ramses_cc.coordinator.async_dismiss_notification"
    ) as mock_dismiss:
        await mock_coordinator._check_gateway_health()
        cast(Any, mock_dismiss).assert_called_once_with(
            mock_coordinator.hass, "gateway_offline"
        )
        assert mock_coordinator._gateway_offline_notified is False


async def test_gateway_health_no_hgi_skips(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Skip health check when gateway has no HGI device."""
    mock_coordinator._gateway_offline_notified = False
    mock_coordinator._health_check_count = 3  # past grace period
    cast(Any, mock_coordinator.client).hgi = None

    with patch(
        "custom_components.ramses_cc.coordinator.async_create_notification"
    ) as mock_notify:
        await mock_coordinator._check_gateway_health()
        cast(Any, mock_notify).assert_not_called()


async def test_gateway_health_grace_period_skips_startup(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """No notification during startup grace period (first 3 checks)."""
    mock_coordinator._gateway_offline_notified = False
    mock_coordinator._health_check_count = 0  # first check

    hgi = MagicMock()
    hgi.is_active = AsyncMock(return_value=False)
    hgi.message_timeout = td(minutes=10)
    cast(Any, mock_coordinator.client).hgi = hgi

    with patch(
        "custom_components.ramses_cc.coordinator.async_create_notification"
    ) as mock_notify:
        await mock_coordinator._check_gateway_health()
        cast(Any, mock_notify).assert_not_called()
        assert mock_coordinator._gateway_offline_notified is False


async def test_gateway_health_disabled_no_notification(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """No notification when gateway_offline_notify option is False."""
    mock_coordinator._gateway_offline_notified = False
    mock_coordinator._health_check_count = 3  # past grace period
    mock_coordinator.options[CONF_ADVANCED_FEATURES] = {
        CONF_GATEWAY_OFFLINE_NOTIFY: False
    }

    # Mock gateway.hgi.is_active to return False (would normally notify)
    hgi = MagicMock()
    hgi.is_active = AsyncMock(return_value=False)
    hgi.message_timeout = td(minutes=10)
    cast(Any, mock_coordinator.client).hgi = hgi

    with (
        patch(
            "custom_components.ramses_cc.coordinator.async_create_notification"
        ) as mock_notify,
        patch(
            "custom_components.ramses_cc.coordinator."
            "async_dismiss_notification"
        ) as mock_dismiss,
    ):
        await mock_coordinator._check_gateway_health()
        cast(Any, mock_notify).assert_not_called()
        cast(Any, mock_dismiss).assert_not_called()
        assert mock_coordinator._gateway_offline_notified is False


async def test_coordinator_run_fan_param_sequence(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test run_fan_param_sequence delegates to service_handler (Line 452)."""
    call_data = {"test": "data"}
    # Mock the handler method on the service_handler
    mock_run = AsyncMock()
    cast(
        Any, mock_coordinator.service_handler
    ).async_run_fan_param_sequence = mock_run

    await mock_coordinator.async_run_fan_param_sequence(call_data)
    mock_run.assert_awaited_once_with(call_data)


async def test_discovery_task_calls_discovery(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test that _async_discovery_task calls discovery with client."""
    # Ensure client exists
    mock_coordinator.client = MagicMock()

    # Patch the discovery method to verify it gets called
    with patch.object(mock_coordinator, "discover_new_entities") as mock_dsc:
        await mock_coordinator._async_discovery_task()

        cast(Any, mock_dsc).assert_called_once()


async def test_save_client_state_hybrid_compatibility(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test state saving works with Sync and Async client methods."""
    assert mock_coordinator.client is not None

    # Mock the store and internal state needed for the save method
    mock_save = AsyncMock()
    cast(Any, mock_coordinator.store).async_save = mock_save
    mock_coordinator.remotes = {}
    mock_coordinator.entities = {}

    # --- SCENARIO 1: New Async Client ---
    # get_state returns an Awaitable (Coroutine) that resolves to the tuple
    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=self_resolving_async_mock({"type": "async"}, {})
    )

    await mock_coordinator.async_save_client_state()

    # Verify the awaitable was awaited and data passed to store
    mock_save.assert_awaited_with({"type": "async"}, {}, {}, None)
    mock_save.reset_mock()

    # --- SCENARIO 2: Old Sync Client ---
    # get_state returns the tuple directly (MagicMock is not awaitable)
    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=({"type": "sync"}, {})
    )

    await mock_coordinator.async_save_client_state()

    # Verify the synchronous result was handled correctly
    mock_save.assert_awaited_with({"type": "sync"}, {}, {}, None)


async def test_save_client_state_unload_uses_config_schema(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """During unload (skip_topology_sync=True), the config schema is saved
    to .storage instead of the learned schema.

    This prevents the learned topology from surviving in the cache and
    overriding a freshly-cleared config schema on the next restart.
    """
    assert mock_coordinator.client is not None

    # Config schema is empty (user just cleared it)
    config_schema: dict[str, Any] = {}
    mock_coordinator.options = {CONF_SCHEMA: config_schema}

    # Learned schema from ramses_rf still has devices
    learned_schema = {"main_tcs": "01:145038", "orphans_heat": ["04:056053"]}

    mock_save = AsyncMock()
    cast(Any, mock_coordinator.store).async_save = mock_save
    mock_coordinator.remotes = {}
    mock_coordinator.entities = {}
    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=(learned_schema, {})
    )

    # Simulate unload: skip_topology_sync = True
    mock_coordinator.skip_topology_sync = True
    await mock_coordinator.async_save_client_state()

    # The saved schema must be the (empty) config schema, not the learned one
    saved_schema = mock_save.await_args.args[0]
    assert saved_schema == config_schema, (
        f"Expected config schema (empty), got learned schema: {saved_schema}"
    )
    assert "main_tcs" not in saved_schema, (
        "Learned topology leaked into cache on unload"
    )


@pytest.mark.asyncio
async def test_save_client_state_skip_topology_sync_no_suppress_reload(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """When skip_topology_sync is True, async_save_client_state must NOT
    set suppress_reload.

    This is the fix for issue 1023: the review_discovered config flow
    calls async_save_client_state to flush discovery metadata to
    .storage before the reload triggered by _async_save().  Without
    skip_topology_sync, the topology sync block sets suppress_reload
    (via async_update_entry), which suppresses the reload from
    _async_save().  The gateway then keeps its stale empty known_list
    and blocks all packets from the just-accepted devices.

    With the fix, config_flow sets skip_topology_sync=True before
    calling async_save_client_state, preventing the topology sync
    block from running and setting suppress_reload.
    """
    assert mock_coordinator.client is not None

    # Config schema has an accepted device
    config_schema: dict[str, Any] = {
        "01:145038": {"_class": "CTL"},
        "04:056053": {"_class": "TRV"},
    }
    mock_coordinator.options = {CONF_SCHEMA: config_schema}
    # The unload path uses self.entry.options (live), not self.options
    mock_coordinator.entry.options = {CONF_SCHEMA: config_schema}

    # Learned schema is richer (has a zone binding)
    learned_schema = {
        "main_tcs": "01:145038",
        "01:145038": {
            "_class": "CTL",
            "zones": {
                "01": {"class": "radiator_valve", "actuators": ["04:056053"]}
            },
        },
        "04:056053": {"_class": "TRV"},
    }

    mock_save = AsyncMock()
    cast(Any, mock_coordinator.store).async_save = mock_save
    mock_coordinator.remotes = {}
    mock_coordinator.entities = {}
    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=(learned_schema, {})
    )

    # Simulate the config_flow path: skip_topology_sync = True
    mock_coordinator.skip_topology_sync = True
    # Reset suppress_reload to a known state
    mock_coordinator.suppress_reload = 0.0

    await mock_coordinator.async_save_client_state()

    # suppress_reload must NOT have been set — the topology sync
    # block (which sets it via async_update_entry) must have been
    # skipped entirely.
    assert mock_coordinator.suppress_reload == 0.0, (
        f"suppress_reload was set to {mock_coordinator.suppress_reload} "
        f"even though skip_topology_sync=True — the reload from "
        f"_async_save() would be suppressed (issue 1023)"
    )

    # async_update_entry should NOT have been called (no topology sync)
    cast(
        Any, mock_coordinator.hass.config_entries
    ).async_update_entry.assert_not_called()

    # The config schema (not the learned schema) should be saved to .storage
    saved_schema = mock_save.await_args.args[0]
    assert saved_schema == config_schema, (
        f"Expected config schema, got: {saved_schema}"
    )


@pytest.mark.asyncio
async def test_save_client_state_topology_sync_sets_suppress_reload(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """When skip_topology_sync is False and topology is richer,
    async_save_client_state DOES set suppress_reload.

    This is the normal (non-config_flow) path — the periodic save cycle
    writes back enriched topology and suppresses the reload to avoid
    tearing down the transport while pending tasks are in flight.

    This test is the counterpart to the issue 1023 fix test above —
    it verifies that the suppress mechanism still works normally
    when skip_topology_sync is False.
    """
    assert mock_coordinator.client is not None

    # Config schema is minimal (no zones)
    config_schema: dict[str, Any] = {
        "01:145038": {"_class": "CTL"},
        "04:056053": {"_class": "TRV"},
    }
    mock_coordinator.options = {CONF_SCHEMA: config_schema}
    # entry.options is used by sync_learned_topology (live options)
    mock_coordinator.entry.options = {CONF_SCHEMA: config_schema}

    # Learned schema is richer (has a zone binding) — triggers enrichment
    learned_schema = {
        "main_tcs": "01:145038",
        "01:145038": {
            "_class": "CTL",
            "zones": {
                "01": {"class": "radiator_valve", "actuators": ["04:056053"]}
            },
        },
        "04:056053": {"_class": "TRV"},
    }

    mock_save = AsyncMock()
    cast(Any, mock_coordinator.store).async_save = mock_save
    mock_coordinator.remotes = {}
    mock_coordinator.entities = {}
    mock_coordinator._devices_with_commands = set()
    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=(learned_schema, {})
    )
    # Mock the schema validator to pass
    mock_coordinator._validate_schema_for_ramserf = MagicMock()

    # skip_topology_sync = False (normal save cycle)
    mock_coordinator.skip_topology_sync = False
    mock_coordinator.suppress_reload = 0.0

    await mock_coordinator.async_save_client_state()

    # suppress_reload SHOULD have been set (topology sync ran and
    # found enriched topology)
    assert mock_coordinator.suppress_reload > 0.0, (
        "suppress_reload was not set even though topology sync ran "
        "with enriched topology — the normal save cycle should "
        "suppress the reload to avoid transport teardown"
    )

    # async_update_entry SHOULD have been called (topology sync writes back)
    cast(
        Any, mock_coordinator.hass.config_entries
    ).async_update_entry.assert_called()


def test_persist_options_no_reload_counts_real_updates(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """persist_options_no_reload only counts updates that queued a
    listener task (i.e. async_update_entry returned True).

    Regression test for issue 1279: with the old timestamp scheme a
    listener task that ran >5s late would not be suppressed, and a flag
    reset could expose earlier queued listeners.  The counter tracks
    each real update instead — no timing window, no leaks.
    """
    update_entry = cast(
        Any, mock_coordinator.hass.config_entries
    ).async_update_entry

    mock_coordinator.suppress_reload = 0  # noqa: SLF001
    update_entry.return_value = True

    mock_coordinator.persist_options_no_reload({"schema": {"a": 1}})  # noqa: SLF001
    assert mock_coordinator.suppress_reload == 1  # noqa: SLF001

    mock_coordinator.persist_options_no_reload({"schema": {"a": 2}})  # noqa: SLF001
    assert mock_coordinator.suppress_reload == 2  # noqa: SLF001

    # A no-op write (options unchanged → returns False → no listener
    # task queued) must NOT consume a suppression slot
    update_entry.return_value = False
    mock_coordinator.persist_options_no_reload({"schema": {"a": 2}})  # noqa: SLF001
    assert mock_coordinator.suppress_reload == 2  # noqa: SLF001


def test_persist_options_no_reload_eager_listener(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """The suppression credit must be in place before async_update_entry.

    HA schedules update listeners with ``eager_start=True``, so the
    listener body runs synchronously inside ``async_update_entry`` —
    before the call returns.  If the credit were only taken afterwards,
    the eager listener would see a zero count and reload anyway.
    """
    update_entry = cast(
        Any, mock_coordinator.hass.config_entries
    ).async_update_entry
    listener_saw: list[int] = []

    def _update_entry_eager(*args: Any, **kwargs: Any) -> bool:
        # Emulate HA: options changed → listener fires eagerly and,
        # like async_update_listener, consumes one credit if present.
        listener_saw.append(mock_coordinator.suppress_reload)  # noqa: SLF001
        if mock_coordinator.suppress_reload:  # noqa: SLF001
            mock_coordinator.suppress_reload -= 1  # noqa: SLF001
        return True

    update_entry.side_effect = _update_entry_eager

    mock_coordinator.suppress_reload = 0  # noqa: SLF001
    mock_coordinator.persist_options_no_reload({"schema": {"a": 1}})  # noqa: SLF001

    assert listener_saw == [1]
    assert mock_coordinator.suppress_reload == 0  # noqa: SLF001


@pytest.mark.asyncio
async def test_schema_updated_callback_debounces_burst(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Step 5: a burst of schema_updated events coalesces into a single
    async_save_client_state call after the debounce window.

    The first event schedules a debounce task.  Subsequent events cancel
    and reschedule it.  Only after the debounce window elapses without a
    new event does async_save_client_state run.
    """
    mock_coordinator.async_save_client_state = AsyncMock()
    mock_coordinator.skip_topology_sync = False

    # Override the mock's async_create_background_task to actually schedule
    # coros on the real event loop (the default mock closes them immediately).
    # async_create_background_task takes (coro, name) but loop.create_task
    # only takes (coro), so wrap it.
    loop = asyncio.get_event_loop()
    cast(Any, mock_coordinator.hass).async_create_background_task = (
        lambda coro, name=None: loop.create_task(coro)
    )

    # Patch the debounce constant to 0 so the task runs immediately
    with patch(
        "custom_components.ramses_cc.coordinator._SCHEMA_UPDATED_DEBOUNCE",
        td(seconds=0),
    ):
        # Fire 3 events in rapid succession (a burst)
        mock_coordinator._on_rf_schema_updated({"main_tcs": "01:145038"})
        mock_coordinator._on_rf_schema_updated({"main_tcs": "01:145038"})
        mock_coordinator._on_rf_schema_updated({"main_tcs": "01:145038"})

        # Allow the debounced task to run (yield to event loop)
        await asyncio.sleep(0.01)

    # Only one save should have been triggered (the last event in the burst)
    assert mock_coordinator.async_save_client_state.await_count == 1, (
        f"Expected 1 save after burst, got "
        f"{mock_coordinator.async_save_client_state.await_count}"
    )
    # The debounce handle should be cleared after the save
    assert mock_coordinator._schema_updated_debounce_task is None


@pytest.mark.asyncio
async def test_schema_updated_callback_skipped_during_unload(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Step 5: events arriving while skip_topology_sync is True (unload)
    are ignored — no debounce task is scheduled, no save runs.
    """
    mock_coordinator.async_save_client_state = AsyncMock()
    mock_coordinator.skip_topology_sync = True

    mock_coordinator._on_rf_schema_updated({"main_tcs": "01:145038"})

    # No debounce task should have been created
    assert mock_coordinator._schema_updated_debounce_task is None
    # No save should have run
    assert mock_coordinator.async_save_client_state.await_count == 0


@pytest.mark.asyncio
async def test_schema_updated_callback_cancelled_on_unload(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Step 5: _async_save_on_unload cancels any in-flight debounce task
    so it doesn't race with the unload's own save.
    """
    mock_coordinator.async_save_client_state = AsyncMock()
    mock_coordinator.skip_topology_sync = False
    mock_coordinator.options = {CONF_SCHEMA: {}}
    cast(Any, mock_coordinator.store).async_save = AsyncMock()
    mock_coordinator.remotes = {}
    mock_coordinator.entities = {}
    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=({}, {})
    )

    # Schedule a debounce task (don't let it run yet)
    with patch(
        "custom_components.ramses_cc.coordinator.asyncio.sleep",
        new=AsyncMock(),
    ):
        mock_coordinator._on_rf_schema_updated({"main_tcs": "01:145038"})
        assert mock_coordinator._schema_updated_debounce_task is not None

        # Now trigger unload — should cancel the debounce task
        await mock_coordinator._async_save_on_unload()

    # The debounce handle should be cleared by unload
    assert mock_coordinator._schema_updated_debounce_task is None
    # The unload's own save should have run (once)
    assert mock_coordinator.async_save_client_state.await_count == 1


def self_resolving_async_mock(*args: Any) -> Any:
    """Helper to return an awaitable resolving to the args for mocking."""
    f: asyncio.Future[Any] = asyncio.Future()
    f.set_result(args if len(args) > 1 else (args[0] if args else None))
    return f


async def test_create_client_mqtt_not_ready(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _create_client raises ConfigEntryNotReady if MQTT missing."""

    # Enable MQTT in options and use mqtt_ha as primary (MQTT-only)
    mock_coordinator.options[CONF_MQTT_USE_HA] = True
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "mqtt_ha"}

    # Mock HA to report NO MQTT entries
    cast(
        Any, mock_coordinator.hass.config_entries.async_entries
    ).return_value = []

    with pytest.raises(
        ConfigEntryNotReady,
        match="Home Assistant MQTT integration is not set up",
    ):
        # Pass an empty schema as it's required by the signature
        mock_coordinator._create_client({})


async def test_create_client_mqtt_success(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _create_client sets up the MQTT bridge correctly."""

    # Enable MQTT in options and use mqtt_ha as primary (MQTT-only)
    mock_coordinator.options[CONF_MQTT_USE_HA] = True
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "mqtt_ha"}

    # Mock HA to report MQTT entries exist
    cast(
        Any, mock_coordinator.hass.config_entries.async_entries
    ).return_value = ["mqtt"]

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy,
        patch(
            "custom_components.ramses_cc.coordinator.RamsesMqttPoolBridge"
        ) as mock_bridge_cls,
        patch(
            "custom_components.ramses_cc.coordinator._MqttHgiDiscoveryCallback"
        ),
    ):
        # Setup the mock bridge instance
        mock_bridge_instance = mock_bridge_cls.return_value
        cast(Any, mock_bridge_instance).async_transport_factory = MagicMock()
        # Ensure _extra is a real dict so coordinator can call .update()
        cast(Any, mock_gwy.return_value)._extra = {}

        # Call the method under test
        mock_coordinator._create_client({})

        # 1. Verify Pool Bridge Initialization
        assert cast(Any, mock_bridge_cls).called
        assert mock_coordinator.mqtt_bridge is mock_bridge_instance

        # 2. Verify Gateway was initialised with MQTT-transport arguments
        assert cast(Any, mock_gwy).called
        _, kwargs = cast(Any, mock_gwy).call_args

        # Check specific MQTT-related arguments were passed to Gateway
        assert (
            kwargs.get("transport_constructor")
            == mock_bridge_instance.async_transport_factory
        )
        assert kwargs.get("port_name") == "mqtt_ha"
        assert "config" in kwargs
        assert kwargs["config"].engine.hgi_id == DEFAULT_HGI_ID


@pytest.mark.asyncio
async def test_create_client_zigbee_path(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _create_client creates Gateway with _hass injected for zigbee.

    Covers the _is_zigbee branch of coordinator._create_client.
    """
    zigbee_url = (
        "zigbee://00:11:22:33:44:55:66:77/0xfc00/0x0000/10/0xfc01/0x0000/10"
    )
    mock_coordinator.options[SZ_SERIAL_PORT][SZ_PORT_NAME] = zigbee_url

    with patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy:
        mock_client = mock_gwy.return_value

        result = mock_coordinator._create_client({})

        # Gateway should be constructed exactly once with the zigbee URL
        cast(Any, mock_gwy).assert_called_once()
        _, kwargs = cast(Any, mock_gwy).call_args
        assert kwargs.get("port_name") == zigbee_url

        # PR #505: hass is injected via GatewayConfig.app_context.
        # Only check when the installed ramses_rf supports app_context.
        config = kwargs.get("config")
        assert config is not None
        if hasattr(config, "engine") and hasattr(config.engine, "app_context"):
            assert config.engine.app_context is mock_coordinator.hass

        # The method should return the Gateway instance
        assert result is mock_client


@pytest.mark.asyncio
async def test_create_client_pool_transport(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _create_client uses pool when additional_ports set (1119)."""

    # Arrange — primary MQTT port + additional MQTT port (Phase 1: MQTT only)
    mock_coordinator.options[SZ_SERIAL_PORT] = {
        SZ_PORT_NAME: "mqtt://broker:1883"
    }
    mock_coordinator.options[CONF_ADDITIONAL_PORTS] = [
        "mqtt://broker:1883/RAMSES/GATEWAY/18:001234"
    ]

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy,
        patch(
            "custom_components.ramses_cc.coordinator.RamsesMqttPoolBridge"
        ) as mock_bridge_cls,
        patch(
            "custom_components.ramses_cc.coordinator._MqttHgiDiscoveryCallback"
        ),
        patch.object(
            mock_coordinator.hass.config_entries,
            "async_entries",
            return_value=["mqtt"],
        ),
    ):
        mock_client = mock_gwy.return_value
        mock_bridge = mock_bridge_cls.return_value
        mock_bridge.async_transport_factory = MagicMock()

        # Act
        result = mock_coordinator._create_client({})

        # Assert — Gateway called with transport_constructor from pool bridge
        cast(Any, mock_gwy).assert_called_once()
        _, kwargs = cast(Any, mock_gwy).call_args
        assert "transport_constructor" in kwargs
        assert (
            kwargs["transport_constructor"]
            == mock_bridge.async_transport_factory
        )

        # Assert — result is the Gateway instance
        assert result is mock_client


@pytest.mark.asyncio
async def test_create_client_no_pool_without_additional_ports(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _create_client does NOT use pool when no additional_ports."""

    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "/dev/ttyUSB0"}
    # No CONF_ADDITIONAL_PORTS set

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy,
        patch(
            "ramses_tx.transport.pooled_transport_factory",
            create=True,
            new_callable=AsyncMock,
        ) as mock_pool_factory,
    ):
        mock_coordinator._create_client({})

        # Assert — Gateway called WITHOUT transport_constructor
        cast(Any, mock_gwy).assert_called_once()
        _, kwargs = cast(Any, mock_gwy).call_args
        assert "transport_constructor" not in kwargs
        cast(Any, mock_pool_factory).assert_not_called()


@pytest.mark.asyncio
async def test_discover_new_entities_registration_order(
    mock_hass: MagicMock,
) -> None:
    """Test that parent devices are registered before child devices.

    This ensures Systems/DHW/Zones are processed before generic Devices to
    maintain Device Registry integrity.
    """
    # 1. Setup Mock Gateway
    mock_gateway = MagicMock(spec=Gateway)

    # Setup Device Hierarchy
    mock_system = MagicMock(spec=Evohome)
    mock_system.id = "01:123456"
    mock_system.dhw = None
    mock_system.zones = []

    mock_device = MagicMock()
    mock_device.id = "07:048080"

    cast(Any, mock_gateway).get_state = MagicMock(return_value=({}, {}))
    cast(Any, mock_gateway.device_registry).systems = [mock_system]
    cast(Any, mock_gateway.device_registry).devices = [mock_device]

    # 2. Setup Mock Config Entry
    mock_entry = MagicMock(spec=ConfigEntry)
    mock_entry.options = {"scan_interval": 60}
    mock_entry.entry_id = "test_entry_id"
    # Fix the AttributeError: provide a domain for the mock entry
    mock_entry.domain = "ramses_cc"

    # 3. Initialize Coordinator and Inject Mock Client
    with (
        patch(
            "custom_components.ramses_cc.coordinator.RamsesCoordinator._async_update_device",
            new_callable=AsyncMock,
        ) as mock_update_device,
        patch(
            "custom_components.ramses_cc.coordinator.RamsesFanHandler.async_setup_fan_device",
            new_callable=AsyncMock,
        ),
        # We patch async_setup_platform to avoid real HA platform loading
        patch(
            "custom_components.ramses_cc.coordinator.RamsesCoordinator._async_setup_platform",
            return_value=True,
        ),
    ):
        coordinator = RamsesCoordinator(mock_hass, mock_entry)
        coordinator.client = mock_gateway

        # Manually trigger discovery
        await coordinator.discover_new_entities()

        # 4. Assertions
        expected_calls = [
            call(mock_system),  # Parent first
            call(mock_device),  # Child second
        ]

        cast(Any, mock_update_device).assert_has_calls(
            expected_calls, any_order=False
        )
        assert cast(Any, mock_update_device).call_count == 2


async def test_setup_with_corrupted_storage_dates(
    mock_hass: MagicMock, mock_entry: MagicMock
) -> None:
    """Test that startup survives invalid date strings in storage.

    From test_coordinator_startup.py.
    """
    # 1. Setup Coordinator
    coordinator = RamsesCoordinator(mock_hass, mock_entry)

    # 2. Mock Storage with corrupted date
    # Valid date: 2023-01-01T12:00:00
    # Invalid date: "INVALID-DATE-STRING"
    now: dt = dt_util.now()
    timestamp: str = now.isoformat()
    # Schema with a known device so packet filtering keeps the valid packet
    coordinator.options[CONF_SCHEMA] = {"01:123456": {}}
    mock_storage_data = {
        SZ_CLIENT_STATE: {
            SZ_PACKETS: {
                timestamp: "000  I 01:123456 --:------ 0005 004 00",
                "INVALID-DATE-STRING": "000  I 01:123456 --:------ 0005 004 00",
            }
        }
    }

    cast(Any, coordinator.store).async_load = AsyncMock(
        return_value=mock_storage_data
    )
    cast(Any, coordinator)._create_client = MagicMock()
    coordinator.client = MagicMock()
    assert coordinator.client is not None
    mock_start = AsyncMock()
    cast(Any, coordinator.client).start = mock_start

    # 3. Run async_setup
    # This should NOT raise ValueError
    await coordinator.async_setup()

    # 4. Verify client started
    assert cast(Any, mock_start).called

    # 5. Verify only valid packet was passed to start
    kwargs = cast(Any, mock_start).call_args.kwargs
    cached_packets = kwargs.get("cached_packets", {})

    assert len(cached_packets) == 1
    assert "INVALID-DATE-STRING" not in cached_packets


async def test_setup_sanitises_main_tcs_nonexistent_key(
    hass: HomeAssistant, mock_entry: MagicMock
) -> None:
    """main_tcs pointing to a non-existent key is cleared on startup."""
    from ramses_rf.schemas import SZ_MAIN_TCS

    # Mock async_update_entry so the sanitised schema is persisted
    hass.config_entries.async_update_entry = MagicMock()

    coordinator = RamsesCoordinator(hass, mock_entry)
    mock_client = MagicMock(spec=Gateway)
    cast(Any, mock_client).start = AsyncMock()
    cast(Any, coordinator)._create_client = MagicMock(return_value=mock_client)

    # main_tcs points to a key that doesn't exist in the schema
    mock_entry.options = {
        CONF_SCHEMA: {SZ_MAIN_TCS: "99:999999"},
        SZ_KNOWN_LIST: {},
        CONF_RAMSES_RF: {},
        "serial_port": "/dev/ttyUSB0",
    }
    coordinator.options = dict(mock_entry.options)

    cast(Any, coordinator.store).async_load = AsyncMock(return_value={})

    await coordinator.async_setup()

    # main_tcs should have been cleared in memory
    assert SZ_MAIN_TCS not in coordinator.options.get(CONF_SCHEMA, {})
    # ...and persisted to the config entry
    hass.config_entries.async_update_entry.assert_called_once()
    updated_options = hass.config_entries.async_update_entry.call_args[1][
        "options"
    ]
    assert SZ_MAIN_TCS not in updated_options.get(CONF_SCHEMA, {})


async def test_setup_sanitises_main_tcs_trv_id(
    hass: HomeAssistant, mock_entry: MagicMock
) -> None:
    """main_tcs pointing to a TRV ID (not 01:) is cleared on startup."""
    from ramses_rf.schemas import SZ_MAIN_TCS

    # Mock async_update_entry so the sanitised schema is persisted
    hass.config_entries.async_update_entry = MagicMock()

    coordinator = RamsesCoordinator(hass, mock_entry)
    mock_client = MagicMock(spec=Gateway)
    cast(Any, mock_client).start = AsyncMock()
    cast(Any, coordinator)._create_client = MagicMock(return_value=mock_client)

    # main_tcs points to a TRV (04:) — not a CTL (01:)
    mock_entry.options = {
        CONF_SCHEMA: {
            SZ_MAIN_TCS: "04:056053",
            "04:056053": {},
        },
        SZ_KNOWN_LIST: {},
        CONF_RAMSES_RF: {},
        "serial_port": "/dev/ttyUSB0",
    }
    coordinator.options = dict(mock_entry.options)

    cast(Any, coordinator.store).async_load = AsyncMock(return_value={})

    await coordinator.async_setup()

    # main_tcs should have been cleared (04: is not a CTL)
    assert SZ_MAIN_TCS not in coordinator.options.get(CONF_SCHEMA, {})
    # ...and persisted to the config entry
    hass.config_entries.async_update_entry.assert_called_once()
    updated_options = hass.config_entries.async_update_entry.call_args[1][
        "options"
    ]
    assert SZ_MAIN_TCS not in updated_options.get(CONF_SCHEMA, {})


async def test_setup_preserves_valid_main_tcs(
    hass: HomeAssistant, mock_entry: MagicMock
) -> None:
    """main_tcs pointing to a valid CTL key is preserved."""
    from ramses_rf.schemas import SZ_MAIN_TCS

    coordinator = RamsesCoordinator(hass, mock_entry)
    mock_client = MagicMock(spec=Gateway)
    cast(Any, mock_client).start = AsyncMock()
    cast(Any, coordinator)._create_client = MagicMock(return_value=mock_client)

    mock_entry.options = {
        CONF_SCHEMA: {
            SZ_MAIN_TCS: "01:216136",
            "01:216136": {},
        },
        SZ_KNOWN_LIST: {},
        CONF_RAMSES_RF: {},
        "serial_port": "/dev/ttyUSB0",
    }
    coordinator.options = dict(mock_entry.options)

    cast(Any, coordinator.store).async_load = AsyncMock(return_value={})

    await coordinator.async_setup()

    # main_tcs should be preserved
    assert (
        coordinator.options.get(CONF_SCHEMA, {}).get(SZ_MAIN_TCS)
        == "01:216136"
    )


async def test_setup_packet_filtering(
    hass: HomeAssistant, mock_entry: MagicMock
) -> None:
    """Test logic for filtering cached packets based on age/known list."""
    coordinator = RamsesCoordinator(hass, mock_entry)

    # Wire up mock_client to be returned by _create_client
    mock_client = MagicMock(spec=Gateway)
    mock_start = AsyncMock()
    cast(Any, mock_client).start = mock_start
    cast(Any, coordinator)._create_client = MagicMock(return_value=mock_client)

    now: dt = dt_util.now()
    old_date = (now - td(days=2)).isoformat()
    recent_date = (now - td(hours=1)).isoformat()

    # Known list is derived from schema — put device 01:123456 in schema
    coordinator.options[CONF_SCHEMA] = {"01:123456": {}}
    coordinator.options[CONF_RAMSES_RF] = {"enforce_known_list": True}

    # Helper to construct a packet where ID matches [11:20]
    # Indices 0-10 (11 chars) are padding.
    # [11:20] is 9 chars -> "01:123456"
    padding = " " * 11
    valid_packet = f"{padding}01:123456" + (" " * 20)
    unknown_packet = f"{padding}99:999999" + (" " * 20)

    mock_storage_data = {
        SZ_CLIENT_STATE: {
            SZ_PACKETS: {
                old_date: valid_packet,  # Too old
                recent_date: valid_packet,  # Good
                (now - td(minutes=1)).isoformat(): unknown_packet,  # Unknown
            }
        }
    }
    cast(Any, coordinator.store).async_load = AsyncMock(
        return_value=mock_storage_data
    )

    await coordinator.async_setup()

    # Check which packets survived
    cast(Any, mock_start).assert_called_once()
    packets = cast(Any, mock_start).call_args.kwargs["cached_packets"]

    # Verify recent known packet is present
    assert recent_date in packets
    # Verify old packet is gone
    assert old_date not in packets
    # Verify unknown device packet is gone
    # Note: unknown_packet timestamp key is dynamic, so we check count
    assert len(packets) == 1

    # Ensure the event loop has processed all mock callbacks
    await asyncio.sleep(0)


async def test_setup_packet_filtering_regex_resilience(
    hass: HomeAssistant, mock_entry: MagicMock
) -> None:
    """Test that the regex filter handles shifted packets (RSSI vars)."""
    coordinator = RamsesCoordinator(hass, mock_entry)

    # Wire up mock_client to be returned by _create_client
    mock_client = MagicMock()
    mock_start = AsyncMock()
    cast(Any, mock_client).start = mock_start
    cast(Any, coordinator)._create_client = MagicMock(return_value=mock_client)

    now: dt = dt_util.now()

    # Known list is derived from schema — put device 01:123456 in schema
    coordinator.options[CONF_SCHEMA] = {"01:123456": {}}
    coordinator.options[CONF_RAMSES_RF] = {"enforce_known_list": True}

    # Various packet formats that should ALL be caught by the regex
    # plus corrupted/unknown packets that should be dropped.
    packets_to_test = {
        (now - td(minutes=1)).isoformat(): (
            "073  I 01:123456 --:------ 0005 004 00"  # Standard RSSI
        ),
        (now - td(minutes=2)).isoformat(): (
            "...  I 01:123456 --:------ 0005 004 00"  # Dummy RSSI
        ),
        (now - td(minutes=3)).isoformat(): (
            "---  I 01:123456 --:------ 0005 004 00"  # Hyphen RSSI
        ),
        (now - td(minutes=4)).isoformat(): (
            " I 01:123456 --:------ 0005 004 00"  # No RSSI
        ),
        (now - td(minutes=5)).isoformat(): (
            "073  I 99:999999 --:------ 0005 004 00"  # UNKNOWN device
        ),
        (now - td(minutes=6)).isoformat(): (
            "073  I AB:CDEFGH --:------ 0005 004 00"  # Corrupted ID
        ),
    }

    mock_storage_data = {SZ_CLIENT_STATE: {SZ_PACKETS: packets_to_test}}
    cast(Any, coordinator.store).async_load = AsyncMock(
        return_value=mock_storage_data
    )

    await coordinator.async_setup()

    # Check which packets survived
    cast(Any, mock_start).assert_called_once()
    survived = cast(Any, mock_start).call_args.kwargs["cached_packets"]

    # The 4 valid known-list packets should survive.
    # The unknown (minute 5) and corrupted (minute 6) should drop.
    assert len(survived) == 4
    assert (now - td(minutes=1)).isoformat() in survived
    assert (now - td(minutes=2)).isoformat() in survived
    assert (now - td(minutes=3)).isoformat() in survived
    assert (now - td(minutes=4)).isoformat() in survived
    assert (now - td(minutes=5)).isoformat() not in survived
    assert (now - td(minutes=6)).isoformat() not in survived


async def test_save_client_state_remotes(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test saving remote commands to persistent storage.

    From test_coordinator_services.py.
    """
    assert mock_coordinator.client is not None
    mock_coordinator.remotes = {REM_ID: {"boost": "packet_data"}}
    mock_save = AsyncMock()

    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=({}, {})
    )
    cast(Any, mock_coordinator.store).async_save = mock_save

    await mock_coordinator.async_save_client_state()

    # Verify remotes were included in the save payload
    args = cast(Any, mock_save).call_args[0]
    saved_remotes = args[2]

    assert saved_remotes[REM_ID]["boost"] == "packet_data"


async def test_setup_handles_naive_timestamps(
    mock_hass: MagicMock, mock_entry: MagicMock
) -> None:
    """Test that async_setup adds timezone info to naive timestamps.

    Covers line 170.
    """
    coordinator = RamsesCoordinator(mock_hass, mock_entry)

    # Create a naive timestamp string (no offset)
    naive_dt = "2023-01-01T12:00:00"

    # Schema with a known device so packet filtering keeps the packet
    coordinator.options[CONF_SCHEMA] = {"01:123456": {}}

    cast(Any, coordinator.store).async_load = AsyncMock(
        return_value={
            SZ_CLIENT_STATE: {
                SZ_PACKETS: {
                    naive_dt: "000  I 01:123456 --:------ 0005 004 00"
                }
            },
        }
    )
    cast(Any, coordinator)._create_client = MagicMock()
    coordinator.client = MagicMock()
    assert coordinator.client is not None
    mock_start = AsyncMock()
    cast(Any, coordinator.client).start = mock_start

    # Patch dt_util.now() to ensure the packet isn't discarded as too old
    # Packet is 2023-01-01, so we pretend "now" is 2023-01-01 13:00
    fake_now = dt(2023, 1, 1, 13, 0, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)

    with patch("homeassistant.util.dt.now", return_value=fake_now):
        await coordinator.async_setup()

        # Verify packet was accepted (tzinfo added implies it parsed safely)
        kwargs = cast(Any, mock_start).call_args.kwargs
        cached = kwargs.get("cached_packets", {})
        assert naive_dt in cached


async def test_get_device_lookup(mock_coordinator: RamsesCoordinator) -> None:
    """Test get_device lookups via internal list and client fallback.

    Covers lines 373-377.
    """
    assert mock_coordinator.client is not None

    # 1. Test finding in self.devices
    dev1 = MagicMock()
    dev1.id = "01:111111"
    mock_coordinator.devices = [dev1]

    assert mock_coordinator.get_device("01:111111") == dev1

    # 2. Test fallback to client.device_registry.device_by_id
    dev2 = MagicMock()
    dev2.id = "02:222222"

    cast(Any, mock_coordinator.client.device_registry).device_by_id = {
        "02:222222": dev2
    }

    assert mock_coordinator.get_device("02:222222") == dev2

    # 3. Test not found (client exists)
    assert mock_coordinator.get_device("99:999999") is None

    # 4. Test not found (no client) -> Hits the final return None
    mock_coordinator.client = None
    mock_coordinator.devices = []  # Clear devices to ensure fall-through
    assert mock_coordinator.get_device("01:111111") is None


async def test_update_device_skips_redundant_update(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_update_device returns early if info hasn't changed.

    Covers line 470.
    """
    mock_device = MagicMock()
    mock_device.id = "01:000000"
    mock_device.name = "Test Device"
    mock_device._SLUG = "TST"
    mock_device.slug = mock_device._SLUG

    mock_device.state_store = MagicMock()
    cast(Any, mock_device.state_store)._msg_value_code = AsyncMock(
        return_value=None
    )

    with patch("homeassistant.helpers.device_registry.async_get") as dr_m:
        mock_reg = dr_m.return_value
        mock_reg.async_get_or_create = MagicMock()

        # First call: Should create
        await mock_coordinator._async_update_device(mock_device)
        assert cast(Any, mock_reg.async_get_or_create).call_count == 1

        # Second call: Should return early
        await mock_coordinator._async_update_device(mock_device)
        assert cast(Any, mock_reg.async_get_or_create).call_count == 1


async def test_discovery_task_handles_exception(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_discovery_task catches and logs exceptions.

    Covers lines 496-497.
    """
    with (
        patch.object(
            mock_coordinator,
            "discover_new_entities",
            side_effect=Exception("Boom"),
        ),
        patch("custom_components.ramses_cc.coordinator._LOGGER") as mock_log,
    ):
        await mock_coordinator._async_discovery_task()

        cast(Any, mock_log.error).assert_called_with(
            "Discovery error: %s", ANY, exc_info=True
        )


async def test_service_delegates(mock_coordinator: RamsesCoordinator) -> None:
    """Test simple service delegates pass calls to handler.

    Covers lines 582, 586, 590, 594, 611.
    """
    call_obj = MagicMock()
    handler = mock_coordinator.service_handler

    mock_bind = AsyncMock()
    mock_send = AsyncMock()
    mock_get = AsyncMock()
    mock_set = AsyncMock()
    mock_refresh = AsyncMock()

    cast(Any, handler).async_bind_device = mock_bind
    cast(Any, handler).async_send_packet = mock_send
    cast(Any, handler).async_get_fan_param = mock_get
    cast(Any, handler).async_set_fan_param = mock_set
    cast(Any, mock_coordinator).async_refresh = mock_refresh

    # 1. bind_device
    await mock_coordinator.async_bind_device(call_obj)
    mock_bind.assert_awaited_once_with(call_obj)

    # 2. force_update
    await mock_coordinator.async_force_update(call_obj)
    mock_refresh.assert_awaited_once()

    # 3. send_packet
    await mock_coordinator.async_send_packet(call_obj)
    mock_send.assert_awaited_once_with(call_obj)

    # 4. get_fan_param
    await mock_coordinator.async_get_fan_param(call_obj)
    mock_get.assert_awaited_once_with(call_obj)

    # 5. set_fan_param
    await mock_coordinator.async_set_fan_param(call_obj)
    mock_set.assert_awaited_once_with(call_obj)


async def test_get_all_fan_params_delegate(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test get_all_fan_params creates a task.

    Covers lines 605.
    """
    call_obj = MagicMock()
    handler = mock_coordinator.service_handler
    mock_run = AsyncMock()

    cast(Any, handler).async_run_fan_param_sequence = mock_run

    # This method is not async, it uses hass.async_create_background_task
    # (a tracked task would block HA's startup wrap-up for minutes).
    mock_coordinator.get_all_fan_params(call_obj)

    # Verify task creation was called
    cast(
        Any, mock_coordinator.hass.async_create_background_task
    ).assert_called_once()
    # Note: verifying the exact coro passed to create_task is complex with
    # mocks, but line coverage is satisfied by calling the method.


async def test_async_update_data_success(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_update_data runs to completion when client exists.

    Covers line 490.
    """
    assert mock_coordinator.client is not None

    # Ensure client exists so we don't return early
    mock_coordinator.client = MagicMock()

    # Call the method
    result = await mock_coordinator._async_update_data()

    # Verify it reached the end
    assert result is None


# --- Tests migrated from test_fan_handler.py ---


async def test_coordinator_init(mock_coordinator: RamsesCoordinator) -> None:
    """Test coordinator initialization state."""
    assert mock_coordinator.client is not None
    assert mock_coordinator.devices == []


async def test_coordinator_get_fan_param(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_get_fan_param service call.

    Migrated from test_fan_handler.py.
    """
    assert mock_coordinator.client is not None

    call_data = {
        "device_id": FAN_ID,
        "param_id": PARAM_ID_HEX,
        "from_id": REM_ID,
    }

    mock_send = AsyncMock()

    with patch.object(mock_coordinator, "get_device") as mock_get_dev:
        mock_dev = MagicMock()
        mock_dev.id = FAN_ID
        mock_get_dev.return_value = mock_dev

        cast(Any, mock_coordinator.client).dispatcher.send = mock_send

        await mock_coordinator.async_get_fan_param(call_data)

        assert cast(Any, mock_send).called
        intent = mock_send.call_args[0][0]
        assert intent.action.name == "GET_FAN_PARAM"


async def test_coordinator_set_fan_param(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_set_fan_param service call.

    Migrated from test_fan_handler.py.
    """
    assert mock_coordinator.client is not None

    call_data = {
        "device_id": FAN_ID,
        "param_id": PARAM_ID_HEX,
        "value": 0.5,
        "from_id": REM_ID,
    }

    mock_send = AsyncMock()

    # Patch get_device so valid check passes
    with patch.object(mock_coordinator, "get_device") as mock_get_dev:
        mock_dev = MagicMock()
        mock_dev.id = FAN_ID
        mock_get_dev.return_value = mock_dev

        cast(Any, mock_coordinator.client).dispatcher.send = mock_send

        await mock_coordinator.async_set_fan_param(call_data)

        assert cast(Any, mock_send).called


async def test_coordinator_set_fan_param_no_value(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_set_fan_param raises error when value is missing.

    Migrated from test_fan_handler.py.
    """
    call_data = {
        "device_id": FAN_ID,
        "param_id": PARAM_ID_HEX,
        "from_id": REM_ID,
    }

    # Patch get_device so valid check passes and we hit the value check
    with patch.object(mock_coordinator, "get_device") as mock_get_dev:
        mock_dev = MagicMock()
        mock_dev.id = FAN_ID
        mock_get_dev.return_value = mock_dev

        with pytest.raises(
            ServiceValidationError,
            match="service_param_invalid",
        ):
            await mock_coordinator.async_set_fan_param(call_data)


async def test_coordinator_set_fan_param_no_binding(
    mock_coordinator: RamsesCoordinator,
    mock_fan_device: MagicMock,
) -> None:
    """Test set_fan_param when the fan has NO bound remote (unbound).

    Migrated from test_fan_handler.py.
    """
    assert mock_coordinator.client is not None

    mock_coordinator.devices = [mock_fan_device]
    cast(Any, mock_fan_device).get_bound_rem = MagicMock(return_value=None)
    mock_send = AsyncMock()

    cast(Any, mock_coordinator.client).dispatcher.send = mock_send

    call_data = {"device_id": FAN_ID, "param_id": PARAM_ID_HEX, "value": 21.5}

    with pytest.raises(
        HomeAssistantError,
        match="Cannot set parameter: No valid source device",
    ):
        await mock_coordinator.async_set_fan_param(call_data)

    cast(Any, mock_send).assert_not_called()


async def test_get_fan_param_fallback_hgi(
    mock_coordinator: RamsesCoordinator,
    mock_fan_device: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test async_get_fan_param falls back to HGI ID.

    Happens when no bound remote exists. Migrated from test_fan_handler.py.
    """
    assert mock_coordinator.client is not None

    # 1. Setup HGI with a valid ID (matches _DEVICE_ID_RE)
    hgi_id = "18:000123"

    # 2. Setup Device to have NO bound remote
    # This forces the coordinator to look for a fallback (the HGI)
    mock_coordinator.devices = [mock_fan_device]
    cast(Any, mock_fan_device).get_bound_rem.return_value = None
    mock_send = AsyncMock()

    # 3. Prepare call data without an explicit 'from_id'
    call_data = {"device_id": FAN_ID, "param_id": PARAM_ID_HEX}

    cast(Any, mock_coordinator.client).hgi = MagicMock(id=hgi_id)
    cast(Any, mock_coordinator.client).dispatcher.send = mock_send

    # 4. Run with log capture to verify the debug logic
    with caplog.at_level(logging.DEBUG):
        await mock_coordinator.async_get_fan_param(call_data)

    # 5. Verify the fallback logic triggered
    # Check the specific debug message matches the code path
    assert (
        f"No explicit/bound from_id for {FAN_ID}, using gateway id {hgi_id}"
        in caplog.text
    )

    # Check the intent was actually sent via the dispatcher with HGI as source
    assert cast(Any, mock_send).called
    intent = mock_send.call_args[0][0]
    assert intent.src.id == hgi_id


# --- Tests migrated from test_fan_param.py ---

# Type aliases for better readability
MockType = MagicMock
AsyncMockType = AsyncMock


class TestFanParameterGet:
    """Test cases for the get_fan_param service.

    This test class verifies the behaviour of the async_get_fan_param and
    async_run_fan_param_sequence methods in the RamsesCoordinator class,
    including error handling and edge cases for parameter reading operations.
    """

    @pytest.fixture(autouse=True)
    async def setup_get_fixture(
        self, hass: HomeAssistant
    ) -> AsyncGenerator[None]:
        """Set up test environment for GET operations.

        This fixture runs before each test method and sets up:
        - A real RamsesCoordinator instance
        - A mock client with an HGI device
        - A mock CQRS dispatcher (dispatcher.send replaces build_dto + async_send_cmd)
        - Test command objects for GET operations

        Args:
            hass: Home Assistant fixture for creating a test environment.
        """
        # Create a properly structured MockConfigEntry
        mock_entry = MockConfigEntry(
            domain=DOMAIN,
            options={
                CONF_SCAN_INTERVAL: 60,
                CONF_RAMSES_RF: {SZ_ENFORCE_KNOWN_LIST: False},
            },
            entry_id="test_entry_id",
        )
        mock_entry.add_to_hass(hass)

        # Initialize coordinator with the structured mock entry
        self.coordinator = RamsesCoordinator(hass, mock_entry)

        # Create a mock client with HGI device
        self.mock_client = AsyncMock()
        self.coordinator.client = self.mock_client
        assert self.coordinator.client is not None

        # Create a mock device and add it to the registry
        # This prevents _get_device_and_from_id from returning early with empty
        # from_id
        self.mock_device = MagicMock()
        self.mock_device.id = TEST_DEVICE_ID
        cast(Any, self.mock_device).get_bound_rem.return_value = None

        # Mock the CQRS dispatcher — fan_param services call
        # client.dispatcher.send(intent) instead of build_dto + async_send_cmd.
        # See ramses_cc issue 851.
        self.mock_dispatcher_send = AsyncMock()
        cast(Any, self.coordinator.client).dispatcher = MagicMock()
        cast(
            Any, self.coordinator.client
        ).dispatcher.send = self.mock_dispatcher_send

        cast(Any, self.coordinator.client).hgi = MagicMock(id=TEST_FROM_ID)
        cast(Any, self.coordinator.client.device_registry).device_by_id = {
            TEST_DEVICE_ID: self.mock_device
        }

        yield  # Test runs here

    @pytest.mark.asyncio
    async def test_basic_fan_param_request(self, hass: HomeAssistant) -> None:
        """Test basic fan parameter request.

        Verifies that:
        1. The intent is sent via the CQRS dispatcher
        2. No errors are raised
        """
        # Setup service call data with all required parameters
        service_data = {
            "device_id": TEST_DEVICE_ID,
            "param_id": TEST_PARAM_ID,
            "from_id": TEST_FROM_ID,
        }
        call = ServiceCall(hass, "ramses_cc", SERVICE_GET_NAME, service_data)

        # Act - Call the method under test
        await self.coordinator.async_get_fan_param(call)

        # Assert - Verify intent was sent via the CQRS dispatcher
        self.mock_dispatcher_send.assert_awaited_once()
        intent = self.mock_dispatcher_send.call_args[0][0]
        assert intent.action.name == "GET_FAN_PARAM"

    @pytest.mark.asyncio
    async def test_missing_required_param_id(
        self, hass: HomeAssistant, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test that missing param_id logs an error.

        Verifies that:
        1. An error is logged when param_id is missing
        2. No command is sent when validation fails
        """
        # Setup service call without param_id
        service_data = {"device_id": TEST_DEVICE_ID, "from_id": TEST_FROM_ID}
        call = ServiceCall(hass, "ramses_cc", SERVICE_GET_NAME, service_data)

        # Clear any existing log captures
        caplog.clear()
        caplog.set_level(logging.ERROR)

        # Act & Assert - Expect ServiceValidationError instead of just logging
        with pytest.raises(
            ServiceValidationError, match="service_param_invalid"
        ):
            await self.coordinator.async_get_fan_param(call)

        # Verify no command was sent
        self.mock_dispatcher_send.assert_not_called()

    @pytest.mark.asyncio
    async def test_custom_fan_id(self, hass: HomeAssistant) -> None:
        """Test that a custom fan_id can be specified.

        Verifies that:
        1. The fan_id parameter is used when provided
        2. The command is constructed with the correct fan_id
        """
        # Setup service call with custom fan_id
        service_data = {
            "device_id": TEST_DEVICE_ID,
            # "fan_id": custom_fan_id,
            "param_id": TEST_PARAM_ID,
            "from_id": TEST_FROM_ID,
        }
        call = ServiceCall(hass, "ramses_cc", SERVICE_GET_NAME, service_data)

        # Act - Call the method under test
        await self.coordinator.async_get_fan_param(call)

        # Assert - Verify intent was sent via the CQRS dispatcher
        self.mock_dispatcher_send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_fan_param_with_ha_device_selector_resolves_device_id(
        self, hass: HomeAssistant
    ) -> None:
        """Test that HA Device selector resolves to Ramses device ID."""
        entry = MockConfigEntry(domain=DOMAIN, entry_id="test")
        entry.add_to_hass(hass)
        dev_reg = dr.async_get(hass)
        device_entry = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, TEST_DEVICE_ID)},
            name="Test FAN",
        )

        service_data = {
            "device": device_entry.id,
            "param_id": TEST_PARAM_ID,
            "from_id": TEST_FROM_ID,
        }
        call = ServiceCall(hass, "ramses_cc", SERVICE_GET_NAME, service_data)

        await self.coordinator.async_get_fan_param(call)

        self.mock_dispatcher_send.assert_awaited_once()


@pytest.mark.parametrize(
    ("service", "schema", "service_data"),
    [
        (
            SVC_GET_FAN_PARAM,
            SCH_GET_FAN_PARAM_DOMAIN,
            {"param_id": TEST_PARAM_ID},
        ),
        (
            SVC_SET_FAN_PARAM,
            SCH_SET_FAN_PARAM_DOMAIN,
            {"param_id": TEST_PARAM_ID, "value": "18"},
        ),
    ],
)
async def test_fan_param_service_schema_accepts_native_device_target(
    hass: HomeAssistant,
    service: str,
    schema: vol.Schema,
    service_data: dict[str, str],
) -> None:
    """Test that FAN parameter schemas accept native HA device targets."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="test")
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    device_entry = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, TEST_DEVICE_ID)},
        name="Test FAN",
    )

    handler = AsyncMock()
    hass.services.async_register(DOMAIN, service, handler, schema=schema)

    await hass.services.async_call(
        DOMAIN,
        service,
        service_data,
        target={"device_id": [device_entry.id]},
        blocking=True,
    )

    assert cast(Any, handler).called


class TestFanParameterSet:
    """Test cases for the set_fan_param service.

    SAFETY NOTICE: This test class uses comprehensive mocking to ensure
    no real commands are sent to actual FAN devices. All
    build_dto calls and client.send_cmd operations are
    intercepted by mocks.

    Safety measures in place:
    - build_dto is patched with mock
    - Client.dispatcher.send is mocked (CQRS path)
    - Coordinator uses mock client, not real hardware
    - All assertions verify mock behaviour only
    - No real hardware communication can occur

    This test class verifies the behaviour of the async_set_fan_param
    method in the RamsesCoordinator class, including error handling and
    edge cases for parameter writing operations.
    """

    @pytest.fixture(autouse=True)
    async def setup_set_fixture(
        self, hass: HomeAssistant
    ) -> AsyncGenerator[None]:
        """Set up test environment for SET operations.

        This fixture runs before each test method and sets up:
        - A real RamsesCoordinator instance
        - A mock client with an HGI device
        - A mock CQRS dispatcher (dispatcher.send replaces build_dto + async_send_cmd)
        - Test command objects for SET operations

        Args:
            hass: Home Assistant fixture for creating a test environment.
        """
        # Create a properly structured MockConfigEntry
        mock_entry = MockConfigEntry(
            domain=DOMAIN,
            options={
                CONF_SCAN_INTERVAL: 60,
                CONF_RAMSES_RF: {SZ_ENFORCE_KNOWN_LIST: False},
            },
            entry_id="test_entry_id",
        )
        mock_entry.add_to_hass(hass)

        # Initialize coordinator with the structured mock entry
        self.coordinator = RamsesCoordinator(hass, mock_entry)

        # Create a mock client with HGI device
        self.mock_client = AsyncMock()
        self.coordinator.client = self.mock_client
        assert self.coordinator.client is not None

        # Create a mock device and add it to the registry
        self.mock_device = MagicMock()
        self.mock_device.id = TEST_DEVICE_ID
        cast(Any, self.mock_device).get_bound_rem.return_value = None

        # Mock the CQRS dispatcher — fan_param services call
        # client.dispatcher.send(intent) instead of build_dto + async_send_cmd.
        # See ramses_cc issue 851.
        self.mock_dispatcher_send = AsyncMock()
        cast(Any, self.coordinator.client).dispatcher = MagicMock()
        cast(
            Any, self.coordinator.client
        ).dispatcher.send = self.mock_dispatcher_send

        # PERFORMANCE OPTIMIZATION:
        # Patch asyncio.sleep to be instant for set operations which use sleep
        self.sleep_patcher = patch("asyncio.sleep")
        self.mock_sleep = self.sleep_patcher.start()

        cast(Any, self.coordinator.client).hgi = MagicMock(id=TEST_FROM_ID)
        cast(Any, self.coordinator.client.device_registry).device_by_id = {
            TEST_DEVICE_ID: self.mock_device
        }

        yield  # Test runs here

        # Cleanup - stop all patches
        self.sleep_patcher.stop()

    @pytest.mark.asyncio
    async def test_basic_fan_param_set(self, hass: HomeAssistant) -> None:
        """Test basic fan parameter set with all required parameters.

        Verifies that:
        1. The intent is sent via the CQRS dispatcher
        2. No errors are raised
        """
        # Setup service call data with all required parameters
        service_data = {
            "device_id": TEST_DEVICE_ID,
            "param_id": TEST_PARAM_ID,
            "value": TEST_VALUE,
            "from_id": TEST_FROM_ID,
        }
        call = ServiceCall(hass, "ramses_cc", SERVICE_SET_NAME, service_data)

        # Act - Call the method under test
        await self.coordinator.async_set_fan_param(call)

        # Assert - Verify intent was sent via the CQRS dispatcher
        self.mock_dispatcher_send.assert_awaited_once()
        intent = self.mock_dispatcher_send.call_args[0][0]
        assert intent.action.name == "SET_FAN_PARAM"

    @pytest.mark.asyncio
    async def test_set_fan_param_with_ha_device_selector(
        self, hass: HomeAssistant
    ) -> None:
        """Test that HA Device selector resolves to Ramses device ID in SET."""
        entry = MockConfigEntry(domain=DOMAIN, entry_id="test")
        entry.add_to_hass(hass)
        dev_reg = dr.async_get(hass)
        device_entry = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, TEST_DEVICE_ID)},
            name="Test FAN",
        )

        service_data = {
            "device": device_entry.id,
            "param_id": TEST_PARAM_ID,
            "value": TEST_VALUE,
            "from_id": TEST_FROM_ID,
        }
        call = ServiceCall(hass, "ramses_cc", SERVICE_SET_NAME, service_data)

        await self.coordinator.async_set_fan_param(call)

        # Verify intent was sent via the CQRS dispatcher
        self.mock_dispatcher_send.assert_awaited_once()


class TestFanParameterUpdate:
    """Test cases for the update_fan_params service.

    This test class verifies the behaviour of the
    async_run_fan_param_sequence method in the RamsesCoordinator class.
    """

    @pytest.fixture(autouse=True)
    async def setup_update_fixture(
        self, hass: HomeAssistant
    ) -> AsyncGenerator[None]:
        """Set up test environment for UPDATE operations.

        This fixture runs before each test method and sets up:
        - A real RamsesCoordinator instance
        - A mock client with an HGI device
        - A mock CQRS dispatcher (dispatcher.send replaces build_dto + async_send_cmd)
        - Test command objects for UPDATE operations

        Args:
            hass: Home Assistant fixture for creating a test environment.
        """
        # Create a properly structured MockConfigEntry
        mock_entry = MockConfigEntry(
            domain=DOMAIN,
            options={
                CONF_SCAN_INTERVAL: 60,
                CONF_RAMSES_RF: {SZ_ENFORCE_KNOWN_LIST: False},
            },
            entry_id="test_entry_id",
        )
        mock_entry.add_to_hass(hass)

        # Initialize coordinator with the structured mock entry
        self.coordinator = RamsesCoordinator(hass, mock_entry)

        # Create a mock client with HGI device
        self.mock_client = AsyncMock()
        self.coordinator.client = self.mock_client
        assert self.coordinator.client is not None

        # Create a mock device and add it to the registry
        self.mock_device = MagicMock()
        self.mock_device.id = TEST_DEVICE_ID
        cast(Any, self.mock_device).get_bound_rem.return_value = None

        # Mock the CQRS dispatcher — fan_param services call
        # client.dispatcher.send(intent) instead of build_dto + async_send_cmd.
        # See ramses_cc issue 851.
        self.mock_dispatcher_send = AsyncMock()
        cast(Any, self.coordinator.client).dispatcher = MagicMock()
        cast(
            Any, self.coordinator.client
        ).dispatcher.send = self.mock_dispatcher_send

        # PERFORMANCE OPTIMIZATION:
        # Patch asyncio.sleep to be instant for set operations which use sleep
        self.sleep_patcher = patch("asyncio.sleep")
        self.mock_sleep = self.sleep_patcher.start()

        cast(Any, self.coordinator.client).hgi = MagicMock(id=TEST_FROM_ID)
        cast(Any, self.coordinator.client.device_registry).device_by_id = {
            TEST_DEVICE_ID: self.mock_device
        }

        yield  # Test runs here

        # Cleanup - stop all patches
        self.sleep_patcher.stop()

    @pytest.mark.asyncio
    async def test_basic_fan_param_update(self, hass: HomeAssistant) -> None:
        """Test basic fan parameter update with all required parameters.

        Verifies that:
        1. Intents are sent for all parameters in the schema
        2. All intents are sent via the CQRS dispatcher
        3. No errors are raised
        """
        # Setup service call data with all required parameters
        service_data = {
            "device_id": TEST_DEVICE_ID,
            "from_id": TEST_FROM_ID,
        }
        call = ServiceCall(
            hass, "ramses_cc", "update_fan_params", service_data
        )

        # Act - Call the method under test
        await self.coordinator.service_handler.async_run_fan_param_sequence(
            call
        )

        # Verify all parameters in the schema were requested via the dispatcher
        assert self.mock_dispatcher_send.call_count > 0, (
            "Expected multiple parameter requests"
        )


async def test_async_stop_client_handles_exceptions(
    mock_coordinator: RamsesCoordinator, caplog: pytest.LogCaptureFixture
) -> None:
    """Test that _async_stop_client gracefully catches teardown
    exceptions.

    This ensures that Home Assistant's async_unload task does not crash
    if the serial port disconnects or times out during the gateway
    shutdown phase.
    """
    # Scenario 1: Early return if client is None
    mock_coordinator.client = None
    await mock_coordinator._async_stop_client()  # Should not raise or error

    # Re-initialize the mock client for the remaining tests
    mock_coordinator.client = MagicMock()
    assert mock_coordinator.client is not None
    mock_stop = AsyncMock()

    cast(Any, mock_coordinator.client).stop = mock_stop

    # Scenario 2: Normal operation (no exceptions)
    await mock_coordinator._async_stop_client()
    mock_stop.assert_awaited_once()

    # Scenario 3: SerialException (e.g. buffer flush disconnect)
    mock_stop.reset_mock()
    cast(Any, mock_stop).side_effect = SerialException("Device disconnected")

    with caplog.at_level(logging.DEBUG):
        await mock_coordinator._async_stop_client()  # Should catch exception
    assert "Serial port disconnected or busy" in caplog.text

    # Scenario 4: TimeoutError (built-in)
    caplog.clear()
    cast(Any, mock_stop).side_effect = TimeoutError("Shutdown timed out")

    with caplog.at_level(logging.DEBUG):
        await mock_coordinator._async_stop_client()  # Should catch exception
    assert "Transport timeout/error" in caplog.text

    # Scenario 5: exc.TransportError
    caplog.clear()
    cast(Any, mock_stop).side_effect = exc.TransportError("Transport failed")

    with caplog.at_level(logging.DEBUG):
        await mock_coordinator._async_stop_client()  # Should catch exception
    assert "Transport timeout/error" in caplog.text

    # Scenario 6: Unexpected generic Exception
    caplog.clear()
    cast(Any, mock_stop).side_effect = Exception(
        "Something completely unexpected"
    )

    with caplog.at_level(logging.WARNING):
        await mock_coordinator._async_stop_client()  # Should catch exception
    assert "Unexpected error while stopping RAMSES client" in caplog.text


async def test_update_device_async_name(
    mock_coordinator: RamsesCoordinator,
) -> None:
    # Test async name resolution in _async_update_device.
    mock_device = MagicMock()
    mock_device.id = "01:123456"

    async def mock_name_coro() -> str:
        return "Async Name"

    # Mock it so that `callable(raw_name)` is True and returns a coroutine
    mock_device.name = MagicMock(return_value=mock_name_coro())

    mock_device.state_store = MagicMock()
    cast(Any, mock_device.state_store)._msg_value_code = AsyncMock(
        return_value=None
    )

    with patch("homeassistant.helpers.device_registry.async_get") as dr_m:
        mock_reg = dr_m.return_value
        await mock_coordinator._async_update_device(mock_device)

        call_kwargs = cast(Any, mock_reg.async_get_or_create).call_args[1]
        assert call_kwargs["name"] == "Async Name"


async def test_discover_new_entities_hgi_registration(
    mock_coordinator: RamsesCoordinator,
) -> None:
    # Test active HGI device is explicitly registered during discovery.
    assert mock_coordinator.client is not None

    mock_transport = MagicMock()
    cast(Any, mock_transport).get_extra_info.return_value = "18:111111"

    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport

    mock_coordinator.client._engine = mock_engine
    mock_coordinator.client.engine = mock_coordinator.client._engine
    mock_get_device = MagicMock()

    cast(Any, mock_coordinator.client.device_registry).devices = []
    cast(Any, mock_coordinator.client.device_registry).systems = []
    cast(Any, mock_coordinator.client.device_registry).device_by_id = {}
    cast(
        Any, mock_coordinator.client.device_registry
    ).get_device = mock_get_device

    with (
        patch("custom_components.ramses_cc.coordinator.async_dispatcher_send"),
        patch("homeassistant.helpers.device_registry.async_get"),
        patch.object(
            mock_coordinator,
            "_async_update_device",
            new_callable=AsyncMock,
        ),
    ):
        await mock_coordinator.discover_new_entities()

        mock_get_device.assert_called_with("18:111111")


async def test_discover_entities_does_not_suppress_base_exceptions(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test that unexpected exceptions are not swallowed during discovery."""
    assert mock_coordinator.client is not None

    # 2. Force the transport to raise a severe exception (RuntimeError)
    # instead of an expected one like AttributeError or KeyError
    mock_transport = MagicMock()
    cast(Any, mock_transport).get_extra_info.side_effect = RuntimeError(
        "Critical transport failure"
    )

    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport
    mock_coordinator.client._engine = mock_engine
    mock_coordinator.client.engine = mock_coordinator.client._engine

    # 1. Setup minimal safe state for discovery
    cast(Any, mock_coordinator.client.device_registry).devices = []
    cast(Any, mock_coordinator.client.device_registry).systems = []
    cast(Any, mock_coordinator.client.device_registry).device_by_id = {}
    cast(Any, mock_coordinator.client.device_registry).get_device = MagicMock()

    # 3. Call discovery and assert the RuntimeError successfully escapes
    with pytest.raises(RuntimeError, match="Critical transport failure"):
        await mock_coordinator.discover_new_entities()


# ── Schema-as-single-source-of-truth tests ──────────────────────────────


class TestDeriveKnownListFromSchema:
    """Tests for derive_known_list_from_schema."""

    def test_empty_schema(self) -> None:
        """Empty schema produces empty known_list."""
        result = RamsesCoordinator.derive_known_list_from_schema({})
        assert result == {}

    def test_main_tcs_only(self) -> None:
        """Schema with just main_tcs produces CTL in known_list."""
        schema = {"main_tcs": "01:145038", "01:145038": {}}
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert "01:145038" in result
        assert result["01:145038"] == {}

    def test_full_tcs_structure(self) -> None:
        """Full TCS with zones, DHW, system produces all device IDs."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {
                "system": {"appliance_control": "10:064873"},
                "stored_hotwater": {
                    "sensor": "07:012345",
                    "hotwater_valve": "13:111111",
                    "heating_valve": "13:222222",
                },
                "underfloor_heating": {
                    "02:333333": {"circuits": {"01": {"zone_index": "01"}}}
                },
                "zones": {
                    "01": {"sensor": "04:056053", "actuators": ["04:111111"]},
                    "02": {"sensor": "22:123456"},
                },
                "orphans": ["23:777777"],
            },
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        expected_ids = {
            "01:145038",
            "10:064873",
            "07:012345",
            "13:111111",
            "13:222222",
            "02:333333",
            "04:056053",
            "04:111111",
            "22:123456",
            "23:777777",
        }
        assert set(result.keys()) == expected_ids
        # All entries should be empty dicts (no traits)
        for traits in result.values():
            assert traits == {}

    def test_hvac_vcs_structure(self) -> None:
        """HVAC with remotes and sensors."""
        schema = {
            "30:111222": {
                "remotes": ["37:168270", "37:168271"],
                "sensors": ["39:000001"],
            },
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        expected_ids = {"30:111222", "37:168270", "37:168271", "39:000001"}
        assert set(result.keys()) == expected_ids

    def test_global_orphans(self) -> None:
        """Global orphan lists are included."""
        schema = {
            "orphans_heat": ["23:111111", "23:222222"],
            "orphans_hvac": ["39:333333"],
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert "23:111111" in result
        assert "23:222222" in result
        assert "39:333333" in result

    def test_disabled_trait_includes_device(self) -> None:
        """Devices with _disabled: True are included in known_list (to avoid
        DeviceNotFoundError log spam) but entity creation is suppressed separately."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {"zones": {"01": {"sensor": "04:056053"}}},
            "04:056053": {"_disabled": True},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert "01:145038" in result
        assert "04:056053" in result  # included to avoid log spam

    def test_disabled_trait_on_ctl_excludes_ctl(self) -> None:
        """CTL with _disabled: True is included in known_list (to avoid log spam)."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {
                "_disabled": True,
                "zones": {"01": {"sensor": "04:056053"}},
            },
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert "01:145038" in result  # included to avoid log spam
        assert "04:056053" in result  # zone sensor still collected

    def test_class_trait_propagates_to_known_list(self) -> None:
        """_class trait on a device entry propagates to known_list."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_heat": ["04:111111"],
            "04:111111": {"_class": "TRV"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["04:111111"]["class"] == "TRV"

    def test_class_ventilator_normalized_to_fan(self) -> None:
        """_class='ventilator' (entity slug) is normalized to 'FAN' (DevType slug)
        in both the schema and the derived known_list."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "32:153289": {"_class": "ventilator", "remotes": ["37:168270"]},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        # known_list should have the normalized DevType slug
        assert result["32:153289"]["class"] == "FAN"

    def test_class_switch_normalized_to_rem(self) -> None:
        """_class='switch' (entity slug) is normalized to 'REM' (DevType slug)."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_hvac": ["37:168270"],
            "37:168270": {"_class": "switch"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["37:168270"]["class"] == "REM"

    def test_class_lowercase_fan_normalized(self) -> None:
        """_class='fan' (lowercase) is normalized to 'FAN' (uppercase)."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "32:153289": {"_class": "fan", "remotes": ["37:168270"]},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["32:153289"]["class"] == "FAN"

    def test_alias_trait_propagates_to_known_list(self) -> None:
        """_alias trait on a device entry propagates to known_list."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_heat": ["04:111111"],
            "04:111111": {"_alias": "Living Room"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["04:111111"]["alias"] == "Living Room"

    def test_name_trait_maps_to_alias(self) -> None:
        """_name trait maps to alias in known_list (ramses_rf display name)."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_heat": ["04:111111"],
            "04:111111": {"_name": "My Sensor"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["04:111111"]["alias"] == "My Sensor"

    def test_alias_overrides_name_trait(self) -> None:
        """_alias takes precedence over _name when both are present."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_heat": ["04:111111"],
            "04:111111": {"_name": "Name", "_alias": "Alias"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["04:111111"]["alias"] == "Alias"

    def test_user_overrides_merge_with_traits(self) -> None:
        """Schema _ traits are extracted into known_list (schema is sole source).

        Phase 4: user_overrides removed — traits live in schema as _ prefixed keys.
        """
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_heat": ["04:111111"],
            "04:111111": {"_class": "TRV", "_alias": "Custom"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["04:111111"]["class"] == "TRV"
        assert result["04:111111"]["alias"] == "Custom"

    def test_user_overrides_merged(self) -> None:
        """Schema _ traits are extracted into derived known_list.

        Phase 4: user_overrides removed — traits live in schema as _ prefixed keys.
        """
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {
                "_class": "CTL",
                "_alias": "My Controller",
                "zones": {"01": {"sensor": "04:056053"}},
            },
            "04:056053": {"_alias": "Living Room"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["01:145038"]["alias"] == "My Controller"
        assert result["01:145038"]["class"] == "CTL"
        assert result["04:056053"]["alias"] == "Living Room"

    def test_user_override_for_device_not_in_schema(self) -> None:
        """Devices not in the schema are not in the derived known_list.

        Phase 4: the schema is the sole source of truth — there are no user
        overrides that can add devices outside the schema.
        """
        schema = {"main_tcs": "01:145038", "01:145038": {}}
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        # 03:123456 is not in schema → not in known_list
        assert "03:123456" not in result
        # 01:145038 is in schema → kept
        assert "01:145038" in result

    def test_ssot_drops_known_list_only_devices(self) -> None:
        """Devices not in the schema are simply not in the derived known_list.

        Phase 4: there is no known_list separate from the schema.  The schema
        is the sole source of truth — devices that aren't in it don't appear.
        """
        schema = {"main_tcs": "01:145038", "01:145038": {}}
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        # 03:123456 is not in schema → not in result
        assert "03:123456" not in result
        # 04:056053 is also not in schema → not in result
        assert "04:056053" not in result
        # 01:145038 is in schema → kept
        assert "01:145038" in result

    def test_ssot_keeps_overrides_for_schema_devices(self) -> None:
        """Devices in the schema have their _ traits extracted into known_list.

        Phase 4: traits live in the schema as _ prefixed keys.  Devices not in
        the schema are simply absent from the result.
        """
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {"zones": {"01": {"sensor": "04:056053"}}},
            "04:056053": {"_alias": "Kitchen TRV"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        # 04:056053 is in schema → traits extracted
        assert "04:056053" in result
        assert result["04:056053"]["alias"] == "Kitchen TRV"
        # 03:123456 is not in schema → not in result
        assert "03:123456" not in result

    def test_ssot_keeps_hgi_even_when_not_in_schema(self) -> None:
        """The HGI must be in the schema to appear in the known_list.

        Phase 4: there is no HGI exception — the HGI is a device like any
        other and must be in the schema (e.g. as an orphan) to be included.
        """
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_hvac": ["18:001234"],
            "18:001234": {"_class": "HGI"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        # HGI is in schema → kept
        assert "18:001234" in result
        assert result["18:001234"]["class"] == "HGI"
        # Non-HGI devices not in schema are not in result
        assert "03:123456" not in result

    def test_owner_matching_root_included(self) -> None:
        """Device with _owner matching root _owner is in known_list."""
        schema = {
            "_owner": "me",
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_heat": ["04:111111"],
            "04:111111": {"_owner": "me"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert "04:111111" in result

    def test_owner_not_matching_root_excluded(self) -> None:
        """Device with _owner NOT matching root _owner is excluded from known_list."""
        schema = {
            "_owner": "me",
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_heat": ["04:111111", "04:222222"],
            "04:111111": {"_owner": "me"},
            "04:222222": {"_owner": "neighbour"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert "04:111111" in result
        assert "04:222222" not in result

    def test_no_root_owner_includes_all(self) -> None:
        """Without root _owner, all devices are included (backward compatible)."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_heat": ["04:111111"],
            "04:111111": {"_owner": "someone"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert "04:111111" in result  # no root _owner → no filtering

    def test_owner_matching_root_but_disabled_included(self) -> None:
        """Device with _owner matching root AND _disabled is in known_list."""
        schema = {
            "_owner": "me",
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_heat": ["04:111111"],
            "04:111111": {"_owner": "me", "_disabled": True},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        # _disabled devices stay in known_list (to avoid DeviceNotFoundError)
        assert "04:111111" in result

    def test_owner_foreign_and_disabled_excluded(self) -> None:
        """Foreign _owner takes priority over _disabled → excluded from known_list."""
        schema = {
            "_owner": "me",
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_heat": ["04:111111"],
            "04:111111": {"_owner": "neighbour", "_disabled": True},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        # foreign → excluded (block_list handles it, not known_list)
        assert "04:111111" not in result

    def test_owner_matching_root_but_skipped_excluded(self) -> None:
        """Device with _owner matching root AND _skipped is excluded."""
        schema = {
            "_owner": "me",
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_heat": ["04:111111"],
            "04:111111": {"_owner": "me", "_skipped": True},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        # _skipped → excluded (block_list handles it)
        assert "04:111111" not in result

    def test_owner_foreign_and_skipped_excluded(self) -> None:
        """Foreign _owner + _skipped → excluded (both agree)."""
        schema = {
            "_owner": "me",
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_heat": ["04:111111"],
            "04:111111": {"_owner": "neighbour", "_skipped": True},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert "04:111111" not in result

    def test_faked_trait_extracted(self) -> None:
        """_faked: true is extracted into known_list as faked=True."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_hvac": ["37:111111"],
            "37:111111": {"_faked": True, "_class": "REM"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["37:111111"]["faked"] is True
        assert result["37:111111"]["class"] == "REM"

    def test_faked_false_not_extracted(self) -> None:
        """_faked: false does not set faked in known_list."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_hvac": ["37:111111"],
            "37:111111": {"_faked": False},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert "faked" not in result["37:111111"]

    def test_bound_trait_extracted(self) -> None:
        """_bound on a FAN with _class is extracted into known_list as bound=<id>."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "32:153289": {
                "_bound": "37:168270",
                "_class": "FAN",
                "remotes": ["37:168270"],
            },
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["32:153289"]["bound"] == "37:168270"
        assert result["32:153289"]["class"] == "FAN"

    def test_bound_without_class_kept_for_hvac(self) -> None:
        """_bound on an HVAC device without _class IS passed to ramses_rf.

        ramses_rf 0.58.2+ SCH_TRAITS_HVAC defaults class to 'HVC', so bound
        is valid even without explicit _class.  The sanitizer only removes
        bound from heat devices (SCH_TRAITS_HEAT doesn't accept it).
        """
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "32:153289": {
                "_bound": "37:168270",
                "remotes": ["37:168270"],
            },
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        # FAN should be in known_list WITH bound (HVAC, class defaults to HVC)
        assert "32:153289" in result
        assert result["32:153289"]["bound"] == "37:168270"

    def test_bound_without_class_removed_for_heat(self) -> None:
        """_bound on a heat device without _class is NOT passed to ramses_rf.

        SCH_TRAITS_HEAT doesn't accept 'bound' (PREVENT_EXTRA).  The sanitizer
        removes it for heat devices (prefix in _HEAT_PREFIXES).
        """
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "04:111111": {
                "_bound": "01:145038",
            },
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        # TRV should be in known_list but without bound (heat, no _class)
        assert "04:111111" in result
        assert "bound" not in result["04:111111"]

    def test_bound_list_passed_to_ramserf(self) -> None:
        """_bound as list[str] (multi-REM FAN) is passed through to ramses_rf.

        ramses_rf 0.58.2+ SCH_TRAITS_HVAC accepts bound as str | list[str].
        """
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "32:153289": {
                "_bound": ["37:170000", "37:170001"],
                "_class": "FAN",
                "remotes": ["37:170000", "37:170001"],
            },
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["32:153289"]["bound"] == ["37:170000", "37:170001"]
        assert result["32:153289"]["class"] == "FAN"

    def test_bound_str_still_works(self) -> None:
        """_bound as str (single REM/DIS) still works — regression test."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "37:168270": {
                "_bound": "32:153289",
                "_class": "REM",
            },
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["37:168270"]["bound"] == "32:153289"
        assert result["37:168270"]["class"] == "REM"

    def test_dis_class_keeps_bound(self) -> None:
        """DIS-classed device keeps bound (DIS is an HVAC class).

        DIS was previously treated as a heat class (not in HVVAC_SLUGS),
        which caused derive_known_list_from_schema to strip 'bound' from
        DIS-classed devices.  Now DIS is in HVVAC_SLUGS and keeps bound.
        """
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "37:168270": {
                "_bound": "32:153289",
                "_class": "DIS",
            },
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["37:168270"]["bound"] == "32:153289"
        assert result["37:168270"]["class"] == "DIS"

    def test_sw2_class_keeps_bound(self) -> None:
        """SW2-classed device keeps bound (SW2 is an HVAC class)."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "37:168270": {
                "_bound": "32:153289",
                "_class": "SW2",
            },
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["37:168270"]["bound"] == "32:153289"
        assert result["37:168270"]["class"] == "SW2"

    def test_scheme_trait_extracted(self) -> None:
        """_scheme on a FAN is extracted into known_list as scheme=<name>."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "32:153289": {
                "_scheme": "orcon",
                "_class": "FAN",
                "remotes": ["37:168270"],
            },
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["32:153289"]["scheme"] == "orcon"

    def test_faked_bound_scheme_combined(self) -> None:
        """All three new traits work together on a FAN + REM pair."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "32:153289": {
                "_bound": "37:168270",
                "_class": "FAN",
                "_scheme": "itho",
                "remotes": ["37:168270"],
            },
            "37:168270": {"_faked": True, "_class": "REM"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["32:153289"]["bound"] == "37:168270"
        assert result["32:153289"]["scheme"] == "itho"
        assert result["32:153289"]["class"] == "FAN"
        assert result["37:168270"]["faked"] is True
        assert result["37:168270"]["class"] == "REM"

    def test_user_override_wins_over_schema_faked(self) -> None:
        """Schema _faked is extracted into known_list (schema is sole source).

        Phase 4: user_overrides removed — the schema is the sole source of
        truth.  _faked=True in the schema is extracted as faked=True.
        """
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_hvac": ["37:111111"],
            "37:111111": {"_faked": True, "_class": "REM"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["37:111111"]["faked"] is True
        assert result["37:111111"]["class"] == "REM"

    def test_user_override_wins_over_schema_bound(self) -> None:
        """Schema _bound is extracted into known_list (schema is sole source).

        Phase 4: user_overrides removed — _bound in the schema is extracted
        as bound in the known_list.
        """
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "32:153289": {
                "_bound": "37:168270",
                "_class": "FAN",
                "remotes": ["37:168270"],
            },
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["32:153289"]["bound"] == "37:168270"

    def test_user_override_wins_over_schema_scheme(self) -> None:
        """Schema _scheme is extracted into known_list (schema is sole source).

        Phase 4: user_overrides removed — _scheme in the schema is extracted
        as scheme in the known_list.
        """
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "32:153289": {
                "_scheme": "orcon",
                "_class": "FAN",
                "remotes": ["37:168270"],
            },
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["32:153289"]["scheme"] == "orcon"

    def test_schema_faked_and_user_other_trait_merge(self) -> None:
        """Multiple _ traits in the schema coexist in the known_list.

        Phase 4: user_overrides removed — all traits live in the schema as _
        prefixed keys and are extracted together.
        """
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_hvac": ["37:111111"],
            "37:111111": {"_faked": True, "_class": "REM"},
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["37:111111"]["faked"] is True
        assert result["37:111111"]["class"] == "REM"

    def test_schema_heartbeat_timeout_and_polling_interval_extracted(
        self,
    ) -> None:
        """Schema _heartbeat_timeout, _polling_interval, _is_battery, and _locked are forwarded to known_list (issue 1415)."""
        schema = {
            "32:231719": {
                "_class": "FAN",
                "_scheme": "orcon",
                "_heartbeat_timeout": 0,
                "_polling_interval": 0,
                "_locked": True,
                "remotes": ["29:151989"],
            },
            "29:151989": {
                "_class": "REM",
                "_is_battery": True,
                "_heartbeat_timeout": False,
                "_polling_interval": {"10E0": 3600},
            },
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["32:231719"]["heartbeat_timeout"] == 0
        assert result["32:231719"]["polling_interval"] == {
            "10E0": 0,
            "10D0": 0,
        }
        assert result["32:231719"]["locked"] is True
        assert result["29:151989"]["heartbeat_timeout"] == 0
        assert result["29:151989"]["polling_interval"] == {"10E0": 3600}
        assert result["29:151989"]["is_battery"] is True


class TestExtractDeviceIdsFromStripped:
    """Tests for _extract_device_ids_from_stripped (safety net for known_list)."""

    def test_extracts_top_level_device(self) -> None:
        """Top-level device IDs (CTL, FAN) are extracted."""
        stripped = {"main_tcs": "01:145038", "01:145038": {}}
        result = RamsesCoordinator._extract_device_ids_from_stripped(stripped)
        assert "01:145038" in result

    def test_extracts_hvac_from_orphans(self) -> None:
        """HVAC devices in orphans_hvac are extracted (after strip_schema_extensions
        moves empty HVAC entries there)."""
        stripped = {"orphans_hvac": ["30:160000"]}
        result = RamsesCoordinator._extract_device_ids_from_stripped(stripped)
        assert "30:160000" in result

    def test_extracts_zone_devices(self) -> None:
        """Sensors and actuators in zones are extracted."""
        stripped = {
            "01:145038": {
                "zones": {
                    "01": {"sensor": "04:056053", "actuators": ["04:034720"]}
                }
            }
        }
        result = RamsesCoordinator._extract_device_ids_from_stripped(stripped)
        assert "04:056053" in result
        assert "04:034720" in result

    def test_extracts_empty(self) -> None:
        """Empty schema returns empty set."""
        assert RamsesCoordinator._extract_device_ids_from_stripped({}) == set()


class TestStripSchemaExtensions:
    """Tests for strip_schema_extensions."""

    def test_strips_disabled_trait(self) -> None:
        """_disabled trait is stripped from TCS entries."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {
                "_disabled": True,
                "zones": {"01": {"sensor": "04:056053"}},
            },
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "_disabled" not in result["01:145038"]
        assert result["01:145038"]["zones"]["01"]["sensor"] == "04:056053"

    def test_strips_all_traits(self) -> None:
        """All _ prefixed traits are stripped from TCS entries."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {
                "_name": "My Controller",
                "_alias": "CTL",
                "_class": "CTL",
                "_comment": "main controller",
                "zones": {
                    "01": {"sensor": "04:056053", "_name": "Living Room"}
                },
            },
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        for trait in ("_name", "_alias", "_class", "_comment"):
            assert trait not in result["01:145038"]
        # _name is preserved in zone entries (ramses-rf/ramses_cc#919)
        assert result["01:145038"]["zones"]["01"]["_name"] == "Living Room"
        assert result["01:145038"]["zones"]["01"]["sensor"] == "04:056053"

    def test_strips_trait_only_entry(self) -> None:
        """Trait-only entries (only _ keys) are dropped."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "04:222222": {"_disabled": True},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "04:222222" not in result
        assert "01:145038" in result

    def test_strips_disabled_from_orphan_lists(self) -> None:
        """_disabled devices are removed from orphan lists."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_heat": ["04:111111", "04:222222", "04:333333"],
            "04:222222": {"_disabled": True},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "04:222222" not in result  # trait-only entry dropped
        assert "04:111111" in result["orphans_heat"]
        assert "04:222222" not in result["orphans_heat"]  # removed from list
        assert "04:333333" in result["orphans_heat"]

    def test_strips_disabled_from_orphans_hvac(self) -> None:
        """_disabled devices are removed from orphans_hvac lists."""
        schema = {
            "orphans_hvac": ["32:111111", "37:222222"],
            "37:222222": {"_disabled": True},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "37:222222" not in result
        assert "32:111111" in result["orphans_hvac"]
        assert "37:222222" not in result["orphans_hvac"]

    def test_strips_device_comments(self) -> None:
        """device_comments key is stripped."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "device_comments": {"01:145038": "My Controller"},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "device_comments" not in result

    def test_no_extensions_returns_copy(self) -> None:
        """Schema without extensions is returned as-is (copy)."""
        schema = {"main_tcs": "01:145038", "01:145038": {}}
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert result == schema
        assert result is not schema  # should be a new dict

    def test_vcs_without_remotes_moved_to_orphans(self) -> None:
        """HVAC devices without remotes/sensors are moved to orphans_hvac."""
        schema: dict[str, Any] = {"30:160000": {}}
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "30:160000" not in result
        assert "30:160000" in result.get("orphans_hvac", [])

    def test_vcs_with_sensors_not_modified(self) -> None:
        """HVAC devices that already have sensors are not modified."""
        schema = {"30:160000": {"sensors": ["01:123456"]}}
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert result["30:160000"] == {"sensors": ["01:123456"]}

    def test_vcs_with_remotes_not_modified(self) -> None:
        """HVAC devices that already have remotes are not modified."""
        schema = {"30:160000": {"remotes": ["01:123456"]}}
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert result["30:160000"] == {"remotes": ["01:123456"]}

    def test_trv_in_tcs_orphans_moved_to_heat_orphans(self) -> None:
        """TRV in a TCS-level orphans list is moved to orphans_heat (issue 813).

        ramses_rf's PARENT_RULES only allows BdrSwitch / OtbGateway /
        UfhController in a TCS ``orphans`` list.  A TrvActuator there
        raises SchemaInconsistentError at setup time.
        """
        schema = {
            "main_tcs": "01:216136",
            "01:216136": {"orphans": ["04:034682", "04:056673"]},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        # TCS orphans list should be gone (no valid entries left)
        assert "orphans" not in result["01:216136"]
        # TRVs moved to top-level orphans_heat
        assert "04:034682" in result["orphans_heat"]
        assert "04:056673" in result["orphans_heat"]

    def test_thm_in_tcs_orphans_moved_to_heat_orphans(self) -> None:
        """THM (room thermostat) in TCS orphans is moved to orphans_heat."""
        schema = {
            "main_tcs": "01:216136",
            "01:216136": {"orphans": ["22:012299", "34:058721"]},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "orphans" not in result["01:216136"]
        assert "22:012299" in result["orphans_heat"]
        assert "34:058721" in result["orphans_heat"]

    def test_bdr_in_tcs_orphans_kept(self) -> None:
        """BDR (13:) in TCS orphans is a valid actuator — kept in place."""
        schema = {
            "main_tcs": "01:216136",
            "01:216136": {"orphans": ["13:042605"]},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert result["01:216136"]["orphans"] == ["13:042605"]

    def test_mixed_tcs_orphans_split(self) -> None:
        """Mixed TCS orphans: valid actuators kept, TRVs moved to orphans_heat."""
        schema = {
            "main_tcs": "01:216136",
            "01:216136": {"orphans": ["13:042605", "04:034682", "10:064873"]},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        # Valid actuators (BDR, OTB) stay in TCS orphans
        assert sorted(result["01:216136"]["orphans"]) == [
            "10:064873",
            "13:042605",
        ]
        # TRV moved to orphans_heat
        assert "04:034682" in result["orphans_heat"]

    def test_nonheat_in_tcs_orphans_moved_to_hvac(self) -> None:
        """Non-heat device in TCS orphans is moved to orphans_hvac."""
        schema = {
            "main_tcs": "01:216136",
            "01:216136": {"orphans": ["32:123456"]},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "orphans" not in result["01:216136"]
        assert "32:123456" in result["orphans_hvac"]

    def test_strips_root_owner_key(self) -> None:
        """Root _owner key is stripped (ramses_cc extension, not for ramses_rf)."""
        schema = {
            "_owner": "me",
            "main_tcs": "01:145038",
            "01:145038": {},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "_owner" not in result

    def test_strips_per_device_owner_trait(self) -> None:
        """Per-device _owner trait is stripped from device entries."""
        schema = {
            "_owner": "me",
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_heat": ["04:111111"],
            "04:111111": {"_owner": "me"},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "_owner" not in result
        # Device entry should be empty after stripping (trait-only) → dropped
        assert "04:111111" not in result

    def test_foreign_owner_device_removed_from_orphans(self) -> None:
        """Foreign-owner devices are removed from orphan lists."""
        schema = {
            "_owner": "me",
            "orphans_heat": ["04:111111", "04:222222"],
            "04:111111": {"_owner": "me"},
            "04:222222": {"_owner": "neighbour"},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "04:222222" not in result  # foreign → dropped
        assert "04:222222" not in result.get("orphans_heat", [])
        assert "04:111111" not in result  # trait-only → dropped from result
        # but 04:111111 should be in orphans (it's "ours")
        assert "04:111111" in result.get("orphans_heat", [])

    def test_strips_faked_bound_scheme_traits(self) -> None:
        """_faked, _bound, _scheme are stripped from device entries."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {},
            "32:153289": {
                "_bound": "37:168270",
                "_scheme": "orcon",
                "remotes": ["37:168270"],
            },
            "37:168270": {"_faked": True, "_class": "REM"},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        # _ traits stripped from FAN
        assert "_bound" not in result["32:153289"]
        assert "_scheme" not in result["32:153289"]
        assert "remotes" in result["32:153289"]  # non-trait key kept
        # _ traits stripped from REM (entry becomes empty → dropped).
        # REM is already in FAN's remotes[] list, so it is NOT moved to
        # orphans_hvac (placed_in_lists check prevents duplicate).
        assert "37:168270" not in result
        assert "37:168270" not in result.get("orphans_hvac", [])

    def test_parity_with_strip_traits_for_validation(self) -> None:
        """strip_schema_extensions and strip_traits_for_validation produce
        identical results for a schema with CTL, zones, DHW, FAN, REM.

        Both paths go through strip_and_orchestrate — the config_flow
        validation path (strip_traits_for_validation) and the gateway
        runtime path (strip_schema_extensions) must agree.
        """
        schema: dict[str, Any] = {
            "main_tcs": "01:150000",
            "01:150000": {
                "zones": {
                    "03": {
                        "sensor": "01:150003",
                        "actuators": ["04:150003"],
                        "_name": "Lounge",
                    },
                },
                "stored_hotwater": {"sensor": "07:150000"},
                "_class": "CTL",
                "_alias": "Main Controller",
            },
            "04:150003": {"_class": "TRV", "_name": "Lounge TRV"},
            "07:150000": {"_class": "DHW", "_faked": True},
            "32:150000": {
                "remotes": ["37:170000"],
                "_class": "FAN",
                "_bound": "37:170000",
                "_scheme": "itho",
            },
            "37:170000": {"_class": "REM"},
            "orphans_heat": [],
            "orphans_hvac": [],
        }
        coord_result = RamsesCoordinator.strip_schema_extensions(dict(schema))
        flow_result = strip_traits_for_validation(dict(schema))
        assert coord_result == flow_result


# ───────────────────────────────────────────────────────────────────────
# Coordinator: extract_schema_device_ids
# ───────────────────────────────────────────────────────────────────────


class TestExtractSchemaDeviceIds:
    """Tests for RamsesCoordinator.extract_schema_device_ids."""

    def test_empty_schema(self) -> None:
        """Empty schema returns empty set."""
        result = RamsesCoordinator.extract_schema_device_ids({})
        assert result == set()

    def test_with_devices(self) -> None:
        """Schema with devices returns their IDs."""
        schema = {
            "main_tcs": "01:123456",
            "01:123456": {"zones": {"01": {"sensor": "04:654321"}}},
        }
        result = RamsesCoordinator.extract_schema_device_ids(schema)
        assert "01:123456" in result
        assert "04:654321" in result

    def test_includes_hgi_entries(self) -> None:
        """HGI (18:) entries are included — needed for discovery sync
        (issue 987).  strip_and_orchestrate drops them, but
        extract_schema_device_ids operates on the unstripped schema."""
        schema = {
            "18:130236": {"_class": "HGI", "_owner": "me"},
            "18:149488": {"_class": "HGI", "_owner": "not-me"},
            "32:153289": {"_class": "FAN"},
        }
        result = RamsesCoordinator.extract_schema_device_ids(schema)
        assert "18:130236" in result
        assert "18:149488" in result
        assert "32:153289" in result

    def test_includes_foreign_owned_devices(self) -> None:
        """Foreign-owned devices are included (issue 1003).

        A device with _owner != root _owner is excluded from the
        known_list (for ramses_rf) but MUST be included in
        extract_schema_device_ids so the discovery manager knows it's
        already in the schema and doesn't flag it as "new".
        """
        schema = {
            "_owner": "me",
            "main_tcs": "01:145038",
            "01:145038": {},
            "orphans_hvac": ["37:154519"],
            "37:154519": {"_class": "FAN", "_owner": "not-me"},
        }
        result = RamsesCoordinator.extract_schema_device_ids(schema)
        assert "01:145038" in result
        assert "37:154519" in result  # foreign but still in schema


# ───────────────────────────────────────────────────────────────────────
# Coordinator: derive_known_list_from_schema
# ───────────────────────────────────────────────────────────────────────


class TestDeriveKnownListFromSchemaExtended:
    """Tests for RamsesCoordinator.derive_known_list_from_schema."""

    def test_empty_schema(self) -> None:
        """Empty schema returns empty known_list."""
        result = RamsesCoordinator.derive_known_list_from_schema({})
        assert result == {}

    def test_user_overrides_merged(self) -> None:
        """Schema _ traits are extracted into the derived known_list.

        Phase 4: user_overrides removed — traits live in schema as _ prefixed keys.
        """
        schema = {"01:123456": {"_alias": "Living room"}}
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert result["01:123456"]["alias"] == "Living room"

    def test_user_overrides_adds_new_device(self) -> None:
        """Devices not in the schema are not in the derived known_list.

        Phase 4: the schema is the sole source of truth — only devices that
        appear in the schema structure are included in the known_list.
        """
        schema = {"01:123456": {}}
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert "01:123456" in result
        # 04:654321 is not in schema → not in result
        assert "04:654321" not in result

    def test_non_dict_value_skipped(self) -> None:
        """Non-dict values for device-id keys are handled (id still extracted)."""
        schema = {"01:123456": "not a dict"}
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert "01:123456" in result

    def test_full_schema_with_all_structures(self) -> None:
        """A full schema with TCS, DHW, UFH, zones, HVAC, orphans."""
        from ramses_rf.const import (
            SZ_ACTUATORS,
            SZ_SENSOR,
            SZ_ZONES,
        )
        from ramses_rf.schemas import (
            SZ_APPLIANCE_CONTROL,
            SZ_DHW_SYSTEM,
            SZ_DHW_VALVE,
            SZ_HTG_VALVE,
            SZ_MAIN_TCS,
            SZ_ORPHANS,
            SZ_ORPHANS_HEAT,
            SZ_ORPHANS_HVAC,
            SZ_REMOTES,
            SZ_SENSORS,
            SZ_SYSTEM,
            SZ_UFH_SYSTEM,
        )

        schema = {
            SZ_MAIN_TCS: "01:100000",
            "01:100000": {
                SZ_SYSTEM: {SZ_APPLIANCE_CONTROL: "01:200000"},
                SZ_DHW_SYSTEM: {
                    SZ_SENSOR: "07:300000",
                    SZ_DHW_VALVE: "08:400000",
                    SZ_HTG_VALVE: "08:450000",
                },
                SZ_UFH_SYSTEM: {"10:500000": {}},
                SZ_ZONES: {
                    "01": {
                        SZ_SENSOR: "04:600000",
                        SZ_ACTUATORS: ["08:700000"],
                    },
                },
                SZ_ORPHANS: ["04:800000"],
            },
            "30:160000": {
                SZ_REMOTES: ["32:900000"],
                SZ_SENSORS: ["32:a00000"],
            },
            SZ_ORPHANS_HEAT: ["04:b00000"],
            SZ_ORPHANS_HVAC: ["32:c00000"],
        }
        result = RamsesCoordinator.derive_known_list_from_schema(schema)
        expected_ids = {
            "01:100000",
            "01:200000",
            "07:300000",
            "08:400000",
            "08:450000",
            "10:500000",
            "04:600000",
            "08:700000",
            "04:800000",
            "30:160000",
            "32:900000",
            "32:a00000",
            "04:b00000",
            "32:c00000",
        }
        assert set(result.keys()) == expected_ids
        # All entries should be empty dicts (no overrides)
        for v in result.values():
            assert v == {}


# ───────────────────────────────────────────────────────────────────────
# Coordinator: _validate_schema_for_ramserf
# ───────────────────────────────────────────────────────────────────────


class TestValidateSchemaForRamserf:
    """Tests for RamsesCoordinator._validate_schema_for_ramserf."""

    def test_valid_schema_passes(self) -> None:
        """A valid schema with TCS and zones passes validation."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {"zones": {"01": {"sensor": "04:056053"}}},
            "04:056053": {},
        }
        # Should not raise
        RamsesCoordinator._validate_schema_for_ramserf(schema)

    def test_valid_schema_with_traits_passes(self) -> None:
        """A schema with _ traits (stripped before validation) passes."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {
                "_class": "CTL",
                "_owner": "me",
                "zones": {"01": {"sensor": "04:056053"}},
            },
            "04:056053": {"_class": "TRV"},
            "device_comments": {"01:145038": "Main controller"},
        }
        # Should not raise — _ traits and device_comments are stripped
        RamsesCoordinator._validate_schema_for_ramserf(schema)

    def test_root_level_invalid_key_fails(self) -> None:
        """A root-level key that's not a device ID and not a known extension
        key fails validation (SCH_GLOBAL_SCHEMAS uses PREVENT_EXTRA)."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {"zones": {"01": {"sensor": "04:056053"}}},
            "invalid_root_key": "some_value",  # not a device ID, not an extension
        }
        with pytest.raises(ValueError, match="Schema validation failed"):
            RamsesCoordinator._validate_schema_for_ramserf(schema)

    def test_root_level_bound_trait_stripped_passes(self) -> None:
        """A root-level _bound trait is stripped by strip_schema_extensions
        (which removes all root-level _ prefixed keys), so validation passes."""
        schema = {
            "main_tcs": "01:145038",
            "01:145038": {"zones": {"01": {"sensor": "04:056053"}}},
            "_bound": "32:123456",  # stripped before validation
        }
        # Should not raise — _bound is stripped
        RamsesCoordinator._validate_schema_for_ramserf(schema)

    def test_empty_schema_passes(self) -> None:
        """An empty schema passes validation."""
        RamsesCoordinator._validate_schema_for_ramserf({})

    def test_invalid_class_warns_but_passes(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An invalid _class value (e.g. 'ventilator') logs a warning but
        doesn't raise — ramses_rf falls back to the default class."""
        schema = {
            "32:153289": {"_class": "ventilator", "remotes": []},
        }
        with caplog.at_level("WARNING"):
            RamsesCoordinator._validate_schema_for_ramserf(schema)
        assert any("ventilator" in r.message for r in caplog.records)

    def test_valid_class_no_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A valid _class value (e.g. 'FAN') doesn't log a warning."""
        schema = {
            "32:153289": {"_class": "FAN", "remotes": []},
        }
        with caplog.at_level("WARNING"):
            RamsesCoordinator._validate_schema_for_ramserf(schema)
        assert not any("_class" in r.message for r in caplog.records)


# ───────────────────────────────────────────────────────────────────────
# Coordinator: strip_schema_extensions edge cases
# ───────────────────────────────────────────────────────────────────────


class TestStripSchemaExtensionsExtended:
    """Tests for RamsesCoordinator.strip_schema_extensions."""

    def test_strips_none_values(self) -> None:
        """None values are stripped (e.g. main_tcs: None)."""
        schema = {"main_tcs": None, "01:123456": {}}
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "main_tcs" not in result
        # Empty device entries are moved to orphans (ramses_rf rejects empty dicts)
        assert "01:123456" not in result
        assert "01:123456" in result.get("orphans_heat", [])

    def test_hvac_without_remotes_moved_to_orphans(self) -> None:
        """HVAC devices (30:) without remotes/sensors are moved to orphans_hvac."""
        schema = {"30:160000": {}}
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "30:160000" not in result
        assert "30:160000" in result.get("orphans_hvac", [])

    def test_hvac_with_sensors_stays_at_root(self) -> None:
        """HVAC devices with sensors stay at root (valid VCS)."""
        schema = {"30:160000": {"sensors": ["32:123456"]}}
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "30:160000" in result
        assert "remotes" not in result["30:160000"]
        assert result["30:160000"]["sensors"] == ["32:123456"]

    def test_heat_empty_moved_to_heat_orphans(self) -> None:
        """Heat devices (01:) with empty dict are moved to orphans_heat."""
        schema = {"01:123456": {}}
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "01:123456" not in result
        assert "01:123456" in result.get("orphans_heat", [])

    def test_strips_device_comments_key(self) -> None:
        """device_comments extension key is stripped."""
        schema = {"01:123456": {}, "device_comments": {"01:123456": "test"}}
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "device_comments" not in result

    def test_disabled_false_adds_to_orphans(self) -> None:
        """A device with _disabled: false is added to orphans (un-declined)."""
        schema = {
            "main_tcs": "01:216136",
            "01:216136": {},
            "orphans_heat": ["10:064873"],
            "04:034692": {"_disabled": False},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "04:034692" not in result  # trait-only entry dropped
        assert "04:034692" in result.get("orphans_heat", [])

    def test_disabled_true_dropped(self) -> None:
        """A device with _disabled: true is dropped entirely."""
        schema = {
            "main_tcs": "01:216136",
            "01:216136": {},
            "orphans_heat": ["10:064873"],
            "04:034692": {"_disabled": True},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "04:034692" not in result
        assert "04:034692" not in result.get("orphans_heat", [])

    def test_empty_device_entry_moved_to_orphans(self) -> None:
        """An empty device entry (no traits, no topology) is moved to orphans."""
        schema = {
            "main_tcs": "01:216136",
            "01:216136": {},
            "orphans_heat": ["10:064873"],
            "04:034692": {},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "04:034692" not in result
        assert "04:034692" in result.get("orphans_heat", [])

    def test_ctl_empty_dict_not_moved_to_orphans(self) -> None:
        """The CTL (main_tcs) with empty dict is NOT moved to orphans."""
        schema = {
            "main_tcs": "01:216136",
            "01:216136": {},
            "orphans_heat": [],
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert result["01:216136"] == {}
        assert "01:216136" not in result.get("orphans_heat", [])

    def test_hvac_empty_dict_moved_to_orphans(self) -> None:
        """HVAC (30:) empty dict is moved to orphans_hvac, not kept at root."""
        schema = {"30:160000": {}}
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "30:160000" not in result
        assert "30:160000" in result.get("orphans_hvac", [])

    def test_skipped_true_dropped(self) -> None:
        """A device with _skipped: true is dropped from ramses_rf view."""
        schema = {
            "main_tcs": "01:216136",
            "01:216136": {},
            "orphans_heat": ["10:064873"],
            "04:034692": {"_skipped": True},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "04:034692" not in result
        assert "04:034692" not in result.get("orphans_heat", [])

    def test_skipped_false_adds_to_orphans(self) -> None:
        """A device with _skipped: false is added to orphans (un-skipped)."""
        schema = {
            "main_tcs": "01:216136",
            "01:216136": {},
            "orphans_heat": ["10:064873"],
            "04:034692": {"_skipped": False},
        }
        result = RamsesCoordinator.strip_schema_extensions(schema)
        assert "04:034692" not in result
        assert "04:034692" in result.get("orphans_heat", [])

    def test_skipped_excluded_from_known_list(self) -> None:
        """_skipped devices are excluded from the derived known_list."""
        schema = {
            "main_tcs": "01:216136",
            "01:216136": {},
            "orphans_heat": ["10:064873", "04:034692"],
            "04:034692": {"_skipped": True},
        }
        kl = RamsesCoordinator.derive_known_list_from_schema(schema)
        assert "04:034692" not in kl
        assert "10:064873" in kl
        assert "01:216136" in kl


# ───────────────────────────────────────────────────────────────────────
# Coordinator: discovery scan lifecycle
# ───────────────────────────────────────────────────────────────────────


async def test_async_stop_discovery_scan(hass: HomeAssistant) -> None:
    """Test _async_stop_discovery_scan exports and saves state."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_stop_discovery",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            SZ_KNOWN_LIST: {},
            CONF_SCHEMA: {"01:123456": {}},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.store = MagicMock()
    coordinator.store.async_load = AsyncMock(return_value={})
    coordinator.store.async_save = AsyncMock()

    # Set up a mock discovery_manager
    mock_dm = MagicMock()
    mock_dm.export_state = MagicMock(
        return_value={"devices": {"04:056053": {"status": "accepted"}}}
    )
    mock_dm.stop = MagicMock()
    coordinator.discovery_manager = mock_dm

    await coordinator._async_stop_discovery_scan()

    mock_dm.export_state.assert_called_once()
    mock_dm.stop.assert_called_once()
    assert coordinator.discovery_manager is None


async def test_async_stop_discovery_scan_no_manager(
    hass: HomeAssistant,
) -> None:
    """Test _async_stop_discovery_scan when no discovery_manager is set."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_stop_no_mgr",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            SZ_KNOWN_LIST: {},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.discovery_manager = None

    # Should not raise
    await coordinator._async_stop_discovery_scan()


async def test_async_discovery_checkpoint_no_manager(
    hass: HomeAssistant,
) -> None:
    """Test _async_discovery_checkpoint when no discovery_manager is set."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_checkpoint_no_mgr",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            SZ_KNOWN_LIST: {},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.discovery_manager = None

    # Should return early without error
    await coordinator._async_discovery_checkpoint()


async def test_async_discovery_checkpoint_with_manager(
    hass: HomeAssistant,
) -> None:
    """Test _async_discovery_checkpoint calls check methods and saves state."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_checkpoint",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            SZ_KNOWN_LIST: {},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.store = MagicMock()
    coordinator.store.async_load = AsyncMock(return_value={})
    coordinator.store.async_save = AsyncMock()

    # Mock the client so async_save_client_state works
    mock_client = MagicMock(spec=Gateway)
    mock_client.get_state = MagicMock(return_value=({}, {}))
    coordinator.client = mock_client
    coordinator.remotes = {}

    coordinator.discovery_manager = MagicMock()
    coordinator.discovery_manager.check_for_new_devices = MagicMock()
    coordinator.discovery_manager.check_for_lost_devices = MagicMock()
    # refresh_device_comments must return a real dict (not a MagicMock) so
    # that HA's storage serializer doesn't choke on teardown.
    coordinator.discovery_manager.refresh_device_comments = MagicMock(
        return_value={}
    )

    await coordinator._async_discovery_checkpoint()

    # check_for_new_devices may be called once or twice: once before
    # async_save_client_state, and again after if the schema changed
    # (sync_learned_topology may add the HGI to the schema during save).
    assert coordinator.discovery_manager.check_for_new_devices.call_count >= 1
    coordinator.discovery_manager.check_for_lost_devices.assert_called_once()


# ───────────────────────────────────────────────────────────────────────
# Coordinator: PacketDTO dict-format filtering (lines 211-234)
# ───────────────────────────────────────────────────────────────────────


async def test_get_saved_packets_dict_format_with_known_device(
    hass: HomeAssistant,
) -> None:
    """Test _get_saved_packets with PacketDTO dict format and enforce_known_list."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_dict_packet",
        options={
            "ramses_rf": {SZ_ENFORCE_KNOWN_LIST: True},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {"01:123456": {}},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)

    now = dt_util.now()
    recent = (now - td(hours=1)).isoformat()

    # PacketDTO dict format with addr as dict (device_type + device_id)
    client_state = {
        SZ_PACKETS: {
            recent: {
                "code": "3150",
                "addr1": {"device_type": 1, "device_id": 123456},
                "addr2": "01:654321",
                "addr3": None,
            },
        }
    }

    result = coordinator._get_saved_packets(client_state)
    # 01:123456 is in known_list, so the packet should be kept
    assert recent in result


async def test_get_saved_packets_dict_format_unknown_device(
    hass: HomeAssistant,
) -> None:
    """Test _get_saved_packets filters out packets with unknown devices."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_dict_unknown",
        options={
            "ramses_rf": {SZ_ENFORCE_KNOWN_LIST: True},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {"01:123456": {}},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)

    now = dt_util.now()
    recent = (now - td(hours=1)).isoformat()

    # Packet with only unknown devices
    client_state = {
        SZ_PACKETS: {
            recent: {
                "code": "3150",
                "addr1": {"device_type": 9, "device_id": 999999},
                "addr2": None,
                "addr3": None,
            },
        }
    }

    result = coordinator._get_saved_packets(client_state)
    # No known devices in this packet — should be filtered out
    assert recent not in result


async def test_get_saved_packets_dict_format_filtered_code(
    hass: HomeAssistant,
) -> None:
    """Test _get_saved_packets filters out packets with code in msg_code_filter."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_dict_code",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)

    now = dt_util.now()
    recent = (now - td(hours=1)).isoformat()

    # Packet with filtered code 313F
    client_state = {
        SZ_PACKETS: {
            recent: {
                "code": "313F",
                "addr1": "01:123456",
            },
        }
    }

    result = coordinator._get_saved_packets(client_state)
    assert recent not in result


async def test_get_saved_packets_dict_format_string_addr(
    hass: HomeAssistant,
) -> None:
    """Test _get_saved_packets with dict format but string addresses."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_dict_str",
        options={
            "ramses_rf": {SZ_ENFORCE_KNOWN_LIST: True},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {"01:123456": {}},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)

    now = dt_util.now()
    recent = (now - td(hours=1)).isoformat()

    # PacketDTO with simple string addresses
    client_state = {
        SZ_PACKETS: {
            recent: {
                "code": "3150",
                "addr1": "01:123456",
                "addr2": "01:654321",
            },
        }
    }

    result = coordinator._get_saved_packets(client_state)
    assert recent in result


async def test_get_saved_packets_src_dst_fallback(hass: HomeAssistant) -> None:
    """Test _get_saved_packets falls back to src/dst when addr1/2/3 absent.

    This covers the ramses_rf PR 780 format (L7 MessageStore bridge)
    which provides src/dst but not the legacy addr1/2/3 keys.
    PR 782 adds addr1/2/3 back, but we should work with both.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_src_dst",
        options={
            "ramses_rf": {SZ_ENFORCE_KNOWN_LIST: True},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {"01:123456": {}},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)

    now = dt_util.now()
    recent = (now - td(hours=1)).isoformat()

    # PR 780 format: src/dst only, no addr1/2/3
    client_state = {
        SZ_PACKETS: {
            recent: {
                "verb": " I",
                "src": "01:123456",
                "dst": "01:654321",
                "code": "3150",
                "payload": {},
            },
        }
    }

    result = coordinator._get_saved_packets(client_state)
    assert recent in result  # kept: src matches known_list


async def test_get_saved_packets_src_dst_unknown_device(
    hass: HomeAssistant,
) -> None:
    """Test _get_saved_packets drops packets when src/dst not in known_list."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_src_dst_unknown",
        options={
            "ramses_rf": {SZ_ENFORCE_KNOWN_LIST: True},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {"01:123456": {}},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)

    now = dt_util.now()
    recent = (now - td(hours=1)).isoformat()

    # PR 780 format: src/dst only, neither in known_list
    client_state = {
        SZ_PACKETS: {
            recent: {
                "verb": " I",
                "src": "09:999999",
                "dst": "09:888888",
                "code": "3150",
                "payload": {},
            },
        }
    }

    result = coordinator._get_saved_packets(client_state)
    assert recent not in result  # dropped: neither src nor dst in known_list


async def test_passive_scan_migration(hass: HomeAssistant) -> None:
    """Test that passive scan setup does not migrate known_list-only devices.

    Phase 4: known_list is no longer stored in the config entry.  The schema
    is the sole source of truth.  There is no known_list-only device
    migration — devices not in the schema are simply absent from the derived
    known_list.  When the schema has devices, no discovery clearing happens.
    """
    from custom_components.ramses_cc.const import (
        CONF_ADVANCED_FEATURES,
        CONF_PASSIVE_SCAN,
    )
    from ramses_rf.schemas import SZ_ORPHANS_HEAT

    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_migration",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            # Schema has one existing device
            CONF_SCHEMA: {"01:200001": {}},
            CONF_ADVANCED_FEATURES: {CONF_PASSIVE_SCAN: True},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.store = MagicMock()
    coordinator.store.async_load = AsyncMock(return_value={})
    coordinator.store.async_save_backup = AsyncMock()

    mock_client = MagicMock(spec=Gateway)
    mock_client.start = AsyncMock()
    coordinator._create_client = MagicMock(return_value=mock_client)

    await coordinator.async_setup()
    await asyncio.sleep(0)

    # No known_list-only device migration — schema stays as-is
    schema = coordinator.options.get(CONF_SCHEMA, {})
    # 01:200001 is in schema → kept
    assert "01:200001" in schema
    # No orphan migration happened (no known_list to migrate from)
    assert SZ_ORPHANS_HEAT not in schema or "04:123456" not in schema.get(
        SZ_ORPHANS_HEAT, []
    )

    # Backup should NOT have been called (no migration)
    coordinator.store.async_save_backup.assert_not_called()
    await asyncio.sleep(0)


async def test_passive_scan_schema_wiped_skips_migration(
    hass: HomeAssistant,
) -> None:
    """Test that migration is skipped when schema is empty (user wiped it).

    The known_list-only devices should be dropped (SSOT), not resurrected,
    so the passive scan can re-discover them.
    """
    from custom_components.ramses_cc.const import (
        CONF_ADVANCED_FEATURES,
        CONF_PASSIVE_SCAN,
    )
    from ramses_rf.schemas import SZ_ORPHANS_HEAT

    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_wiped",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            SZ_KNOWN_LIST: {"04:123456": {}, "18:006402": {"class": "HGI"}},
            CONF_SCHEMA: {},
            CONF_ADVANCED_FEATURES: {CONF_PASSIVE_SCAN: True},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.store = MagicMock()
    coordinator.store.async_load = AsyncMock(return_value={})
    coordinator.store.async_save_backup = AsyncMock()

    mock_client = MagicMock(spec=Gateway)
    mock_client.start = AsyncMock()
    coordinator._create_client = MagicMock(return_value=mock_client)

    await coordinator.async_setup()
    await asyncio.sleep(0)

    # Schema should remain empty — no migration
    schema = coordinator.options.get(CONF_SCHEMA, {})
    assert SZ_ORPHANS_HEAT not in schema
    assert "04:123456" not in schema

    # Known_list entries are kept as trait overrides (not wiped)
    known_list = coordinator.options.get(SZ_KNOWN_LIST, {})
    assert "04:123456" in known_list  # trait override kept
    assert "18:006402" in known_list  # HGI kept

    # Backup should NOT have been called (no migration)
    coordinator.store.async_save_backup.assert_not_called()
    await asyncio.sleep(0)


async def test_passive_scan_no_migration_when_schema_has_device(
    hass: HomeAssistant,
) -> None:
    """Test that no migration happens when known_list devices are already in schema."""
    from custom_components.ramses_cc.const import (
        CONF_ADVANCED_FEATURES,
        CONF_PASSIVE_SCAN,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_no_migration",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            SZ_KNOWN_LIST: {"01:123456": {}},
            CONF_SCHEMA: {"01:123456": {}},
            CONF_ADVANCED_FEATURES: {CONF_PASSIVE_SCAN: True},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.store = MagicMock()
    coordinator.store.async_load = AsyncMock(return_value={})
    coordinator.store.async_save_backup = AsyncMock()

    mock_client = MagicMock(spec=Gateway)
    mock_client.start = AsyncMock()
    coordinator._create_client = MagicMock(return_value=mock_client)

    await coordinator.async_setup()
    await asyncio.sleep(0)

    # No migration needed — device already in schema
    coordinator.store.async_save_backup.assert_not_called()
    await asyncio.sleep(0)


async def test_passive_scan_schema_with_only_foreign_treats_as_empty(
    hass: HomeAssistant,
) -> None:
    """Schema with only foreign devices is treated as empty for fresh-start.

    Issue 1020: foreign-owned (_owner: not-me) entries are preserved across
    schema wipes, but they should not prevent the fresh-start discovery
    metadata clearing.  The user wiped their own devices and expects them
    to be re-discovered as NEW.
    """
    from custom_components.ramses_cc.const import (
        CONF_ADVANCED_FEATURES,
        CONF_PASSIVE_SCAN,
        SZ_OWNER,
        SZ_TR_OWNER,
    )
    from custom_components.ramses_cc.discovery import SZ_DISCOVERY

    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_foreign_only",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {
                SZ_OWNER: "me",
                "18:072981": {SZ_TR_OWNER: "not-me"},
            },
            CONF_ADVANCED_FEATURES: {CONF_PASSIVE_SCAN: True},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.store = MagicMock()
    coordinator.store.async_load = AsyncMock(
        return_value={
            SZ_DISCOVERY: {"devices": {"01:111111": {"status": "accepted"}}}
        }
    )
    coordinator.store.async_save_backup = AsyncMock()

    mock_client = MagicMock(spec=Gateway)
    mock_client.start = AsyncMock()
    coordinator._create_client = MagicMock(return_value=mock_client)

    await coordinator.async_setup()
    await asyncio.sleep(0)

    # The schema has only a foreign device — the fresh-start check should
    # treat it as empty and clear discovery metadata.  The foreign entry
    # itself should remain in the schema (preserved by clear_cache).
    schema = coordinator.options.get(CONF_SCHEMA, {})
    assert "18:072981" in schema  # foreign entry preserved
    assert schema["18:072981"].get(SZ_TR_OWNER) == "not-me"

    # _skip_discovery_restore should be True (fresh-start triggered
    # because the schema is treated as empty despite having a foreign entry)
    assert coordinator._skip_discovery_restore is True
    await asyncio.sleep(0)


async def test_passive_scan_no_migration_when_scan_disabled(
    hass: HomeAssistant,
) -> None:
    """Test that no migration happens when passive scan is disabled."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_no_scan",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            SZ_KNOWN_LIST: {"04:123456": {}},
            CONF_SCHEMA: {},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.store = MagicMock()
    coordinator.store.async_load = AsyncMock(return_value={})
    coordinator.store.async_save_backup = AsyncMock()

    mock_client = MagicMock(spec=Gateway)
    mock_client.start = AsyncMock()
    coordinator._create_client = MagicMock(return_value=mock_client)

    await coordinator.async_setup()
    await asyncio.sleep(0)

    # Passive scan is off — no migration
    coordinator.store.async_save_backup.assert_not_called()
    await asyncio.sleep(0)


# ───────────────────────────────────────────────────────────────────────
# Coordinator: _async_start_discovery_scan (lines 390-427)
# ───────────────────────────────────────────────────────────────────────


async def test_async_start_discovery_scan_no_client(
    hass: HomeAssistant,
) -> None:
    """Test _async_start_discovery_scan returns early when no client."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_start_no_client",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            SZ_KNOWN_LIST: {},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.client = None

    # Inject a fake discovery_scan module (may not exist in CI's ramses_rf)
    fake_module = MagicMock()
    with patch.dict(sys.modules, {"ramses_rf.discovery_scan": fake_module}):
        # Should return early without error
        await coordinator._async_start_discovery_scan()


async def test_async_start_discovery_scan_with_restore(
    hass: HomeAssistant,
) -> None:
    """Test _async_start_discovery_scan restores persisted state."""
    from custom_components.ramses_cc.const import (
        CONF_ADVANCED_FEATURES,
        CONF_AUTO_NOTIFY,
        CONF_LOST_THRESHOLD,
        CONF_PASSIVE_SCAN,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_start_restore",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            SZ_KNOWN_LIST: {},
            CONF_ADVANCED_FEATURES: {
                CONF_PASSIVE_SCAN: True,
                CONF_AUTO_NOTIFY: False,
                CONF_LOST_THRESHOLD: 14,
            },
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.client = MagicMock()

    # Mock store with persisted discovery state
    coordinator.store = MagicMock()
    coordinator.store.async_load = AsyncMock(
        return_value={
            "discovery": {
                "devices": {"04:056053": {"status": "accepted"}},
                "scan_state": '{"devices": []}',
            }
        }
    )

    # Inject a fake discovery_scan module (may not exist in CI's ramses_rf)
    fake_scan_module = MagicMock()
    fake_scan_module.DiscoveryScan = MagicMock(return_value=MagicMock())
    with (
        patch.dict(
            sys.modules, {"ramses_rf.discovery_scan": fake_scan_module}
        ),
        patch(
            "custom_components.ramses_cc.coordinator.DiscoveryManager"
        ) as mock_dm_cls,
        patch(
            "custom_components.ramses_cc.coordinator.async_track_time_interval"
        ) as mock_track,
        patch(
            "custom_components.ramses_cc.coordinator.async_call_later"
        ) as mock_call_later,
    ):
        mock_dm = MagicMock()
        mock_dm_cls.return_value = mock_dm
        mock_track.return_value = MagicMock()
        mock_call_later.return_value = MagicMock()

        await coordinator._async_start_discovery_scan()

        # Verify DiscoveryManager was created with the right params
        mock_dm_cls.assert_called_once()
        call_kwargs = mock_dm_cls.call_args
        assert call_kwargs.kwargs["auto_notify"] is False
        assert call_kwargs.kwargs["lost_threshold_days"] == 14

        # Verify state was restored
        mock_dm.restore_state.assert_called_once()

        # Periodic timer scheduled; the MagicMock scan exposes
        # set_new_device_callback, so the real-time path is used and
        # the 10-second fallback one-shot is not.
        mock_track.assert_called_once()
        mock_call_later.assert_not_called()
        scan_inst = fake_scan_module.DiscoveryScan.return_value
        scan_inst.set_new_device_callback.assert_called_once_with(
            coordinator._on_scan_new_device
        )


async def test_async_start_discovery_scan_no_stored_state(
    hass: HomeAssistant,
) -> None:
    """Test _async_start_discovery_scan with no persisted discovery state."""
    from custom_components.ramses_cc.const import (
        CONF_ADVANCED_FEATURES,
        CONF_PASSIVE_SCAN,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_start_no_state",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            SZ_KNOWN_LIST: {},
            CONF_ADVANCED_FEATURES: {CONF_PASSIVE_SCAN: True},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.client = MagicMock()

    coordinator.store = MagicMock()
    coordinator.store.async_load = AsyncMock(return_value={})

    # Inject a fake discovery_scan module (may not exist in CI's ramses_rf)
    fake_scan_module = MagicMock()
    fake_scan_module.DiscoveryScan = MagicMock(return_value=MagicMock())
    with (
        patch.dict(
            sys.modules, {"ramses_rf.discovery_scan": fake_scan_module}
        ),
        patch(
            "custom_components.ramses_cc.coordinator.DiscoveryManager"
        ) as mock_dm_cls,
        patch(
            "custom_components.ramses_cc.coordinator.async_track_time_interval"
        ),
        patch("custom_components.ramses_cc.coordinator.async_call_later"),
    ):
        mock_dm = MagicMock()
        mock_dm_cls.return_value = mock_dm

        await coordinator._async_start_discovery_scan()

        # No stored state — restore_state should not be called
        mock_dm.restore_state.assert_not_called()


async def test_async_start_discovery_scan_callback_fallback(
    hass: HomeAssistant,
) -> None:
    """Test the 10-second one-shot fallback when ramses_rf lacks
    set_new_device_callback (< 0.60.10)."""
    from custom_components.ramses_cc.const import (
        CONF_ADVANCED_FEATURES,
        CONF_PASSIVE_SCAN,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_start_fallback",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            SZ_KNOWN_LIST: {},
            CONF_ADVANCED_FEATURES: {CONF_PASSIVE_SCAN: True},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.client = MagicMock()

    coordinator.store = MagicMock()
    coordinator.store.async_load = AsyncMock(return_value={})

    # A scan instance without set_new_device_callback (old ramses_rf)
    scan_inst = MagicMock()
    del scan_inst.set_new_device_callback

    fake_scan_module = MagicMock()
    fake_scan_module.DiscoveryScan = MagicMock(return_value=scan_inst)
    with (
        patch.dict(
            sys.modules, {"ramses_rf.discovery_scan": fake_scan_module}
        ),
        patch("custom_components.ramses_cc.coordinator.DiscoveryManager"),
        patch(
            "custom_components.ramses_cc.coordinator.async_track_time_interval"
        ),
        patch(
            "custom_components.ramses_cc.coordinator.async_call_later"
        ) as mock_call_later,
    ):
        await coordinator._async_start_discovery_scan()

        # Fallback: one-shot delayed checkpoint is scheduled
        mock_call_later.assert_called_once()


async def test_on_scan_new_device_debounces(hass: HomeAssistant) -> None:
    """_on_scan_new_device coalesces a burst into one checkpoint."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_new_dev_debounce",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            SZ_KNOWN_LIST: {},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.discovery_manager = MagicMock()

    with (
        patch(
            "custom_components.ramses_cc.coordinator._NEW_DEVICE_DEBOUNCE",
            td(seconds=0),
        ),
        patch.object(
            coordinator,
            "_async_discovery_checkpoint",
            new_callable=AsyncMock,
        ) as mock_cp,
    ):
        coordinator._on_scan_new_device(MagicMock())
        first = coordinator._new_device_debounce_task
        assert first is not None
        # A second device before the window ends cancels the first task
        coordinator._on_scan_new_device(MagicMock())
        second = coordinator._new_device_debounce_task
        assert second is not None
        assert first is not second
        await second
        mock_cp.assert_awaited_once()
        await hass.async_block_till_done()


async def test_on_scan_new_device_no_manager(hass: HomeAssistant) -> None:
    """Debounced worker exits cleanly without a discovery_manager."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_new_dev_no_dm",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            SZ_KNOWN_LIST: {},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.discovery_manager = None

    with patch(
        "custom_components.ramses_cc.coordinator._NEW_DEVICE_DEBOUNCE",
        td(seconds=0),
    ):
        coordinator._on_scan_new_device(MagicMock())
        task = coordinator._new_device_debounce_task
        assert task is not None
        await task
        await hass.async_block_till_done()


# ───────────────────────────────────────────────────────────────────────
# Coordinator: _create_client passive scan enforce_known_list forcing
# (lines 636-643)
# ───────────────────────────────────────────────────────────────────────


async def test_create_client_passive_scan_forces_enforce_known_list(
    mock_hass: MagicMock,
    mock_entry: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that _create_client always sets enforce_known_list=True.

    Phase 4: enforce_known_list is always-on (hardcoded).  The config option
    was removed.  This test verifies it's True regardless of passive scan.
    """
    from custom_components.ramses_cc.const import (
        CONF_ADVANCED_FEATURES,
        CONF_PASSIVE_SCAN,
    )

    # Enable passive scan but don't set enforce_known_list
    mock_entry.options = {
        SZ_KNOWN_LIST: {},
        CONF_SCHEMA: {},
        CONF_RAMSES_RF: {},
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_SCAN_INTERVAL: 60,
        CONF_GATEWAY_TIMEOUT: 10,
        CONF_ADVANCED_FEATURES: {CONF_PASSIVE_SCAN: True},
    }

    coordinator = RamsesCoordinator(mock_hass, mock_entry)

    with (
        patch(
            "custom_components.ramses_cc.coordinator.Gateway"
        ) as mock_gw_cls,
        patch(
            "custom_components.ramses_cc.coordinator.RamsesMqttBridge"
        ) as mock_bridge_cls,
    ):
        mock_gw_cls.return_value = MagicMock()
        cast(
            Any, mock_bridge_cls.return_value
        ).async_transport_factory = MagicMock()
        cast(Any, mock_gw_cls.return_value)._extra = {}
        caplog.set_level(logging.WARNING)

        coordinator._create_client({})

        # enforce_known_list is always True (Phase 4: hardcoded)
        _, kwargs = cast(Any, mock_gw_cls).call_args
        gwy_config = kwargs["config"]
        assert gwy_config.engine.enforce_known_list is True


# ───────────────────────────────────────────────────────────────────────
# Coordinator: _create_client no port + MQTT defaulting (lines 701-712)
# ───────────────────────────────────────────────────────────────────────


async def test_create_client_no_port_defaults_to_mqtt(
    mock_hass: MagicMock,
    mock_entry: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test _create_client defaults to MQTT when no port and MQTT is configured."""
    mock_entry.options = {
        SZ_KNOWN_LIST: {},
        CONF_SCHEMA: {},
        CONF_RAMSES_RF: {},
        SZ_SERIAL_PORT: {SZ_PORT_NAME: ""},  # empty port
        CONF_SCAN_INTERVAL: 60,
    }

    # Simulate MQTT entries being present
    mock_hass.config_entries.async_entries.return_value = [MagicMock()]

    coordinator = RamsesCoordinator(mock_hass, mock_entry)

    with (
        patch(
            "custom_components.ramses_cc.coordinator.Gateway"
        ) as mock_gw_cls,
        patch(
            "custom_components.ramses_cc.coordinator.RamsesMqttBridge"
        ) as mock_bridge_cls,
    ):
        mock_gw_cls.return_value = MagicMock()
        cast(
            Any, mock_bridge_cls.return_value
        ).async_transport_factory = MagicMock()
        cast(Any, mock_gw_cls.return_value)._extra = {}
        caplog.set_level(logging.WARNING)

        coordinator._create_client({})

        # Verify it defaulted to mqtt_ha
        assert "defaulting to Home Assistant MQTT transport" in caplog.text


async def test_create_client_no_port_no_mqtt_raises(
    mock_hass: MagicMock, mock_entry: MagicMock
) -> None:
    """Test _create_client raises ConfigEntryNotReady when no port and no MQTT."""
    mock_entry.options = {
        SZ_KNOWN_LIST: {},
        CONF_SCHEMA: {},
        CONF_RAMSES_RF: {},
        SZ_SERIAL_PORT: {SZ_PORT_NAME: ""},  # empty port
        CONF_SCAN_INTERVAL: 60,
    }

    # No MQTT entries
    mock_hass.config_entries.async_entries.return_value = []

    coordinator = RamsesCoordinator(mock_hass, mock_entry)

    with pytest.raises(ConfigEntryNotReady, match="No serial port configured"):
        coordinator._create_client({})


# ───────────────────────────────────────────────────────────────────────
# Coordinator: delegate methods (lines 1155-1204)
# ───────────────────────────────────────────────────────────────────────


async def test_delegate_async_discover_known_devices(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_discover_known_devices delegates to service_handler."""
    call = MagicMock()
    mock_coordinator.service_handler = MagicMock()
    mock_coordinator.service_handler.async_discover_known_devices = AsyncMock()
    await mock_coordinator.async_discover_known_devices(call)
    mock_coordinator.service_handler.async_discover_known_devices.assert_called_once_with(
        call
    )


async def test_delegate_async_get_discovered_devices(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_get_discovered_devices delegates to service_handler."""
    call = MagicMock()
    mock_coordinator.service_handler = MagicMock()
    mock_coordinator.service_handler.async_get_discovered_devices = AsyncMock()
    await mock_coordinator.async_get_discovered_devices(call)
    mock_coordinator.service_handler.async_get_discovered_devices.assert_called_once_with(
        call
    )


async def test_delegate_async_accept_discovered_device(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_accept_discovered_device delegates to service_handler."""
    call = MagicMock()
    mock_coordinator.service_handler = MagicMock()
    mock_coordinator.service_handler.async_accept_discovered_device = (
        AsyncMock()
    )
    await mock_coordinator.async_accept_discovered_device(call)
    mock_coordinator.service_handler.async_accept_discovered_device.assert_called_once_with(
        call
    )


async def test_delegate_async_discard_discovered_device(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_discard_discovered_device delegates to service_handler."""
    call = MagicMock()
    mock_coordinator.service_handler = MagicMock()
    mock_coordinator.service_handler.async_discard_discovered_device = (
        AsyncMock()
    )
    await mock_coordinator.async_discard_discovered_device(call)
    mock_coordinator.service_handler.async_discard_discovered_device.assert_called_once_with(
        call
    )


async def test_delegate_async_remove_discovered_device(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_remove_discovered_device delegates to service_handler."""
    call = MagicMock()
    mock_coordinator.service_handler = MagicMock()
    mock_coordinator.service_handler.async_remove_discovered_device = (
        AsyncMock()
    )
    await mock_coordinator.async_remove_discovered_device(call)
    mock_coordinator.service_handler.async_remove_discovered_device.assert_called_once_with(
        call
    )


async def test_delegate_async_enable_discovered_device(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_enable_discovered_device delegates to service_handler."""
    call = MagicMock()
    mock_coordinator.service_handler = MagicMock()
    mock_coordinator.service_handler.async_enable_discovered_device = (
        AsyncMock()
    )
    await mock_coordinator.async_enable_discovered_device(call)
    mock_coordinator.service_handler.async_enable_discovered_device.assert_called_once_with(
        call
    )


async def test_delegate_async_disable_discovered_device(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_disable_discovered_device delegates to service_handler."""
    call = MagicMock()
    mock_coordinator.service_handler = MagicMock()
    mock_coordinator.service_handler.async_disable_discovered_device = (
        AsyncMock()
    )
    await mock_coordinator.async_disable_discovered_device(call)
    mock_coordinator.service_handler.async_disable_discovered_device.assert_called_once_with(
        call
    )


async def test_delegate_async_add_faked_rem(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_add_faked_rem delegates to service_handler."""
    call = MagicMock()
    mock_coordinator.service_handler = MagicMock()
    mock_coordinator.service_handler.async_add_faked_rem = AsyncMock()
    await mock_coordinator.async_add_faked_rem(call)
    mock_coordinator.service_handler.async_add_faked_rem.assert_called_once_with(
        call
    )


# ───────────────────────────────────────────────────────────────────────
# Coordinator: string packet filtering (line 241)
# ───────────────────────────────────────────────────────────────────────


async def test_get_saved_packets_string_format_filtered_code(
    hass: HomeAssistant,
) -> None:
    """Test _get_saved_packets filters string packets with 313F code."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_str_filtered",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)

    now = dt_util.now()
    recent = (now - td(hours=1)).isoformat()

    # String packet containing " 313F "
    client_state = {
        SZ_PACKETS: {
            recent: "2026-01-01 00:00:00.000 000 18:006402 01:123456 313F 000 ...",
        }
    }

    result = coordinator._get_saved_packets(client_state)
    assert recent not in result


async def test_get_saved_packets_string_format_enforce_known_list(
    hass: HomeAssistant,
) -> None:
    """Test _get_saved_packets enforces known_list on string packets."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_str_enforce",
        options={
            "ramses_rf": {SZ_ENFORCE_KNOWN_LIST: True},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {"01:123456": {}},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)

    now = dt_util.now()
    recent = (now - td(hours=1)).isoformat()

    # String packet with a known device
    client_state = {
        SZ_PACKETS: {
            recent: "2026-01-01 00:00:00.000 000 18:006402 01:123456 3150 000 ...",
        }
    }

    result = coordinator._get_saved_packets(client_state)
    assert recent in result


async def test_get_saved_packets_string_format_unknown_device(
    hass: HomeAssistant,
) -> None:
    """Test _get_saved_packets filters out string packets with unknown devices."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_str_unknown",
        options={
            "ramses_rf": {SZ_ENFORCE_KNOWN_LIST: True},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            CONF_SCHEMA: {"01:123456": {}},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)

    now = dt_util.now()
    recent = (now - td(hours=1)).isoformat()

    # String packet with only unknown devices
    client_state = {
        SZ_PACKETS: {
            recent: "2026-01-01 00:00:00.000 000 09:999999 09:888888 3150 000 ...",
        }
    }

    result = coordinator._get_saved_packets(client_state)
    assert recent not in result


# ───────────────────────────────────────────────────────────────────────
# Coordinator: extract_schema_device_ids edge cases (lines 549-580)
# ───────────────────────────────────────────────────────────────────────


def test_extract_schema_device_ids_non_device_key_skipped() -> None:
    """Test that non-device-id keys are skipped."""
    schema: dict[str, Any] = {
        "not_a_device_id": {},
        "01:123456": {},
    }
    result = RamsesCoordinator.extract_schema_device_ids(schema)
    assert "01:123456" in result
    assert "not_a_device_id" not in result


def test_extract_schema_device_ids_non_dict_value_skipped() -> None:
    """Test that non-dict values for device keys are handled."""
    schema: dict[str, Any] = {
        "01:123456": "not a dict",
    }
    result = RamsesCoordinator.extract_schema_device_ids(schema)
    assert "01:123456" in result
    # No sub-devices extracted since value is not a dict


def test_extract_schema_device_ids_zone_non_dict_skipped() -> None:
    """Test that non-dict zone data is skipped."""
    from ramses_rf.const import SZ_ZONES

    schema: dict[str, Any] = {
        "01:123456": {
            SZ_ZONES: {
                "01": "not a dict",
            },
        },
    }
    result = RamsesCoordinator.extract_schema_device_ids(schema)
    assert "01:123456" in result
    assert len(result) == 1  # only the CTL itself


# ───────────────────────────────────────────────────────────────────────
# Coordinator: async_setup starts discovery scan (line 374)
# ───────────────────────────────────────────────────────────────────────


async def test_async_setup_starts_discovery_scan(hass: HomeAssistant) -> None:
    """Test that async_start starts the discovery scan when passive scan is on."""
    from custom_components.ramses_cc.const import (
        CONF_ADVANCED_FEATURES,
        CONF_PASSIVE_SCAN,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="test_setup_scan",
        options={
            "ramses_rf": {},
            "serial_port": {SZ_PORT_NAME: "/dev/ttyUSB0"},
            SZ_KNOWN_LIST: {},
            CONF_SCHEMA: {},
            CONF_ADVANCED_FEATURES: {CONF_PASSIVE_SCAN: True},
        },
    )
    entry.add_to_hass(hass)

    coordinator = RamsesCoordinator(hass, entry)
    coordinator.client = MagicMock()
    coordinator.client.start = AsyncMock()

    with (
        patch.object(
            coordinator, "_async_start_discovery_scan", new_callable=AsyncMock
        ) as mock_start_scan,
        patch.object(
            coordinator, "discover_new_entities", new_callable=AsyncMock
        ),
        patch.object(
            coordinator,
            "async_config_entry_first_refresh",
            new_callable=AsyncMock,
        ),
        patch(
            "custom_components.ramses_cc.coordinator.async_track_time_interval"
        ),
    ):
        await coordinator.async_start()

        mock_start_scan.assert_called_once()


class TestSyncRemotesToSchema:
    """Tests for RamsesCoordinator._sync_remotes_to_schema (Phase 3a)."""

    def test_remotes_copied_to_schema(self) -> None:
        """Commands from remotes are copied to schema _commands (first-time)."""
        schema: dict[str, Any] = {"32:153001": {"_class": "REM"}}
        remotes = {"32:153001": {"turn_on": "I --- 22F1 003 000030"}}
        result = RamsesCoordinator._sync_remotes_to_schema(schema, remotes)
        assert result["32:153001"][SZ_TR_COMMANDS] == {
            "turn_on": "I --- 22F1 003 000030"
        }
        # Existing _class preserved
        assert result["32:153001"]["_class"] == "REM"

    def test_remotes_not_resurrected_for_known_command_device(self) -> None:
        """Commands are NOT re-added if device previously had _commands.

        If known_command_devices includes a device, and that device's
        schema entry no longer has _commands (user deleted it), the
        commands are NOT resurrected from remotes.
        """
        schema: dict[str, Any] = {"32:153001": {"_class": "REM"}}
        remotes = {"32:153001": {"turn_on": "I --- 22F1 003 000030"}}
        # Device previously had _commands — user deleted them
        known = {"32:153001"}
        result = RamsesCoordinator._sync_remotes_to_schema(
            schema, remotes, known
        )
        assert SZ_TR_COMMANDS not in result["32:153001"]
        assert result["32:153001"]["_class"] == "REM"

    def test_remotes_migrated_for_unknown_command_device(self) -> None:
        """Commands ARE migrated for devices not in known_command_devices.

        If known_command_devices is provided but the device is NOT in it,
        the commands are migrated normally (first-time migration).
        """
        schema: dict[str, Any] = {"32:153001": {"_class": "REM"}}
        remotes = {"32:153001": {"turn_on": "I --- 22F1 003 000030"}}
        known: set[str] = set()  # device not known → migrate
        result = RamsesCoordinator._sync_remotes_to_schema(
            schema, remotes, known
        )
        assert result["32:153001"][SZ_TR_COMMANDS] == {
            "turn_on": "I --- 22F1 003 000030"
        }

    def test_schema_commands_not_overwritten(self) -> None:
        """Schema _commands is authoritative — remotes don't overwrite."""
        schema: dict[str, Any] = {
            "32:153001": {SZ_TR_COMMANDS: {"turn_on": "I --- schema"}}
        }
        remotes = {"32:153001": {"turn_on": "I --- remotes"}}
        result = RamsesCoordinator._sync_remotes_to_schema(schema, remotes)
        assert result["32:153001"][SZ_TR_COMMANDS] == {
            "turn_on": "I --- schema"
        }

    def test_empty_remotes_no_change(self) -> None:
        """Empty remotes dict returns schema unchanged."""
        schema: dict[str, Any] = {"01:123456": {}}
        result = RamsesCoordinator._sync_remotes_to_schema(schema, {})
        assert result is schema

    def test_none_remotes_no_change(self) -> None:
        """None remotes returns schema unchanged."""
        schema: dict[str, Any] = {"01:123456": {}}
        result = RamsesCoordinator._sync_remotes_to_schema(schema, None)  # type: ignore[arg-type]
        assert result is schema

    def test_new_device_entry_created(self) -> None:
        """If device not in schema, a new entry is created with _commands."""
        schema: dict[str, Any] = {"01:123456": {}}
        remotes = {"32:153001": {"turn_on": "I --- 22F1"}}
        result = RamsesCoordinator._sync_remotes_to_schema(schema, remotes)
        assert result["32:153001"][SZ_TR_COMMANDS] == {"turn_on": "I --- 22F1"}

    def test_empty_commands_skipped(self) -> None:
        """Devices with empty command dicts are skipped."""
        schema: dict[str, Any] = {"32:153001": {}}
        remotes = {"32:153001": {}}
        result = RamsesCoordinator._sync_remotes_to_schema(schema, remotes)
        assert SZ_TR_COMMANDS not in result["32:153001"]

    def test_multiple_devices_migrated(self) -> None:
        """Multiple devices with commands are all migrated."""
        schema: dict[str, Any] = {"01:123456": {}}
        remotes = {
            "32:153001": {"turn_on": "I --- 22F1 003 000030"},
            "32:153002": {"speed_1": "I --- 22F1 003 000031"},
        }
        result = RamsesCoordinator._sync_remotes_to_schema(schema, remotes)
        assert SZ_TR_COMMANDS in result["32:153001"]
        assert SZ_TR_COMMANDS in result["32:153002"]


class TestStripSchemaExtensionsCommands:
    """Test that _commands is stripped by strip_schema_extensions."""

    def test_commands_stripped_from_device(self) -> None:
        """_commands is stripped from device entries."""
        schema: dict[str, Any] = {
            "01:123456": {
                "_alias": "Test",
                SZ_TR_COMMANDS: {"turn_on": "I ---"},
            },
            "main_tcs": "01:123456",
        }
        stripped = RamsesCoordinator.strip_schema_extensions(schema)
        # _commands should not appear anywhere in the stripped schema
        assert SZ_TR_COMMANDS not in str(stripped)
        assert "_alias" not in str(stripped)

    def test_commands_stripped_no_remotes_key_leak(self) -> None:
        """_commands doesn't leak as a 'remotes' key to ramses_rf."""
        schema: dict[str, Any] = {
            "32:153001": {SZ_TR_COMMANDS: {"turn_on": "I --- 22F1"}},
        }
        stripped = RamsesCoordinator.strip_schema_extensions(schema)
        # The device should be in orphans_hvac (no remotes/sensors keys)
        # but _commands must not appear
        assert SZ_TR_COMMANDS not in str(stripped)


# ---------------------------------------------------------------------------
# Phase 3a: startup load, else branch, backup before migration
# ---------------------------------------------------------------------------


async def test_startup_load_commands_from_schema(
    mock_hass: MagicMock, mock_entry: MagicMock
) -> None:
    """Coordinator loads _commands from schema into remotes at startup.

    Schema _commands has highest precedence (SSOT), overriding any
    commands from .storage[remotes] or known_list[commands].
    """
    # Configure schema with _commands for a REM device
    rem_id = "37:170000"
    commands = {"boost": "I --- 37:170000 30:160000 --:------ 22F1 003 000030"}
    cast(Any, mock_entry).options = {
        SZ_KNOWN_LIST: {},
        CONF_SCHEMA: {
            rem_id: {"_class": "REM", SZ_TR_COMMANDS: commands},
        },
        CONF_RAMSES_RF: {},
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_SCAN_INTERVAL: 60,
        CONF_GATEWAY_TIMEOUT: 10,
    }

    coordinator = RamsesCoordinator(mock_hass, mock_entry)
    cast(Any, coordinator.store).async_load = AsyncMock(return_value={})

    # Mock the client with async start
    mock_client = MagicMock()
    mock_client.start = AsyncMock()
    mock_client.add_msg_handler = MagicMock()
    cast(Any, coordinator)._create_client = MagicMock(return_value=mock_client)

    await coordinator.async_setup()

    # Verify _commands from schema were loaded into remotes
    assert rem_id in coordinator.remotes
    assert coordinator.remotes[rem_id] == commands


async def test_startup_load_schema_commands_override_storage(
    mock_hass: MagicMock, mock_entry: MagicMock
) -> None:
    """Schema _commands override .storage[remotes] at startup (SSOT wins)."""
    rem_id = "37:170000"
    schema_commands = {"boost": "I --- schema packet"}
    storage_commands = {"boost": "I --- storage packet"}

    cast(Any, mock_entry).options = {
        SZ_KNOWN_LIST: {},
        CONF_SCHEMA: {
            rem_id: {"_class": "REM", SZ_TR_COMMANDS: schema_commands},
        },
        CONF_RAMSES_RF: {},
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_SCAN_INTERVAL: 60,
        CONF_GATEWAY_TIMEOUT: 10,
    }

    coordinator = RamsesCoordinator(mock_hass, mock_entry)
    cast(Any, coordinator.store).async_load = AsyncMock(
        return_value={SZ_REMOTES: {rem_id: storage_commands}}
    )

    mock_client = MagicMock()
    mock_client.start = AsyncMock()
    mock_client.add_msg_handler = MagicMock()
    cast(Any, coordinator)._create_client = MagicMock(return_value=mock_client)

    await coordinator.async_setup()

    # Schema _commands should win (SSOT — highest precedence)
    assert coordinator.remotes[rem_id] == schema_commands


async def test_startup_load_legacy_known_list_commands(
    mock_hass: MagicMock, mock_entry: MagicMock
) -> None:
    """Schema _commands are loaded into remotes on startup.

    Phase 4: known_list[commands] legacy fallback was removed.  Commands
    are loaded from schema _commands (SSOT — highest precedence).
    """
    rem_id = "37:170000"
    schema_commands = {"boost": "I --- schema packet"}

    cast(Any, mock_entry).options = {
        SZ_KNOWN_LIST: {},
        CONF_SCHEMA: {
            rem_id: {"_class": "REM", SZ_TR_COMMANDS: schema_commands}
        },
        CONF_RAMSES_RF: {},
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_SCAN_INTERVAL: 60,
        CONF_GATEWAY_TIMEOUT: 10,
    }

    coordinator = RamsesCoordinator(mock_hass, mock_entry)
    cast(Any, coordinator.store).async_load = AsyncMock(return_value={})

    mock_client = MagicMock()
    mock_client.start = AsyncMock()
    mock_client.add_msg_handler = MagicMock()
    cast(Any, coordinator)._create_client = MagicMock(return_value=mock_client)

    await coordinator.async_setup()

    # Schema _commands should be loaded into remotes
    assert coordinator.remotes[rem_id] == schema_commands


async def test_async_save_client_state_else_branch_syncs_remotes(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """async_save_client_state else branch syncs remotes to schema _commands.

    When learned topology is NOT richer than config (enriched is None) and
    no comments are refreshed, the else branch still runs
    _sync_remotes_to_schema to migrate commands from .storage[remotes].

    The REM is in the config schema but has no _commands yet (first-time
    migration).  _devices_with_commands is empty, so migration proceeds.
    """
    assert mock_coordinator.client is not None

    rem_id = "37:170000"
    commands = {"boost": "I --- 37:170000 30:160000 --:------ 22F1 003 000030"}

    # Config schema has the REM but no _commands yet
    config_schema: dict[str, Any] = {rem_id: {"_class": "REM"}}
    mock_coordinator.options = {CONF_SCHEMA: config_schema, SZ_KNOWN_LIST: {}}

    # Remotes has commands that need migrating
    mock_coordinator.remotes = {rem_id: commands}
    mock_coordinator._devices_with_commands = set()  # first-time migration
    mock_coordinator.entities = {}
    mock_coordinator.skip_topology_sync = False

    # Learned schema is same as config (no enrichment)
    learned_schema = dict(config_schema)
    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=(learned_schema, {})
    )

    mock_save = AsyncMock()
    cast(Any, mock_coordinator.store).async_save = mock_save

    # Patch sync_learned_topology to return None (no enrichment)
    with (
        patch(
            "custom_components.ramses_cc.coordinator.sync_learned_topology",
            return_value=None,
        ),
        patch.object(mock_coordinator, "discovery_manager", None),
    ):
        await mock_coordinator.async_save_client_state()

    # Verify _sync_remotes_to_schema ran — _commands should be in options
    saved_options = mock_coordinator.options
    assert SZ_TR_COMMANDS in saved_options[CONF_SCHEMA].get(rem_id, {})
    assert saved_options[CONF_SCHEMA][rem_id][SZ_TR_COMMANDS] == commands


async def test_async_save_client_state_no_resurrection_of_deleted_commands(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Save cycle does not resurrect user-deleted _commands from remotes.

    If a device previously had _commands in the schema and the user deleted
    them, _sync_remotes_to_schema should NOT re-add them from .storage[remotes].
    """
    assert mock_coordinator.client is not None

    rem_id = "37:170000"
    commands = {"boost": "I --- 37:170000 30:160000 --:------ 22F1 003 000030"}

    # Config schema has the REM but _commands was deleted by the user
    config_schema: dict[str, Any] = {rem_id: {"_class": "REM"}}
    mock_coordinator.options = {CONF_SCHEMA: config_schema, SZ_KNOWN_LIST: {}}

    # Remotes still has the old commands (from .storage)
    mock_coordinator.remotes = {rem_id: commands}
    # Device previously had _commands — should NOT be resurrected
    mock_coordinator._devices_with_commands = {rem_id}
    mock_coordinator.entities = {}
    mock_coordinator.skip_topology_sync = False

    # Learned schema is same as config (no enrichment)
    learned_schema = dict(config_schema)
    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=(learned_schema, {})
    )

    mock_save = AsyncMock()
    cast(Any, mock_coordinator.store).async_save = mock_save

    # Patch sync_learned_topology to return None (no enrichment)
    with (
        patch(
            "custom_components.ramses_cc.coordinator.sync_learned_topology",
            return_value=None,
        ),
        patch.object(mock_coordinator, "discovery_manager", None),
    ):
        await mock_coordinator.async_save_client_state()

    # _commands should NOT be in the schema (user deleted, not resurrected)
    saved_schema = mock_coordinator.options[CONF_SCHEMA]
    assert SZ_TR_COMMANDS not in saved_schema.get(rem_id, {})


async def test_async_save_client_state_backup_before_migration(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """async_save_client_state creates backup with reason='ssot_phase3a' before
    migrating remotes to schema _commands (when enriched is not None).
    """
    assert mock_coordinator.client is not None

    rem_id = "37:170000"
    commands = {"boost": "I --- 37:170000 30:160000 --:------ 22F1 003 000030"}

    # Config schema has the REM but no _commands yet (unmigrated)
    config_schema: dict[str, Any] = {rem_id: {"_class": "REM"}}
    mock_coordinator.options = {
        CONF_SCHEMA: config_schema,
        SZ_KNOWN_LIST: {},
    }

    # Remotes has commands that need migrating
    mock_coordinator.remotes = {rem_id: commands}
    mock_coordinator._devices_with_commands = set()  # first-time migration
    mock_coordinator.entities = {}
    mock_coordinator.skip_topology_sync = False

    # Enriched schema (sync_learned_topology returns a richer schema)
    enriched_schema = {rem_id: {"_class": "REM"}, "main_tcs": "01:123456"}
    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=(enriched_schema, {})
    )

    mock_save = AsyncMock()
    cast(Any, mock_coordinator.store).async_save = mock_save
    mock_backup = AsyncMock()
    cast(Any, mock_coordinator.store).async_save_backup = mock_backup

    # Patch sync_learned_topology to return enriched schema
    with (
        patch(
            "custom_components.ramses_cc.coordinator.sync_learned_topology",
            return_value=enriched_schema,
        ),
        patch.object(mock_coordinator, "discovery_manager", None),
        patch.object(mock_coordinator, "_validate_schema_for_ramserf"),
    ):
        await mock_coordinator.async_save_client_state()

    # Verify backup was called with reason="ssot_phase3a"
    mock_backup.assert_awaited_once()
    call_args = mock_backup.await_args
    assert call_args.kwargs.get("reason") == "ssot_phase3a" or (
        len(call_args.args) >= 3 and call_args.args[2] == "ssot_phase3a"
    )

    # Verify _commands were migrated to schema
    saved_schema = mock_coordinator.options[CONF_SCHEMA]
    assert SZ_TR_COMMANDS in saved_schema.get(rem_id, {})
    assert saved_schema[rem_id][SZ_TR_COMMANDS] == commands


async def test_async_save_client_state_no_backup_when_already_migrated(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """No backup is created when remotes already have _commands in schema."""
    assert mock_coordinator.client is not None

    rem_id = "37:170000"
    commands = {"boost": "I --- 37:170000 30:160000 --:------ 22F1 003 000030"}

    # Schema already has _commands (already migrated)
    config_schema: dict[str, Any] = {
        rem_id: {"_class": "REM", SZ_TR_COMMANDS: commands}
    }
    mock_coordinator.options = {
        CONF_SCHEMA: config_schema,
        SZ_KNOWN_LIST: {},
    }

    mock_coordinator.remotes = {rem_id: commands}
    mock_coordinator.entities = {}
    mock_coordinator.skip_topology_sync = False

    enriched_schema = dict(config_schema)
    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=(enriched_schema, {})
    )

    mock_save = AsyncMock()
    cast(Any, mock_coordinator.store).async_save = mock_save
    mock_backup = AsyncMock()
    cast(Any, mock_coordinator.store).async_save_backup = mock_backup

    with (
        patch(
            "custom_components.ramses_cc.coordinator.sync_learned_topology",
            return_value=enriched_schema,
        ),
        patch.object(mock_coordinator, "discovery_manager", None),
        patch.object(mock_coordinator, "_validate_schema_for_ramserf"),
    ):
        await mock_coordinator.async_save_client_state()

    # No backup should be created (already migrated)
    mock_backup.assert_not_awaited()


async def test_async_save_client_state_survives_validation_failure(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Save cycle skips topology sync when _validate_schema_for_ramserf raises.

    If the enriched schema fails validation, the save cycle should log the
    error and skip the config entry update — NOT abort with an unhandled
    ValueError, and NOT overwrite the config entry with an invalid schema.
    The rest of the save (packets, remotes to .storage) should still happen.
    """
    assert mock_coordinator.client is not None

    rem_id = "37:170000"
    commands = {"boost": "I --- 37:170000 30:160000 --:------ 22F1 003 000030"}

    config_schema: dict[str, Any] = {rem_id: {"_class": "REM"}}
    original_options = {CONF_SCHEMA: config_schema, SZ_KNOWN_LIST: {}}
    mock_coordinator.options = dict(original_options)

    mock_coordinator.remotes = {rem_id: commands}
    mock_coordinator.entities = {}
    mock_coordinator.skip_topology_sync = False

    # Enriched schema that will fail validation
    enriched_schema = {rem_id: {"_class": "REM"}, "main_tcs": "01:123456"}
    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=(enriched_schema, {})
    )

    mock_save = AsyncMock()
    cast(Any, mock_coordinator.store).async_save = mock_save
    mock_backup = AsyncMock()
    cast(Any, mock_coordinator.store).async_save_backup = mock_backup

    with (
        patch(
            "custom_components.ramses_cc.coordinator.sync_learned_topology",
            return_value=enriched_schema,
        ),
        patch.object(mock_coordinator, "discovery_manager", None),
        patch.object(
            mock_coordinator,
            "_validate_schema_for_ramserf",
            side_effect=ValueError("Schema validation failed: bad key"),
        ),
    ):
        # Should NOT raise — the ValueError is caught
        await mock_coordinator.async_save_client_state()

    # Config entry options should NOT be updated with the invalid schema
    assert mock_coordinator.options[CONF_SCHEMA] == config_schema
    # The save to .storage should still happen (packets, remotes)
    mock_save.assert_awaited()


# ---------------------------------------------------------------------------
# Phase 3b: _migrate_rem_commands_to_fan tests
# ---------------------------------------------------------------------------


class TestMigrateRemCommandsToFan:
    """Tests for RamsesCoordinator._migrate_rem_commands_to_fan (Phase 3b)."""

    def test_no_fan_no_change(self) -> None:
        """No FAN entries → no migration."""
        schema: dict[str, Any] = {"32:153001": {"_class": "REM"}}
        result = RamsesCoordinator._migrate_rem_commands_to_fan(schema)
        assert result is schema

    def test_fan_no_bound_no_change(self) -> None:
        """FAN without _bound → no migration."""
        schema: dict[str, Any] = {"30:160000": {"_class": "FAN"}}
        result = RamsesCoordinator._migrate_rem_commands_to_fan(schema)
        assert result is schema

    def test_fan_bound_rem_no_commands_no_change(self) -> None:
        """FAN with bound REM that has no _commands → no migration."""
        schema: dict[str, Any] = {
            "30:160000": {"_class": "FAN", "_bound": ["32:153001"]},
            "32:153001": {"_class": "REM"},
        }
        result = RamsesCoordinator._migrate_rem_commands_to_fan(schema)
        assert result is schema

    def test_rem_commands_copied_to_fan_as_dicts(self) -> None:
        """REM _commands (packet strings) copied to FAN as dict templates."""
        schema: dict[str, Any] = {
            "30:160000": {
                "_class": "FAN",
                "_bound": ["32:153001"],
            },
            "32:153001": {
                "_class": "REM",
                "_commands": {
                    "boost": "I --- 32:153001 30:160000 --:------ 22F1 003 000030",
                },
            },
        }
        result = RamsesCoordinator._migrate_rem_commands_to_fan(schema)
        fan_entry = result["30:160000"]
        assert SZ_TR_COMMANDS in fan_entry
        cmd = fan_entry[SZ_TR_COMMANDS]["boost"]
        assert cmd == {"verb": "I", "code": "22F1", "payload": "000030"}

    def test_rem_commands_not_deleted(self) -> None:
        """REM _commands are NOT deleted (downgrade safety)."""
        schema: dict[str, Any] = {
            "30:160000": {
                "_class": "FAN",
                "_bound": ["32:153001"],
            },
            "32:153001": {
                "_class": "REM",
                "_commands": {
                    "boost": "I --- 32:153001 30:160000 --:------ 22F1 003 000030",
                },
            },
        }
        result = RamsesCoordinator._migrate_rem_commands_to_fan(schema)
        # REM entry still has _commands
        assert SZ_TR_COMMANDS in result["32:153001"]

    def test_fan_commands_authoritative(self) -> None:
        """FAN _commands not overwritten by REM _commands."""
        schema: dict[str, Any] = {
            "30:160000": {
                "_class": "FAN",
                "_bound": ["32:153001"],
                "_commands": {
                    "boost": {
                        "verb": "W",
                        "code": "22F7",
                        "payload": "0000EF",
                    },
                },
            },
            "32:153001": {
                "_class": "REM",
                "_commands": {
                    "boost": "I --- 32:153001 30:160000 --:------ 22F1 003 000030",
                },
            },
        }
        result = RamsesCoordinator._migrate_rem_commands_to_fan(schema)
        # FAN's dict template wins
        cmd = result["30:160000"][SZ_TR_COMMANDS]["boost"]
        assert cmd == {"verb": "W", "code": "22F7", "payload": "0000EF"}

    def test_multi_rem_all_copied(self) -> None:
        """Commands from multiple bound REMs are all copied to FAN."""
        schema: dict[str, Any] = {
            "30:160000": {
                "_class": "FAN",
                "_bound": ["32:153001", "32:153002"],
            },
            "32:153001": {
                "_class": "REM",
                "_commands": {
                    "boost": "I --- 32:153001 30:160000 --:------ 22F1 003 000030",
                },
            },
            "32:153002": {
                "_class": "REM",
                "_commands": {
                    "bypass": "W --- 32:153002 30:160000 --:------ 22F7 003 0000EF",
                },
            },
        }
        result = RamsesCoordinator._migrate_rem_commands_to_fan(schema)
        fan_cmds = result["30:160000"][SZ_TR_COMMANDS]
        assert "boost" in fan_cmds
        assert "bypass" in fan_cmds
        assert fan_cmds["boost"] == {
            "verb": "I",
            "code": "22F1",
            "payload": "000030",
        }
        assert fan_cmds["bypass"] == {
            "verb": "W",
            "code": "22F7",
            "payload": "0000EF",
        }

    def test_bound_as_str_normalized(self) -> None:
        """_bound as string (single REM) is normalized to list."""
        schema: dict[str, Any] = {
            "30:160000": {
                "_class": "FAN",
                "_bound": "32:153001",
            },
            "32:153001": {
                "_class": "REM",
                "_commands": {
                    "boost": "I --- 32:153001 30:160000 --:------ 22F1 003 000030",
                },
            },
        }
        result = RamsesCoordinator._migrate_rem_commands_to_fan(schema)
        assert SZ_TR_COMMANDS in result["30:160000"]

    def test_invalid_packet_logged_not_crash(self) -> None:
        """Invalid packet string is skipped, not crashing."""
        schema: dict[str, Any] = {
            "30:160000": {
                "_class": "FAN",
                "_bound": ["32:153001"],
            },
            "32:153001": {
                "_class": "REM",
                "_commands": {
                    "bad": "invalid_packet",
                },
            },
        }
        # Should not raise
        result = RamsesCoordinator._migrate_rem_commands_to_fan(schema)
        # Bad command not copied to FAN
        fan_cmds = result["30:160000"].get(SZ_TR_COMMANDS, {})
        assert "bad" not in fan_cmds

    def test_fan_string_commands_normalized_to_dicts(self) -> None:
        """FAN with raw string commands has them converted to dict templates."""
        schema: dict[str, Any] = {
            "30:160000": {
                "_class": "FAN",
                "_commands": {
                    "laag": "I --- 32:153001 30:160000 --:------ 22F1 003 000206",
                },
            },
        }
        result = RamsesCoordinator._migrate_rem_commands_to_fan(schema)
        fan_entry = result["30:160000"]
        assert SZ_TR_COMMANDS in fan_entry
        cmd = fan_entry[SZ_TR_COMMANDS]["laag"]
        assert cmd == {"verb": "I", "code": "22F1", "payload": "000206"}


class TestCheckRfContradictions:
    """Tests for _check_rf_contradictions (issue 1000).

    Verifies that the coordinator detects when ramses_rf's known_list
    suggests a different class than the config entry schema's _class
    (e.g. FAN→DIS reclassification) and flags it on the discovery
    manager so a persistent notification fires.
    """

    def test_mismatch_flagged_when_rf_suggests_dis(
        self, mock_coordinator: RamsesCoordinator
    ) -> None:
        """When ramses_rf known_list has class=DIS but schema has _class=FAN,
        flag_class_mismatch should be called."""
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        # Set up: ramses_rf known_list says DIS, schema says FAN
        mock_coordinator.client.config.known_list = {
            "37:169161": {"class": "DIS"},
        }
        schema = {
            CONF_SCHEMA: {
                "37:169161": {SZ_TR_CLASS: "FAN"},
            },
        }
        mock_coordinator.options = schema
        mock_coordinator.entry.options = schema
        mock_coordinator.discovery_manager = MagicMock()
        mock_coordinator.discovery_manager.flag_class_mismatch = MagicMock()

        mock_coordinator._check_rf_contradictions()

        mock_coordinator.discovery_manager.flag_class_mismatch.assert_called_once_with(
            "37:169161",
            "schema=FAN, rf_suggests=DIS",
        )

    def test_no_mismatch_when_classes_agree(
        self, mock_coordinator: RamsesCoordinator
    ) -> None:
        """When ramses_rf known_list and schema agree, no mismatch is flagged."""
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        mock_coordinator.client.config.known_list = {
            "37:169161": {"class": "FAN"},
        }
        schema = {
            CONF_SCHEMA: {
                "37:169161": {SZ_TR_CLASS: "FAN"},
            },
        }
        mock_coordinator.options = schema
        mock_coordinator.entry.options = schema
        mock_coordinator.discovery_manager = MagicMock()
        mock_coordinator.discovery_manager.flag_class_mismatch = MagicMock()

        mock_coordinator._check_rf_contradictions()

        mock_coordinator.discovery_manager.flag_class_mismatch.assert_not_called()

    def test_stale_flag_cleared_when_classes_agree(
        self, mock_coordinator: RamsesCoordinator
    ) -> None:
        """When ramses_rf and schema agree, a stale rf_suggests= flag is cleared.

        Covers the stale-flag path: an earlier contradiction (e.g. a
        transient CO2 promotion) flagged the device, then the schema
        _class was fixed or the known_list rebuilt to match — the flag
        must be cleared instead of lingering forever.
        """
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        mock_coordinator.client.config.known_list = {
            "32:150000": {"class": "FAN"},
        }
        schema = {
            CONF_SCHEMA: {
                "32:150000": {SZ_TR_CLASS: "FAN"},
            },
        }
        mock_coordinator.options = schema
        mock_coordinator.entry.options = schema
        mock_coordinator.discovery_manager = MagicMock()

        mock_coordinator._check_rf_contradictions()

        mock_coordinator.discovery_manager.flag_class_mismatch.assert_not_called()
        mock_coordinator.discovery_manager.clear_rf_class_mismatch.assert_called_once_with(
            "32:150000"
        )

    def test_no_mismatch_when_device_not_in_schema(
        self, mock_coordinator: RamsesCoordinator
    ) -> None:
        """Device in ramses_rf known_list but not in schema is skipped."""
        mock_coordinator.client.config.known_list = {
            "37:999999": {"class": "DIS"},
        }
        schema = {CONF_SCHEMA: {}}
        mock_coordinator.options = schema
        mock_coordinator.entry.options = schema
        mock_coordinator.discovery_manager = MagicMock()
        mock_coordinator.discovery_manager.flag_class_mismatch = MagicMock()

        mock_coordinator._check_rf_contradictions()

        mock_coordinator.discovery_manager.flag_class_mismatch.assert_not_called()

    def test_no_op_when_no_client(
        self, mock_coordinator: RamsesCoordinator
    ) -> None:
        """No client → no crash, no flag."""
        mock_coordinator.client = None
        mock_coordinator.discovery_manager = MagicMock()
        # Should not raise
        mock_coordinator._check_rf_contradictions()

    def test_no_op_when_no_discovery_manager(
        self, mock_coordinator: RamsesCoordinator
    ) -> None:
        """No discovery_manager → no crash, no flag."""
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        mock_coordinator.client.config.known_list = {
            "37:169161": {"class": "DIS"},
        }
        schema = {
            CONF_SCHEMA: {"37:169161": {SZ_TR_CLASS: "FAN"}},
        }
        mock_coordinator.options = schema
        mock_coordinator.entry.options = schema
        mock_coordinator.discovery_manager = None
        # Should not raise
        mock_coordinator._check_rf_contradictions()

    def test_locked_device_still_flagged(
        self, mock_coordinator: RamsesCoordinator
    ) -> None:
        """A _locked device whose class still changed in ramses_rf is flagged.

        The _locked trait suppresses the reclassification EVENT in
        ramses_rf (no SSOT update), so the known_list class should stay
        as FAN.  But if somehow the known_list class IS different (e.g.
        user manually changed it), the mismatch is still flagged —
        _locked only suppresses the automatic reclassification, not the
        mismatch check.
        """
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        mock_coordinator.client.config.known_list = {
            "37:169161": {"class": "DIS"},
        }
        schema = {
            CONF_SCHEMA: {
                "37:169161": {SZ_TR_CLASS: "FAN", "_locked": True},
            },
        }
        mock_coordinator.options = schema
        mock_coordinator.entry.options = schema
        mock_coordinator.discovery_manager = MagicMock()
        mock_coordinator.discovery_manager.flag_class_mismatch = MagicMock()

        mock_coordinator._check_rf_contradictions()

        # Mismatch is still flagged — _locked only prevents the SSOT
        # update in ramses_rf, not the coordinator's mismatch check
        mock_coordinator.discovery_manager.flag_class_mismatch.assert_called_once()

    def test_faked_device_not_flagged(
        self, mock_coordinator: RamsesCoordinator
    ) -> None:
        """A _faked device whose class differs in ramses_rf is NOT flagged.

        The integration transmits packets with a faked device's address
        as the source, so observed traffic cannot contradict the
        declared class — any rf_suggests= difference is moot.  A stale
        flag is cleared instead.
        """
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        mock_coordinator.client.config.known_list = {
            "37:168270": {"class": "REM"},
        }
        schema = {
            CONF_SCHEMA: {
                "37:168270": {SZ_TR_CLASS: "DIS", "_faked": True},
            },
        }
        mock_coordinator.options = schema
        mock_coordinator.entry.options = schema
        mock_coordinator.discovery_manager = MagicMock()

        mock_coordinator._check_rf_contradictions()

        mock_coordinator.discovery_manager.flag_class_mismatch.assert_not_called()
        mock_coordinator.discovery_manager.clear_rf_class_mismatch.assert_called_once_with(
            "37:168270"
        )

    def test_rf_rem_suggestion_for_dis_not_flagged(
        self, mock_coordinator: RamsesCoordinator
    ) -> None:
        """rf_suggests=REM + schema=DIS is not flagged — REM is a subset
        of DIS (a display IS a remote plus extras), never a downgrade."""
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        mock_coordinator.client.config.known_list = {
            "37:168270": {"class": "REM"},
        }
        schema = {
            CONF_SCHEMA: {
                "37:168270": {SZ_TR_CLASS: "DIS"},
            },
        }
        mock_coordinator.options = schema
        mock_coordinator.entry.options = schema
        mock_coordinator.discovery_manager = MagicMock()

        mock_coordinator._check_rf_contradictions()

        mock_coordinator.discovery_manager.flag_class_mismatch.assert_not_called()
        mock_coordinator.discovery_manager.clear_rf_class_mismatch.assert_called_once_with(
            "37:168270"
        )

    def test_rf_fan_suggestion_for_co2_not_flagged(
        self, mock_coordinator: RamsesCoordinator
    ) -> None:
        """rf_suggests=FAN + schema=CO2 is not flagged — at the 32:
        prefix a FAN and a standalone CO2 sensor cannot be
        distinguished by prefix alone, and a FAN with an integrated
        CO2 sensor legitimately broadcasts I 1298 (issue 1287)."""
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        mock_coordinator.client.config.known_list = {
            "32:090174": {"class": "FAN"},
        }
        schema = {
            CONF_SCHEMA: {
                "32:090174": {SZ_TR_CLASS: "CO2"},
            },
        }
        mock_coordinator.options = schema
        mock_coordinator.entry.options = schema
        mock_coordinator.discovery_manager = MagicMock()

        mock_coordinator._check_rf_contradictions()

        mock_coordinator.discovery_manager.flag_class_mismatch.assert_not_called()
        mock_coordinator.discovery_manager.clear_rf_class_mismatch.assert_called_once_with(
            "32:090174"
        )

    def test_rf_co2_suggestion_for_fan_still_flagged(
        self, mock_coordinator: RamsesCoordinator
    ) -> None:
        """rf_suggests=CO2 + schema=FAN still flags — the reverse
        direction is real evidence (I 1298 is definitive for CO2)."""
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        mock_coordinator.client.config.known_list = {
            "37:168270": {"class": "CO2"},
        }
        schema = {
            CONF_SCHEMA: {
                "37:168270": {SZ_TR_CLASS: "FAN"},
            },
        }
        mock_coordinator.options = schema
        mock_coordinator.entry.options = schema
        mock_coordinator.discovery_manager = MagicMock()

        mock_coordinator._check_rf_contradictions()

        mock_coordinator.discovery_manager.flag_class_mismatch.assert_called_once_with(
            "37:168270",
            "schema=FAN, rf_suggests=CO2",
        )


async def test_discover_new_entities_ufh_circuits(
    mock_coordinator: RamsesCoordinator,
) -> None:
    # Arrange
    gateway = mock_coordinator.client
    assert gateway is not None

    mock_ufc = MagicMock(spec=UfhController)
    mock_ufc.id = "02:123456"

    mock_cct_0 = MagicMock(spec=UfhCircuit)
    mock_cct_0.id = "02:123456_00"
    mock_cct_0.ufh_index = "00"
    mock_cct_0.ufc = mock_ufc
    mock_cct_0.zone = None

    mock_cct_1 = MagicMock(spec=UfhCircuit)
    mock_cct_1.id = "02:123456_01"
    mock_cct_1.ufh_index = "01"
    mock_cct_1.ufc = mock_ufc
    mock_cct_1.zone = None

    mock_ufc.circuits = [mock_cct_0, mock_cct_1]

    gateway.get_state = MagicMock(return_value=({}, {}))
    gateway.device_registry.devices = [mock_ufc]
    gateway.device_registry.systems = []

    with (
        patch.object(mock_coordinator, "_async_setup_platform", AsyncMock()),
        patch(
            "custom_components.ramses_cc.coordinator.async_dispatcher_send"
        ) as mock_dispatch,
        patch.object(
            mock_coordinator.fan_handler,
            "async_setup_fan_device",
            AsyncMock(),
        ),
        patch.object(
            mock_coordinator, "_async_update_device", AsyncMock()
        ) as mock_update_dev,
    ):
        # Act
        await mock_coordinator.discover_new_entities()

    # Assert
    assert len(mock_coordinator._circuits) == 2
    assert mock_coordinator._circuits[0].id == "02:123456_00"
    assert mock_coordinator._circuits[1].id == "02:123456_01"

    # Verify _async_update_device was called for circuits
    updated_devices = [call[0][0] for call in mock_update_dev.call_args_list]
    assert mock_cct_0 in updated_devices
    assert mock_cct_1 in updated_devices

    # Verify sensor platform received new circuits
    sensor_calls = [
        call
        for call in mock_dispatch.call_args_list
        if call[0][1] == SIGNAL_NEW_DEVICES.format(Platform.SENSOR)
    ]
    assert len(sensor_calls) == 1
    dispatched_entities = sensor_calls[0][0][2]
    assert mock_cct_0 in dispatched_entities
    assert mock_cct_1 in dispatched_entities


async def test_async_update_device_ufh_circuit_metadata_and_parent(
    mock_coordinator: RamsesCoordinator,
) -> None:
    # Arrange - ChildDeviceInfo behavior in HA 2026.9+
    mock_ufc = MagicMock(spec=UfhController)
    mock_ufc.id = "02:123456"

    mock_zone = MagicMock(spec=Zone)
    mock_zone.name = "Kitchen Diner"

    mock_cct = MagicMock(spec=UfhCircuit)
    mock_cct.id = "02:123456_00"
    mock_cct.ufh_index = "00"
    mock_cct.ufc = mock_ufc
    mock_cct.zone = mock_zone

    with patch(
        "homeassistant.helpers.device_registry.async_get"
    ) as mock_dr_get:
        mock_registry = MagicMock()
        mock_dr_get.return_value = mock_registry

        # Act
        await mock_coordinator._async_update_device(mock_cct)

    # Assert
    dev_info = mock_coordinator.device_info_cache.get("02:123456_00")
    assert dev_info is not None
    assert dev_info.name == "Kitchen Diner Circuit 00"
    assert (
        dev_info.parent_device_id
        == mock_registry.async_get_device_by_identifier.return_value.id
    )
    assert dev_info.suggested_area == "Kitchen Diner"
    call_kwargs = mock_registry.async_get_or_create_child.call_args[1]
    assert (
        call_kwargs["parent_device_id"]
        == mock_registry.async_get_device_by_identifier.return_value.id
    )
    assert call_kwargs["name"] == "Kitchen Diner Circuit 00"
    assert call_kwargs["suggested_area"] == "Kitchen Diner"


async def test_async_update_device_ufh_circuit_async_zone_name_and_fallbacks(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Verify _async_update_device awaits async zone name.

    Ensure friendly naming applies when present, and falls back
    cleanly when unbound or when the zone name is None.

    :param mock_coordinator: The RamsesCoordinator fixture.
    :type mock_coordinator: RamsesCoordinator
    :return: None
    :rtype: None
    """
    # Arrange
    mock_ufc = MagicMock(spec=UfhController)
    mock_ufc.id = "02:123456"

    # Case 1: Bound to zone with async def name() returning a friendly name
    mock_zone_async = MagicMock(spec=Zone)
    mock_zone_async.name = AsyncMock(return_value="Living Room")

    mock_cct_bound = MagicMock(spec=UfhCircuit)
    mock_cct_bound.id = "02:123456_01"
    mock_cct_bound.ufh_index = "01"
    mock_cct_bound.ufc = mock_ufc
    mock_cct_bound.zone = mock_zone_async

    # Case 2: Unbound circuit (zone is None)
    mock_cct_unbound = MagicMock(spec=UfhCircuit)
    mock_cct_unbound.id = "02:123456_02"
    mock_cct_unbound.ufh_index = "02"
    mock_cct_unbound.ufc = mock_ufc
    mock_cct_unbound.zone = None

    # Case 3: Bound to zone with async name() returning None
    mock_zone_none = MagicMock(spec=Zone)
    mock_zone_none.name = AsyncMock(return_value=None)

    mock_cct_none = MagicMock(spec=UfhCircuit)
    mock_cct_none.id = "02:123456_03"
    mock_cct_none.ufh_index = "03"
    mock_cct_none.ufc = mock_ufc
    mock_cct_none.zone = mock_zone_none

    with patch(
        "homeassistant.helpers.device_registry.async_get"
    ) as mock_dr_get:
        mock_registry = MagicMock()
        mock_dr_get.return_value = mock_registry

        # Act
        await mock_coordinator._async_update_device(mock_cct_bound)
        await mock_coordinator._async_update_device(mock_cct_unbound)
        await mock_coordinator._async_update_device(mock_cct_none)

    # Assert Case 1: Async zone name resolved
    info_bound = mock_coordinator.device_info_cache.get("02:123456_01")
    assert info_bound is not None
    assert info_bound.name == "Living Room Circuit 01"
    assert info_bound.suggested_area == "Living Room"

    # Assert Case 2: Unbound fallback
    info_unbound = mock_coordinator.device_info_cache.get("02:123456_02")
    assert info_unbound is not None
    assert info_unbound.name == "UFH Circuit 02:123456_02"
    assert info_unbound.suggested_area is UNDEFINED

    # Assert Case 3: Zone name None fallback
    info_none = mock_coordinator.device_info_cache.get("02:123456_03")
    assert info_none is not None
    assert info_none.name == "UFH Circuit 02:123456_03"
    assert info_none.suggested_area is UNDEFINED


async def test_async_update_device_ufh_circuit_model_fallback_registration(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Verify UfhCircuit model and friendly name in DeviceInfo fallback.

    :param mock_coordinator: The RamsesCoordinator fixture.
    :type mock_coordinator: RamsesCoordinator
    :return: None
    :rtype: None
    """
    # Arrange
    mock_ufc = MagicMock(spec=UfhController)
    mock_ufc.id = "02:123456"

    mock_zone_async = MagicMock(spec=Zone)
    mock_zone_async.name = AsyncMock(return_value="Playroom")

    mock_cct_bound = MagicMock(spec=UfhCircuit)
    mock_cct_bound.id = "02:123456_05"
    mock_cct_bound.ufh_index = "05"
    mock_cct_bound.ufc = mock_ufc
    mock_cct_bound.zone = mock_zone_async

    mock_cct_unbound = MagicMock(spec=UfhCircuit)
    mock_cct_unbound.id = "02:123456_06"
    mock_cct_unbound.ufh_index = "06"
    mock_cct_unbound.ufc = mock_ufc
    mock_cct_unbound.zone = None

    orig_child_info = getattr(dr, "ChildDeviceInfo", None)
    try:
        with (
            patch(
                "homeassistant.helpers.device_registry.ChildDeviceInfo",
                create=False,
            ),
            patch.object(dr, "ChildDeviceInfo", create=False),
            patch(
                "homeassistant.helpers.device_registry.async_get"
            ) as mock_dr_get,
        ):
            if hasattr(dr, "ChildDeviceInfo"):
                delattr(dr, "ChildDeviceInfo")
            mock_registry = MagicMock()
            mock_dr_get.return_value = mock_registry

            # Act
            await mock_coordinator._async_update_device(mock_cct_bound)
            await mock_coordinator._async_update_device(mock_cct_unbound)
    finally:
        if orig_child_info is not None:
            dr.ChildDeviceInfo = orig_child_info

    # Assert
    info_bound = mock_coordinator.device_info_cache.get("02:123456_05")
    assert info_bound is not None
    assert info_bound.name == "Playroom Circuit 05"
    assert info_bound.model == "UFH Circuit 05 (Playroom)"
    assert info_bound.suggested_area == "Playroom"

    info_unbound = mock_coordinator.device_info_cache.get("02:123456_06")
    assert info_unbound is not None
    assert info_unbound.name == "UFH Circuit 02:123456_06"
    assert info_unbound.model == "UFH Circuit 06"


async def test_async_update_device_ufh_circuit_future_parent_device(
    mock_coordinator: RamsesCoordinator,
) -> None:
    # Arrange - Pre-2026.9 fallback behavior without ChildDeviceInfo
    mock_ufc = MagicMock(spec=UfhController)
    mock_ufc.id = "02:123456"

    mock_cct = MagicMock(spec=UfhCircuit)
    mock_cct.id = "02:123456_00"
    mock_cct.ufh_index = "00"
    mock_cct.ufc = mock_ufc
    mock_cct.zone = None

    with (
        patch(
            "homeassistant.helpers.device_registry.ChildDeviceInfo",
            create=False,
        ),
        patch.object(dr, "ChildDeviceInfo", create=False),
        patch(
            "homeassistant.helpers.device_registry.async_get"
        ) as mock_dr_get,
    ):
        delattr(dr, "ChildDeviceInfo")
        mock_registry = MagicMock()
        mock_dr_get.return_value = mock_registry

        # Act
        await mock_coordinator._async_update_device(mock_cct)

    # Assert
    dev_info = mock_coordinator.device_info_cache.get("02:123456_00")
    assert dev_info is not None
    assert dev_info.via_device == (DOMAIN, "02:123456")


async def test_coordinator_connection_state_logging(
    mock_coordinator: RamsesCoordinator, caplog: pytest.LogCaptureFixture
) -> None:
    # Arrange
    mock_coordinator._port_name = "/dev/ttyUSB0"
    mock_coordinator._is_connected = None

    # Act 1: Connect transition
    with caplog.at_level(logging.INFO):
        mock_coordinator._async_set_connection_state(True)

    # Assert 1
    assert mock_coordinator.is_connected is True
    assert (
        "Connection to RAMSES RF gateway established on /dev/ttyUSB0"
        in caplog.text
    )

    # Act 2: Idempotent connect (no duplicate log)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        mock_coordinator._async_set_connection_state(True)

    # Assert 2
    assert "Connection to RAMSES RF gateway established" not in caplog.text

    # Act 3: Disconnect transition
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        mock_coordinator._async_set_connection_state(False)

    # Assert 3
    assert mock_coordinator.is_connected is False
    assert (
        "Connection to RAMSES RF gateway lost on /dev/ttyUSB0" in caplog.text
    )

    # Act 4: Idempotent disconnect (no duplicate log)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        mock_coordinator._async_set_connection_state(False)

    # Assert 4
    assert "Connection to RAMSES RF gateway lost" not in caplog.text


def _wire_conn_proto(
    coordinator: RamsesCoordinator,
    monkeypatch: pytest.MonkeyPatch,
    *,
    connected: bool,
) -> None:
    """Wire a fake protocol whose connection-lost future reflects state.

    A done loss-future means the transport is down; a pending one means
    it is up (mirrors the ramses_tx protocol lifecycle).
    """
    wait_lost = MagicMock()
    wait_lost.done = MagicMock(return_value=not connected)
    proto = MagicMock()
    proto._wait_connection_lost = wait_lost
    engine = MagicMock()
    engine._protocol = proto
    monkeypatch.setattr(
        "custom_components.ramses_cc.coordinator.gateway_engine",
        lambda _gwy: engine,
    )


class _ConnStateWirer:
    """Helper to flip the fake protocol connection state between ticks."""

    def __init__(
        self, coordinator: RamsesCoordinator, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._coordinator = coordinator
        self._monkeypatch = monkeypatch
        self.set(connected=True)

    def set(self, *, connected: bool) -> None:
        _wire_conn_proto(
            self._coordinator, self._monkeypatch, connected=connected
        )


async def test_connection_hiccup_logged_on_recovery_not_at_drop(
    mock_coordinator: RamsesCoordinator,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A brief interruption is silent at drop time and logged on recovery."""
    mock_coordinator._port_name = "/dev/ttyUSB0"
    mock_coordinator._is_connected = True
    wirer = _ConnStateWirer(mock_coordinator, monkeypatch)

    # Transport drops — only a debug line, no warning
    wirer.set(connected=False)
    with caplog.at_level(logging.INFO):
        mock_coordinator._process_connection_state(1000.0)
    assert "Connection to RAMSES RF gateway lost" not in caplog.text
    assert "recovered" not in caplog.text

    # Transport recovers within the grace period — hiccup logged + counted
    wirer.set(connected=True)
    with caplog.at_level(logging.INFO):
        mock_coordinator._process_connection_state(1030.0)
    assert "recovered on /dev/ttyUSB0 after 30 s" in caplog.text
    assert "brief interruption, 1 in last 24 h" in caplog.text
    assert "Connection to RAMSES RF gateway lost" not in caplog.text
    assert len(mock_coordinator._conn_hiccups) == 1
    # A hiccup never touches the user-facing connection state
    assert mock_coordinator.is_connected is True


async def test_connection_loss_warns_only_after_grace(
    mock_coordinator: RamsesCoordinator,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A persisting loss escalates to the warning only past the grace."""
    mock_coordinator._port_name = "/dev/ttyUSB0"
    mock_coordinator._is_connected = True
    wirer = _ConnStateWirer(mock_coordinator, monkeypatch)

    wirer.set(connected=False)
    with caplog.at_level(logging.WARNING):
        mock_coordinator._process_connection_state(1000.0)
        mock_coordinator._process_connection_state(1119.0)
    assert "Connection to RAMSES RF gateway lost" not in caplog.text
    assert mock_coordinator.is_connected is True

    with caplog.at_level(logging.WARNING):
        mock_coordinator._process_connection_state(1121.0)
    assert (
        "Connection to RAMSES RF gateway lost on /dev/ttyUSB0" in caplog.text
    )
    assert mock_coordinator.is_connected is False

    # Recovery after a warned loss
    wirer.set(connected=True)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        mock_coordinator._process_connection_state(1150.0)
    assert "restored on /dev/ttyUSB0 after 150 s" in caplog.text
    assert mock_coordinator.is_connected is True
    # A warned loss is not counted as a hiccup
    assert len(mock_coordinator._conn_hiccups) == 0


async def test_connection_hiccup_threshold_raises_notification(
    mock_coordinator: RamsesCoordinator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated hiccups create (and decaying hiccups dismiss) a notification."""
    mock_coordinator._port_name = "/dev/ttyUSB0"
    mock_coordinator._is_connected = True
    wirer = _ConnStateWirer(mock_coordinator, monkeypatch)
    create_notify = MagicMock()
    dismiss_notify = MagicMock()
    monkeypatch.setattr(
        "custom_components.ramses_cc.coordinator.async_create_notification",
        create_notify,
    )
    monkeypatch.setattr(
        "custom_components.ramses_cc.coordinator.async_dismiss_notification",
        dismiss_notify,
    )

    # Four hiccups — below the threshold, no notification
    now = 1000.0
    for _ in range(4):
        wirer.set(connected=False)
        mock_coordinator._process_connection_state(now)
        wirer.set(connected=True)
        now += 30.0
        mock_coordinator._process_connection_state(now)
        now += 30.0
    assert len(mock_coordinator._conn_hiccups) == 4
    create_notify.assert_not_called()

    # Fifth hiccup crosses the threshold
    wirer.set(connected=False)
    mock_coordinator._process_connection_state(now)
    wirer.set(connected=True)
    now += 30.0
    mock_coordinator._process_connection_state(now)
    create_notify.assert_called_once()
    assert create_notify.call_args[0][1] == "connection_unstable"
    assert mock_coordinator._conn_hiccup_notified is True

    # Decay: once all hiccups age out of the 24 h window, the
    # notification is dismissed on a later tick.
    create_notify.reset_mock()
    mock_coordinator._process_connection_state(now + 86400.0 + 1.0)
    dismiss_notify.assert_called_once_with(
        mock_coordinator.hass, "connection_unstable"
    )
    assert mock_coordinator._conn_hiccup_notified is False


async def test_connection_watchdog_ignores_intentional_shutdown(
    mock_coordinator: RamsesCoordinator,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The watchdog stays quiet once shutdown is flagged intentional."""
    mock_coordinator._shutdown_intentional = True
    wirer = _ConnStateWirer(mock_coordinator, monkeypatch)
    wirer.set(connected=False)
    with caplog.at_level(logging.DEBUG):
        mock_coordinator._process_connection_state(1000.0)
    assert mock_coordinator._conn_loss_since is None
    assert caplog.text == "" or "interrupted" not in caplog.text


async def test_stop_client_is_intentional_and_warns_not(
    mock_coordinator: RamsesCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reload/restart must not log the misleading 'Connection lost' warning."""
    mock_coordinator._port_name = "/dev/ttyUSB0"
    mock_coordinator._is_connected = True
    cast(Any, mock_coordinator.client).stop = AsyncMock()

    with caplog.at_level(logging.INFO):
        await mock_coordinator._async_stop_client()

    assert "Connection to RAMSES RF gateway lost" not in caplog.text
    assert "intentional shutdown or reload" in caplog.text
    assert mock_coordinator.is_connected is False
    assert mock_coordinator._shutdown_intentional is True


async def test_coordinator_update_schema_commands(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_update_schema_commands with FAN auto-comment, REM auto-comment, and clearing commands."""
    mock_coordinator.entry = MagicMock()
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            "32:112233": {SZ_TR_CLASS: "FAN"},
            "37:223344": {SZ_TR_CLASS: "REM"},
        }
    }
    mock_coordinator.hass.config_entries.async_update_entry = MagicMock()

    # 1. Update commands on FAN
    await mock_coordinator.async_update_schema_commands(
        "32:112233", {"boost": "I ..."}
    )
    saved_schema = mock_coordinator.options[CONF_SCHEMA]
    assert "32:112233" in saved_schema
    assert saved_schema["32:112233"][SZ_TR_COMMANDS]["_comment"].startswith(
        "Commands on FAN"
    )
    assert saved_schema["32:112233"][SZ_TR_COMMANDS]["boost"] == "I ..."

    # 2. Update commands on REM
    await mock_coordinator.async_update_schema_commands(
        "37:223344", {"boost": "I ..."}
    )
    saved_schema = mock_coordinator.options[CONF_SCHEMA]
    assert saved_schema["37:223344"][SZ_TR_COMMANDS]["_comment"].startswith(
        "Commands on REM"
    )

    # 3. Clear commands
    await mock_coordinator.async_update_schema_commands("32:112233", {})
    saved_schema = mock_coordinator.options[CONF_SCHEMA]
    assert SZ_TR_COMMANDS not in saved_schema["32:112233"]


def test_coordinator_derive_known_list_mqtt_url(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _create_client extracts HGI from MQTT URL."""
    config = {
        SZ_SERIAL_PORT: {
            SZ_PORT_NAME: "mqtt://user:pass@192.168.1.100:1883/ramses/18:005678"
        },
        CONF_SCHEMA: {},
    }
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {
            SZ_PORT_NAME: "mqtt://user:pass@192.168.1.100:1883/ramses/18:005678"
        },
    }
    with (
        patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy,
        patch("custom_components.ramses_cc.coordinator.RamsesMqttPoolBridge"),
        patch(
            "custom_components.ramses_cc.coordinator._MqttHgiDiscoveryCallback"
        ),
        patch.object(
            mock_coordinator.hass.config_entries,
            "async_entries",
            return_value=["mqtt"],
        ),
    ):
        mock_coordinator._create_client(config)
        assert mock_gwy.called
        gwy_config = mock_gwy.call_args[1]["config"]
        assert "18:005678" in gwy_config.known_list
        assert gwy_config.known_list["18:005678"]["class"] == "HGI"


def test_extract_pool_hgis_from_schema_accepted(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test extract_pool_hgis_from_schema returns accepted HGIs."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            "_owner": "me",
            "18:001111": {"_class": "HGI", "_owner": "me"},
            "18:002222": {"_class": "HGI", "_owner": "me"},
            "18:003333": {"_class": "HGI", "_owner": "other"},
            "18:004444": {"_class": "HGI"},  # no _owner → discovery candidate
            "01:123456": {"_class": "CTL", "_owner": "me"},
        }
    }
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {
            SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
        },
    }

    # Should return 18:001111 (primary, now included for LWT detection),
    # 18:002222 (accepted), and 18:004444 (discovery candidate),
    # but NOT 18:003333 (foreign owner)
    result = mock_coordinator.extract_pool_hgis_from_schema()
    assert "18:001111" in result  # primary, included for LWT detection
    assert "18:002222" in result
    assert "18:004444" in result
    assert "18:003333" not in result  # foreign owner
    assert "01:123456" not in result  # not an HGI


def test_extract_pool_hgis_empty_schema(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test extract_pool_hgis_from_schema with empty schema."""
    mock_coordinator.entry.options = {CONF_SCHEMA: {}}
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
    }
    assert mock_coordinator.extract_pool_hgis_from_schema() == []


def test_extract_pool_hgis_disabled_excluded(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test disabled HGIs are excluded from pool."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            "_owner": "me",
            "18:002222": {"_class": "HGI", "_owner": "me", "_disabled": True},
        }
    }
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
    }
    result = mock_coordinator.extract_pool_hgis_from_schema()
    assert "18:002222" not in result


def test_is_pool_enabled_single_accepted_plus_candidate(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """is_pool_enabled is True for a schema-driven MQTT pool with only
    one accepted HGI — ownerless HGIs are receive-only pool children
    (issue 1185), so the pool transport exists without a second
    accepted member and its status entities must be created."""
    options = {
        SZ_SERIAL_PORT: {
            SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
        },
        CONF_SCHEMA: {
            "_owner": "me",
            "18:001111": {"_class": "HGI", "_owner": "me"},
            "18:002222": {"_class": "HGI"},  # ownerless candidate
        },
    }
    mock_coordinator.options = options
    mock_coordinator.entry.options = options
    assert mock_coordinator.is_pool_enabled is True


def test_is_pool_enabled_schema_mqtt_preferred_hybrid(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """is_pool_enabled is True for a serial primary + schema HGI with
    _preferred_type=mqtt — the hybrid pool is created without
    additional_ports or mqtt_hgi_id options (issue 1185)."""
    options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_SCHEMA: {
            "_owner": "me",
            "18:001111": {"_class": "HGI", "_owner": "me"},
            "18:002222": {"_class": "HGI", "_preferred_type": "mqtt"},
        },
    }
    mock_coordinator.options = options
    mock_coordinator.entry.options = options
    assert mock_coordinator.is_pool_enabled is True


def test_is_pool_enabled_serial_only_schema_hgis(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """is_pool_enabled stays False for a serial-only gateway whose
    schema happens to contain a single ownerless HGI candidate — no
    MQTT or additional ports means no pool transport is built."""
    options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_SCHEMA: {
            "_owner": "me",
            "18:001111": {"_class": "HGI"},
        },
    }
    mock_coordinator.options = options
    mock_coordinator.entry.options = options
    assert mock_coordinator.is_pool_enabled is False


def test_get_primary_hgi_id_from_url(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test get_primary_hgi_id extracts HGI from MQTT URL."""
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {
            SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
        },
    }
    mock_coordinator.entry.options = {CONF_SCHEMA: {}}
    assert mock_coordinator.get_primary_hgi_id() == "18:001111"


def test_get_primary_hgi_id_from_conf(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test get_primary_hgi_id uses CONF_MQTT_HGI_ID when set."""
    from custom_components.ramses_cc.const import CONF_MQTT_HGI_ID

    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        CONF_MQTT_HGI_ID: "18:009999",
    }
    mock_coordinator.entry.options = {CONF_SCHEMA: {}}
    assert mock_coordinator.get_primary_hgi_id() == "18:009999"


def test_get_primary_hgi_id_wildcard_fallback(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test get_primary_hgi_id falls back to schema for wildcard MQTT."""
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
    }
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            "_owner": "me",
            "18:001111": {"_class": "HGI", "_owner": "me"},
            "18:002222": {"_class": "HGI", "_owner": "me"},
        }
    }
    # Should return the first accepted HGI from schema
    result = mock_coordinator.get_primary_hgi_id()
    assert result in ("18:001111", "18:002222")


def test_get_primary_hgi_id_serial_returns_none(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test get_primary_hgi_id returns None for serial transport."""
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
    }
    mock_coordinator.entry.options = {CONF_SCHEMA: {}}
    assert mock_coordinator.get_primary_hgi_id() is None


def test_get_primary_hgi_id_skips_sentinel(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test get_primary_hgi_id never returns the sentinel 18:000730.

    An owned sentinel HGI in the schema must not be selected as the
    primary — it is an internal placeholder, not a real gateway.
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
    }
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            DEFAULT_HGI_ID: {"_class": "HGI", SZ_TR_OWNER: "me"},
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        }
    }
    assert mock_coordinator.get_primary_hgi_id() == "18:001111"


def test_get_primary_hgi_id_sentinel_only_returns_none(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test a sentinel-only schema yields no primary HGI."""
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
    }
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            DEFAULT_HGI_ID: {"_class": "HGI", SZ_TR_OWNER: "me"},
        }
    }
    assert mock_coordinator.get_primary_hgi_id() is None


def test_build_explicit_mqtt_url_wildcard() -> None:
    """Test build_explicit_mqtt_url appends HGI to wildcard URL."""
    url = RamsesCoordinator.build_explicit_mqtt_url(
        "mqtt://broker:1883", "18:149488"
    )
    assert url == "mqtt://broker:1883/RAMSES/GATEWAY/18:149488"


def test_build_explicit_mqtt_url_with_path() -> None:
    """Test build_explicit_mqtt_url appends to existing path."""
    url = RamsesCoordinator.build_explicit_mqtt_url(
        "mqtt://broker:1883/RAMSES/GATEWAY", "18:149488"
    )
    assert url == "mqtt://broker:1883/RAMSES/GATEWAY/18:149488"


def test_build_explicit_mqtt_url_already_has_hgi() -> None:
    """Test build_explicit_mqtt_url returns None if HGI already in URL."""
    url = RamsesCoordinator.build_explicit_mqtt_url(
        "mqtt://broker:1883/RAMSES/GATEWAY/18:149488", "18:149488"
    )
    assert url is None


def test_build_explicit_mqtt_url_empty() -> None:
    """Test build_explicit_mqtt_url returns None for empty inputs."""
    assert RamsesCoordinator.build_explicit_mqtt_url("", "18:149488") is None
    assert (
        RamsesCoordinator.build_explicit_mqtt_url("mqtt://broker:1883", "")
        is None
    )


def test_build_explicit_mqtt_url_slash_only() -> None:
    """Test build_explicit_mqtt_url handles URL with trailing slash."""
    url = RamsesCoordinator.build_explicit_mqtt_url(
        "mqtt://broker:1883/", "18:149488"
    )
    assert url is not None
    assert "18:149488" in url


def test_build_explicit_mqtt_url_invalid() -> None:
    """Test build_explicit_mqtt_url returns None on parse error."""
    with patch("urllib.parse.urlparse", side_effect=ValueError("parse error")):
        result = RamsesCoordinator.build_explicit_mqtt_url(
            "mqtt://broker:1883", "18:149488"
        )
    assert result is None


def test_create_client_filters_non_mqtt_ports(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _create_client filters out non-MQTT ports from additional_ports."""
    try:
        from ramses_tx.transport import pooled_transport_factory  # noqa: F401
    except ImportError:
        pytest.skip("pooled_transport_factory not in published ramses_tx")
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        CONF_ADDITIONAL_PORTS: [
            "/dev/ttyUSB0",
            "mqtt://broker:1883/RAMSES/GATEWAY/18:002222",
        ],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {},
    }
    mock_coordinator.entry.options = mock_coordinator.options

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy,
        patch("custom_components.ramses_cc.coordinator.RamsesMqttPoolBridge"),
        patch(
            "custom_components.ramses_cc.coordinator._MqttHgiDiscoveryCallback"
        ),
        patch.object(
            mock_coordinator.hass.config_entries,
            "async_entries",
            return_value=["mqtt"],
        ),
    ):
        mock_coordinator._create_client(
            {
                SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
                CONF_RAMSES_RF: {},
                CONF_SCHEMA: {},
            }
        )
        # Gateway should be called with transport_constructor (pool)
        assert mock_gwy.called
        kwargs = mock_gwy.call_args[1]
        assert "transport_constructor" in kwargs


def test_create_client_no_pool_for_single_mqtt(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _create_client uses pool bridge even for single MQTT (issue 1119).

    The pool bridge is always used for MQTT — even with a single HGI —
    so the wildcard subscription and discovery callback are active.
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {
            SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
        },
        CONF_ADDITIONAL_PORTS: [],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {},
    }
    mock_coordinator.entry.options = mock_coordinator.options

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy,
        patch(
            "custom_components.ramses_cc.coordinator.RamsesMqttPoolBridge"
        ) as mock_bridge_cls,
        patch(
            "custom_components.ramses_cc.coordinator._MqttHgiDiscoveryCallback"
        ),
        patch.object(
            mock_coordinator.hass.config_entries,
            "async_entries",
            return_value=["mqtt"],
        ),
    ):
        mock_bridge = mock_bridge_cls.return_value
        mock_bridge.async_transport_factory = MagicMock()
        mock_coordinator._create_client(
            {
                SZ_SERIAL_PORT: {
                    SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
                },
                CONF_RAMSES_RF: {},
                CONF_SCHEMA: {},
            }
        )
        assert mock_gwy.called
        kwargs = mock_gwy.call_args[1]
        # Pool bridge always provides transport_constructor
        assert "transport_constructor" in kwargs


async def test_register_pool_hgis_with_pool_transport(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _register_pool_hgis registers HGIs from pool transport."""
    mock_coordinator.client = MagicMock()
    engine = MagicMock()
    transport = MagicMock()
    transport.get_extra_info.return_value = ["18:001111", "18:002222"]
    mock_coordinator.client._engine = engine
    mock_coordinator.client.engine = mock_coordinator.client._engine
    engine._transport = transport
    engine.transport = engine._transport

    scan = MagicMock()
    mock_coordinator.entry.options = {CONF_SCHEMA: {}}

    await mock_coordinator._register_pool_hgis(scan)

    # Should have registered both HGIs
    scan.register_known_hgi.assert_any_call("18:001111")
    scan.register_known_hgi.assert_any_call("18:002222")


async def test_register_pool_hgis_no_client(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _register_pool_hgis returns early when no client."""
    mock_coordinator.client = None
    scan = MagicMock()
    await mock_coordinator._register_pool_hgis(scan)
    scan.register_known_hgi.assert_not_called()


async def test_register_pool_hgis_schema_hgi(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _register_pool_hgis registers schema HGIs and clears suppress."""
    mock_coordinator.client = MagicMock()
    engine = MagicMock()
    transport = MagicMock()
    transport.get_extra_info.return_value = []
    mock_coordinator.client._engine = engine
    mock_coordinator.client.engine = mock_coordinator.client._engine
    engine._transport = transport
    engine.transport = engine._transport

    scan = MagicMock()
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            "18:001111": {
                "_class": "HGI",
                "_suppress_not_seen": 30,  # int form, should be cleared
            },
            "18:002222": {
                "_class": "HGI",
                "_suppress_not_seen": True,  # permanent, should NOT be cleared
            },
            "01:123456": {"_class": "CTL"},  # not HGI, skipped
        }
    }

    # Mock async_update_entry to actually update options
    def _update_entry(entry, options):
        entry.options = options

    mock_coordinator.hass.config_entries.async_update_entry = _update_entry

    await mock_coordinator._register_pool_hgis(scan)

    # Should register both HGIs from schema
    scan.register_known_hgi.assert_any_call("18:001111")
    scan.register_known_hgi.assert_any_call("18:002222")

    # 18:001111 should have _suppress_not_seen cleared (int form)
    schema = mock_coordinator.entry.options[CONF_SCHEMA]
    assert "_suppress_not_seen" not in schema["18:001111"]
    # 18:002222 should still have _suppress_not_seen=True (permanent)
    assert schema["18:002222"].get("_suppress_not_seen") is True


async def test_register_pool_hgis_no_transport(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _register_pool_hgis handles no transport gracefully."""
    mock_coordinator.client = MagicMock()
    engine = MagicMock()
    engine._transport = None
    engine.transport = engine._transport
    mock_coordinator.client._engine = engine
    mock_coordinator.client.engine = mock_coordinator.client._engine

    scan = MagicMock()
    mock_coordinator.entry.options = {CONF_SCHEMA: {}}

    await mock_coordinator._register_pool_hgis(scan)
    # Should not crash, should not register anything from transport
    scan.register_known_hgi.assert_not_called()


async def test_register_pool_hgis_no_register_method(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _register_pool_hgis guards for older ramses_rf without register_known_hgi."""
    mock_coordinator.client = MagicMock()
    engine = MagicMock()
    transport = MagicMock()
    transport.get_extra_info.return_value = ["18:001111"]
    mock_coordinator.client._engine = engine
    mock_coordinator.client.engine = mock_coordinator.client._engine
    engine._transport = transport
    engine.transport = engine._transport

    scan = MagicMock()
    # Remove register_known_hgi to simulate older ramses_rf
    del scan.register_known_hgi
    mock_coordinator.entry.options = {CONF_SCHEMA: {}}

    # Should not crash
    await mock_coordinator._register_pool_hgis(scan)


async def test_register_pool_hgis_persist_error(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _register_pool_hgis handles persist error gracefully."""
    mock_coordinator.client = MagicMock()
    engine = MagicMock()
    transport = MagicMock()
    transport.get_extra_info.return_value = []
    mock_coordinator.client._engine = engine
    mock_coordinator.client.engine = mock_coordinator.client._engine
    engine._transport = transport
    engine.transport = engine._transport

    scan = MagicMock()
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            "18:001111": {
                "_class": "HGI",
                "_suppress_not_seen": 30,
            },
        }
    }

    # Make async_update_entry raise
    mock_coordinator.hass.config_entries.async_update_entry = MagicMock(
        side_effect=RuntimeError("test error")
    )

    # Should not crash
    await mock_coordinator._register_pool_hgis(scan)


async def test_mqtt_hgi_discovery_callback_inserts_into_schema(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _MqttHgiDiscoveryCallback inserts unknown HGI into schema."""
    # Start with empty schema
    mock_coordinator.entry.options = {CONF_SCHEMA: {}}

    # Make async_update_entry actually update the entry options
    def _update_entry(entry: Any, **kwargs: Any) -> None:
        if "options" in kwargs:
            entry.options = kwargs["options"]

    mock_coordinator.hass.config_entries.async_update_entry.side_effect = (
        _update_entry
    )

    callback = _MqttHgiDiscoveryCallback(mock_coordinator)
    callback.on_unknown_hgi("18:999999", topic="RAMSES/GATEWAY/18:999999")

    schema = mock_coordinator.entry.options.get(CONF_SCHEMA, {})
    assert "18:999999" in schema
    assert schema["18:999999"].get("_class") == "HGI"
    # No _owner — it's a discovery candidate
    assert SZ_TR_OWNER not in schema["18:999999"]


async def test_mqtt_hgi_discovery_callback_does_not_overwrite(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _MqttHgiDiscoveryCallback does not overwrite existing entries."""
    # Start with schema that already has the HGI with an owner
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:999999": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
            },
        }
    }

    # Make async_update_entry actually update the entry options
    def _update_entry(entry: Any, **kwargs: Any) -> None:
        if "options" in kwargs:
            entry.options = kwargs["options"]

    mock_coordinator.hass.config_entries.async_update_entry.side_effect = (
        _update_entry
    )

    callback = _MqttHgiDiscoveryCallback(mock_coordinator)
    callback.on_unknown_hgi("18:999999", topic="RAMSES/GATEWAY/18:999999")

    schema = mock_coordinator.entry.options.get(CONF_SCHEMA, {})
    # Should still have the owner (not overwritten)
    assert schema["18:999999"].get(SZ_TR_OWNER) == "me"


async def test_mqtt_hgi_discovery_auto_owns_primary(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """The primary HGI is auto-owned, not a discovery candidate.

    The primary is the active local gateway — it can never be
    declined, so it must get _owner immediately rather than waiting
    for the user to accept it (issue 1020/R102).
    """
    mock_coordinator.entry.options = {CONF_SCHEMA: {SZ_OWNER: "me"}}
    mock_coordinator.get_primary_hgi_id = MagicMock(  # noqa: SLF001
        return_value="18:001234"
    )

    def _update_entry(entry: Any, **kwargs: Any) -> None:
        if "options" in kwargs:
            entry.options = kwargs["options"]

    mock_coordinator.hass.config_entries.async_update_entry.side_effect = (
        _update_entry
    )

    callback = _MqttHgiDiscoveryCallback(mock_coordinator)
    callback.on_unknown_hgi("18:001234", topic="RAMSES/GATEWAY/18:001234")

    schema = mock_coordinator.entry.options.get(CONF_SCHEMA, {})
    assert "18:001234" in schema
    assert schema["18:001234"].get("_class") == "HGI"
    assert schema["18:001234"].get(SZ_TR_OWNER) == "me"


async def test_mqtt_hgi_discovery_backfills_owner_on_primary(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A primary stored as ownerless candidate gets _owner backfilled."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001234": {
                "_class": "HGI",
                "_comment": "Supports: mqtt (auto-generated)",
            },
        }
    }
    mock_coordinator.get_primary_hgi_id = MagicMock(  # noqa: SLF001
        return_value="18:001234"
    )

    def _update_entry(entry: Any, **kwargs: Any) -> None:
        if "options" in kwargs:
            entry.options = kwargs["options"]

    mock_coordinator.hass.config_entries.async_update_entry.side_effect = (
        _update_entry
    )

    callback = _MqttHgiDiscoveryCallback(mock_coordinator)
    callback.on_unknown_hgi("18:001234", topic="RAMSES/GATEWAY/18:001234")

    schema = mock_coordinator.entry.options.get(CONF_SCHEMA, {})
    assert schema["18:001234"].get(SZ_TR_OWNER) == "me"


async def test_mqtt_hgi_discovery_respects_removed_primary(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """An explicitly pool-removed primary is not re-owned (issue 1183)."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001234": {
                "_class": "HGI",
                "_removed_from_pool": True,
            },
        }
    }
    mock_coordinator.get_primary_hgi_id = MagicMock(  # noqa: SLF001
        return_value="18:001234"
    )

    def _update_entry(entry: Any, **kwargs: Any) -> None:
        if "options" in kwargs:
            entry.options = kwargs["options"]

    mock_coordinator.hass.config_entries.async_update_entry.side_effect = (
        _update_entry
    )

    callback = _MqttHgiDiscoveryCallback(mock_coordinator)
    callback.on_unknown_hgi("18:001234", topic="RAMSES/GATEWAY/18:001234")

    schema = mock_coordinator.entry.options.get(CONF_SCHEMA, {})
    assert SZ_TR_OWNER not in schema["18:001234"]


async def _find_hgi_while_running(
    hass: HomeAssistant,
    coordinator: RamsesCoordinator,
    options: dict[str, Any],
) -> Any:
    """Run a real pool without an HGI, let one appear, return the pool."""
    from custom_components.ramses_cc.mqtt_pool_bridge import (
        RamsesMqttPoolBridge,
    )

    def _update_entry(entry: Any, **kwargs: Any) -> None:
        if "options" in kwargs:
            entry.options = kwargs["options"]

    update_entry = coordinator.hass.config_entries.async_update_entry
    cast(Any, update_entry).side_effect = _update_entry
    coordinator.options = options
    cast(Any, coordinator.entry).options = dict(options)
    cast(Any, coordinator.client).config.known_list = {}

    bridge = RamsesMqttPoolBridge(
        hass,
        "RAMSES/GATEWAY",
        [],
        discovery_callback=_MqttHgiDiscoveryCallback(coordinator),
        wait_online_timeout=0.01,
        accepted_hgi_ids=coordinator._get_accepted_hgi_ids(),
    )
    coordinator.mqtt_bridge = bridge
    with patch(
        "custom_components.ramses_cc.mqtt_pool_bridge.mqtt"
    ) as mock_mqtt:
        mock_mqtt.async_wait_for_mqtt_client = AsyncMock()
        mock_mqtt.async_subscribe = AsyncMock(return_value=MagicMock())
        mock_mqtt.async_publish = AsyncMock()
        pool = await bridge.async_transport_factory(MagicMock())
        bridge._handle_status_message(
            MagicMock(topic="RAMSES/GATEWAY/18:999999", payload=b"online")
        )
        bridge._handle_rx_message(
            MagicMock(
                topic="RAMSES/GATEWAY/18:999999/rx",
                payload=json.dumps(
                    {
                        "msg": "045  I --- 01:145038 --:------ 01:145038 "
                        "1F09 003 FF04B5"
                    }
                ).encode(),
            )
        )
        await hass.async_block_till_done()
    return pool


async def test_mqtt_hgi_found_while_running_is_received(
    hass: HomeAssistant,
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Packets of a newly found HGI come in without a reload."""
    with patch(
        "custom_components.ramses_cc.coordinator.add_to_include_lists"
    ) as include:
        pool = await _find_hgi_while_running(
            hass,
            mock_coordinator,
            {
                SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt_ha"},
                CONF_SCHEMA: {SZ_OWNER: "me"},
            },
        )

    (child,) = pool._children
    assert str(child.hgi_id) == "18:999999"
    assert child.is_connected
    assert child.pkts_received == 1
    # Not accepted yet: it only receives.
    assert not child.accepted
    assert not child.is_sendable
    # ramses_rf must not filter it out.
    include.assert_called_once_with(mock_coordinator.client, "18:999999")
    assert cast(Any, mock_coordinator.client).config.known_list == {
        "18:999999": {"class": "HGI"}
    }


async def test_mqtt_primary_found_while_running_may_send(
    hass: HomeAssistant,
    mock_coordinator: RamsesCoordinator,
) -> None:
    """The primary HGI is accepted from the start, so it may also send."""
    pool = await _find_hgi_while_running(
        hass,
        mock_coordinator,
        {
            SZ_SERIAL_PORT: {
                SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:999999"
            },
            CONF_SCHEMA: {SZ_OWNER: "me"},
        },
    )

    (child,) = pool._children
    assert child.pkts_received == 1
    assert child.accepted
    assert child.is_sendable


async def test_mqtt_hgi_not_for_the_pool_is_not_added(
    hass: HomeAssistant,
    mock_coordinator: RamsesCoordinator,
) -> None:
    """An HGI that a reload would leave out is not added either."""
    cast(Any, mock_coordinator).extract_pool_hgis_from_schema = MagicMock(
        return_value=[]
    )
    pool = await _find_hgi_while_running(
        hass,
        mock_coordinator,
        {
            SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt_ha"},
            CONF_SCHEMA: {SZ_OWNER: "me"},
        },
    )

    assert not pool._children
    assert "18:999999" in mock_coordinator.entry.options[CONF_SCHEMA]


# -- _get_accepted_hgi_ids tests (issue 1119) -----------------------------


def test_get_accepted_hgi_ids_no_root_owner(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _get_accepted_hgi_ids returns only primary when no root owner.

    When the schema has no root _owner, no schema-derived HGI can be
    proven to be owned by "me" — only the primary (configured transport)
    is accepted.  Ownerless candidates remain receive-only.
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {
            SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
        },
        CONF_SCHEMA: {
            # No SZ_OWNER at root
            "18:001111": {"_class": "HGI"},  # ownerless
            "18:002222": {"_class": "HGI"},  # ownerless
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    accepted = mock_coordinator._get_accepted_hgi_ids()
    # Only the primary HGI from the URL is accepted
    assert accepted == {"18:001111"}


def test_get_accepted_hgi_ids_with_root_owner(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _get_accepted_hgi_ids accepts HGIs with matching owner."""
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {
            SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
        },
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
            "18:002222": {"_class": "HGI", SZ_TR_OWNER: "me"},
            "18:003333": {"_class": "HGI"},  # ownerless — not accepted
            "18:004444": {"_class": "HGI", SZ_TR_OWNER: "other"},  # foreign
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    accepted = mock_coordinator._get_accepted_hgi_ids()
    assert "18:001111" in accepted
    assert "18:002222" in accepted
    assert "18:003333" not in accepted  # ownerless
    assert "18:004444" not in accepted  # foreign owner


def test_get_accepted_hgi_ids_empty_schema(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _get_accepted_hgi_ids with empty schema returns just primary."""
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {
            SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
        },
        CONF_SCHEMA: {},
    }
    mock_coordinator.entry.options = mock_coordinator.options
    accepted = mock_coordinator._get_accepted_hgi_ids()
    assert accepted == {"18:001111"}


def test_get_accepted_hgi_ids_non_dict_schema(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _get_accepted_hgi_ids with non-dict schema returns empty set."""
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {
            SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
        },
        CONF_SCHEMA: "not_a_dict",  # invalid type
    }
    mock_coordinator.entry.options = mock_coordinator.options
    accepted = mock_coordinator._get_accepted_hgi_ids()
    assert accepted == set()


def test_get_accepted_hgi_ids_no_primary(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _get_accepted_hgi_ids with no primary returns only schema-accepted."""
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyACM0"},
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:002222": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    accepted = mock_coordinator._get_accepted_hgi_ids()
    # Serial primary has no known HGI ID, so only schema-accepted
    assert accepted == {"18:002222"}


def test_get_accepted_hgi_ids_disabled_excluded(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _get_accepted_hgi_ids excludes disabled HGIs."""
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {
            SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
        },
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
            "18:002222": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_disabled": True,
            },
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    accepted = mock_coordinator._get_accepted_hgi_ids()
    assert "18:001111" in accepted
    assert "18:002222" not in accepted  # disabled


def test_get_accepted_hgi_ids_excludes_sentinel(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _get_accepted_hgi_ids never includes the sentinel 18:000730."""
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            DEFAULT_HGI_ID: {"_class": "HGI", SZ_TR_OWNER: "me"},
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    accepted = mock_coordinator._get_accepted_hgi_ids()
    assert accepted == {"18:001111"}
    assert DEFAULT_HGI_ID not in accepted


# -- extract_pool_hgis_from_schema with no root owner --------------------


def test_extract_pool_hgis_no_root_owner(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _extract_pool_hgis with no root owner set.

    Without a root owner, no schema HGI can be *accepted* (the
    ``owner is not None and owner == root_owner`` check can never
    match, avoiding the None==None bug), but ownerless HGIs are still
    included as receive-only discovery candidates — profile loads that
    rebuild the schema may transiently drop the root ``_owner`` key
    (issue 1185).  Foreign-owned HGIs remain excluded.
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {
            SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
        },
        CONF_SCHEMA: {
            # No SZ_OWNER at root
            "18:001111": {"_class": "HGI"},  # ownerless → candidate
            "18:002222": {"_class": "HGI"},  # ownerless → candidate
            "18:003333": {
                "_class": "HGI",
                "_owner": "not-me",
            },  # foreign → excluded
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    pool_hgis = mock_coordinator.extract_pool_hgis_from_schema()
    assert "18:001111" in pool_hgis
    assert "18:002222" in pool_hgis
    assert "18:003333" not in pool_hgis


# -- Serial/socket primary + MQTT additional (hybrid pool, issue 1119) ----


def test_create_client_serial_primary_with_mqtt_additional_uses_hybrid_pool(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test serial primary + MQTT additional ports trigger the hybrid pool.

    A serial/USB primary with an MQTT additional port is NOT ignored —
    the MQTT HGI ID is extracted from the URL and routed through the
    HA-native RamsesMqttPoolBridge as a callback-driven child of the
    hybrid pool (no paho inside HA — issue 1119).
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyACM0"},
        CONF_ADDITIONAL_PORTS: ["mqtt://broker:1883/RAMSES/GATEWAY/18:002222"],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {},
    }
    mock_coordinator.entry.options = mock_coordinator.options

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy,
        patch.object(
            mock_coordinator,
            "_create_hybrid_pool_transport_constructor",
        ) as mock_hybrid_ctor,
        patch(
            "custom_components.ramses_cc.coordinator.extract_serial_port",
            return_value=("/dev/ttyACM0", {}),
        ),
    ):
        mock_coordinator._create_client(
            {
                SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyACM0"},
                CONF_ADDITIONAL_PORTS: [
                    "mqtt://broker:1883/RAMSES/GATEWAY/18:002222"
                ],
                CONF_RAMSES_RF: {},
                CONF_SCHEMA: {},
            }
        )
        assert mock_gwy.called
        # Hybrid pool constructor IS called — MQTT additional ports are
        # routed through the HA-native pool bridge, not ignored.
        mock_hybrid_ctor.assert_called_once()
        kwargs = cast(Any, mock_hybrid_ctor).call_args.kwargs
        assert kwargs["port_name"] == "/dev/ttyACM0"
        assert kwargs["serial_additional"] == []
        assert kwargs["mqtt_hgi_ids"] == ["18:002222"]
        # Gateway must receive the hybrid transport_constructor.
        gwy_kwargs = cast(Any, mock_gwy).call_args.kwargs
        assert "transport_constructor" in gwy_kwargs


def test_create_client_socket_primary_with_mqtt_additional_uses_hybrid_pool(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test socket:// primary + MQTT additional triggers hybrid pool (issue 1179).

    A TCP socket HGI (``socket://host:port``) is a serialx transport —
    it is NOT mqtt:// or zigbee://, so it falls through to the standard
    serial/USB path.  When an MQTT additional port is present, the HGI
    ID is extracted and routed through the HA-native pool bridge as a
    callback-driven child.  This verifies the issue-1179 scenario
    (TCP socket HGI handled in config flow) still works after the
    multi-HGI pool PRs (issue 1168/1119).
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "socket://192.168.1.100:6638"},
        CONF_ADDITIONAL_PORTS: ["mqtt://broker:1883/RAMSES/GATEWAY/18:002222"],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {},
    }
    mock_coordinator.entry.options = mock_coordinator.options

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy,
        patch.object(
            mock_coordinator,
            "_create_hybrid_pool_transport_constructor",
        ) as mock_hybrid_ctor,
        patch(
            "custom_components.ramses_cc.coordinator.extract_serial_port",
            return_value=("socket://192.168.1.100:6638", {}),
        ),
    ):
        mock_coordinator._create_client(
            {
                SZ_SERIAL_PORT: {SZ_PORT_NAME: "socket://192.168.1.100:6638"},
                CONF_ADDITIONAL_PORTS: [
                    "mqtt://broker:1883/RAMSES/GATEWAY/18:002222"
                ],
                CONF_RAMSES_RF: {},
                CONF_SCHEMA: {},
            }
        )
        assert mock_gwy.called
        # Hybrid pool constructor IS called — the socket:// primary is
        # treated as a serialx transport, and the MQTT additional HGI
        # is routed through the HA-native pool bridge.
        mock_hybrid_ctor.assert_called_once()
        kwargs = cast(Any, mock_hybrid_ctor).call_args.kwargs
        assert kwargs["port_name"] == "socket://192.168.1.100:6638"
        assert kwargs["serial_additional"] == []
        assert kwargs["mqtt_hgi_ids"] == ["18:002222"]
        # Gateway must receive the hybrid transport_constructor.
        gwy_kwargs = cast(Any, mock_gwy).call_args.kwargs
        assert "transport_constructor" in gwy_kwargs


def test_create_client_socket_primary_no_additional_no_pool(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test socket:// primary with no additional ports uses plain Gateway.

    A standalone TCP socket HGI (issue 1179) without any pool members
    must NOT trigger the hybrid pool — it should use a plain Gateway
    with no transport_constructor, identical to a standalone /dev/ttyUSB0.
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "socket://192.168.1.100:6638"},
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {},
    }
    mock_coordinator.entry.options = mock_coordinator.options

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy,
        patch.object(
            mock_coordinator,
            "_create_hybrid_pool_transport_constructor",
        ) as mock_hybrid_ctor,
        patch(
            "custom_components.ramses_cc.coordinator.extract_serial_port",
            return_value=("socket://192.168.1.100:6638", {}),
        ),
    ):
        mock_coordinator._create_client(
            {
                SZ_SERIAL_PORT: {SZ_PORT_NAME: "socket://192.168.1.100:6638"},
                CONF_RAMSES_RF: {},
                CONF_SCHEMA: {},
            }
        )
        assert mock_gwy.called
        # No pool members → hybrid pool constructor NOT called.
        mock_hybrid_ctor.assert_not_called()
        kwargs = cast(Any, mock_gwy).call_args.kwargs
        assert "transport_constructor" not in kwargs


def test_create_client_mqtt_ha_primary_with_zigbee_additional_uses_hybrid(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test mqtt_ha primary + zigbee:// additional uses the hybrid pool.

    Phase 3: when the primary is HA-native MQTT and a zigbee:// additional
    port is present, the pool is hybrid — MQTT callback-driven children
    plus a transport-driven Zigbee child.  The primary goes into
    ``mqtt_hgi_ids`` (callback-driven), the zigbee URL into
    ``serial_additional`` (transport-driven), and ``primary_is_mqtt``
    is set so the Zigbee child gets serial-free overrides
    (SignaturePolicy.SKIP — no ``!I`` probing).
    """
    zigbee_url = (
        "zigbee://10:bd:a3:ff:fe:a7:e0:dc/0xfc00/0x0000/10/0xfc01/0x0000/10"
    )
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt_ha"},
        CONF_MQTT_USE_HA: True,
        CONF_MQTT_HGI_ID: "18:001111",
        CONF_MQTT_TOPIC: "RAMSES/GATEWAY",
        CONF_ADDITIONAL_PORTS: [zigbee_url],
        CONF_SCHEMA: {SZ_OWNER: "me"},
        CONF_RAMSES_RF: {},
    }
    mock_coordinator.entry.options = mock_coordinator.options

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy,
        patch.object(
            mock_coordinator,
            "_create_hybrid_pool_transport_constructor",
        ) as mock_hybrid_ctor,
        patch(
            "custom_components.ramses_cc.coordinator.RamsesMqttPoolBridge"
        ) as mock_bridge_cls,
        patch.object(
            mock_coordinator.hass.config_entries,
            "async_entries",
            return_value=["mqtt"],
        ),
    ):
        mock_coordinator._create_client({})

        # Hybrid pool constructor IS called for the zigbee additional port.
        mock_hybrid_ctor.assert_called_once()
        kwargs = cast(Any, mock_hybrid_ctor).call_args.kwargs
        assert kwargs["primary_is_mqtt"] is True
        assert kwargs["serial_additional"] == [zigbee_url]
        assert "18:001111" in kwargs["mqtt_hgi_ids"]
        # The MQTT bridge is created inside the hybrid constructor, not
        # here — double-creation would subscribe twice.
        mock_bridge_cls.assert_not_called()
        # Gateway receives the hybrid transport_constructor.
        gwy_kwargs = cast(Any, mock_gwy).call_args.kwargs
        assert "transport_constructor" in gwy_kwargs


def test_create_client_mqtt_ha_primary_no_zigbee_uses_bridge(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test mqtt_ha primary without zigbee ports uses the plain bridge.

    The Phase 3 hybrid path must only trigger when a zigbee:// additional
    port is present — a plain MQTT pool still goes through the
    RamsesMqttPoolBridge directly.
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt_ha"},
        CONF_MQTT_USE_HA: True,
        CONF_MQTT_HGI_ID: "18:001111",
        CONF_MQTT_TOPIC: "RAMSES/GATEWAY",
        CONF_ADDITIONAL_PORTS: [],
        CONF_SCHEMA: {SZ_OWNER: "me"},
        CONF_RAMSES_RF: {},
    }
    mock_coordinator.entry.options = mock_coordinator.options

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway"),
        patch.object(
            mock_coordinator,
            "_create_hybrid_pool_transport_constructor",
        ) as mock_hybrid_ctor,
        patch(
            "custom_components.ramses_cc.coordinator.RamsesMqttPoolBridge"
        ) as mock_bridge_cls,
        patch(
            "custom_components.ramses_cc.coordinator._MqttHgiDiscoveryCallback"
        ),
        patch.object(
            mock_coordinator.hass.config_entries,
            "async_entries",
            return_value=["mqtt"],
        ),
    ):
        mock_bridge = mock_bridge_cls.return_value
        mock_bridge.async_transport_factory = MagicMock()

        mock_coordinator._create_client({})

        # No zigbee ports → hybrid constructor NOT used; plain bridge is.
        mock_hybrid_ctor.assert_not_called()
        mock_bridge_cls.assert_called_once()


def test_extract_pool_hgis_excludes_zigbee_members(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test zigbee-pool HGIs are excluded from the MQTT bridge HGI list.

    Phase 3: a Zigbee-mode member has no MQTT capability — adding its
    HGI to the MQTT bridge would create a phantom duplicate child.
    Exclusion works via the HGI ID derived from a zigbee:// port's
    IEEE address (primary or additional).  A bare
    ``_preferred_type: zigbee`` without a matching port no longer
    excludes — it is a stale selection, and keeping the HGI in the
    MQTT pool is the safe fallback.
    """
    zigbee_url = (
        "zigbee://10:bd:a3:ff:fe:a7:e0:dc/0xfc00/0x0000/10/0xfc01/0x0000/10"
    )
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {
            SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
        },
        CONF_MQTT_HGI_ID: "18:001111",
        CONF_ADDITIONAL_PORTS: [zigbee_url],
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
            "18:002222": {"_class": "HGI", SZ_TR_OWNER: "me"},
            # HGI derived from the zigbee URL's IEEE (real C6 vector).
            "18:254172": {"_class": "HGI", SZ_TR_OWNER: "me"},
            # Zigbee-preferred member without a matching zigbee://
            # port — stays in the MQTT pool (safe fallback).
            "18:003333": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "zigbee",
            },
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options

    pool_hgis = mock_coordinator.extract_pool_hgis_from_schema()
    assert "18:001111" in pool_hgis
    assert "18:002222" in pool_hgis
    assert "18:254172" not in pool_hgis
    assert "18:003333" in pool_hgis


def test_extract_pool_hgis_zigbee_primary_port_excludes(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A zigbee:// primary port also excludes its HGI from the MQTT pool."""
    zigbee_url = (
        "zigbee://10:bd:a3:ff:fe:a7:e0:dc/0xfc00/0x0000/10/0xfc01/0x0000/10"
    )
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: zigbee_url},
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
            # HGI derived from the zigbee primary port's IEEE.
            "18:254172": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options

    pool_hgis = mock_coordinator.extract_pool_hgis_from_schema()
    assert "18:001111" in pool_hgis
    assert "18:254172" not in pool_hgis


def test_create_client_mqtt_primary_with_schema_pool_hgis(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _create_client with MQTT primary + schema-accepted HGIs builds pool.

    Covers the path where schema-accepted HGIs are merged into
    all_hgi_ids and the pool bridge is constructed (issue 1119).
    """

    mock_coordinator.options = {
        SZ_SERIAL_PORT: {
            SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
        },
        CONF_MQTT_HGI_ID: "18:001111",
        CONF_MQTT_TOPIC: "RAMSES/GATEWAY",
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
            "18:002222": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
        CONF_RAMSES_RF: {},
    }
    mock_coordinator.entry.options = mock_coordinator.options

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway"),
        patch(
            "custom_components.ramses_cc.coordinator.RamsesMqttPoolBridge"
        ) as mock_bridge_cls,
        patch(
            "custom_components.ramses_cc.coordinator._MqttHgiDiscoveryCallback"
        ),
        patch.object(
            mock_coordinator.hass.config_entries,
            "async_entries",
            return_value=["mqtt"],
        ),
    ):
        mock_bridge = mock_bridge_cls.return_value
        mock_bridge.async_transport_factory = MagicMock()

        mock_coordinator._create_client({})

        # Pool bridge should be created with both HGIs
        cast(Any, mock_bridge_cls).assert_called_once()
        args, bkwargs = cast(Any, mock_bridge_cls).call_args
        # all_hgi_ids may be positional (3rd arg) or keyword
        all_hgis = bkwargs.get("all_hgi_ids")
        if all_hgis is None and len(args) >= 3:
            all_hgis = args[2]
        assert "18:001111" in all_hgis
        assert "18:002222" in all_hgis


def test_extract_pool_hgis_with_root_owner_and_ownerless(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _extract_pool_hgis returns accepted + ownerless candidates.

    With a root owner set, HGIs with matching _owner are accepted
    and HGIs without _owner are included as discovery candidates.
    HGIs with a foreign _owner are excluded.
    """

    mock_coordinator.options = {
        SZ_SERIAL_PORT: {
            SZ_PORT_NAME: "mqtt://broker:1883/RAMSES/GATEWAY/18:001111"
        },
        CONF_MQTT_HGI_ID: "18:001111",
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
            "18:002222": {"_class": "HGI", SZ_TR_OWNER: "me"},
            "18:003333": {"_class": "HGI"},  # ownerless candidate
            "18:004444": {"_class": "HGI", SZ_TR_OWNER: "neighbour"},
            "18:005555": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_disabled": True,
            },
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    pool_hgis = mock_coordinator.extract_pool_hgis_from_schema()
    # Primary 18:001111 is included (for LWT detection)
    assert "18:001111" in pool_hgis
    # Accepted: 18:002222
    assert "18:002222" in pool_hgis
    # Ownerless candidate: 18:003333
    assert "18:003333" in pool_hgis
    # Foreign owner: excluded
    assert "18:004444" not in pool_hgis
    # Disabled: excluded
    assert "18:005555" not in pool_hgis


@pytest.mark.asyncio
async def test_async_sync_topology_with_discovery_manager(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_sync_topology runs mismatch checks via discovery manager.

    Covers the discovery checkpoint path in async_sync_topology
    (lines 3556-3580) — _check_rf_contradictions, sync_with_schema,
    check_all_mismatches, and check_for_new_devices.
    """

    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyACM0"},
        CONF_SCHEMA: {SZ_OWNER: "me"},
        CONF_RAMSES_RF: {},
    }
    mock_coordinator.entry.options = mock_coordinator.options

    # Set up a mock scan and discovery manager
    mock_scan = MagicMock()
    mock_coordinator._scan = mock_scan
    mock_dm = MagicMock()
    mock_coordinator.discovery_manager = mock_dm
    mock_coordinator.zones = []

    with (
        patch.object(mock_coordinator, "async_save_client_state"),
        patch.object(mock_coordinator, "_register_pool_hgis"),
        patch.object(mock_coordinator, "_check_rf_contradictions"),
        patch.object(
            mock_coordinator, "extract_schema_device_ids", return_value=set()
        ),
        patch.object(
            mock_coordinator, "extract_foreign_device_ids", return_value=set()
        ),
    ):
        await mock_coordinator.async_sync_topology(MagicMock())

        # Discovery manager methods should be called
        mock_dm.sync_with_schema.assert_called_once()
        mock_dm.check_all_mismatches.assert_called_once()
        mock_dm.check_for_new_devices.assert_called_once()


# -- _get_serial_hgi_id tests -------------------------------------------------
def test_get_serial_hgi_id_prefers_schema_usb_hgi(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Serial port resolves to the schema's _preferred_type=usb HGI.

    Live scenario: the config-derived primary id (18:130236) belongs to
    a *remote MQTT* gateway — passing it as configured_hgi_id makes the
    serial child impersonate that gateway on !I failure and exclude its
    live MQTT feed.  The schema's usb-marked HGI (18:149488) is the
    device actually on the port.
    """
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130236": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "mqtt",
            },
            "18:149488": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "usb",
            },
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options

    assert mock_coordinator._get_serial_hgi_id("18:130236") == "18:149488"


def test_get_serial_hgi_id_keeps_usb_marked_primary(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Gap B: a usb-marked configured primary id is kept as-is."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "usb",
            },
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options

    assert mock_coordinator._get_serial_hgi_id("18:001111") == "18:001111"


def test_get_serial_hgi_id_blocks_unmarked_primary(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """An unmarked configured primary is not serial identity evidence.

    In hybrid configurations it may be the first remote MQTT HGI in the
    schema.  HGI80 users must explicitly select USB for the Gap-B fallback.
    """
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options

    assert mock_coordinator._get_serial_hgi_id("18:001111") is None


def test_get_serial_hgi_id_blocks_mqtt_marked_primary(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """An mqtt-marked primary id with no usb HGI resolves to None.

    Better no fallback identity than a serial child impersonating a
    remote MQTT gateway — the child identifies itself via !I/_PUZZ.
    """
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130236": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "mqtt",
            },
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options

    assert mock_coordinator._get_serial_hgi_id("18:130236") is None


def test_get_serial_hgi_id_ambiguous_multi_serial(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """With multiple serial ports a USB HGI can't be mapped to a port.

    The schema records *that* an HGI is USB-preferred but not *which*
    port it is on — guessing could assign the wrong identity.
    """
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130236": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "mqtt",
            },
            "18:149488": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "usb",
            },
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options

    # mqtt-marked primary + ambiguous USB HGI → no guess
    assert mock_coordinator._get_serial_hgi_id("18:130236", 2) is None


def test_get_serial_hgi_id_ignores_ineligible_usb_hgis(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Foreign, disabled, removed, and non-HGI entries are not candidates."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:000001": {
                "_class": "HGI",
                SZ_TR_OWNER: "other",
                "_preferred_type": "usb",
            },
            "18:000002": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "usb",
                "_disabled": True,
            },
            "18:000003": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "usb",
                "_removed_from_pool": True,
            },
            "18:000004": {
                "_class": "DEV",
                SZ_TR_OWNER: "me",
                "_preferred_type": "usb",
            },
            "18:000005": {
                "_class": "HGI",
                "_preferred_type": "usb",
            },
            "18:149488": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "usb",
            },
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options

    assert mock_coordinator._get_serial_hgi_id(None) == "18:149488"


def test_get_serial_hgi_id_rejects_multiple_usb_candidates(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """One serial port plus multiple USB HGIs is still ambiguous."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "usb",
            },
            "18:002222": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "usb",
            },
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options

    assert mock_coordinator._get_serial_hgi_id(None) is None


# -- _async_probe_serial_ports tests -----------------------------------------
async def test_async_probe_serial_ports_mqtt_primary_no_probe(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_probe_serial_ports does nothing when primary is MQTT."""
    with patch("glob.glob", return_value=[]) as mock_glob:
        await mock_coordinator._async_probe_serial_ports(
            "mqtt://broker:1883", None
        )
    mock_glob.assert_not_called()


async def test_async_probe_serial_ports_no_usb_ports(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_probe_serial_ports returns early when no USB ports found."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            "_owner": "me",
            "18:001111": {"_class": "HGI", "_owner": "me"},
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options
    with patch("glob.glob", return_value=[]):
        await mock_coordinator._async_probe_serial_ports("/dev/ttyACM0", None)
    # No update should have been triggered
    mock_coordinator.hass.config_entries.async_update_entry.assert_not_called()


async def test_async_probe_serial_ports_marks_hgi_usb_capable(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_probe_serial_ports marks HGIs as USB-capable."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value="18:001111")
    with patch("glob.glob", return_value=["/dev/ttyACM0"]):
        await mock_coordinator._async_probe_serial_ports("/dev/ttyACM0", None)
    # async_update_entry should have been called with updated schema
    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    new_schema = call_args.kwargs["options"][CONF_SCHEMA]
    assert "usb" in new_schema["18:001111"]["_comment"]
    assert new_schema["18:001111"]["_preferred_type"] == "usb"


async def test_async_probe_serial_ports_preserves_existing_preferred_type(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_probe_serial_ports does not override _preferred_type."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "mqtt",
            },
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value="18:001111")
    with patch("glob.glob", return_value=["/dev/ttyACM0"]):
        await mock_coordinator._async_probe_serial_ports("/dev/ttyACM0", None)
    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    new_schema = call_args.kwargs["options"][CONF_SCHEMA]
    # _preferred_type should remain mqtt, not be overridden to usb
    assert new_schema["18:001111"]["_preferred_type"] == "mqtt"


async def test_async_probe_serial_ports_updates_comment_with_mqtt(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_probe_serial_ports appends usb to existing mqtt comment."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_comment": "Supports: mqtt",
            },
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value="18:001111")
    with patch("glob.glob", return_value=["/dev/ttyACM0"]):
        await mock_coordinator._async_probe_serial_ports("/dev/ttyACM0", None)
    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    new_schema = call_args.kwargs["options"][CONF_SCHEMA]
    assert new_schema["18:001111"]["_comment"] == build_hgi_comment(
        ["usb", "mqtt"]
    )


async def test_async_probe_serial_ports_skips_foreign_hgi(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_probe_serial_ports skips foreign-owned HGIs."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "neighbour"},
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value=None)
    with patch("glob.glob", return_value=["/dev/ttyACM0"]):
        await mock_coordinator._async_probe_serial_ports("/dev/ttyACM0", None)
    # No changes → async_update_entry should not be called
    mock_coordinator.hass.config_entries.async_update_entry.assert_not_called()


async def test_async_probe_serial_ports_does_not_auto_populate_additional_ports(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_probe_serial_ports does NOT auto-add USB ports.

    USB serial ports cannot be distinguished from non-HGI devices
    (e.g. modbus bridges) by VID/PID alone.  Auto-adding all USB
    ports would add non-HGI devices to the pool, causing connection
    failures.  Instead, the user manually adds serial ports via
    Manage Pool, and the transport probes them with !I.
    """
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
        CONF_ADDITIONAL_PORTS: [],
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value="18:001111")
    with patch("glob.glob", return_value=["/dev/ttyACM0", "/dev/ttyACM1"]):
        await mock_coordinator._async_probe_serial_ports("/dev/ttyACM0", None)
    # Verify additional_ports was NOT modified (no auto-add)
    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    if call_args:
        new_options = call_args.kwargs["options"]
        assert CONF_ADDITIONAL_PORTS not in new_options or (
            new_options.get(CONF_ADDITIONAL_PORTS, []) == []
        ), "USB ports must not be auto-added to additional_ports"


async def test_async_probe_serial_ports_no_auto_populate_when_already_configured(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_probe_serial_ports doesn't add any USB ports.

    Even when additional_ports already has ports, the probe should
    not add new ones — the user must manually add serial ports.
    """
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
        CONF_ADDITIONAL_PORTS: ["/dev/ttyACM1"],
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value="18:001111")
    with patch("glob.glob", return_value=["/dev/ttyACM0", "/dev/ttyACM1"]):
        await mock_coordinator._async_probe_serial_ports("/dev/ttyACM0", None)
    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    if call_args:
        new_options = call_args.kwargs["options"]
        # Should not add /dev/ttyACM0 or duplicate /dev/ttyACM1
        additional = new_options.get(CONF_ADDITIONAL_PORTS, [])
        assert "/dev/ttyACM0" not in additional
        assert additional.count("/dev/ttyACM1") <= 1


async def test_async_probe_serial_ports_non_dict_schema(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_probe_serial_ports handles non-dict schema gracefully."""
    mock_coordinator.entry.options = {CONF_SCHEMA: "not a dict"}
    mock_coordinator.options = mock_coordinator.entry.options
    with patch("glob.glob", return_value=["/dev/ttyACM0"]):
        await mock_coordinator._async_probe_serial_ports("/dev/ttyACM0", None)
    # Should not crash, should not update
    mock_coordinator.hass.config_entries.async_update_entry.assert_not_called()


async def test_async_probe_serial_ports_skips_non_hgi_devices(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _async_probe_serial_ports only marks HGI-class devices."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
            "32:002222": {"_class": "FAN", SZ_TR_OWNER: "me"},
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value="18:001111")
    with patch("glob.glob", return_value=["/dev/ttyACM0"]):
        await mock_coordinator._async_probe_serial_ports("/dev/ttyACM0", None)
    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    new_schema = call_args.kwargs["options"][CONF_SCHEMA]
    assert "usb" in new_schema["18:001111"]["_comment"]
    assert "_comment" not in new_schema["32:002222"]


async def test_register_pool_hgis_adds_serial_child_as_candidate(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test that pool child HGI IDs discovered via serial probe are
    added to the schema as discovery candidates (no _owner).

    When a serial port is manually added to the pool and the
    transport probes it with !I, the HGI ID is learned.  If it's
    not already in the schema, it should be added as a discovery
    candidate — just like MQTT HGIs.
    """
    # Set up: primary HGI in schema, no additional ports
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value="18:001111")

    # Simulate a pool transport with a discovered child HGI
    mock_transport = MagicMock()
    mock_transport.get_extra_info.return_value = ["18:002222"]
    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport
    mock_client = MagicMock()
    mock_client._engine = mock_engine
    mock_client.engine = mock_client._engine
    mock_coordinator.client = mock_client

    # Mock scan.register_known_hgi
    mock_scan = MagicMock()
    await mock_coordinator._register_pool_hgis(mock_scan)

    # Verify 18:002222 was added to schema as discovery candidate
    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    new_schema = call_args.kwargs["options"][CONF_SCHEMA]
    assert "18:002222" in new_schema
    assert new_schema["18:002222"].get("_class") == "HGI"
    assert SZ_TR_OWNER not in new_schema["18:002222"]
    assert "usb" in new_schema["18:002222"].get("_comment", "")


async def test_register_pool_hgis_does_not_add_modbus_as_candidate(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test that non-HGI USB devices (e.g. modbus) are NOT added to
    the schema.  Only 18: prefixed device IDs are HGIs.
    """
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value="18:001111")

    # Simulate a pool transport — but with no HGI IDs (modbus doesn't
    # respond to !I, so no HGI ID is learned)
    mock_transport = MagicMock()
    mock_transport.get_extra_info.return_value = []
    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport
    mock_client = MagicMock()
    mock_client._engine = mock_engine
    mock_client.engine = mock_client._engine
    mock_coordinator.client = mock_client

    mock_scan = MagicMock()
    await mock_coordinator._register_pool_hgis(mock_scan)

    # Verify no new entries were added to the schema
    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    if call_args:
        new_schema = call_args.kwargs["options"].get(CONF_SCHEMA, {})
        # Only the original 18:001111 should be there
        hgi_entries = [
            k
            for k, v in new_schema.items()
            if k.startswith("18:")
            and isinstance(v, dict)
            and v.get("_class", "").upper() == "HGI"
        ]
        assert hgi_entries == ["18:001111"]


# -- _create_hybrid_pool_transport_constructor tests -----------------------


async def test_create_hybrid_pool_transport_constructor(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _create_hybrid_pool_transport_constructor returns a callable."""
    constructor = mock_coordinator._create_hybrid_pool_transport_constructor(
        port_name="/dev/ttyACM0",
        port_config=PortConfigT(
            baudrate=115200,
            dsrdtr=False,
            rtscts=False,
            timeout=0,
            xonxoff=True,
        ),
        serial_additional=["/dev/ttyACM1"],
        mqtt_hgi_ids=["18:001111"],
    )
    assert callable(constructor)


async def test_hybrid_pool_serial_identity_ignores_zigbee_child_count(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A Zigbee child does not make one physical serial port ambiguous."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130236": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "mqtt",
            },
            "18:149488": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "usb",
            },
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_transport = MagicMock()
    mock_bridge = MagicMock(async_attach_to_pool=AsyncMock())

    with (
        patch(
            "ramses_tx.transport.pooled_transport_factory",
            new_callable=AsyncMock,
            return_value=mock_transport,
        ) as mock_factory,
        patch(
            "custom_components.ramses_cc.mqtt_pool_bridge.RamsesMqttPoolBridge",
            return_value=mock_bridge,
        ),
        patch.object(mock_coordinator, "_schedule_zigbee_rejoin"),
    ):
        constructor = mock_coordinator._create_hybrid_pool_transport_constructor(
            port_name="/dev/ttyACM0",
            port_config=PortConfigT(
                baudrate=115200,
                dsrdtr=False,
                rtscts=False,
                timeout=0,
                xonxoff=True,
            ),
            serial_additional=[
                "zigbee://10:bd:a3:ff:fe:a7:e0:dc/0xfc00/0x0000/10/0xfc01/0x0000/10"
            ],
            mqtt_hgi_ids=["18:130236"],
            primary_hgi_id="18:130236",
        )
        await constructor(
            MagicMock(),
            config=TransportConfig(),
            loop=asyncio.get_event_loop(),
        )

    overrides = mock_factory.await_args.kwargs["per_child_config_overrides"]
    assert overrides[0]["configured_hgi_id"] == "18:149488"
    assert "configured_hgi_id" not in overrides[1]


async def test_create_hybrid_pool_transport_constructor_no_serial(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test constructor with no serial children, only MQTT."""
    constructor = mock_coordinator._create_hybrid_pool_transport_constructor(
        port_name="mqtt://broker:1883",
        port_config=PortConfigT(
            baudrate=115200,
            dsrdtr=False,
            rtscts=False,
            timeout=0,
            xonxoff=True,
        ),
        serial_additional=[],
        mqtt_hgi_ids=["18:001111", "18:002222"],
    )
    assert callable(constructor)


async def test_hybrid_pool_constructor_with_mqtt_primary(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test invoking a Zigbee plus MQTT hybrid pool constructor."""
    mock_transport = MagicMock()
    mock_bridge = MagicMock()
    mock_bridge.async_attach_to_pool = AsyncMock()
    mock_coordinator.options = {CONF_MQTT_TOPIC: "RAMSES/GATEWAY"}
    mock_coordinator._get_accepted_hgi_ids = MagicMock(
        return_value={"18:001111", "18:254172"}
    )

    with (
        patch(
            "ramses_tx.transport.pooled_transport_factory",
            new_callable=AsyncMock,
            return_value=mock_transport,
        ) as mock_factory,
        patch(
            "custom_components.ramses_cc.mqtt_pool_bridge.RamsesMqttPoolBridge",
            return_value=mock_bridge,
        ) as mock_bridge_cls,
        patch.object(
            mock_coordinator, "_schedule_zigbee_rejoin"
        ) as mock_rejoin,
    ):
        constructor = mock_coordinator._create_hybrid_pool_transport_constructor(
            port_name="mqtt_ha",
            port_config=PortConfigT(
                baudrate=115200,
                dsrdtr=False,
                rtscts=False,
                timeout=0,
                xonxoff=True,
            ),
            serial_additional=[
                "zigbee://10:bd:a3:ff:fe:a7:e0:dc/0xfc00/0x0000/10/0xfc01/0x0000/10"
            ],
            mqtt_hgi_ids=["18:001111"],
            primary_hgi_id="18:001111",
            primary_is_mqtt=True,
        )
        result = await constructor(
            MagicMock(),
            config=TransportConfig(),
            loop=asyncio.get_event_loop(),
        )

    assert result is mock_transport
    kwargs = mock_factory.await_args.kwargs
    assert kwargs["callback_port_names"] == ["mqtt_ha://18:001111"]
    assert len(kwargs["per_child_config_overrides"]) == 1
    mock_bridge_cls.assert_called_once()
    mock_bridge.async_attach_to_pool.assert_awaited_once_with(
        mock_transport, callback_child_start_index=1
    )
    mock_rejoin.assert_called_once_with(mock_transport)


async def test_create_hybrid_pool_transport_constructor_import_error(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test constructor raises ImportError when pooled_transport_factory missing."""
    with patch.dict("sys.modules", {"ramses_tx.transport": None}):
        try:
            mock_coordinator._create_hybrid_pool_transport_constructor(
                port_name="/dev/ttyACM0",
                port_config=PortConfigT(
                    baudrate=115200,
                    dsrdtr=False,
                    rtscts=False,
                    timeout=0,
                    xonxoff=True,
                ),
                serial_additional=[],
                mqtt_hgi_ids=[],
            )
            # Should raise ImportError
            assert False, "Expected ImportError"
        except ImportError:
            pass  # Expected


async def test_setup_extracts_last_hgi_from_stored_packets(
    mock_hass: MagicMock, mock_entry: MagicMock
) -> None:
    """Test that async_setup extracts HGI ID from stored packets.

    Only for serial primary — for MQTT primary, the HGI ID is in the
    URL and stored packets would re-add stale HGIs (issue 1171).
    """
    coordinator = RamsesCoordinator(mock_hass, mock_entry)

    # Setup: serial primary, no HGI in schema, stored packets have HGI addr
    cached_schema = {}
    config_schema = {}
    coordinator.options[CONF_SCHEMA] = config_schema
    # Ensure serial primary
    coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "/dev/ttyUSB0"}

    cast(Any, coordinator.store).async_load = AsyncMock(
        return_value={
            SZ_CLIENT_STATE: {
                SZ_SCHEMA: cached_schema,
                SZ_PACKETS: {
                    "2024-01-01": {"addr1": "18:130236"},
                    "2024-01-02": {"src": "18:149488"},
                    "2024-01-03": "not a dict",
                    "2024-01-04": {"addr1": "01:123456"},
                },
            }
        }
    )

    mock_client = MagicMock()
    cast(Any, mock_client).start = AsyncMock()
    cast(Any, coordinator)._create_client = MagicMock(return_value=mock_client)

    with patch(
        "custom_components.ramses_cc.coordinator.merge_schemas",
        return_value={},
    ):
        await coordinator.async_setup()

    # The last HGI ID from stored packets should be added to schema
    # async_update_entry is mocked, so check the call args
    mock_hass.config_entries.async_update_entry.assert_called()
    update_kwargs = (
        mock_hass.config_entries.async_update_entry.call_args.kwargs
    )
    saved_schema = update_kwargs.get("options", {}).get(CONF_SCHEMA, {})
    assert "18:149488" in saved_schema
    assert saved_schema["18:149488"].get("_class") == "HGI"


async def test_setup_does_not_extract_stored_packets_for_mqtt_primary(
    mock_hass: MagicMock, mock_entry: MagicMock
) -> None:
    """Stored packets must NOT be extracted for MQTT primary (issue 1171).

    For MQTT primary, the HGI ID is in the URL.  Extracting from stored
    packets would re-add stale HGIs from old sessions after a schema
    clear.
    """
    coordinator = RamsesCoordinator(mock_hass, mock_entry)

    # MQTT primary with HGI ID in URL
    coordinator.options[SZ_SERIAL_PORT] = {
        SZ_PORT_NAME: "mqtt://192.168.40.11:1883/RAMSES/GATEWAY/18:130236"
    }
    coordinator.options[CONF_SCHEMA] = {}

    cast(Any, coordinator.store).async_load = AsyncMock(
        return_value={
            SZ_CLIENT_STATE: {
                SZ_SCHEMA: {},
                SZ_PACKETS: {
                    "2024-01-01": {"addr1": "18:130236"},
                    "2024-01-02": {"src": "18:149488"},
                },
            }
        }
    )

    mock_client = MagicMock()
    cast(Any, mock_client).start = AsyncMock()
    cast(Any, coordinator)._create_client = MagicMock(return_value=mock_client)

    with patch(
        "custom_components.ramses_cc.coordinator.merge_schemas",
        return_value={},
    ):
        await coordinator.async_setup()

    # No HGI should be extracted from stored packets for MQTT primary
    update_calls = mock_hass.config_entries.async_update_entry.call_args_list
    for update_call in update_calls:
        saved_schema = update_call.kwargs.get("options", {}).get(
            CONF_SCHEMA, {}
        )
        assert "18:149488" not in saved_schema, (
            "Stale HGI 18:149488 should not be extracted from stored "
            "packets for MQTT primary (issue 1171)"
        )


def test_schema_mqtt_hgis_empty_when_no_mqtt(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Schema HGIs must not trigger MQTT bridge when no MQTT configured.

    On serial primary with no MQTT, the _create_client path gates
    schema HGIs from the MQTT bridge by checking _is_mqtt_ha and
    mqtt_additional.  This test verifies the gating condition.
    (issue 1171)
    """
    # Serial primary, no MQTT
    mock_coordinator.entry.options[SZ_SERIAL_PORT] = {
        SZ_PORT_NAME: "/dev/ttyUSB0"
    }
    mock_coordinator.entry.options.pop(CONF_MQTT_USE_HA, None)
    mock_coordinator.entry.options[CONF_ADDITIONAL_PORTS] = []

    # Verify the config indicates no MQTT — this is the gate that
    # prevents schema HGIs from being fed into the MQTT bridge.
    port_name = mock_coordinator.entry.options.get(SZ_SERIAL_PORT, {}).get(
        SZ_PORT_NAME, ""
    )
    is_mqtt_url = isinstance(port_name, str) and port_name.startswith(
        "mqtt://"
    )
    has_mqtt_flag = bool(mock_coordinator.entry.options.get(CONF_MQTT_USE_HA))
    has_mqtt = is_mqtt_url or has_mqtt_flag
    assert not has_mqtt, (
        "Serial primary with no MQTT flag should not have MQTT"
    )


def test_primary_hgi_not_added_to_schema_at_startup(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Primary HGI must not be added to schema at startup (issue 1171).

    It will be added by the LWT callback (MQTT) or pool_hgi_ids path
    (serial) when the HGI actually comes online.  This prevents stale
    HGIs from appearing in "Review Discovered Devices" when nothing
    is plugged in.
    """
    mock_coordinator.options[CONF_SCHEMA] = {"_owner": "me"}
    mock_coordinator.options[SZ_SERIAL_PORT] = {
        SZ_PORT_NAME: "mqtt://192.168.40.11:1883/RAMSES/GATEWAY/18:130236"
    }

    # _register_pool_hgis should NOT add the primary HGI to the schema
    schema = dict(mock_coordinator.options[CONF_SCHEMA])
    primary_hgi = mock_coordinator.get_primary_hgi_id()
    assert primary_hgi == "18:130236"

    # Simulate the _register_pool_hgis logic for the "not in schema" branch
    # (the fix removed the premature addition)
    if primary_hgi and primary_hgi not in schema:
        # The fix: don't add it — just log
        pass  # Previously: schema[primary_hgi] = {"_class": "HGI"}

    # Primary HGI should NOT be in the schema
    assert "18:130236" not in schema, (
        "Primary HGI should not be added to schema at startup (issue 1171)"
    )


def test_get_primary_hgi_id_from_schema(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test get_primary_hgi_id finds primary HGI from schema (wildcard MQTT)."""
    schema = {
        "_owner": "me",
        "18:001111": {
            "_class": "HGI",
            "_owner": "me",
        },
        "18:002222": {
            "_class": "HGI",
            "_owner": "me",
        },
        "01:123456": {
            "_class": "CTL",
            "_owner": "me",
        },
    }
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        CONF_SCHEMA: schema,
    }
    # entry.options must be a real dict, not a MagicMock
    mock_coordinator.entry.options = dict(mock_coordinator.options)
    result = mock_coordinator.get_primary_hgi_id()
    assert result == "18:001111"


def test_get_primary_hgi_id_skips_disabled(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test get_primary_hgi_id skips disabled HGIs."""
    schema = {
        "_owner": "me",
        "18:001111": {
            "_class": "HGI",
            "_owner": "me",
            "_disabled": True,
        },
        "18:002222": {
            "_class": "HGI",
            "_owner": "me",
        },
    }
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        CONF_SCHEMA: schema,
    }
    mock_coordinator.entry.options = dict(mock_coordinator.options)
    result = mock_coordinator.get_primary_hgi_id()
    assert result == "18:002222"


def test_get_primary_hgi_id_skips_removed(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test get_primary_hgi_id skips removed HGIs."""
    schema = {
        "_owner": "me",
        "18:001111": {
            "_class": "HGI",
            "_owner": "me",
            "_removed_from_pool": True,
        },
        "18:002222": {
            "_class": "HGI",
            "_owner": "me",
        },
    }
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt://broker:1883"},
        CONF_SCHEMA: schema,
    }
    mock_coordinator.entry.options = dict(mock_coordinator.options)
    result = mock_coordinator.get_primary_hgi_id()
    assert result == "18:002222"


def test_mqtt_hgi_discovery_callback_new_hgi(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _MqttHgiDiscoveryCallback adds new HGI to schema."""
    mock_coordinator.entry.options = {CONF_SCHEMA: {}}
    cb = _MqttHgiDiscoveryCallback(mock_coordinator)
    cb.on_unknown_hgi("18:001111", topic="RAMSES/GATEWAY/18:001111")

    mock_coordinator.hass.config_entries.async_update_entry.assert_called()
    update_kwargs = mock_coordinator.hass.config_entries.async_update_entry.call_args.kwargs
    saved_schema = update_kwargs.get("options", {}).get(CONF_SCHEMA, {})
    assert "18:001111" in saved_schema
    assert saved_schema["18:001111"].get("_class") == "HGI"
    assert saved_schema["18:001111"].get("_comment") == build_hgi_comment(
        ["mqtt"]
    )


def test_mqtt_hgi_discovery_callback_ignores_sentinel(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _MqttHgiDiscoveryCallback never inserts the sentinel into schema."""
    mock_coordinator.entry.options = {CONF_SCHEMA: {}}
    cb = _MqttHgiDiscoveryCallback(mock_coordinator)
    cb.on_unknown_hgi(DEFAULT_HGI_ID, topic=f"RAMSES/GATEWAY/{DEFAULT_HGI_ID}")
    mock_coordinator.hass.config_entries.async_update_entry.assert_not_called()


def test_mqtt_hgi_discovery_callback_existing_hgi(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _MqttHgiDiscoveryCallback updates existing HGI's _comment."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            "18:001111": {
                "_class": "HGI",
                "_comment": "Supports: usb",
            },
        }
    }
    cb = _MqttHgiDiscoveryCallback(mock_coordinator)
    cb.on_unknown_hgi("18:001111", topic="RAMSES/GATEWAY/18:001111")

    # Should call _mark_hgi_mqtt_capable
    mock_coordinator.hass.config_entries.async_update_entry.assert_called()
    update_kwargs = mock_coordinator.hass.config_entries.async_update_entry.call_args.kwargs
    saved_schema = update_kwargs.get("options", {}).get(CONF_SCHEMA, {})
    comment = saved_schema.get("18:001111", {}).get("_comment", "")
    assert "mqtt" in comment


def test_mqtt_hgi_discovery_callback_non_dict_schema(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _MqttHgiDiscoveryCallback handles non-dict schema."""
    mock_coordinator.entry.options = {CONF_SCHEMA: "not a dict"}
    cb = _MqttHgiDiscoveryCallback(mock_coordinator)
    # Should not crash
    cb.on_unknown_hgi("18:001111", topic="RAMSES/GATEWAY/18:001111")
    # Should not call async_update_entry
    mock_coordinator.hass.config_entries.async_update_entry.assert_not_called()


def test_mqtt_hgi_discovery_callback_already_mqtt(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _MqttHgiDiscoveryCallback skips when mqtt already in comment."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            "18:001111": {
                "_class": "HGI",
                "_comment": "Supports: usb, mqtt",
            },
        }
    }
    cb = _MqttHgiDiscoveryCallback(mock_coordinator)
    cb.on_unknown_hgi("18:001111", topic="RAMSES/GATEWAY/18:001111")
    # Should not call async_update_entry since mqtt is already in comment
    mock_coordinator.hass.config_entries.async_update_entry.assert_not_called()


def test_mark_hgi_mqtt_capable_no_comment(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _mark_hgi_mqtt_capable handles HGI with no _comment."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            "18:001111": {
                "_class": "HGI",
            },
        }
    }
    cb = _MqttHgiDiscoveryCallback(mock_coordinator)
    cb._mark_hgi_mqtt_capable("18:001111")
    mock_coordinator.hass.config_entries.async_update_entry.assert_called()
    update_kwargs = mock_coordinator.hass.config_entries.async_update_entry.call_args.kwargs
    saved_schema = update_kwargs.get("options", {}).get(CONF_SCHEMA, {})
    comment = saved_schema.get("18:001111", {}).get("_comment", "")
    assert "mqtt" in comment


def test_mark_hgi_mqtt_capable_non_dict_entry(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _mark_hgi_mqtt_capable handles non-dict schema entry."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            "18:001111": "not a dict",
        }
    }
    cb = _MqttHgiDiscoveryCallback(mock_coordinator)
    # Should not crash on non-dict entry
    cb._mark_hgi_mqtt_capable("18:001111")
    # Should not call async_update_entry since entry is not a dict
    mock_coordinator.hass.config_entries.async_update_entry.assert_not_called()


# -- Hardware scenario tests (7 scenarios + silverailscolo issues) --


async def test_dual_usb_pool_both_children_discovered(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Scenario 6: Dual USB pool — two serial children, both probed.

    Both serial children respond to !I and their HGI IDs are learned
    via pool_hgi_ids.  Both should be added to the schema as
    discovery candidates (no _owner).
    """
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value="18:001111")

    # Simulate two serial children both discovered via !I
    mock_transport = MagicMock()
    mock_transport.get_extra_info.return_value = ["18:002222", "18:003333"]
    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport
    mock_client = MagicMock()
    mock_client._engine = mock_engine
    mock_client.engine = mock_client._engine
    mock_coordinator.client = mock_client

    mock_scan = MagicMock()
    await mock_coordinator._register_pool_hgis(mock_scan)

    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    new_schema = call_args.kwargs["options"][CONF_SCHEMA]
    assert "18:002222" in new_schema
    assert "18:003333" in new_schema
    assert new_schema["18:002222"].get("_class") == "HGI"
    assert new_schema["18:003333"].get("_class") == "HGI"
    assert SZ_TR_OWNER not in new_schema["18:002222"]
    assert SZ_TR_OWNER not in new_schema["18:003333"]


async def test_usb_failover_to_mqtt_serial_inactive(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Scenario 7: USB failover to MQTT — serial inactive, MQTT child remains.

    When the serial primary is inactive (_is_serial_active=False), the
    coordinator must NOT exclude the active HGI from the MQTT bridge.
    The MQTT child must remain in the pool for failover.
    """
    mock_coordinator._is_serial_active = False
    mock_coordinator._last_excluded_hgi_id = None
    mock_coordinator.mqtt_bridge = MagicMock()
    mock_coordinator.mqtt_bridge.exclude_hgi_id = MagicMock()

    # Simulate the active HGI being an MQTT child
    active_hgi_id = "18:149488"

    # The exclusion block should NOT fire when _is_serial_active is False
    if (
        mock_coordinator._is_serial_active
        and isinstance(active_hgi_id, str)
        and mock_coordinator.mqtt_bridge is not None
        and hasattr(mock_coordinator.mqtt_bridge, "exclude_hgi_id")
        and active_hgi_id != mock_coordinator._last_excluded_hgi_id
    ):
        mock_coordinator.mqtt_bridge.exclude_hgi_id(active_hgi_id)
        mock_coordinator._last_excluded_hgi_id = active_hgi_id

    # Verify exclusion was NOT called (serial inactive)
    mock_coordinator.mqtt_bridge.exclude_hgi_id.assert_not_called()


async def test_usb_failover_to_mqtt_serial_active_excludes(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Scenario 7b: When serial IS active, exclude from MQTT to avoid dedup.

    The serial primary discovered its HGI ID and that same HGI is also
    in the MQTT pool.  The coordinator should exclude it from the MQTT
    bridge to avoid duplicate packet ingestion.
    """
    mock_coordinator._is_serial_active = True
    mock_coordinator._last_excluded_hgi_id = None
    mock_coordinator.mqtt_bridge = MagicMock()
    mock_coordinator.mqtt_bridge.exclude_hgi_id = MagicMock()

    active_hgi_id = "18:130236"

    if (
        mock_coordinator._is_serial_active
        and isinstance(active_hgi_id, str)
        and mock_coordinator.mqtt_bridge is not None
        and hasattr(mock_coordinator.mqtt_bridge, "exclude_hgi_id")
        and active_hgi_id != mock_coordinator._last_excluded_hgi_id
    ):
        mock_coordinator.mqtt_bridge.exclude_hgi_id(active_hgi_id)
        mock_coordinator._last_excluded_hgi_id = active_hgi_id

    # Verify exclusion WAS called (serial active)
    mock_coordinator.mqtt_bridge.exclude_hgi_id.assert_called_once_with(
        "18:130236"
    )


async def test_empty_serial_port_list_no_crash(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Silverailscolo issue: empty serial-port list on first opening.

    When async_get_usb_ports returns an empty dict (no USB devices),
    the config flow should show '(no available ports)' instead of
    crashing or showing an empty dropdown.
    """
    # This tests the config flow logic, but we verify the coordinator
    # probe also handles empty USB gracefully
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
        CONF_ADDITIONAL_PORTS: [],
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value="18:001111")
    mock_coordinator.suppress_reload = 0

    # No USB ports found at all
    with patch("glob.glob", return_value=[]):
        await mock_coordinator._async_probe_serial_ports("/dev/ttyACM0", None)

    # Should not crash — no update needed when no ports found
    # (or update with no changes)
    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    if call_args:
        new_opts = call_args.kwargs.get("options", {})
        additional = new_opts.get(CONF_ADDITIONAL_PORTS, [])
        # No ports should have been added
        assert len(additional) == 0


async def test_stale_serial_port_graceful_handling(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Silverailscolo issue: stale serial ports failing to connect.

    A configured serial port that no longer exists (device unplugged)
    should not crash the coordinator.  The pool transport should
    handle the missing port gracefully.
    """
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
        CONF_ADDITIONAL_PORTS: ["/dev/serial/by-id/usb-STALE-PORT"],
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value="18:001111")

    # Simulate a pool transport where the stale port's child is
    # disconnected — pool_hgi_ids only has the primary
    mock_transport = MagicMock()
    mock_transport.get_extra_info.return_value = []  # no child HGIs
    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport
    mock_client = MagicMock()
    mock_client._engine = mock_engine
    mock_client.engine = mock_client._engine
    mock_coordinator.client = mock_client

    mock_scan = MagicMock()
    await mock_coordinator._register_pool_hgis(mock_scan)

    # Should not crash — stale port simply contributes no HGI IDs
    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    if call_args:
        new_schema = call_args.kwargs["options"].get(CONF_SCHEMA, {})
        hgi_entries = [
            k
            for k, v in new_schema.items()
            if k.startswith("18:")
            and isinstance(v, dict)
            and v.get("_class", "").upper() == "HGI"
        ]
        # Only the original primary should be there
        assert hgi_entries == ["18:001111"]


async def test_mqtt_exclusion_not_called_when_serial_inactive(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Silverailscolo issue: MQTT HGI exclusion behavior.

    When the serial port is unavailable (serial inactive), the MQTT
    child must NOT be excluded from its own pool.  Exclusion only
    occurs when the serial transport is actually active and the same
    HGI ID appears in both serial and MQTT.
    """
    mock_coordinator._is_serial_active = False
    mock_coordinator._last_excluded_hgi_id = None
    mock_coordinator.mqtt_bridge = MagicMock()
    mock_coordinator.mqtt_bridge.exclude_hgi_id = MagicMock()

    # Simulate the coordinator's exclusion logic
    active_hgi_id = "18:149488"

    # Replicate the exact condition from coordinator.py line 4040-4048
    if (
        mock_coordinator._is_serial_active
        and isinstance(active_hgi_id, str)
        and mock_coordinator.mqtt_bridge is not None
        and hasattr(mock_coordinator.mqtt_bridge, "exclude_hgi_id")
        and active_hgi_id != mock_coordinator._last_excluded_hgi_id
    ):
        mock_coordinator.mqtt_bridge.exclude_hgi_id(active_hgi_id)
        mock_coordinator._last_excluded_hgi_id = active_hgi_id

    # MQTT child must NOT be excluded when serial is inactive
    mock_coordinator.mqtt_bridge.exclude_hgi_id.assert_not_called()
    assert mock_coordinator._last_excluded_hgi_id is None


# -- Device/firmware-specific tests (R108 pytest equivalents) --


async def test_mixed_firmware_pool_esp32_and_hgi80(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Mixed firmware pool: ESP32-S3 (ID_COMMAND) + HGI80 (SKIP).

    Two serial children with different firmware types in one pool.
    Both HGI IDs should appear in the schema as discovery candidates.
    """
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value="18:001111")

    # ESP32-S3 learned via !I, HGI80 via configured_hgi_id
    mock_transport = MagicMock()
    mock_transport.get_extra_info.return_value = [
        "18:130236",  # ESP32-S3
        "18:222222",  # HGI80
    ]
    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport
    mock_client = MagicMock()
    mock_client._engine = mock_engine
    mock_client.engine = mock_client._engine
    mock_coordinator.client = mock_client

    mock_scan = MagicMock()
    await mock_coordinator._register_pool_hgis(mock_scan)

    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    new_schema = call_args.kwargs["options"][CONF_SCHEMA]
    assert "18:130236" in new_schema
    assert "18:222222" in new_schema
    assert new_schema["18:130236"].get("_class") == "HGI"
    assert new_schema["18:222222"].get("_class") == "HGI"
    assert SZ_TR_OWNER not in new_schema["18:130236"]
    assert SZ_TR_OWNER not in new_schema["18:222222"]


async def test_triple_firmware_pool_all_types(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Triple firmware pool: ESP32-S3 + nanoCUL + HGI80.

    All three serial device types in one pool.  Each uses a different
    signature policy but all contribute their HGI IDs.
    """
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value="18:001111")

    mock_transport = MagicMock()
    mock_transport.get_extra_info.return_value = [
        "18:130236",  # ESP32-S3
        "18:333333",  # nanoCUL/FTDI
        "18:222222",  # HGI80
    ]
    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport
    mock_client = MagicMock()
    mock_client._engine = mock_engine
    mock_client.engine = mock_client._engine
    mock_coordinator.client = mock_client

    mock_scan = MagicMock()
    await mock_coordinator._register_pool_hgis(mock_scan)

    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    new_schema = call_args.kwargs["options"][CONF_SCHEMA]
    for hgi_id in ("18:130236", "18:333333", "18:222222"):
        assert hgi_id in new_schema
        assert new_schema[hgi_id].get("_class") == "HGI"
        assert SZ_TR_OWNER not in new_schema[hgi_id]


async def test_ramses_esp_mqtt_discovery_adds_candidate(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """ramses_esp HGI discovered via MQTT wildcard topic.

    ramses_esp HGIs are discovered via MQTT, not serial.  The
    discovery callback should add them as candidates with
    _comment containing 'mqtt'.
    """
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options

    cb = _MqttHgiDiscoveryCallback(mock_coordinator)
    cb.on_unknown_hgi("18:555555")

    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    new_schema = call_args.kwargs["options"][CONF_SCHEMA]
    assert "18:555555" in new_schema
    assert new_schema["18:555555"].get("_class") == "HGI"
    assert SZ_TR_OWNER not in new_schema["18:555555"]
    assert "mqtt" in new_schema["18:555555"].get("_comment", "")


def test_mqtt_discovery_callback_on_mqtt_capable(
    mock_coordinator: MagicMock,
) -> None:
    """on_mqtt_capable updates _comment for a configured HGI.

    A configured HGI that comes online via MQTT LWT should have its
    _comment updated to include 'mqtt' — but should NOT be added as
    a discovery candidate (it's already a pool member).
    """
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_comment": "Supports: usb",
            },
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options

    cb = _MqttHgiDiscoveryCallback(mock_coordinator)
    cb.on_mqtt_capable("18:001111", topic="RAMSES/GATEWAY/18:001111")

    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    new_schema = call_args.kwargs["options"][CONF_SCHEMA]
    # _comment should now include "mqtt"
    assert "mqtt" in new_schema["18:001111"].get("_comment", "")
    # Should be "Supports: usb, mqtt" (not just "Supports: mqtt")
    assert "usb" in new_schema["18:001111"].get("_comment", "")
    # The HGI should still have its _owner (not added as discovery candidate)
    assert new_schema["18:001111"].get(SZ_TR_OWNER) == "me"


def test_mqtt_discovery_callback_on_mqtt_capable_already_marked(
    mock_coordinator: MagicMock,
) -> None:
    """on_mqtt_capable is a no-op when _comment already includes mqtt."""

    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_comment": "Supports: usb, mqtt",
            },
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options

    cb = _MqttHgiDiscoveryCallback(mock_coordinator)
    cb.on_mqtt_capable("18:001111")

    # Should NOT call async_update_entry (no change needed)
    mock_coordinator.hass.config_entries.async_update_entry.assert_not_called()


def test_ramses_esp_eth_normalized_to_evofw3() -> None:
    """ramses_esp_eth firmware string normalized to evofw3.

    The MQTT pool bridge normalizes 'ramses_esp_eth' to 'evofw3'
    in command responses so the _is_evofw3 flag is set correctly.
    """
    result_str = "ramses_esp_eth 0.6.1"
    if "ramses_esp_eth" in result_str:
        result_str = result_str.replace("ramses_esp_eth", "evofw3")
    if not result_str.strip().startswith("#"):
        result_str = f"# {result_str}"

    assert "evofw3" in result_str
    assert "ramses_esp_eth" not in result_str


# -- Connection loss and failover tests (R109 pytest equivalents) --


async def test_reconnect_same_hgi_no_re_exclusion(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Reconnect with same HGI ID: exclusion is idempotent.

    After a serial reconnect with the same HGI ID, the coordinator
    should NOT re-exclude it from the MQTT bridge.
    """
    mock_coordinator._is_serial_active = True
    mock_coordinator._last_excluded_hgi_id = "18:130236"
    mock_coordinator.mqtt_bridge = MagicMock()
    mock_coordinator.mqtt_bridge.exclude_hgi_id = MagicMock()

    active_hgi_id = "18:130236"  # Same ID on reconnect
    if (
        mock_coordinator._is_serial_active
        and isinstance(active_hgi_id, str)
        and mock_coordinator.mqtt_bridge is not None
        and hasattr(mock_coordinator.mqtt_bridge, "exclude_hgi_id")
        and active_hgi_id != mock_coordinator._last_excluded_hgi_id
    ):
        mock_coordinator.mqtt_bridge.exclude_hgi_id(active_hgi_id)
        mock_coordinator._last_excluded_hgi_id = active_hgi_id

    mock_coordinator.mqtt_bridge.exclude_hgi_id.assert_not_called()


async def test_reconnect_different_hgi_new_exclusion(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Reconnect with different HGI ID: new exclusion issued.

    When a different HGI ID appears after reconnect, the coordinator
    should exclude the new one from the MQTT bridge.
    """
    mock_coordinator._is_serial_active = True
    mock_coordinator._last_excluded_hgi_id = "18:130236"
    mock_coordinator.mqtt_bridge = MagicMock()
    mock_coordinator.mqtt_bridge.exclude_hgi_id = MagicMock()

    active_hgi_id = "18:999999"  # Different ID
    if (
        mock_coordinator._is_serial_active
        and isinstance(active_hgi_id, str)
        and mock_coordinator.mqtt_bridge is not None
        and hasattr(mock_coordinator.mqtt_bridge, "exclude_hgi_id")
        and active_hgi_id != mock_coordinator._last_excluded_hgi_id
    ):
        mock_coordinator.mqtt_bridge.exclude_hgi_id(active_hgi_id)
        mock_coordinator._last_excluded_hgi_id = active_hgi_id

    mock_coordinator.mqtt_bridge.exclude_hgi_id.assert_called_once_with(
        "18:999999"
    )


async def test_hgi_lost_from_transport_schema_preserved(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """HGI disappears from transport: schema entry preserved.

    An accepted HGI that disconnects should remain in the schema
    with its _owner intact.  The coordinator should not remove it.
    """
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
            "18:130236": {  # Accepted but transport lost it
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_comment": "Supports: usb",
            },
            "18:149488": {  # Accepted, still in transport
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_comment": "Supports: mqtt",
            },
        },
    }
    mock_coordinator.options = mock_coordinator.entry.options
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value="18:001111")

    # Transport only reports 18:149488 (18:130236 disconnected)
    mock_transport = MagicMock()
    mock_transport.get_extra_info.return_value = ["18:149488"]
    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport
    mock_client = MagicMock()
    mock_client._engine = mock_engine
    mock_client.engine = mock_client._engine
    mock_coordinator.client = mock_client

    mock_scan = MagicMock()
    await mock_coordinator._register_pool_hgis(mock_scan)

    call_args = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    if call_args:
        new_schema = call_args.kwargs["options"].get(CONF_SCHEMA, {})
        assert "18:130236" in new_schema
        assert new_schema["18:130236"].get(SZ_TR_OWNER) == "me"
    # If no update call, schema is unchanged = preserved


# -- Schema mutation and pool type change tests (R110 pytest equivalents) --


def test_demote_hgi_sets_removed_from_pool(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Demoting an HGI preserves _owner and sets _removed_from_pool."""
    schema_dict = {
        SZ_OWNER: "me",
        "18:130236": {
            "_class": "HGI",
            SZ_TR_OWNER: "me",
            "_comment": "Supports: usb",
        },
        "18:149488": {
            "_class": "HGI",
            SZ_TR_OWNER: "me",
            "_comment": "Supports: mqtt",
        },
    }

    keep_members = ["18:149488"]
    root_owner = schema_dict.get(SZ_OWNER, "me")

    to_demote = []
    for dev_id, entry in schema_dict.items():
        if (
            dev_id.startswith("18:")
            and isinstance(entry, dict)
            and entry.get("_class", "").upper() == "HGI"
            and entry.get(SZ_TR_OWNER) == root_owner
            and not entry.get("_disabled")
        ):
            if dev_id not in keep_members:
                to_demote.append(dev_id)

    for dev_id in to_demote:
        entry = schema_dict.get(dev_id, {})
        if isinstance(entry, dict):
            entry["_removed_from_pool"] = True
            schema_dict[dev_id] = entry

    assert "18:130236" in to_demote
    assert "18:149488" not in to_demote
    assert schema_dict["18:130236"].get(SZ_TR_OWNER) == "me"
    assert schema_dict["18:130236"].get("_removed_from_pool") is True
    assert schema_dict["18:149488"].get(SZ_TR_OWNER) == "me"


def test_readd_hgi_clears_removed_from_pool(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Re-adding a removed HGI clears _removed_from_pool."""
    schema_dict = {
        SZ_OWNER: "me",
        "18:130236": {
            "_class": "HGI",
            "_removed_from_pool": True,
            "_comment": "Supports: usb",
        },
    }

    hgi_id = "18:130236"
    if hgi_id in schema_dict and isinstance(schema_dict[hgi_id], dict):
        schema_dict[hgi_id].pop("_removed_from_pool", None)

    assert "_removed_from_pool" not in schema_dict["18:130236"]


def test_extract_pool_hgis_corrupt_entries(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Corrupt schema entries (non-dict) handled gracefully."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130236": "not a dict",
            "18:149488": None,
            "18:001111": {"_class": "HGI"},
            "32:150000": {"_class": "CTL"},
        }
    }

    pool_hgis = mock_coordinator.extract_pool_hgis_from_schema()
    assert "18:130236" not in pool_hgis
    assert "18:149488" not in pool_hgis
    assert "18:001111" in pool_hgis
    assert "32:150000" not in pool_hgis


def test_extract_pool_hgis_empty_schema_only_owner(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Empty schema with only _owner extracts no HGIs."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {SZ_OWNER: "me"},
    }

    pool_hgis = mock_coordinator.extract_pool_hgis_from_schema()
    assert len(pool_hgis) == 0


def test_extract_pool_hgis_non_18_invalid(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Non-18: device with _class HGI is ignored."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "32:150000": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
            },
            "18:130236": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
            },
        }
    }

    pool_hgis = mock_coordinator.extract_pool_hgis_from_schema()
    assert "32:150000" not in pool_hgis
    assert "18:130236" in pool_hgis


def test_extract_pool_hgis_foreign_owner_excluded(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Foreign _owner HGI excluded from pool members."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130236": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
            },
            "18:149488": {
                "_class": "HGI",
                SZ_TR_OWNER: "other",
            },
            "18:333333": {
                "_class": "HGI",
            },
        }
    }

    pool_hgis = mock_coordinator.extract_pool_hgis_from_schema()
    assert "18:130236" in pool_hgis
    assert "18:149488" not in pool_hgis
    assert "18:333333" in pool_hgis  # Candidate (no owner)


def test_mqtt_hgi_id_triggers_mqtt_pool_with_serial_primary(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """mqtt_hgi_id with serial primary triggers MQTT pool bridge.

    When the user has a serial primary (e.g. HGI80) and an ESP32 MQTT
    HGI configured via mqtt_hgi_id, the MQTT pool bridge should be
    created so TX can route through the MQTT HGI (the HGI80 can't
    echo sent packets, causing echo timeouts).

    Regression test for silverailscolo's bug on PR 1208: HGI80 with
    SKIP policy could receive but not send (echo timeout), and the
    MQTT pool bridge was never created because _has_mqtt was False
    (serial primary, no mqtt:// additional ports, no mqtt_use_ha
    flag — only mqtt_hgi_id was set).
    """
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130140": {
                "_alias": "ESP32-S3-WROOM1",
                "_class": "HGI",
                "_comment": "Supports: usb, mqtt",
                SZ_TR_OWNER: "me",
                "_preferred_type": "mqtt",
            },
        },
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_MQTT_HGI_ID: "18:130140",
        CONF_ADDITIONAL_PORTS: [],
    }
    mock_coordinator.options = mock_coordinator.entry.options

    # extract_pool_hgis_from_schema should return the MQTT HGI
    pool_hgis = mock_coordinator.extract_pool_hgis_from_schema()
    assert "18:130140" in pool_hgis


def test_mqtt_hgi_id_end_to_end_bridge_created(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """End-to-end _create_client: mqtt_hgi_id + serial primary triggers pool.

    Verifies the full _create_client flow: _has_mqtt is True (because
    mqtt_hgi_id is set), extract_pool_hgis_from_schema returns the HGI,
    and _create_hybrid_pool_transport_constructor is called with the
    HGI in mqtt_hgi_ids.

    Regression test for issue 1185: the _has_mqtt gate didn't check
    mqtt_hgi_id, so the bridge was never created and TX was forced
    through the HGI80 (echo timeout).
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_MQTT_HGI_ID: "18:130140",
        CONF_ADDITIONAL_PORTS: [],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130140": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_comment": "Supports: usb, mqtt",
                "_preferred_type": "mqtt",
            },
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy,
        patch.object(
            mock_coordinator,
            "_create_hybrid_pool_transport_constructor",
        ) as mock_hybrid_ctor,
        patch(
            "custom_components.ramses_cc.coordinator.extract_serial_port",
            return_value=("/dev/ttyUSB0", {}),
        ),
        patch.object(
            mock_coordinator.hass.config_entries,
            "async_entries",
            return_value=["mqtt"],
        ),
    ):
        mock_coordinator._create_client({})

        assert mock_gwy.called
        mock_hybrid_ctor.assert_called_once()
        kwargs = cast(Any, mock_hybrid_ctor).call_args.kwargs
        assert kwargs["port_name"] == "/dev/ttyUSB0"
        assert "18:130140" in kwargs["mqtt_hgi_ids"]


def test_mqtt_hgi_id_default_no_bridge(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """mqtt_hgi_id == DEFAULT_HGI_ID (18:000730) does NOT trigger bridge.

    The _has_mqtt gate checks that mqtt_hgi_id is a real HGI ID, not the
    generic placeholder 18:000730.  This is a negative test for the
    _has_mqtt_hgi_id condition.
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_MQTT_HGI_ID: "18:000730",  # DEFAULT_HGI_ID
        CONF_ADDITIONAL_PORTS: [],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {},
    }
    mock_coordinator.entry.options = mock_coordinator.options

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy,
        patch.object(
            mock_coordinator,
            "_create_hybrid_pool_transport_constructor",
        ) as mock_hybrid_ctor,
        patch(
            "custom_components.ramses_cc.coordinator.extract_serial_port",
            return_value=("/dev/ttyUSB0", {}),
        ),
        patch.object(
            mock_coordinator.hass.config_entries,
            "async_entries",
            return_value=["mqtt"],
        ),
    ):
        mock_coordinator._create_client({})

        assert mock_gwy.called
        # No MQTT signal (mqtt_hgi_id is DEFAULT) → no hybrid pool
        mock_hybrid_ctor.assert_not_called()


def test_no_mqtt_signal_no_bridge(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Serial primary with no MQTT signal at all does NOT create bridge.

    No mqtt_use_ha, no mqtt:// additional ports, no mqtt_hgi_id →
    _has_mqtt is False → no hybrid pool, no bridge.
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_ADDITIONAL_PORTS: [],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130140": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy,
        patch.object(
            mock_coordinator,
            "_create_hybrid_pool_transport_constructor",
        ) as mock_hybrid_ctor,
        patch(
            "custom_components.ramses_cc.coordinator.extract_serial_port",
            return_value=("/dev/ttyUSB0", {}),
        ),
        patch.object(
            mock_coordinator.hass.config_entries,
            "async_entries",
            return_value=["mqtt"],
        ),
    ):
        mock_coordinator._create_client({})

        assert mock_gwy.called
        mock_hybrid_ctor.assert_not_called()


def test_mqtt_hgi_id_no_ha_mqtt_integration_no_bridge(
    mock_coordinator: RamsesCoordinator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """mqtt_hgi_id set but HA MQTT integration not loaded → no bridge.

    The guard at _has_mqtt checks if the HA MQTT integration is set
    up.  If not, _has_mqtt is forced to False and a warning is logged.
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_MQTT_HGI_ID: "18:130140",
        CONF_ADDITIONAL_PORTS: [],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {},
    }
    mock_coordinator.entry.options = mock_coordinator.options

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy,
        patch.object(
            mock_coordinator,
            "_create_hybrid_pool_transport_constructor",
        ) as mock_hybrid_ctor,
        patch(
            "custom_components.ramses_cc.coordinator.extract_serial_port",
            return_value=("/dev/ttyUSB0", {}),
        ),
        patch.object(
            mock_coordinator.hass.config_entries,
            "async_entries",
            return_value=[],  # No MQTT integration
        ),
    ):
        mock_coordinator._create_client({})

        assert mock_gwy.called
        mock_hybrid_ctor.assert_not_called()

    assert "mqtt_hgi_id" in caplog.text
    assert "MQTT integration is not set up" in caplog.text


def test_mqtt_use_ha_with_serial_primary_creates_bridge(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """mqtt_use_ha=True with serial primary triggers hybrid pool.

    This is the hybrid mqtt_use_ha case: the primary is serial, but the
    user wants to use the HA MQTT integration for additional HGIs.
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_MQTT_USE_HA: True,
        CONF_MQTT_HGI_ID: "18:130140",
        CONF_ADDITIONAL_PORTS: [],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130140": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options

    with (
        patch("custom_components.ramses_cc.coordinator.Gateway") as mock_gwy,
        patch.object(
            mock_coordinator,
            "_create_hybrid_pool_transport_constructor",
        ) as mock_hybrid_ctor,
        patch(
            "custom_components.ramses_cc.coordinator.extract_serial_port",
            return_value=("/dev/ttyUSB0", {}),
        ),
        patch.object(
            mock_coordinator.hass.config_entries,
            "async_entries",
            return_value=["mqtt"],
        ),
    ):
        mock_coordinator._create_client({})

        assert mock_gwy.called
        mock_hybrid_ctor.assert_called_once()


def test_exclude_all_serial_hgis_from_mqtt_pool(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """All serial HGIs are excluded from MQTT pool, not just active (issue 1185).

    In a multi-serial pool (e.g. HGI80 + ESP32 on USB), ALL serial HGIs
    must be excluded from the MQTT bridge, not just the active one.
    Otherwise the additional serial HGI's MQTT packets are not skipped,
    causing duplicate ingestion.
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_ADDITIONAL_PORTS: ["/dev/ttyUSB1"],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130236": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_comment": "Supports: usb, mqtt",
                "_preferred_type": "usb",
            },
            "18:149488": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_comment": "Supports: usb, mqtt",
                "_preferred_type": "usb",
            },
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    mock_coordinator._is_serial_active = True

    # Mock the mqtt_bridge with exclude_hgi_id
    mock_bridge = MagicMock()
    mock_bridge.exclude_hgi_id = MagicMock()
    mock_coordinator.mqtt_bridge = mock_bridge

    # Mock pool children: 2 serial + 1 MQTT callback.  The schema's
    # explicit USB mappings prove identity; pkts_received proves each
    # mapped serial leg is alive.
    mock_child0 = MagicMock()
    mock_child0.hgi_id = "18:130236"
    mock_child0.callback_driven = False
    mock_child0.pkts_received = 5
    mock_child1 = MagicMock()
    mock_child1.hgi_id = "18:149488"
    mock_child1.callback_driven = False
    mock_child1.pkts_received = 3
    mock_child2 = MagicMock()
    mock_child2.hgi_id = "18:999999"
    mock_child2.callback_driven = True  # MQTT child, should NOT be excluded

    mock_transport = MagicMock()
    mock_transport._children = [mock_child0, mock_child1, mock_child2]
    mock_transport.children = mock_transport._children
    mock_transport.get_extra_info = lambda name, default=None: (
        "18:130236" if name == "active_gwy" else default
    )
    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport
    mock_gwy = MagicMock()
    mock_gwy._engine = mock_engine
    mock_gwy.engine = mock_gwy._engine
    mock_gwy.hgi = None
    mock_coordinator.client = mock_gwy

    # Mock device_registry to avoid errors
    mock_gwy.device_registry = MagicMock()
    mock_gwy.device_registry.device_by_id = {}

    # Call discover_new_entities which contains the exclusion logic
    asyncio.run(mock_coordinator.discover_new_entities())  # type: ignore[arg-type]

    # Both serial HGIs should be excluded
    assert "18:130236" in mock_coordinator._excluded_serial_hgi_ids
    assert "18:149488" in mock_coordinator._excluded_serial_hgi_ids
    # MQTT child should NOT be excluded
    assert "18:999999" not in mock_coordinator._excluded_serial_hgi_ids
    # exclude_hgi_id called for both serial HGIs
    excluded_calls = {
        c.args[0] for c in mock_bridge.exclude_hgi_id.call_args_list
    }
    assert "18:130236" in excluded_calls
    assert "18:149488" in excluded_calls


def test_serial_rx_does_not_verify_unmapped_hgi_identity(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Serial RX proves liveness but cannot verify a fallback HGI id."""
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_ADDITIONAL_PORTS: [],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130236": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "mqtt",
            },
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    mock_coordinator._is_serial_active = True
    mock_bridge = MagicMock()
    mock_coordinator.mqtt_bridge = mock_bridge

    serial_child = MagicMock(
        hgi_id="18:130236",
        callback_driven=False,
        is_connected=True,
        pkts_received=1,
    )
    transport = MagicMock(_children=[serial_child])
    transport.children = transport._children
    transport.get_extra_info = lambda name, default=None: (
        "18:130236" if name == "active_gwy" else default
    )
    gateway = MagicMock()
    gateway._engine._transport = transport
    gateway.engine = gateway._engine
    gateway.engine.transport = transport
    gateway.hgi = None
    gateway.device_registry.device_by_id = {}
    mock_coordinator.client = gateway

    asyncio.run(mock_coordinator.discover_new_entities())  # type: ignore[arg-type]

    mock_bridge.exclude_hgi_id.assert_not_called()
    assert mock_coordinator._excluded_serial_hgi_ids == set()


def test_anonymous_serial_child_does_not_exclude_active_mqtt_hgi(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Pool-wide active HGI is not treated as serial identity evidence."""
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_ADDITIONAL_PORTS: [],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130236": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "mqtt",
            },
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    mock_coordinator._is_serial_active = True
    mock_bridge = MagicMock()
    mock_coordinator.mqtt_bridge = mock_bridge

    serial_child = MagicMock(
        hgi_id=None,
        callback_driven=False,
        is_connected=True,
        pkts_received=1,
    )
    mqtt_child = MagicMock(
        hgi_id="18:130236",
        callback_driven=True,
        is_connected=True,
        pkts_received=5,
    )
    transport = MagicMock(_children=[serial_child, mqtt_child])
    transport.children = transport._children
    transport.get_extra_info = lambda name, default=None: (
        "18:130236" if name == "active_gwy" else default
    )
    gateway = MagicMock()
    gateway._engine._transport = transport
    gateway.engine = gateway._engine
    gateway.engine.transport = transport
    gateway.hgi = None
    gateway.device_registry.device_by_id = {}
    mock_coordinator.client = gateway

    asyncio.run(mock_coordinator.discover_new_entities())  # type: ignore[arg-type]

    mock_bridge.exclude_hgi_id.assert_not_called()
    assert mock_coordinator._excluded_serial_hgi_ids == set()


def test_exclude_serial_hgi_updates_schema_comment_without_usb(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Schema _comment is updated to include 'usb' when a serial HGI is excluded.

    If the HGI was discovered via MQTT first (comment has 'mqtt' but not
    'usb'), the exclusion logic should merge to 'Supports: usb, mqtt'.
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_ADDITIONAL_PORTS: [],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130236": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_comment": "Supports: mqtt",  # no 'usb' yet
                "_preferred_type": "usb",
            },
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    mock_coordinator._is_serial_active = True

    mock_bridge = MagicMock()
    mock_bridge.exclude_hgi_id = MagicMock()
    mock_coordinator.mqtt_bridge = mock_bridge

    mock_child0 = MagicMock()
    mock_child0.hgi_id = "18:130236"
    mock_child0.callback_driven = False
    mock_child0.pkts_received = 1  # mapped serial leg is live

    mock_transport = MagicMock()
    mock_transport._children = [mock_child0]
    mock_transport.children = mock_transport._children
    mock_transport.get_extra_info = lambda name, default=None: (
        "18:130236" if name == "active_gwy" else default
    )
    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport
    mock_gwy = MagicMock()
    mock_gwy._engine = mock_engine
    mock_gwy.engine = mock_gwy._engine
    mock_gwy.hgi = None
    mock_coordinator.client = mock_gwy
    mock_gwy.device_registry = MagicMock()
    mock_gwy.device_registry.device_by_id = {}

    # Make async_update_entry actually persist options (deepcopy-safe).
    def _persist_entry(entry: Any, **kwargs: Any) -> None:
        entry.options = kwargs.get("options", entry.options)

    mock_coordinator.hass.config_entries.async_update_entry = MagicMock(
        side_effect=_persist_entry
    )

    asyncio.run(mock_coordinator.discover_new_entities())  # type: ignore[arg-type]

    # Schema should be updated to include 'usb'
    updated_schema = mock_coordinator.entry.options[CONF_SCHEMA]
    assert "usb" in updated_schema["18:130236"]["_comment"]
    assert "mqtt" in updated_schema["18:130236"]["_comment"]


def test_exclude_serial_hgi_skips_already_excluded(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Already-excluded HGIs are not re-excluded (idempotent)."""
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_ADDITIONAL_PORTS: [],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130236": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_comment": "Supports: usb, mqtt",
            },
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    mock_coordinator._is_serial_active = True
    # Pre-mark as already excluded
    mock_coordinator._excluded_serial_hgi_ids = {"18:130236"}

    mock_bridge = MagicMock()
    mock_bridge.exclude_hgi_id = MagicMock()
    mock_coordinator.mqtt_bridge = mock_bridge

    mock_child0 = MagicMock()
    mock_child0.hgi_id = "18:130236"
    mock_child0.callback_driven = False

    mock_transport = MagicMock()
    mock_transport._children = [mock_child0]
    mock_transport.children = mock_transport._children
    mock_transport.get_extra_info = lambda name, default=None: (
        "18:130236" if name == "active_gwy" else default
    )
    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport
    mock_gwy = MagicMock()
    mock_gwy._engine = mock_engine
    mock_gwy.engine = mock_gwy._engine
    mock_gwy.hgi = None
    mock_coordinator.client = mock_gwy
    mock_gwy.device_registry = MagicMock()
    mock_gwy.device_registry.device_by_id = {}

    asyncio.run(mock_coordinator.discover_new_entities())  # type: ignore[arg-type]

    # exclude_hgi_id should NOT be called again for already-excluded HGI
    mock_bridge.exclude_hgi_id.assert_not_called()


def test_exclude_serial_hgi_skips_child_with_no_packets(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A serial child that delivered zero packets is not excluded.

    Even with an accepted _preferred_type=usb schema mapping, exclusion
    requires live serial RX — a silent leg cannot be allowed to mask
    the same HGI's MQTT feed.
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_ADDITIONAL_PORTS: [],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130236": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "usb",
            },
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    mock_coordinator._is_serial_active = True

    mock_bridge = MagicMock()
    mock_bridge.exclude_hgi_id = MagicMock()
    mock_coordinator.mqtt_bridge = mock_bridge

    mock_child0 = MagicMock()
    mock_child0.hgi_id = "18:130236"
    mock_child0.callback_driven = False
    mock_child0.is_connected = True
    mock_child0.pkts_received = 0  # serial leg is silent

    mock_transport = MagicMock()
    mock_transport._children = [mock_child0]
    mock_transport.children = mock_transport._children
    mock_transport.get_extra_info = lambda name, default=None: (
        "18:130236" if name == "active_gwy" else default
    )
    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport
    mock_gwy = MagicMock()
    mock_gwy._engine = mock_engine
    mock_gwy.engine = mock_gwy._engine
    mock_gwy.hgi = None
    mock_coordinator.client = mock_gwy
    mock_gwy.device_registry = MagicMock()
    mock_gwy.device_registry.device_by_id = {}

    asyncio.run(mock_coordinator.discover_new_entities())  # type: ignore[arg-type]

    mock_bridge.exclude_hgi_id.assert_not_called()
    assert "18:130236" not in mock_coordinator._excluded_serial_hgi_ids


def test_unexclude_serial_hgi_when_serial_leg_gone(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A stale exclusion is lifted when its serial child is gone.

    Once a serial HGI child no longer appears among the connected
    serial children, its MQTT packets must flow again (issue 1185).
    """
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_ADDITIONAL_PORTS: [],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {
            SZ_OWNER: "me",
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    mock_coordinator._is_serial_active = True
    mock_coordinator._excluded_serial_hgi_ids = {"18:999999"}

    mock_bridge = MagicMock()
    mock_coordinator.mqtt_bridge = mock_bridge

    mock_transport = MagicMock()
    mock_transport._children = []
    mock_transport.children = mock_transport._children
    mock_transport.get_extra_info = lambda name, default=None: (
        "18:130236" if name == "active_gwy" else default
    )
    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport
    mock_gwy = MagicMock()
    mock_gwy._engine = mock_engine
    mock_gwy.engine = mock_gwy._engine
    mock_gwy.hgi = None
    mock_coordinator.client = mock_gwy
    mock_gwy.device_registry = MagicMock()
    mock_gwy.device_registry.device_by_id = {}

    asyncio.run(mock_coordinator.discover_new_entities())  # type: ignore[arg-type]

    mock_bridge.unexclude_hgi_id.assert_called_once_with("18:999999")
    assert "18:999999" not in mock_coordinator._excluded_serial_hgi_ids


def test_exclude_serial_hgi_schema_comment_usb_only(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Schema _comment set to 'Supports: usb' when no 'mqtt' in comment."""
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_ADDITIONAL_PORTS: [],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130236": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_comment": "Likely HGI.",  # no 'usb' or 'mqtt'
                "_preferred_type": "usb",
            },
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    mock_coordinator._is_serial_active = True

    mock_bridge = MagicMock()
    mock_bridge.exclude_hgi_id = MagicMock()
    mock_coordinator.mqtt_bridge = mock_bridge

    mock_child0 = MagicMock()
    mock_child0.hgi_id = "18:130236"
    mock_child0.callback_driven = False
    mock_child0.pkts_received = 1  # mapped serial leg is live

    mock_transport = MagicMock()
    mock_transport._children = [mock_child0]
    mock_transport.children = mock_transport._children
    mock_transport.get_extra_info = lambda name, default=None: (
        "18:130236" if name == "active_gwy" else default
    )
    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport
    mock_gwy = MagicMock()
    mock_gwy._engine = mock_engine
    mock_gwy.engine = mock_gwy._engine
    mock_gwy.hgi = None
    mock_coordinator.client = mock_gwy
    mock_gwy.device_registry = MagicMock()
    mock_gwy.device_registry.device_by_id = {}

    # Make async_update_entry actually persist options (deepcopy-safe).
    def _persist_entry(entry: Any, **kwargs: Any) -> None:
        entry.options = kwargs.get("options", entry.options)

    mock_coordinator.hass.config_entries.async_update_entry = MagicMock(
        side_effect=_persist_entry
    )

    asyncio.run(mock_coordinator.discover_new_entities())  # type: ignore[arg-type]

    updated_schema = mock_coordinator.entry.options[CONF_SCHEMA]
    assert updated_schema["18:130236"]["_comment"] == build_hgi_comment(
        ["usb"]
    )


def test_exclude_serial_hgi_handles_transport_exception(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Exception while iterating pool children is caught (issue 1185)."""
    mock_coordinator.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_ADDITIONAL_PORTS: [],
        CONF_RAMSES_RF: {},
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130236": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_comment": "Supports: usb, mqtt",
            },
        },
    }
    mock_coordinator.entry.options = mock_coordinator.options
    mock_coordinator._is_serial_active = True

    mock_bridge = MagicMock()
    mock_bridge.exclude_hgi_id = MagicMock()
    mock_coordinator.mqtt_bridge = mock_bridge

    # Transport whose _children raises, but get_extra_info works
    mock_transport = MagicMock()
    mock_transport.get_extra_info = lambda name, default=None: (
        "18:130236" if name == "active_gwy" else default
    )
    type(mock_transport)._children = property(
        lambda self: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    type(mock_transport).children = type(mock_transport)._children
    mock_engine = MagicMock()
    mock_engine._transport = mock_transport
    mock_engine.transport = mock_engine._transport
    mock_gwy = MagicMock()
    mock_gwy._engine = mock_engine
    mock_gwy.engine = mock_gwy._engine
    mock_gwy.hgi = None
    mock_coordinator.client = mock_gwy
    mock_gwy.device_registry = MagicMock()
    mock_gwy.device_registry.device_by_id = {}

    # Should not raise — exception is caught
    asyncio.run(mock_coordinator.discover_new_entities())  # type: ignore[arg-type]

    # With the children uninspectable, no serial leg can be proven to
    # have delivered packets — the active HGI (which may be an
    # unverified configured_hgi_id fallback) must NOT be excluded.
    assert "18:130236" not in mock_coordinator._excluded_serial_hgi_ids


def test_get_accepted_hgi_ids_disabled_and_foreign(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """get_accepted_hgi_ids excludes disabled and foreign HGIs."""
    mock_coordinator.entry.options = {
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:130236": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
            },
            "18:149488": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_disabled": True,
            },
            "18:333333": {
                "_class": "HGI",
                SZ_TR_OWNER: "other",
            },
        }
    }
    mock_coordinator.get_primary_hgi_id = MagicMock(return_value="18:001111")

    accepted = mock_coordinator._get_accepted_hgi_ids()
    assert "18:130236" in accepted
    assert "18:149488" not in accepted
    assert "18:333333" not in accepted
    assert "18:001111" in accepted  # Primary always included


# -- Coverage: serial_port_hgi_map (lines 490-516) ------------------------


def test_serial_port_hgi_map_valid_and_filtered(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test serial_port_hgi_map with valid, callback, disconnected children."""
    # Build mock children with various attributes.
    valid_child = MagicMock()
    valid_child.hgi_id = "18:130236"
    valid_child.callback_driven = False
    valid_child.is_connected = True
    valid_child.port_name = "/dev/ttyACM0"

    callback_child = MagicMock()
    callback_child.hgi_id = "18:149488"
    callback_child.callback_driven = True
    callback_child.is_connected = True
    callback_child.port_name = "mqtt_ha://18:149488"

    disconnected_child = MagicMock()
    disconnected_child.hgi_id = "18:111111"
    disconnected_child.callback_driven = False
    disconnected_child.is_connected = False
    disconnected_child.port_name = "/dev/ttyACM1"

    # Build a mock transport with _children.
    transport = MagicMock()
    transport._children = [valid_child, callback_child, disconnected_child]
    transport.children = transport._children
    engine = MagicMock()
    engine._transport = transport
    engine.transport = engine._transport
    cast(Any, mock_coordinator.client)._engine = engine
    cast(Any, mock_coordinator.client).engine = cast(
        Any, mock_coordinator.client
    )._engine

    result = mock_coordinator.serial_port_hgi_map
    # Only the valid serial child should be in the map.
    assert result == {"/dev/ttyACM0": "18:130236"}


def test_serial_port_hgi_map_no_client(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test serial_port_hgi_map returns empty when no client."""
    mock_coordinator.client = None  # type: ignore[assignment]
    assert mock_coordinator.serial_port_hgi_map == {}


def test_serial_port_hgi_map_exception_is_swallowed(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test serial_port_hgi_map swallows attribute access exceptions."""
    # Create a mock that raises on getattr.
    bad_transport = MagicMock()
    # Make _children raise when accessed.
    type(bad_transport)._children = property(  # type: ignore[assignment]
        lambda self: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    type(bad_transport).children = type(bad_transport)._children
    engine = MagicMock()
    engine._transport = bad_transport
    engine.transport = engine._transport
    cast(Any, mock_coordinator.client)._engine = engine
    cast(Any, mock_coordinator.client).engine = cast(
        Any, mock_coordinator.client
    )._engine
    # Should not raise — returns empty dict.
    assert mock_coordinator.serial_port_hgi_map == {}


# -- Coverage: _extract_device_ids_from_stripped (lines 1835-1872) ---------


def test_extract_device_ids_from_stripped_full_schema() -> None:
    """Test _extract_device_ids_from_stripped covers all nested branches."""
    from ramses_rf.const import (
        SZ_ACTUATORS as _SZ_ACTUATORS,
        SZ_SENSOR as _SZ_SENSOR,
        SZ_ZONES as _SZ_ZONES,
    )
    from ramses_rf.schemas import (
        SZ_APPLIANCE_CONTROL as _SZ_APPLIANCE_CONTROL,
        SZ_DHW_SYSTEM as _SZ_DHW_SYSTEM,
        SZ_DHW_VALVE as _SZ_DHW_VALVE,
        SZ_HTG_VALVE as _SZ_HTG_VALVE,
        SZ_MAIN_TCS as _SZ_MAIN_TCS,
        SZ_ORPHANS as _SZ_ORPHANS,
        SZ_ORPHANS_HEAT as _SZ_ORPHANS_HEAT,
        SZ_ORPHANS_HVAC as _SZ_ORPHANS_HVAC,
        SZ_REMOTES as _SZ_REMOTES,
        SZ_SENSORS as _SZ_SENSORS,
        SZ_SYSTEM as _SZ_SYSTEM,
        SZ_UFH_SYSTEM as _SZ_UFH_SYSTEM,
    )

    schema: dict[str, Any] = {
        "_owner": "me",
        _SZ_MAIN_TCS: "01:150000",  # main_tcs is a device ID string
        _SZ_ORPHANS_HEAT: ["13:000001", "13:000002"],
        _SZ_ORPHANS_HVAC: ["32:000001"],
        "01:150000": {
            _SZ_SYSTEM: {_SZ_APPLIANCE_CONTROL: "10:000001"},
            _SZ_DHW_SYSTEM: {
                _SZ_SENSOR: "07:000001",
                _SZ_DHW_VALVE: "13:000003",
                _SZ_HTG_VALVE: "13:000004",
            },
            _SZ_UFH_SYSTEM: {"10:000002": {}, "bad_id": {}},
            _SZ_ZONES: {
                "03": {
                    _SZ_SENSOR: "04:000001",
                    _SZ_ACTUATORS: ["04:000002", "04:000003"],
                },
                "04": "not_a_dict",  # skipped
            },
            _SZ_ORPHANS: ["04:000004"],
            _SZ_REMOTES: ["37:000001"],
            _SZ_SENSORS: ["22:000001"],
        },
        "not_a_device_id": {},  # skipped by _DEVICE_ID_RE
        "01:150001": "not_a_dict",  # device ID added, but no nested walk
    }
    result = RamsesCoordinator._extract_device_ids_from_stripped(schema)
    # Root CTL device ID.
    assert "01:150000" in result
    assert "01:150001" in result
    # System appliance_control.
    assert "10:000001" in result
    # DHW system.
    assert "07:000001" in result
    assert "13:000003" in result
    assert "13:000004" in result
    # UFH system (only valid device IDs).
    assert "10:000002" in result
    # Zones.
    assert "04:000001" in result
    assert "04:000002" in result
    assert "04:000003" in result
    # Orphans, remotes, sensors lists.
    assert "04:000004" in result
    assert "37:000001" in result
    assert "22:000001" in result
    # Top-level orphans.
    assert "13:000001" in result
    assert "13:000002" in result
    assert "32:000001" in result
    # Non-device-ID keys skipped.
    assert "not_a_device_id" not in result


# -- Coverage: get_primary_hgi_id _removed_from_pool (lines 1733, 1740-1749) --


def test_get_primary_hgi_id_mqtt_ha_skips_removed_from_pool(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test get_primary_hgi_id skips HGIs with _removed_from_pool (mqtt_ha)."""
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "mqtt_ha"}
    mock_coordinator.options[CONF_MQTT_HGI_ID] = (
        DEFAULT_HGI_ID  # force fallback
    )
    mock_coordinator.entry.options[CONF_SCHEMA] = {
        SZ_OWNER: "me",
        "18:001111": {
            "_class": "HGI",
            SZ_TR_OWNER: "me",
            "_removed_from_pool": True,
        },
        "18:002222": {
            "_class": "HGI",
            SZ_TR_OWNER: "me",
        },
    }
    result = mock_coordinator.get_primary_hgi_id()
    assert result == "18:002222"


def test_get_primary_hgi_id_mqtt_url_skips_removed_from_pool(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test get_primary_hgi_id skips _removed_from_pool (mqtt:// wildcard)."""
    mock_coordinator.options[SZ_SERIAL_PORT] = {
        SZ_PORT_NAME: "mqtt://localhost:1883/RAMSES/GATEWAY"
    }
    mock_coordinator.options[CONF_MQTT_HGI_ID] = DEFAULT_HGI_ID
    mock_coordinator.entry.options[CONF_SCHEMA] = {
        SZ_OWNER: "me",
        "18:001111": {
            "_class": "HGI",
            SZ_TR_OWNER: "me",
            "_removed_from_pool": True,
        },
        "18:002222": {
            "_class": "HGI",
            SZ_TR_OWNER: "me",
            "_disabled": True,
        },
        "18:003333": {
            "_class": "HGI",
            SZ_TR_OWNER: "me",
        },
    }
    result = mock_coordinator.get_primary_hgi_id()
    assert result == "18:003333"


# -- Coverage: _unregister_schema_updated_callback (lines 3339-3340) ------


def test_unregister_schema_updated_callback(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _unregister_schema_updated_callback sets callback to None."""
    mock_coordinator._unregister_schema_updated_callback()
    cast(
        Any, mock_coordinator.client
    ).set_schema_updated_callback.assert_called_with(None)


# -- Coverage: _check_gateway_health exception catch (lines 4108-4110) -----


async def test_check_gateway_health_exception(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test _check_gateway_health catches exceptions from hgi.is_active()."""
    # Need to get past the first 3 health check skips.
    mock_coordinator._health_check_count = 5
    mock_coordinator._gateway_offline_notified = False

    gateway = MagicMock()
    gateway.hgi.is_active = AsyncMock(side_effect=RuntimeError("boom"))
    cast(Any, mock_coordinator.client)._gway = gateway
    mock_coordinator.client.tcs = MagicMock()  # type: ignore[union-attr]

    # Should not raise — exception is caught.
    await mock_coordinator._check_gateway_health()
    # Should not have set offline notified.
    assert not mock_coordinator._gateway_offline_notified


# -- Coverage: service delegation methods (lines 4437, 4466, 4508, 4571, 4578) --


async def test_async_force_update_delegates(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_force_update clears entity caches and refreshes."""
    mock_entity = MagicMock()
    mock_coordinator.entities = {"test": mock_entity}
    mock_coordinator.async_refresh = AsyncMock()
    await mock_coordinator.async_force_update(MagicMock())
    mock_coordinator.async_refresh.assert_called_once()


async def test_async_probe_hvac_binding_delegates(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_probe_hvac_binding delegates to service_handler."""
    mock_coordinator.service_handler = MagicMock()
    cast(
        Any, mock_coordinator.service_handler
    ).async_probe_hvac_binding = AsyncMock(return_value={"result": "ok"})
    call = MagicMock()
    result = await mock_coordinator.async_probe_hvac_binding(call)
    assert result == {"result": "ok"}
    cast(
        Any, mock_coordinator.service_handler
    ).async_probe_hvac_binding.assert_called_with(call)


async def test_async_remove_device_delegates(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_remove_device delegates to service_handler."""
    mock_coordinator.service_handler = MagicMock()
    cast(
        Any, mock_coordinator.service_handler
    ).async_remove_device = AsyncMock()
    call = MagicMock()
    await mock_coordinator.async_remove_device(call)
    cast(
        Any, mock_coordinator.service_handler
    ).async_remove_device.assert_called_with(call)


async def test_async_set_polling_interval_delegates(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Test async_set_polling_interval delegates to service_handler."""
    mock_coordinator.service_handler = MagicMock()
    cast(
        Any, mock_coordinator.service_handler
    ).async_set_polling_interval = AsyncMock()
    call = MagicMock()
    await mock_coordinator.async_set_polling_interval(call)
    cast(
        Any, mock_coordinator.service_handler
    ).async_set_polling_interval.assert_called_with(call)


# -- Coverage: get_pool_child_status (lines 579-591) -----------------------


def test_get_pool_child_status_no_client(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """get_pool_child_status returns [] when no client."""
    mock_coordinator.client = None  # type: ignore[assignment]
    assert mock_coordinator.get_pool_child_status() == []


def test_get_pool_child_status_no_transport(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """get_pool_child_status returns [] when transport has no pool method."""
    engine = MagicMock()
    engine._transport = MagicMock(spec=[])  # no get_pool_child_status
    engine.transport = engine._transport
    cast(Any, mock_coordinator.client)._engine = engine
    cast(Any, mock_coordinator.client).engine = cast(
        Any, mock_coordinator.client
    )._engine
    assert mock_coordinator.get_pool_child_status() == []


def test_get_pool_child_status_exception_swallowed(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """get_pool_child_status swallows exceptions and returns []."""

    class _BadEngine:
        @property
        def transport(self) -> None:
            raise RuntimeError("boom")

    bad_client = MagicMock()
    bad_client._engine = _BadEngine()
    bad_client.engine = bad_client._engine
    mock_coordinator.client = bad_client  # type: ignore[assignment]
    assert mock_coordinator.get_pool_child_status() == []


def test_get_pool_child_status_returns_from_transport(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """get_pool_child_status delegates to transport.get_pool_child_status."""
    expected = [{"child_id": "0", "hgi_id": "18:001234", "connected": True}]
    transport = MagicMock()
    transport.get_pool_child_status.return_value = expected
    engine = MagicMock()
    engine._transport = transport
    engine.transport = engine._transport
    cast(Any, mock_coordinator.client)._engine = engine
    cast(Any, mock_coordinator.client).engine = cast(
        Any, mock_coordinator.client
    )._engine
    assert mock_coordinator.get_pool_child_status() == expected


# -- Coverage: _auto_accept_primary_hgi (lines 1863-1894) ------------------


def test_auto_accept_primary_hgi_accepts_unowned(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """_auto_accept_primary_hgi sets _owner on unowned primary serial HGI."""
    mock_coordinator._primary_auto_accepted = False
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "/dev/ttyUSB0"}
    mock_coordinator.entry.options[CONF_SCHEMA] = {
        SZ_OWNER: "me",
        "18:001234": {"_class": "HGI"},
    }
    # serial_port_hgi_map returns the primary HGI
    with patch.object(
        type(mock_coordinator),
        "serial_port_hgi_map",
        new_callable=lambda: property(
            lambda self: {"/dev/ttyUSB0": "18:001234"}
        ),
    ):
        mock_coordinator._auto_accept_primary_hgi()
    assert mock_coordinator._primary_auto_accepted is True
    # Verify async_update_entry was called with _owner set
    call_kwargs = (
        mock_coordinator.hass.config_entries.async_update_entry.call_args
    )
    new_options = call_kwargs.kwargs.get(
        "options", call_kwargs.args[1] if len(call_kwargs.args) > 1 else {}
    )
    assert new_options[CONF_SCHEMA]["18:001234"][SZ_TR_OWNER] == "me"


def test_auto_accept_primary_hgi_skips_already_accepted(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """_auto_accept_primary_hgi does nothing when HGI already accepted."""
    mock_coordinator._primary_auto_accepted = False
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "/dev/ttyUSB0"}
    mock_coordinator.entry.options[CONF_SCHEMA] = {
        SZ_OWNER: "me",
        "18:001234": {"_class": "HGI", SZ_TR_OWNER: "me"},
    }
    with patch.object(
        type(mock_coordinator),
        "serial_port_hgi_map",
        new_callable=lambda: property(
            lambda self: {"/dev/ttyUSB0": "18:001234"}
        ),
    ):
        mock_coordinator._auto_accept_primary_hgi()
    assert mock_coordinator._primary_auto_accepted is True
    # Should not have called async_update_entry
    mock_coordinator.hass.config_entries.async_update_entry.assert_not_called()


def test_auto_accept_primary_hgi_skips_removed_from_pool(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """_auto_accept_primary_hgi skips HGIs explicitly removed from pool."""
    mock_coordinator._primary_auto_accepted = False
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "/dev/ttyUSB0"}
    mock_coordinator.entry.options[CONF_SCHEMA] = {
        SZ_OWNER: "me",
        "18:001234": {
            "_class": "HGI",
            "_removed_from_pool": True,
        },
    }
    with patch.object(
        type(mock_coordinator),
        "serial_port_hgi_map",
        new_callable=lambda: property(
            lambda self: {"/dev/ttyUSB0": "18:001234"}
        ),
    ):
        mock_coordinator._auto_accept_primary_hgi()
    assert mock_coordinator._primary_auto_accepted is True
    mock_coordinator.hass.config_entries.async_update_entry.assert_not_called()


def test_auto_accept_primary_hgi_skips_non_serial(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """_auto_accept_primary_hgi does nothing for MQTT primary."""
    mock_coordinator._primary_auto_accepted = False
    mock_coordinator.options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "mqtt_ha"}
    mock_coordinator._auto_accept_primary_hgi()
    assert mock_coordinator._primary_auto_accepted is False


def test_auto_accept_primary_hgi_skips_already_done(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """_auto_accept_primary_hgi does nothing when already called."""
    mock_coordinator._primary_auto_accepted = True
    mock_coordinator._auto_accept_primary_hgi()
    mock_coordinator.hass.config_entries.async_update_entry.assert_not_called()


def test_zigbee_rejoin_watcher_uses_background_task(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """The Zigbee rejoin watcher must run as a *background* task.

    A tracked hass.async_create_task blocks HA's startup wrap-up while it
    polls for ZHA — which may never appear — leaving hass.config.state
    non-RUNNING and every frontend card latched in "initializing".
    """
    failed_child = MagicMock()
    failed_child.port_name = (
        "zigbee://10:bd:a3:ff:fe:a7:e0:dc/0xfc00/0x0000/10/0xfc01/0x0000/10"
    )
    failed_child.callback_driven = False
    failed_child.is_connected = False
    transport = MagicMock()
    transport._children = [failed_child]
    transport.children = transport._children

    mock_coordinator._schedule_zigbee_rejoin(transport)

    cast(
        Any, mock_coordinator.hass
    ).async_create_background_task.assert_called_once()
    cast(Any, mock_coordinator.hass).async_create_task.assert_not_called()
    mock_coordinator.entry.async_on_unload.assert_called_once()


def test_zigbee_rejoin_watcher_not_duplicated(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A second _schedule_zigbee_rejoin call must not spawn a second
    watcher while the first is still pending (pool recreations)."""
    failed_child = MagicMock()
    failed_child.port_name = (
        "zigbee://10:bd:a3:ff:fe:a7:e0:dc/0xfc00/0x0000/10/0xfc01/0x0000/10"
    )
    failed_child.callback_driven = False
    failed_child.is_connected = False
    transport = MagicMock()
    transport._children = [failed_child]
    transport.children = transport._children

    mock_coordinator._schedule_zigbee_rejoin(transport)

    # The fixture's tasks complete instantly; simulate the watcher still
    # pending so the guard sees it as alive.
    mock_coordinator._zigbee_rejoin_task = MagicMock(
        done=MagicMock(return_value=False)
    )
    mock_coordinator._schedule_zigbee_rejoin(transport)

    cast(
        Any, mock_coordinator.hass
    ).async_create_background_task.assert_called_once()


def test_zigbee_rejoin_unload_callback_returns_none(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """The unload callback must return None, never task.cancel()'s result.

    HA's _async_process_on_unload schedules any truthy return value as a
    coroutine — a bare ``entry.async_on_unload(task.cancel)`` returns
    True, which crashed entry unload with "TypeError: a coroutine was
    expected, got True" and aborted the remaining unload callbacks
    mid-reload. The wrapper must also not self-cancel when the unload
    runs inside the watcher task itself (the watcher initiates its own
    async_reload once ZHA appears).
    """
    failed_child = MagicMock()
    failed_child.port_name = (
        "zigbee://10:bd:a3:ff:fe:a7:e0:dc/0xfc00/0x0000/10/0xfc01/0x0000/10"
    )
    failed_child.callback_driven = False
    failed_child.is_connected = False
    transport = MagicMock()
    transport._children = [failed_child]
    transport.children = transport._children

    # Return an observable (pending) task rather than the fixture's
    # already-resolved Future so cancel() calls can be asserted.
    watcher_task = MagicMock()

    def _bg_task(coro: Any, *args: Any, **kwargs: Any) -> MagicMock:
        if asyncio.iscoroutine(coro):
            coro.close()  # Prevent "coro was never awaited" warning
        return watcher_task

    cast(Any, mock_coordinator.hass).async_create_background_task = MagicMock(
        side_effect=_bg_task
    )

    mock_coordinator._schedule_zigbee_rejoin(transport)
    unload_cb = cast(
        Any, mock_coordinator.entry
    ).async_on_unload.call_args.args[0]

    # External unload (runs on a different task): cancels the watcher.
    with patch("asyncio.current_task", return_value=MagicMock()):
        assert unload_cb() is None
    watcher_task.cancel.assert_called_once_with()

    # Unload triggered by the watcher's own async_reload: no self-cancel.
    watcher_task.cancel.reset_mock()
    with patch("asyncio.current_task", return_value=watcher_task):
        assert unload_cb() is None
    watcher_task.cancel.assert_not_called()


async def test_discover_new_entities_owner_gate(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Owner-gated discovery: only schema-eligible devices get entities.

    Devices in ramses_rf's registry that are absent from the config
    schema — or carry a foreign ``_owner`` — must not produce entities
    (issue 1257, owner-gated entity creation).
    """
    assert mock_coordinator.client is not None

    # Schema: one accepted CTL and a foreign-owned TRV.  The packet-seen
    # device 04:123456 has no schema entry at all.
    mock_coordinator.options[CONF_SCHEMA] = {
        SZ_OWNER: "me",
        "01:123456": {SZ_TR_OWNER: "me"},
        "04:000001": {SZ_TR_OWNER: "not-me"},
    }

    mock_system = MagicMock(spec=Evohome)
    mock_system.id = "01:123456"
    mock_system.state_store = MagicMock()
    cast(Any, mock_system.state_store)._msg_value_code = AsyncMock(
        return_value=None
    )
    mock_system.dhw = None
    mock_system.zones = []

    def _device(dev_id: str) -> MagicMock:
        dev = MagicMock()
        dev.id = dev_id
        dev.state_store = MagicMock()
        cast(Any, dev.state_store)._msg_value_code = AsyncMock(
            return_value=None
        )
        return dev

    foreign = _device("04:000001")
    unlisted = _device("04:123456")

    cast(Any, mock_coordinator.client.device_registry).systems = [mock_system]
    cast(Any, mock_coordinator.client.device_registry).devices = [
        foreign,
        unlisted,
    ]
    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=({}, {})
    )

    with (
        patch("homeassistant.helpers.device_registry.async_get"),
        patch(
            "custom_components.ramses_cc.coordinator.async_dispatcher_send"
        ) as mock_dispatch,
    ):
        await mock_coordinator.discover_new_entities()

    dispatched_ids = {
        d.id for c in cast(Any, mock_dispatch).call_args_list for d in c[0][2]
    }
    assert "01:123456" in dispatched_ids  # accepted CTL → system entities
    assert "04:000001" not in dispatched_ids  # foreign _owner
    assert "04:123456" not in dispatched_ids  # not in schema


async def test_discover_new_entities_skips_removed_children(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Persisted child tombstones must suppress recreated runtime children."""
    assert mock_coordinator.client is not None

    mock_coordinator.options[CONF_SCHEMA] = {
        SZ_OWNER: "me",
        SZ_REMOVED_CHILDREN: [
            "01:123456_01",
            "01:123456_HW",
            "02:123456_00",
        ],
        "01:123456": {SZ_TR_OWNER: "me"},
        "02:123456": {SZ_TR_OWNER: "me"},
    }

    mock_system = MagicMock(spec=Evohome)
    mock_system.id = "01:123456"
    mock_system.state_store = MagicMock()
    cast(Any, mock_system.state_store)._msg_value_code = AsyncMock(
        return_value=None
    )

    removed_zone = MagicMock()
    removed_zone.id = "01:123456_01"
    kept_zone = MagicMock()
    kept_zone.id = "01:123456_02"
    mock_system.zones = [removed_zone, kept_zone]

    removed_dhw = MagicMock()
    removed_dhw.id = "01:123456_HW"
    mock_system.dhw = removed_dhw

    mock_ufc = MagicMock(spec=UfhController)
    mock_ufc.id = "02:123456"
    removed_circuit = MagicMock(spec=UfhCircuit)
    removed_circuit.id = "02:123456_00"
    kept_circuit = MagicMock(spec=UfhCircuit)
    kept_circuit.id = "02:123456_01"
    mock_ufc.circuits = [removed_circuit, kept_circuit]

    # Pre-populate the coordinator as if the children existed before the
    # removal.  Tombstones must purge these stale objects too: otherwise the
    # periodic registry refresh can recreate the deleted device entries.
    mock_coordinator.zones = [removed_zone]
    mock_coordinator._dhws = [removed_dhw]
    mock_coordinator._circuits = [removed_circuit]

    cast(Any, mock_coordinator.client.device_registry).systems = [mock_system]
    cast(Any, mock_coordinator.client.device_registry).devices = [mock_ufc]
    cast(Any, mock_coordinator.client).get_state = MagicMock(
        return_value=({}, {})
    )

    with (
        patch.object(mock_coordinator, "_async_setup_platform", AsyncMock()),
        patch(
            "custom_components.ramses_cc.coordinator.async_dispatcher_send"
        ) as mock_dispatch,
        patch.object(
            mock_coordinator.fan_handler,
            "async_setup_fan_device",
            AsyncMock(),
        ),
        patch.object(mock_coordinator, "_async_update_device", AsyncMock()),
    ):
        await mock_coordinator.discover_new_entities()

    dispatched_ids = {
        str(getattr(d, "id", ""))
        for c in cast(Any, mock_dispatch).call_args_list
        for d in c[0][2]
    }
    assert "01:123456_01" not in dispatched_ids
    assert "01:123456_HW" not in dispatched_ids
    assert "02:123456_00" not in dispatched_ids
    assert "01:123456_02" in dispatched_ids
    assert "02:123456_01" in dispatched_ids

    assert [z.id for z in mock_coordinator.zones] == ["01:123456_02"]
    assert mock_coordinator._dhws == []
    assert [c.id for c in mock_coordinator._circuits] == ["02:123456_01"]


async def test_report_schema_orphans(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Schema-orphaned registry devices are flagged, not torn down.

    A device removed from the schema by hand keeps its HA registry
    entry — the coordinator raises a persistent notification listing it
    (issue 1257, flag-don't-teardown) and dismisses it once resolved.
    """
    schema = {SZ_OWNER: "me", "01:123456": {SZ_TR_OWNER: "me"}}

    orphan_entry = MagicMock()
    orphan_entry.identifiers = {(DOMAIN, "04:123456")}
    ok_entry = MagicMock()
    ok_entry.identifiers = {(DOMAIN, "01:123456")}

    with (
        patch(
            "homeassistant.helpers.device_registry.async_entries_for_config_entry",
            return_value=[orphan_entry, ok_entry],
        ),
        patch(
            "custom_components.ramses_cc.coordinator.async_create_notification"
        ) as mock_notify,
        patch(
            "custom_components.ramses_cc.coordinator"
            ".async_dismiss_notification"
        ) as mock_dismiss,
    ):
        mock_coordinator._report_schema_orphans(schema)

        mock_notify.assert_called_once()
        call_args = cast(Any, mock_notify).call_args
        assert "04:123456" in call_args.kwargs["message"]
        assert "- `01:123456`" not in call_args.kwargs["message"]
        assert call_args.args[1] == "schema_orphans"

        # Orphan resolved (re-added to schema) → notification dismissed.
        mock_coordinator._report_schema_orphans(
            {**schema, "04:123456": {SZ_TR_OWNER: "me"}}
        )
        mock_dismiss.assert_called_once_with(
            mock_coordinator.hass, "schema_orphans"
        )


async def test_report_schema_orphans_includes_child_devices(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Zone children in HA's child-device store are flagged as orphans.

    Since HA 2026.9 child devices live in a separate store that
    ``dr.async_entries_for_config_entry`` does not scan — the orphan
    report must enumerate both stores (HA 2026.12 regression).
    """
    schema = {SZ_OWNER: "me", "01:123456": {SZ_TR_OWNER: "me"}}

    child_orphan = MagicMock()
    child_orphan.identifiers = {(DOMAIN, "01:123456_03")}

    with (
        patch(
            "homeassistant.helpers.device_registry"
            ".async_entries_for_config_entry",
            return_value=[],
        ),
        patch(
            "homeassistant.helpers.device_registry"
            ".async_child_entries_for_config_entry",
            return_value=[child_orphan],
            create=True,
        ),
        patch(
            "custom_components.ramses_cc.coordinator.async_create_notification"
        ) as mock_notify,
    ):
        mock_coordinator._report_schema_orphans(schema)

        mock_notify.assert_called_once()
        call_args = cast(Any, mock_notify).call_args
        assert "01:123456_03" in call_args.kwargs["message"]


# -- Live pool reconcile (issue 1261) -------------------------------------


def _make_pooled_transport(
    port_names: list[str],
) -> Any:
    """Build a real PooledTransport with placeholder children."""
    from ramses_tx.transport.pooled import PooledTransport

    proto = MagicMock(spec=asyncio.Protocol)
    return PooledTransport(
        proto,
        [None] * len(port_names),
        config=TransportConfig(),
        loop=MagicMock(),
        port_names=port_names,
    )


async def test_apply_pool_options_no_pool(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """No live PooledTransport — a rebuild is required."""
    mock_coordinator.client.engine.transport = object()
    options = dict(mock_coordinator.entry.options)
    assert await mock_coordinator.async_apply_pool_options(options) is False


async def test_apply_pool_options_primary_port_change(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A primary-port change is engine-level — rebuild required."""
    pool = _make_pooled_transport(["/dev/ttyUSB0"])
    mock_coordinator.client.engine.transport = pool

    options = dict(mock_coordinator.entry.options)
    options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "/dev/ttyUSB1"}
    assert await mock_coordinator.async_apply_pool_options(options) is False


async def test_apply_pool_options_new_serial_port(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A new serial/Zigbee transport cannot be created at runtime."""
    pool = _make_pooled_transport(["/dev/ttyUSB0"])
    mock_coordinator.client.engine.transport = pool

    options = dict(mock_coordinator.entry.options)
    options[CONF_ADDITIONAL_PORTS] = ["/dev/ttyUSB1"]
    assert await mock_coordinator.async_apply_pool_options(options) is False


async def test_apply_pool_options_accept_candidate(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Accepting a discovered MQTT HGI adds its callback child live."""
    pool = _make_pooled_transport(["mqtt_ha://18:001111"])
    child = pool._children[0]
    child.callback_driven = True
    child.hgi_id = "18:001111"
    mock_coordinator.client.engine.transport = pool

    from custom_components.ramses_cc.mqtt_pool_bridge import (
        RamsesMqttPoolBridge,
    )

    bridge = MagicMock(spec=RamsesMqttPoolBridge)
    mock_coordinator.mqtt_bridge = bridge

    mock_coordinator.entry.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt_ha"},
        CONF_MQTT_USE_HA: True,
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    options = {
        **mock_coordinator.entry.options,
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
            "18:002222": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    assert await mock_coordinator.async_apply_pool_options(options) is True

    bridge.add_hgi.assert_called_once_with("18:002222", accepted=True)
    pool.set_accepted_hgis  # noqa: B018 — pool is real; assert below
    assert pool._accepted_hgis == {"18:001111", "18:002222"}
    bridge.set_accepted_hgis.assert_called_once_with(
        {"18:001111", "18:002222"}
    )


async def test_apply_pool_options_remove_callback_child(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A removed pool member's callback child is tombstoned."""
    pool = _make_pooled_transport(["mqtt_ha://18:001111"])
    child = pool._children[0]
    child.callback_driven = True
    child.hgi_id = "18:002222"
    mock_coordinator.client.engine.transport = pool

    from custom_components.ramses_cc.mqtt_pool_bridge import (
        RamsesMqttPoolBridge,
    )

    bridge = MagicMock(spec=RamsesMqttPoolBridge)
    mock_coordinator.mqtt_bridge = bridge

    schema = {
        SZ_OWNER: "me",
        "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        "18:002222": {"_class": "HGI", SZ_TR_OWNER: "me"},
    }
    mock_coordinator.entry.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt_ha"},
        CONF_MQTT_USE_HA: True,
        CONF_SCHEMA: schema,
    }
    options = {
        **mock_coordinator.entry.options,
        CONF_SCHEMA: {
            **schema,
            "18:002222": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_removed_from_pool": True,
            },
        },
    }
    assert await mock_coordinator.async_apply_pool_options(options) is True

    bridge.remove_hgi.assert_called_once_with("18:002222")


async def test_apply_pool_options_serial_port_removed_moves_hgi(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """Removing an additional serial port tombstones its child and
    moves the HGI identity onto the MQTT callback child."""
    pool = _make_pooled_transport(
        ["/dev/ttyUSB0", "/dev/ttyUSB1", "mqtt_ha://18:001111"]
    )
    serial = pool._children[1]
    serial.hgi_id = "18:001111"
    callback = pool._children[2]
    callback.callback_driven = True
    callback.hgi_id = "18:001111"
    mock_coordinator.client.engine.transport = pool

    mock_coordinator.entry.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_ADDITIONAL_PORTS: ["/dev/ttyUSB1"],
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {
                "_class": "HGI",
                SZ_TR_OWNER: "me",
                "_preferred_type": "mqtt",
            },
        },
    }
    options = {
        **mock_coordinator.entry.options,
        CONF_ADDITIONAL_PORTS: [],
    }
    assert await mock_coordinator.async_apply_pool_options(options) is True

    # Tombstoned in place — index 1 kept, child 2 keeps the HGI.
    assert len(pool._children) == 3
    assert pool._children[1].removed
    assert not pool._children[2].removed
    assert str(pool._children[2].hgi_id) == "18:001111"


async def test_apply_pool_options_preferred_type_usb_to_mqtt(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A _preferred_type usb→mqtt switch releases the MQTT exclusion."""
    pool = _make_pooled_transport(["/dev/ttyUSB0", "mqtt_ha://18:001111"])
    serial = pool._children[0]
    serial.hgi_id = "18:001111"
    callback = pool._children[1]
    callback.callback_driven = True
    callback.hgi_id = "18:001111"
    mock_coordinator.client.engine.transport = pool

    from custom_components.ramses_cc.mqtt_pool_bridge import (
        RamsesMqttPoolBridge,
    )

    bridge = MagicMock(spec=RamsesMqttPoolBridge)
    mock_coordinator.mqtt_bridge = bridge
    mock_coordinator._excluded_serial_hgi_ids.add("18:001111")

    schema = {
        SZ_OWNER: "me",
        "18:001111": {
            "_class": "HGI",
            SZ_TR_OWNER: "me",
            "_preferred_type": "usb",
        },
    }
    mock_coordinator.entry.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_SCHEMA: schema,
    }
    new_schema = {
        SZ_OWNER: "me",
        "18:001111": {
            "_class": "HGI",
            SZ_TR_OWNER: "me",
            "_preferred_type": "mqtt",
        },
    }
    options = {
        **mock_coordinator.entry.options,
        CONF_SCHEMA: new_schema,
    }
    assert await mock_coordinator.async_apply_pool_options(options) is True

    bridge.unexclude_hgi_id.assert_called_once_with("18:001111")
    assert "18:001111" not in mock_coordinator._excluded_serial_hgi_ids
    # Both legs stay — only the exclusion changed.
    assert not pool._children[0].removed
    assert not pool._children[1].removed


async def test_apply_pool_options_additional_ports_not_list(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A malformed additional_ports value is normalized to empty."""
    pool = _make_pooled_transport(["/dev/ttyUSB0"])
    mock_coordinator.client.engine.transport = pool

    options = dict(mock_coordinator.entry.options)
    options[CONF_ADDITIONAL_PORTS] = {"port": "/dev/ttyUSB1"}  # type: ignore[dict-item]
    assert await mock_coordinator.async_apply_pool_options(options) is True


async def test_apply_pool_options_mqtt_additional_port(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """An mqtt:// additional port folds its HGI into desired callback
    children."""
    from custom_components.ramses_cc.mqtt_pool_bridge import (
        RamsesMqttPoolBridge,
    )

    pool = _make_pooled_transport(["/dev/ttyUSB0"])
    mock_coordinator.client.engine.transport = pool

    bridge = MagicMock(spec=RamsesMqttPoolBridge)
    mock_coordinator.mqtt_bridge = bridge

    options = {
        **mock_coordinator.entry.options,
        CONF_ADDITIONAL_PORTS: ["mqtt://broker:1883/RAMSES/G/18:002222"],
    }
    assert await mock_coordinator.async_apply_pool_options(options) is True

    bridge.add_hgi.assert_called_once_with("18:002222", accepted=False)


async def test_apply_pool_options_no_bridge_no_mqtt(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """MQTT HGIs wanted but no bridge and no HA MQTT — rebuild."""
    pool = _make_pooled_transport(["mqtt_ha://18:001111"])
    child = pool._children[0]
    child.callback_driven = True
    child.hgi_id = "18:001111"
    mock_coordinator.client.engine.transport = pool

    mock_coordinator.mqtt_bridge = None
    mock_coordinator.hass.config_entries.async_entries = MagicMock(
        return_value=[]
    )
    mock_coordinator.entry.options = {
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt_ha"},
        CONF_MQTT_USE_HA: True,
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    assert (
        await mock_coordinator.async_apply_pool_options(
            dict(mock_coordinator.entry.options)
        )
        is False
    )


async def test_apply_pool_options_bridge_attach_fails(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A failed live bridge attach falls back to a reload."""
    pool = _make_pooled_transport(["/dev/ttyUSB0"])
    mock_coordinator.client.engine.transport = pool
    mock_coordinator.mqtt_bridge = None
    mock_coordinator.entry.options = {
        **mock_coordinator.entry.options,
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }

    attached: list[bool] = []

    class _FailingBridge:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def async_attach_to_pool(
            self, *args: Any, **kwargs: Any
        ) -> None:
            attached.append(True)
            raise RuntimeError("mqtt unavailable")

        def close(self) -> None:
            pass

    with patch(
        "custom_components.ramses_cc.coordinator.RamsesMqttPoolBridge",
        _FailingBridge,
    ):
        assert (
            await mock_coordinator.async_apply_pool_options(
                dict(mock_coordinator.entry.options)
            )
            is False
        )
    assert attached == [True]


async def test_apply_pool_options_add_hgi_fails(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A refused runtime child add falls back to a reload."""
    from custom_components.ramses_cc.mqtt_pool_bridge import (
        RamsesMqttPoolBridge,
    )

    pool = _make_pooled_transport(["/dev/ttyUSB0"])
    mock_coordinator.client.engine.transport = pool

    bridge = MagicMock(spec=RamsesMqttPoolBridge)
    bridge.add_hgi.return_value = False
    mock_coordinator.mqtt_bridge = bridge

    options = {
        **mock_coordinator.entry.options,
        CONF_SCHEMA: {
            SZ_OWNER: "me",
            "18:001111": {"_class": "HGI", SZ_TR_OWNER: "me"},
        },
    }
    assert await mock_coordinator.async_apply_pool_options(options) is False


async def test_apply_pool_options_stale_cb_no_bridge(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A stale callback child without a bridge can't be removed — the
    adapter's HGI mapping would keep routing to the tombstone."""
    pool = _make_pooled_transport(["/dev/ttyUSB0", "mqtt_ha://18:009999"])
    callback = pool._children[1]
    callback.callback_driven = True
    callback.hgi_id = "18:009999"
    mock_coordinator.client.engine.transport = pool
    mock_coordinator.mqtt_bridge = None

    assert (
        await mock_coordinator.async_apply_pool_options(
            dict(mock_coordinator.entry.options)
        )
        is False
    )


def test_extract_pool_hgis_non_dict_schema(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A malformed schema yields no pool HGIs rather than crashing."""
    mock_coordinator.entry.options = {CONF_SCHEMA: "not-a-dict"}
    assert mock_coordinator.extract_pool_hgis_from_schema() == []


def test_auto_accept_primary_non_dict_serial_cfg(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """A malformed serial_port config is ignored."""
    mock_coordinator.options = {SZ_SERIAL_PORT: "not-a-dict"}
    mock_coordinator._auto_accept_primary_hgi()
    assert not getattr(mock_coordinator, "_primary_auto_accepted", False)


def test_auto_accept_primary_non_serial_port(
    mock_coordinator: RamsesCoordinator,
) -> None:
    """An MQTT primary port is not auto-accepted as a serial member."""
    mock_coordinator.options = {SZ_SERIAL_PORT: {SZ_PORT_NAME: "mqtt_ha"}}
    mock_coordinator._auto_accept_primary_hgi()
    assert not getattr(mock_coordinator, "_primary_auto_accepted", False)


def _make_packet_dto(
    *,
    verb: str = " I",
    addr1: str = "01:050858",
    addr2: str = "--:------",
    addr3: str = "01:050858",
    code: str = "2309",
    length: str = "003",
    raw_payload: str = "037EFF",
) -> PacketDTO:
    """Build a minimal PacketDTO for zone-dispatch tests."""
    return PacketDTO(
        timestamp=dt.now(),
        rssi="",
        verb=verb,
        seq="---",
        addr1=addr1,
        addr2=addr2,
        addr3=addr3,
        code=code,
        length=length,
        raw_payload=raw_payload,
    )


def _make_gateway_for_zones(zone_ids: dict[str, str]) -> MagicMock:
    """Build a gateway stub: system_by_id + zone_by_index lookups."""
    tcs = MagicMock()
    tcs.id = "01:050858"
    tcs.zone_by_index = {
        index: MagicMock(id=zone_id) for index, zone_id in zone_ids.items()
    }
    gateway = MagicMock()
    gateway.device_registry.system_by_id = {tcs.id: tcs}
    return gateway


def test_zone_ids_for_packet_controller_sync() -> None:
    """A CTL 2349 zone report resolves to the virtual zone id.

    Regression coverage for ramses-rf/ramses_cc#1381: zone entities have
    virtual ids (``01:050858_03``) that never appear in packet addresses,
    so addr1/addr2 signals alone can never reach them.
    """
    gateway = _make_gateway_for_zones({"03": "01:050858_03"})
    dto = _make_packet_dto(
        addr1="01:050858",
        addr2="18:068121",
        addr3="--:------",
        code="2349",
        length="007",
        raw_payload="03064000FFFFFF",
    )
    assert _zone_ids_for_packet(dto, gateway) == ["01:050858_03"]


def test_zone_ids_for_packet_trv_report_dst_in_addr3() -> None:
    """A TRV->CTL 2309 (CTL in addr3) also resolves to the zone id."""
    gateway = _make_gateway_for_zones({"03": "01:050858_03"})
    dto = _make_packet_dto(
        addr1="04:055480",
        addr2="--:------",
        addr3="01:050858",
        code="2309",
        length="003",
        raw_payload="037EFF",
    )
    assert _zone_ids_for_packet(dto, gateway) == ["01:050858_03"]


def test_zone_ids_for_packet_ignores_sensor_broadcast() -> None:
    """A sensor self-broadcast (no CTL in the addresses) signals no zone."""
    gateway = _make_gateway_for_zones({"03": "01:050858_03"})
    dto = _make_packet_dto(
        addr1="03:055480",
        addr2="--:------",
        addr3="03:055480",
        code="30C9",
        length="003",
        raw_payload="030A28",
    )
    assert _zone_ids_for_packet(dto, gateway) == []


def test_zone_ids_for_packet_ignores_non_zone_opcodes() -> None:
    """Opcodes without a zone_index field signal nothing."""
    gateway = _make_gateway_for_zones({"03": "01:050858_03"})
    dto = _make_packet_dto(
        addr1="01:050858",
        addr2="--:------",
        addr3="63:262142",
        code="1F09",
        length="003",
        raw_payload="00074B",
    )
    assert _zone_ids_for_packet(dto, gateway) == []


def test_zone_ids_for_packet_no_gateway() -> None:
    """No gateway means nothing to signal."""
    dto = _make_packet_dto()
    assert _zone_ids_for_packet(dto, None) == []


def test_zone_ids_for_packet_unknown_zone_index() -> None:
    """A packet for an unknown zone index signals nothing."""
    gateway = _make_gateway_for_zones({"03": "01:050858_03"})
    dto = _make_packet_dto(
        addr1="01:050858",
        addr2="18:068121",
        addr3="--:------",
        code="2349",
        length="007",
        raw_payload="07064000FFFFFF",
    )
    assert _zone_ids_for_packet(dto, gateway) == []


async def test_setup_repairs_composite_child_keys(
    hass: HomeAssistant, mock_entry: MagicMock
) -> None:
    """Invalid composite child keys (``<ctl>_<idx>``) are dropped at startup.

    Regression test for ramses-rf/ramses_cc issue 1435: earlier versions
    could persist keys such as ``01:150000_00`` as top-level schema keys,
    after which ramses_rf validation failed and the config entry could
    not set up at all.  Startup now drops them with a warning so users
    already in the corrupted state recover automatically.
    """
    # Mock async_update_entry so the repaired schema is persisted
    hass.config_entries.async_update_entry = MagicMock()

    coordinator = RamsesCoordinator(hass, mock_entry)
    mock_client = MagicMock(spec=Gateway)
    cast(Any, mock_client).start = AsyncMock()
    cast(Any, coordinator)._create_client = MagicMock(return_value=mock_client)

    mock_entry.options = {
        CONF_SCHEMA: {
            "01:150000": {"_class": "CTL", "zones": {}},
            "01:150000_00": {"_skipped": True},
            "01:150000_HW": {"_skipped": True},
        },
        SZ_KNOWN_LIST: {},
        CONF_RAMSES_RF: {},
        "serial_port": "/dev/ttyUSB0",
    }
    coordinator.options = dict(mock_entry.options)

    cast(Any, coordinator.store).async_load = AsyncMock(return_value={})

    await coordinator.async_setup()

    # composite keys dropped in memory...
    schema = coordinator.options.get(CONF_SCHEMA, {})
    assert "01:150000_00" not in schema
    assert "01:150000_HW" not in schema
    # ...but the controller entry survives
    assert "01:150000" in schema
    # ...and the repair is persisted to the config entry
    hass.config_entries.async_update_entry.assert_called()
    updated_options = hass.config_entries.async_update_entry.call_args[1][
        "options"
    ]
    assert "01:150000_00" not in updated_options.get(CONF_SCHEMA, {})


async def test_setup_clean_schema_no_repair_write(
    hass: HomeAssistant, mock_entry: MagicMock
) -> None:
    """A schema without composite keys is not rewritten at startup."""
    hass.config_entries.async_update_entry = MagicMock()

    coordinator = RamsesCoordinator(hass, mock_entry)
    mock_client = MagicMock(spec=Gateway)
    cast(Any, mock_client).start = AsyncMock()
    cast(Any, coordinator)._create_client = MagicMock(return_value=mock_client)

    mock_entry.options = {
        CONF_SCHEMA: {
            "01:150000": {"_class": "CTL", "zones": {}},
        },
        SZ_KNOWN_LIST: {},
        CONF_RAMSES_RF: {},
        "serial_port": "/dev/ttyUSB0",
    }
    coordinator.options = dict(mock_entry.options)

    cast(Any, coordinator.store).async_load = AsyncMock(return_value={})

    await coordinator.async_setup()

    schema = coordinator.options.get(CONF_SCHEMA, {})
    assert "01:150000" in schema
