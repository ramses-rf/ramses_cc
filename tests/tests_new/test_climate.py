"""Tests for the ramses_cc climate platform to achieve 100% coverage."""

from datetime import datetime as dt, timedelta as td
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import probatio as prob
import pytest
from homeassistant.components.climate.const import (
    FAN_AUTO,
    FAN_OFF,
    PRESET_AWAY,
    PRESET_NONE,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.ramses_cc.climate import (
    RamsesController,
    RamsesHvac,
    RamsesZone,
    SystemMode,
    ZoneMode,
    _normalise_fan_info_for_selector,
    async_setup_entry,
)
from custom_components.ramses_cc.const import (
    PRESET_PERMANENT,
    PRESET_TEMPORARY,
    SZ_KNOWN_LIST,
)
from ramses_rf.const import SZ_MODE, SZ_SETPOINT, SZ_SYSTEM_MODE
from ramses_rf.devices import HvacVentilator, Temperature
from ramses_rf.enums import ThermalMode
from ramses_rf.models import TemperatureState
from ramses_rf.models.dto import ThermalDemandDTO, UfhCircuitDTO
from ramses_rf.strategies.itho import IthoStrategy
from ramses_rf.strategies.orcon import OrconStrategy
from ramses_rf.systems.tcs import Evohome
from ramses_rf.systems.zones import Zone
from ramses_tx.exceptions import ProtocolSendFailed, TransportError

# Constants
SZ_HEAT_DEMAND = "heat_demand"


@pytest.fixture
def mock_coordinator() -> MagicMock:
    """Return a mock RamsesCoordinator.

    :return: A mock object simulating the RamsesCoordinator.
    """
    coordinator = MagicMock()
    coordinator.async_post_update = MagicMock()
    coordinator.async_register_platform = MagicMock()
    coordinator.async_get_fan_param = AsyncMock()
    coordinator.async_set_fan_param = AsyncMock()
    coordinator.get_all_fan_params = MagicMock()
    return coordinator


@pytest.fixture
def mock_description() -> MagicMock:
    """Return a mock EntityDescription.

    :return: A mock object simulating the RamsesClimateEntityDescription.
    """
    desc = MagicMock()
    # FIX: Assign a concrete string to the key to satisfy the new unique_id
    # logic in entity.py
    desc.key = "controller"
    return desc


async def test_async_setup_entry(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Test the platform setup and entity creation callback.

    :param hass: The Home Assistant instance.
    :param mock_coordinator: The mock coordinator fixture.
    """
    entry = MagicMock()
    entry.runtime_data = mock_coordinator
    async_add_entities = MagicMock()

    # Mock async_get_current_platform to avoid RuntimeError in test env
    with patch(
        "custom_components.ramses_cc.climate.async_get_current_platform"
    ) as mock_plat:
        mock_plat.return_value = MagicMock()
        await async_setup_entry(hass, entry, async_add_entities)

    mock_coordinator.async_register_platform.assert_called_once()
    callback_func = mock_coordinator.async_register_platform.call_args[0][1]

    # Use spec mocks here only to ensure isinstance checks pass during mapping
    dev_evo = MagicMock(spec=Evohome)
    dev_zone = MagicMock(spec=Zone)
    dev_hvac = MagicMock(spec=HvacVentilator)
    dev_evo.id = "01:111"
    dev_zone.id = "04:111"
    dev_hvac.id = "30:111"

    callback_func([dev_evo, dev_zone, dev_hvac])
    assert async_add_entities.call_count == 1
    entities = async_add_entities.call_args[0][0]
    assert len(entities) == 3
    assert isinstance(entities[0], RamsesController)
    assert isinstance(entities[1], RamsesZone)
    assert isinstance(entities[2], RamsesHvac)


async def test_controller_properties_and_attributes(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test RamsesController properties, state attributes, and edges.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=Evohome)
    mock_device.id = "01:123456"
    mock_device.zones = []

    controller = RamsesController(
        mock_coordinator, mock_device, mock_description
    )
    assert controller.unique_id == "01:123456"

    # 1. extra_state_attributes
    mock_device.heat_demand = MagicMock(return_value=0.5)
    mock_device.heat_demands = MagicMock(return_value={"01": 0.5})
    mock_device.relay_demands = MagicMock(return_value={"01": 1.0})
    mock_device.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO}
    )
    mock_device.tpi_params = MagicMock(return_value={"p": 1})

    attrs = controller.extra_state_attributes
    assert attrs["heat_demand"] == 0.5
    assert attrs["heat_demands"] == {"01": 0.5}
    assert attrs["system_mode"] == {SZ_SYSTEM_MODE: SystemMode.AUTO}

    # Coverage for lines 213-214: system_mode with 'until'
    # Inject a naive datetime to verify fields_to_aware processing
    naive_dt = dt(2023, 1, 1, 12, 0, 0)
    mock_device.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO, "until": naive_dt}
    )
    attrs_until = controller.extra_state_attributes
    # Verify the branch was taken and 'until' exists in the output
    assert "until" in attrs_until["system_mode"]

    # 2. current_temperature logic
    # Case A: Happy Path (calculation successful)
    z1 = MagicMock()
    z1.temperature = MagicMock(return_value=20.0)
    z1.setpoint = MagicMock(return_value=21.0)
    z1.heat_demand = MagicMock(return_value=0.5)

    z2 = MagicMock()
    z2.temperature = MagicMock(return_value=22.0)
    z2.setpoint = MagicMock(return_value=19.0)
    z2.heat_demand = MagicMock(return_value=0.0)

    mock_device.zones = [z1, z2]
    # (20 + 22) / 2 = 21.0
    assert controller.current_temperature == 21.0

    # Coverage for line 190: Zones exist, but have no temp (filtered list is
    # empty)
    z_no_temp = MagicMock()
    z_no_temp.temperature = MagicMock(return_value=None)
    mock_device.zones = [z_no_temp]
    # NEW CACHE LOGIC: Should return the last known good temp (21.0)
    assert controller.current_temperature == 21.0

    # Case B: TypeError logic (sum failure due to invalid type)
    zone_bad = MagicMock()
    zone_bad.temperature = MagicMock(return_value="error")
    mock_device.zones = [zone_bad]
    # NEW CACHE LOGIC: Should return the last known good temp (21.0)
    assert controller.current_temperature == 21.0

    # 3. target_temperature logic (max of zones with demand)
    z1.setpoint = MagicMock(return_value=20.0)
    z1.heat_demand = MagicMock(return_value=None)
    z2.setpoint = MagicMock(return_value=22.0)
    z2.heat_demand = MagicMock(return_value=0.5)

    z3 = MagicMock()
    z3.setpoint = MagicMock(return_value=None)
    z3.heat_demand = MagicMock(return_value=0.5)

    mock_device.zones = [z1, z2, z3]
    assert controller.target_temperature == 22.0

    mock_device.zones = [z1]
    # Filtered out (demand None), temps list is empty -> uses cache 22.0
    assert controller.target_temperature == 22.0


async def test_controller_modes_and_actions(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test RamsesController HVAC modes, actions, and presets.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=Evohome)
    mock_device.id = "01:123456"
    mock_device.zones = []
    controller = RamsesController(
        mock_coordinator, mock_device, mock_description
    )

    # 1. hvac_action
    mock_device.system_mode = MagicMock(return_value=None)
    mock_device.heat_demand = MagicMock(return_value=None)
    assert controller.hvac_action is None

    mock_device.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.HEAT_OFF}
    )
    assert controller.hvac_action == HVACAction.OFF

    mock_device.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO}
    )
    mock_device.heat_demand = MagicMock(return_value=0.5)
    assert controller.hvac_action == HVACAction.HEATING

    mock_device.heat_demand = MagicMock(return_value=0)
    assert controller.hvac_action == HVACAction.IDLE

    mock_device.heat_demand = MagicMock(return_value=None)
    assert controller.hvac_action is None

    # 2. hvac_mode
    mock_device.system_mode = MagicMock(return_value=None)
    assert controller.hvac_mode == HVACMode.HEAT

    mock_device.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.HEAT_OFF}
    )
    assert controller.hvac_mode == HVACMode.OFF

    mock_device.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AWAY}
    )
    assert controller.hvac_mode == HVACMode.AUTO

    mock_device.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO}
    )
    assert controller.hvac_mode == HVACMode.HEAT

    # 3. preset_mode
    mock_device.system_mode = MagicMock(return_value=None)
    assert controller.preset_mode == PRESET_NONE

    mock_device.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO}
    )
    assert controller.preset_mode == PRESET_NONE

    mock_device.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AWAY}
    )
    assert controller.preset_mode == PRESET_AWAY


async def test_controller_services(
    hass: HomeAssistant,
    mock_coordinator: MagicMock,
    mock_description: MagicMock,
    freezer: Any,
) -> None:
    """Test RamsesController service calls and mode setting logic.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    :param freezer: The freezer fixture to control time.
    """

    # Force HA to UTC to align with freezer's default behavior
    await hass.config.async_set_time_zone("UTC")

    mock_device = MagicMock(spec=Evohome)
    mock_device.id = "01:000001"
    mock_device.zones = []

    # Update: Ensure async methods are AsyncMock (from new code)
    mock_device.set_mode = AsyncMock()
    mock_device.reset_mode = AsyncMock()
    mock_device.get_faultlog = AsyncMock()

    controller = RamsesController(
        mock_coordinator, mock_device, mock_description
    )
    cast(Any, controller).async_write_ha_state_delayed = MagicMock()
    controller.async_write_ha_state = MagicMock()

    # 1. set_hvac_mode and set_preset_mode wrappers
    # Patch the instance method to verify it is called correctly
    with patch.object(controller, "async_set_system_mode") as mock_set_mode:
        await controller.async_set_hvac_mode(HVACMode.HEAT)
        mock_set_mode.assert_called_with(SystemMode.AUTO)

        await controller.async_set_preset_mode(PRESET_AWAY)
        mock_set_mode.assert_called_with(SystemMode.AWAY)

    # 2. async_set_system_mode with 'period' AND 'duration' logic
    with patch(
        "custom_components.ramses_cc.climate.SCH_SET_SYSTEM_MODE_EXTRA"
    ):
        # Case A: Period None
        await controller.async_set_system_mode("auto", period=None)
        # Update: use assert_awaited_with for async methods
        mock_device.set_mode.assert_awaited_with("auto", until=None)

        # Set frozen time for duration/period calculations
        freezer.move_to("2023-01-01 12:00:00")

        # Case B: Duration provided (Coverage for lines 266 & 273)
        test_duration = td(hours=1)
        await controller.async_set_system_mode("auto", duration=test_duration)

        # 12:00 + 1h = 13:00
        expected_until_dur = dt_util.as_utc(dt(2023, 1, 1, 13, 0, 0))
        mock_device.set_mode.assert_awaited_with(
            "auto", until=expected_until_dur
        )

        # Case C: Period 0 (Next Day)
        zero_period = td(0)
        await controller.async_set_system_mode("auto", period=zero_period)

        # Calculation for next day 00:00:00 local time
        expected_midnight = dt_util.as_utc(dt(2023, 1, 2, 0, 0, 0))
        mock_device.set_mode.assert_awaited_with(
            "auto", until=expected_midnight
        )

        # Case D: Standard Period
        std_period = td(hours=2)
        await controller.async_set_system_mode("auto", period=std_period)
        # Use dt_util.as_utc to ensure object matches aware datetime from mock
        expected_std_until = dt_util.as_utc(dt(2023, 1, 1, 14, 0, 0))
        mock_device.set_mode.assert_awaited_with(
            "auto", until=expected_std_until
        )

    # 3. Service Calls
    await controller.async_reset_system_mode()
    mock_device.reset_mode.assert_awaited_once()

    await controller.async_get_system_faults(5)
    mock_device.get_faultlog.assert_awaited_with(limit=5, force_refresh=True)


async def test_zone_properties_and_config(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test RamsesZone properties, config, and attributes.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    # Removed spec=Zone because it blocks access to .tcs
    mock_device = MagicMock()
    mock_device.id = "04:123456"
    mock_device.tcs = MagicMock()

    mock_device.tcs.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO}
    )
    mock_device.setpoint_bounds = MagicMock(return_value=None)
    mock_device.config = MagicMock(
        return_value={"min_temp": 5, "max_temp": 35}
    )
    mock_device.temperature = MagicMock(return_value=19.5)
    mock_device.setpoint = MagicMock(return_value=20.0)
    mock_device.heat_demand = MagicMock(return_value=None)

    zone = RamsesZone(mock_coordinator, mock_device, mock_description)

    # Basics
    assert zone.target_temperature == 20.0
    assert zone.current_temperature == 19.5

    # NEW CACHE LOGIC:
    mock_device.temperature = MagicMock(return_value=None)
    mock_device.setpoint = MagicMock(return_value=None)
    assert zone.current_temperature == 19.5
    assert zone.target_temperature == 20.0

    # Config checks (min/max)
    # 1. Fallback when bounds and config are missing
    mock_device.setpoint_bounds = MagicMock(return_value=None)
    mock_device.config = MagicMock(return_value=None)
    assert zone.min_temp == 5.0
    assert zone.max_temp == 35.0

    # 2. Fallback when config is present but missing specific keys
    mock_device.config = MagicMock(return_value={})
    assert zone.min_temp == 5.0
    assert zone.max_temp == 35.0

    # 3. Uses config values when bounds are missing
    mock_device.config = MagicMock(
        return_value={"min_temp": 10.0, "max_temp": 30.0}
    )
    assert zone.min_temp == 10.0
    assert zone.max_temp == 30.0

    # 4. Prioritizes setpoint_bounds over config
    mock_device.setpoint_bounds = MagicMock(
        return_value={"min_temp": 12.0, "max_temp": 28.0}
    )
    assert zone.min_temp == 12.0
    assert zone.max_temp == 28.0

    # Extra state attributes
    mock_device.params = MagicMock(return_value={"p": 1})
    mock_device.index = "01"
    mock_device.heating_type = "radiator"
    mock_device.mode = MagicMock(return_value={"m": 1})
    mock_device.schedule = MagicMock(return_value=[])
    mock_device.schedule_version = 1

    attrs = zone.extra_state_attributes
    assert attrs["zone_index"] == "01"

    # Coverage for mode with 'until'
    naive_dt = dt(2023, 1, 1, 12, 0, 0)
    mock_device.mode = MagicMock(
        return_value={SZ_MODE: ZoneMode.TEMPORARY, "until": naive_dt}
    )
    attrs_until = zone.extra_state_attributes
    # Verify the branch was taken and 'until' exists in the output
    assert "until" in attrs_until["mode"]


async def test_zone_modes_and_actions(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test RamsesZone HVAC modes, actions, and presets.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock()
    mock_device.id = "04:123456"
    mock_device.tcs = MagicMock()

    mock_device.tcs.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO}
    )
    mock_device.config = MagicMock(
        return_value={"min_temp": 5, "max_temp": 35}
    )

    zone = RamsesZone(mock_coordinator, mock_device, mock_description)

    # 1. hvac_action
    mock_device.tcs.system_mode = MagicMock(return_value=None)
    mock_device.heat_demand = MagicMock(return_value=None)
    assert zone.hvac_action is None

    mock_device.tcs.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.HEAT_OFF}
    )
    assert zone.hvac_action == HVACAction.OFF

    mock_device.tcs.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO}
    )
    mock_device.heat_demand = MagicMock(return_value=0.5)
    assert zone.hvac_action == HVACAction.HEATING

    mock_device.heat_demand = MagicMock(return_value=0)
    assert zone.hvac_action == HVACAction.IDLE

    mock_device.heat_demand = MagicMock(return_value=None)
    assert zone.hvac_action is None

    # 2. hvac_mode
    mock_device.tcs.system_mode = MagicMock(return_value=None)
    mock_device.mode = MagicMock(return_value=None)
    assert zone.hvac_mode is None

    # System AWAY no longer reports AUTO: schedule-following is normal
    # heating operation (HEAT), with the away preset carrying the state
    mock_device.tcs.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AWAY}
    )
    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 15.0, SZ_MODE: ZoneMode.SCHEDULE}
    )
    assert zone.hvac_mode == HVACMode.HEAT

    mock_device.tcs.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.HEAT_OFF}
    )
    assert zone.hvac_mode == HVACMode.OFF

    mock_device.tcs.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO}
    )
    mock_device.mode = MagicMock(return_value=None)
    assert zone.hvac_mode is None

    # Config checks for Off vs Heat: only a PERMANENT override at/below
    # min_temp is a frost hold (OFF); overrides above min_temp are HEAT
    mock_device.thermal_mode = MagicMock(return_value=ThermalMode.HEAT)
    assert zone.hvac_modes == [
        HVACMode.OFF,
        HVACMode.HEAT,
        HVACMode.AUTO,
        HVACMode.COOL,
    ]
    # ...on heating-only systems (no thermal mode) COOL is not offered
    mock_device.thermal_mode = MagicMock(return_value=None)
    assert zone.hvac_modes == [
        HVACMode.OFF,
        HVACMode.HEAT,
        HVACMode.AUTO,
    ]

    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 4.0, SZ_MODE: ZoneMode.PERMANENT}
    )
    assert zone.hvac_mode == HVACMode.OFF  # Below min_temp

    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 4.0, SZ_MODE: ZoneMode.ADVANCED}
    )
    assert zone.hvac_mode == HVACMode.HEAT  # not a permanent frost hold

    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 20.0, SZ_MODE: ZoneMode.ADVANCED}
    )
    assert zone.hvac_mode == HVACMode.HEAT

    # A schedule sitting at/below min_temp is not off (issue 1434)
    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 5.0, SZ_MODE: ZoneMode.SCHEDULE}
    )
    assert zone.hvac_mode == HVACMode.HEAT

    # Config checks for Off vs Heat when config is None (default min_temp 5.0)
    mock_device.config = MagicMock(return_value=None)
    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 5.0, SZ_MODE: ZoneMode.PERMANENT}
    )
    assert zone.hvac_mode == HVACMode.OFF

    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 5.5, SZ_MODE: ZoneMode.PERMANENT}
    )
    assert zone.hvac_mode == HVACMode.HEAT

    # A PERMANENT override without a setpoint cannot be distinguished
    mock_device.mode = MagicMock(return_value={SZ_MODE: ZoneMode.PERMANENT})
    assert zone.hvac_mode is None

    # A bool setpoint (0x7EFF TRV sentinel) is an unknown setpoint
    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: False, SZ_MODE: ZoneMode.PERMANENT}
    )
    assert zone.hvac_mode is None

    # An actively cooling system reports COOL
    mock_device.thermal_mode = MagicMock(return_value=ThermalMode.COOL)
    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 20.0, SZ_MODE: ZoneMode.SCHEDULE}
    )
    assert zone.hvac_mode == HVACMode.COOL
    mock_device.thermal_mode = MagicMock(return_value=None)

    # Restore config for subsequent tests
    mock_device.config = MagicMock(
        return_value={"min_temp": 5, "max_temp": 35}
    )

    # 3. preset_mode

    # Verify combined preset_modes list includes system presets
    assert zone.preset_modes is not None
    assert PRESET_AWAY in zone.preset_modes
    assert PRESET_NONE in zone.preset_modes
    assert PRESET_TEMPORARY in zone.preset_modes

    mock_device.tcs.system_mode = MagicMock(return_value=None)
    mock_device.mode = MagicMock(return_value=None)
    assert zone.preset_mode is None

    mock_device.tcs.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AWAY}
    )
    assert zone.preset_mode == PRESET_AWAY

    mock_device.tcs.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO}
    )
    mock_device.mode = MagicMock(return_value=None)
    assert zone.preset_mode is None

    mock_device.mode = MagicMock(return_value={SZ_MODE: ZoneMode.SCHEDULE})
    assert zone.preset_mode == PRESET_NONE

    # Schedule mode with system_mode is None returns PRESET_NONE
    mock_device.tcs.system_mode = MagicMock(return_value=None)
    mock_device.mode = MagicMock(return_value={SZ_MODE: ZoneMode.SCHEDULE})
    assert zone.preset_mode == PRESET_NONE

    mock_device.mode = MagicMock(return_value={SZ_MODE: ZoneMode.TEMPORARY})
    assert zone.preset_mode == "temporary"


async def test_zone_methods_and_services(
    hass: HomeAssistant,
    mock_coordinator: MagicMock,
    mock_description: MagicMock,
    freezer: Any,
) -> None:
    """Test RamsesZone methods (set_temp, set_mode) and services.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    :param freezer: The freezer fixture.
    """

    await hass.config.async_set_time_zone("UTC")

    mock_device = MagicMock()
    mock_device.id = "04:000001"
    mock_device.tcs = MagicMock()
    mock_device.tcs.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO}
    )

    # Update: Ensure async methods are AsyncMock (from new code)
    mock_device.set_mode = AsyncMock()
    mock_device.reset_mode = AsyncMock()
    mock_device.set_config = AsyncMock()
    mock_device.reset_config = AsyncMock()
    mock_device.get_schedule = AsyncMock()
    mock_device.set_schedule = AsyncMock()
    mock_device.set_frost_mode = AsyncMock()

    zone = RamsesZone(mock_coordinator, mock_device, mock_description)
    cast(Any, zone).async_write_ha_state_delayed = MagicMock()
    zone.async_write_ha_state = MagicMock()

    # 1. set_hvac_mode
    # HVAC mode changes never create an override (issue 1432):
    # auto/heat/cool return the zone to its schedule, re-applying the
    # reported mode is a no-op, and only OFF sends a command (frost hold)
    with patch.object(zone, "async_set_zone_mode") as mock_set:
        # Mock async_reset_zone_mode only for this specific test block
        zone.async_reset_zone_mode = AsyncMock()

        # AUTO (deprecated alias) always returns the zone to its schedule
        await zone.async_set_hvac_mode(HVACMode.AUTO)
        zone.async_reset_zone_mode.assert_called_once()
        mock_set.assert_not_called()

        # HEAT while already reporting HEAT is a no-op
        zone.async_reset_zone_mode.reset_mock()
        mock_device.mode = MagicMock(
            return_value={SZ_SETPOINT: 21.0, SZ_MODE: ZoneMode.SCHEDULE}
        )
        mock_device.config = MagicMock(
            return_value={"min_temp": 5, "max_temp": 35}
        )
        await zone.async_set_hvac_mode(HVACMode.HEAT)
        zone.async_reset_zone_mode.assert_not_called()
        mock_device.set_frost_mode.assert_not_called()

        # HEAT from OFF returns the zone to its schedule
        mock_device.mode = MagicMock(
            return_value={SZ_SETPOINT: 5.0, SZ_MODE: ZoneMode.PERMANENT}
        )
        await zone.async_set_hvac_mode(HVACMode.HEAT)
        zone.async_reset_zone_mode.assert_called_once()
        mock_set.assert_not_called()

        # OFF calls set_frost_mode directly
        mock_device.mode = MagicMock(
            return_value={SZ_SETPOINT: 21.0, SZ_MODE: ZoneMode.SCHEDULE}
        )
        await zone.async_set_hvac_mode(HVACMode.OFF)
        mock_device.set_frost_mode.assert_awaited_once()
        mock_set.assert_not_called()

        # Invalid mode raises ServiceValidationError
        with pytest.raises(ServiceValidationError, match="invalid_hvac_mode"):
            await zone.async_set_hvac_mode(cast(HVACMode, "invalid_mode"))

    # 1a. Explicit coverage for async_reset_zone_mode body
    del zone.async_reset_zone_mode
    await zone.async_reset_zone_mode()
    mock_device.reset_mode.assert_awaited_once()

    # 2. set_preset_mode
    with patch.object(zone, "async_set_zone_mode") as mock_set:
        # A. Zone-specific preset (handled locally)
        await zone.async_set_preset_mode(PRESET_NONE)
        mock_set.assert_called_with(
            mode=ZoneMode.SCHEDULE, setpoint=None, duration=None
        )

        # B. System-wide preset (routed to TCS - Issue #566)
        mock_set.reset_mock()
        mock_device.tcs.set_mode = AsyncMock()
        await zone.async_set_preset_mode(PRESET_AWAY)

        # Verify it hit the central controller and DID NOT hit the zone
        mock_device.tcs.set_mode.assert_awaited_once_with(SystemMode.AWAY)
        mock_set.assert_not_called()

    # 3. set_temperature variations
    with patch.object(zone, "async_set_zone_mode") as mock_set:
        # A. No args -> Schedule
        await zone.async_set_temperature(temperature=None)
        mock_set.assert_called_with(
            mode=ZoneMode.SCHEDULE, setpoint=None, duration=None, until=None
        )
        # B. Temp only -> Advanced
        await zone.async_set_temperature(temperature=21.0)
        mock_set.assert_called_with(
            mode=ZoneMode.ADVANCED, setpoint=21.0, duration=None, until=None
        )
        # C. Duration -> Temporary
        dur = td(hours=1)
        await zone.async_set_temperature(temperature=21.0, duration=dur)
        mock_set.assert_called_with(
            mode=ZoneMode.TEMPORARY, setpoint=21.0, duration=dur, until=None
        )
        # D. Until -> Temporary (Covering 'or until is not None' branch)
        until = dt(2023, 1, 1, 12, 0, 0)
        await zone.async_set_temperature(temperature=21.0, until=until)
        mock_set.assert_called_with(
            mode=ZoneMode.TEMPORARY, setpoint=21.0, duration=None, until=until
        )

    # 3a. set_temperature no-op rule (issue 1432): replaying the current
    # target without duration/until (e.g. scene restore) creates no override
    mock_device.setpoint = MagicMock(return_value=21.0)
    with patch.object(zone, "async_set_zone_mode") as mock_set:
        await zone.async_set_temperature(temperature=21.0)
        mock_set.assert_not_called()

        # ...but an explicit duration/until still creates an override
        dur = td(hours=1)
        await zone.async_set_temperature(temperature=21.0, duration=dur)
        mock_set.assert_called_with(
            mode=ZoneMode.TEMPORARY, setpoint=21.0, duration=dur, until=None
        )

        # ...and a different target is applied as normal
        mock_set.reset_mock()
        await zone.async_set_temperature(temperature=21.5)
        mock_set.assert_called_with(
            mode=ZoneMode.ADVANCED, setpoint=21.5, duration=None, until=None
        )

    # 4. async_set_zone_mode logic (calculating 'until' from duration)
    # We patch SCH_SET_ZONE_MODE_EXTRA to control schema validation return
    # values
    with patch(
        "custom_components.ramses_cc.climate.SCH_SET_ZONE_MODE_EXTRA"
    ) as m_sch:
        # Case: Just setpoint (schema returns input)
        m_sch.side_effect = lambda x: x
        await zone.async_set_zone_mode(setpoint=21.0)
        mock_device.set_mode.assert_awaited_with(
            mode=None, setpoint=21.0, until=None
        )

        # Case: Duration provided (schema returns dict with duration)
        m_sch.side_effect = None
        m_sch.return_value = {"duration": td(hours=1)}
        freezer.move_to("2023-01-01 12:00:00")

        await zone.async_set_zone_mode(mode="temp", duration=td(hours=1))

        # Expected is now 13:00 UTC
        expected_until = dt_util.as_utc(dt(2023, 1, 1, 13, 0, 0))
        mock_device.set_mode.assert_awaited_with(
            mode="temp", setpoint=None, until=expected_until
        )

        # Case: Duration provided BUT until is ALSO provided
        # if until is None and "duration" in checked_entry: -> False because
        # until is NOT None
        m_sch.return_value = {"duration": td(hours=1)}
        explicit_until = dt(2023, 1, 1, 15, 0, 0)
        await zone.async_set_zone_mode(
            mode="temp", duration=td(hours=1), until=explicit_until
        )
        # Expectation: The loop calculation for until is SKIPPED, uses
        # explicit_until
        mock_device.set_mode.assert_awaited_with(
            mode="temp", setpoint=None, until=explicit_until
        )

    # 5. Miscellaneous Services
    # async_fake_zone_temp
    mock_device.sensor = None
    with pytest.raises(HomeAssistantError):
        await zone.async_fake_zone_temp(20.0)

    mock_device.sensor = AsyncMock(spec=Temperature)
    mock_device.temp_state = TemperatureState()
    await zone.async_fake_zone_temp(22.5)
    mock_device.sensor.set_temperature.assert_awaited_with(22.5)
    assert mock_device.temp_state.temperature == 22.5

    # Config / Schedule
    await zone.async_reset_zone_config()
    mock_device.reset_config.assert_awaited_once()

    await zone.async_set_zone_config(min_temp=10)
    mock_device.set_config.assert_awaited_with(min_temp=10)

    res = await zone.async_get_zone_schedule()
    mock_device.get_schedule.assert_awaited_once_with(force_io=False)
    assert isinstance(res, dict)
    assert "schedule" in res

    mock_device.get_schedule.reset_mock()
    res = await zone.async_get_zone_schedule(force_io=True)
    mock_device.get_schedule.assert_awaited_once_with(force_io=True)
    assert isinstance(res, dict)
    assert "schedule" in res

    await zone.async_set_zone_schedule('{"day": 1}')
    mock_device.set_schedule.assert_awaited_with({"day": 1})

    await zone.async_set_zone_schedule({"day": 2})
    mock_device.set_schedule.assert_awaited_with({"day": 2})

    await zone.async_set_zone_schedule('{"schedule": [{"day_of_week": 0}]}')
    mock_device.set_schedule.assert_awaited_with([{"day_of_week": 0}])

    await zone.async_set_zone_schedule({"schedule": [{"day_of_week": 1}]})
    mock_device.set_schedule.assert_awaited_with([{"day_of_week": 1}])

    await zone.async_set_zone_schedule([{"day_of_week": 2}])
    mock_device.set_schedule.assert_awaited_with([{"day_of_week": 2}])


async def test_hvac_properties_and_modes(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test RamsesHvac properties and mode determination.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:654321"

    mock_device.indoor_humidity = MagicMock(return_value=0.55)
    mock_device.indoor_temp = MagicMock(return_value=21.5)
    mock_device.fan_info = MagicMock(return_value=None)
    mock_device.get_bound_rem = MagicMock(return_value="30:987654")

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)

    # 1. async_added_to_hass
    with patch(
        "custom_components.ramses_cc.climate.RamsesEntity.async_added_to_hass",
        new_callable=AsyncMock,
    ) as mock_added:
        await hvac.async_added_to_hass()
        mock_added.assert_awaited()
        # Ensure underlying method was called
        mock_device.get_bound_rem.assert_called()
        assert hvac._bound_rem == "30:987654"

    # 2. Properties
    assert hvac.current_humidity == 55

    mock_device.indoor_humidity = MagicMock(return_value=None)
    # NEW CACHE LOGIC:
    assert hvac.current_humidity == 55

    assert hvac.current_temperature == 21.5

    mock_device.indoor_temp = MagicMock(return_value=None)
    # NEW CACHE LOGIC:
    assert hvac.current_temperature == 21.5

    assert hvac.preset_mode == PRESET_NONE

    attrs = hvac.extra_state_attributes
    assert attrs["bound_rem"] == "30:987654"

    # 3. Mode/Action Logic
    # Fan Info None (Initial state without cache)
    mock_device.fan_info = MagicMock(return_value=None)
    assert hvac.hvac_mode is None
    assert hvac.hvac_action is None
    assert hvac.fan_mode is None

    # Fan Off
    mock_device.fan_info = MagicMock(return_value="off")
    assert hvac.hvac_mode == HVACMode.OFF
    assert hvac.hvac_action == HVACAction.OFF
    assert hvac.icon == "mdi:hvac-off"
    assert hvac.fan_mode == "off"

    # Fan Low
    mock_device.fan_info = MagicMock(return_value="low")
    assert hvac.hvac_mode == HVACMode.AUTO
    assert hvac.icon == "mdi:hvac"
    assert hvac.hvac_action == HVACAction.FAN
    assert hvac.fan_mode == "low"

    # NEW CACHE LOGIC: Dropped fan info retains cached "low"
    mock_device.fan_info = MagicMock(return_value=None)
    assert hvac.hvac_mode == HVACMode.AUTO
    assert hvac.hvac_action == HVACAction.FAN
    assert hvac.fan_mode == "low"


async def test_error_handling(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test protocol/transport errors raise HomeAssistantError.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=Evohome)
    mock_device.id = "01:999999"
    mock_device.zones = []

    mock_device.reset_mode = AsyncMock()
    mock_device.set_mode = AsyncMock()
    mock_device.get_faultlog = AsyncMock()

    controller = RamsesController(
        mock_coordinator, mock_device, mock_description
    )
    cast(Any, controller).async_write_ha_state_delayed = MagicMock()

    # Define a list of methods and the mock target to fail
    # (method_to_call, args, mock_method_name_on_device)
    test_cases = [
        (controller.async_reset_system_mode, [], "reset_mode"),
        (controller.async_set_system_mode, ["auto"], "set_mode"),
        (controller.async_get_system_faults, [5], "get_faultlog"),
    ]

    for method, args, device_method_name in test_cases:
        # Case 1: ProtocolSendFailed
        getattr(
            mock_device, device_method_name
        ).side_effect = ProtocolSendFailed("Send failed")
        with pytest.raises(HomeAssistantError, match="Failed to .*"):
            await method(*args)

        # Case 2: TimeoutError
        getattr(mock_device, device_method_name).side_effect = TimeoutError(
            "Timed out"
        )
        with pytest.raises(HomeAssistantError, match="Failed to .*"):
            await method(*args)

        # Case 3: TransportError
        getattr(mock_device, device_method_name).side_effect = TransportError(
            "Transport error"
        )
        with pytest.raises(HomeAssistantError, match="Failed to .*"):
            await method(*args)

    # Zone Error Handling
    zone_device = MagicMock()
    zone_device.id = "04:888888"

    zone_device.reset_mode = AsyncMock()
    zone_device.reset_config = AsyncMock()
    zone_device.set_config = AsyncMock()
    zone_device.set_mode = AsyncMock()
    zone_device.get_schedule = AsyncMock()
    zone_device.set_schedule = AsyncMock()

    zone = RamsesZone(mock_coordinator, zone_device, mock_description)
    cast(Any, zone).async_write_ha_state_delayed = MagicMock()
    zone.async_write_ha_state = MagicMock()

    zone_cases = [
        (zone.async_reset_zone_mode, [], "reset_mode"),
        (zone.async_reset_zone_config, [], "reset_config"),
        (zone.async_set_zone_config, [], "set_config"),
        (zone.async_set_zone_mode, [ZoneMode.SCHEDULE], "set_mode"),
        (zone.async_get_zone_schedule, [], "get_schedule"),
        (zone.async_set_zone_schedule, ["{}"], "set_schedule"),
    ]

    for method, args, device_method_name in zone_cases:
        getattr(
            zone_device, device_method_name
        ).side_effect = ProtocolSendFailed("Boom")
        with pytest.raises(HomeAssistantError, match="Failed to .*"):
            await method(*args)


async def test_service_validation_errors(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test ServiceValidationError handling in Controller and Zone.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=Evohome)
    mock_device.id = "01:999999"
    mock_device.zones = []
    controller = RamsesController(
        mock_coordinator, mock_device, mock_description
    )

    # 1. Invalid HVAC Mode
    with pytest.raises(ServiceValidationError, match="invalid_hvac_mode"):
        await controller.async_set_hvac_mode(cast(HVACMode, "invalid_mode"))

    # 2. Invalid Preset Mode
    with pytest.raises(ServiceValidationError, match="invalid_preset_mode"):
        await controller.async_set_preset_mode("invalid_preset")

    # 3. prob.Invalid in async_set_hvac_mode
    with (
        patch.object(
            controller,
            "async_set_system_mode",
            side_effect=prob.Invalid("Boom"),
        ),
        pytest.raises(ServiceValidationError, match="validation_error"),
    ):
        await controller.async_set_hvac_mode(HVACMode.HEAT)

    # 4. prob.Invalid in async_set_preset_mode
    with (
        patch.object(
            controller,
            "async_set_system_mode",
            side_effect=prob.Invalid("Boom"),
        ),
        pytest.raises(ServiceValidationError, match="validation_error"),
    ):
        await controller.async_set_preset_mode(PRESET_AWAY)

    # Zone Validation Errors
    mock_zone_dev = MagicMock()
    mock_zone_dev.id = "04:123456"
    zone = RamsesZone(mock_coordinator, mock_zone_dev, mock_description)

    # 5. prob.Invalid in async_set_hvac_mode
    # The OFF path calls set_frost_mode directly on the device
    mock_zone_dev.set_frost_mode = AsyncMock(side_effect=prob.Invalid("Boom"))
    with pytest.raises(ServiceValidationError, match="validation_error"):
        await zone.async_set_hvac_mode(HVACMode.OFF)

    # 6. prob.Invalid in async_set_preset_mode (Zone mode fallback)
    with (
        patch.object(
            zone, "async_set_zone_mode", side_effect=prob.Invalid("Boom")
        ),
        pytest.raises(ServiceValidationError, match="validation_error"),
    ):
        await zone.async_set_preset_mode(PRESET_NONE)

    # 6a. prob.Invalid in async_set_preset_mode (TCS system routing)
    mock_zone_dev.tcs.set_mode = AsyncMock(side_effect=prob.Invalid("Boom"))
    with pytest.raises(ServiceValidationError, match="validation_error"):
        await zone.async_set_preset_mode(PRESET_AWAY)

    # 6b. KeyError for invalid preset fallback
    with pytest.raises(ServiceValidationError, match="invalid_preset_mode"):
        await zone.async_set_preset_mode("invalid_unmapped_preset")

    # 7. prob.Invalid in async_set_temperature
    with (
        patch.object(
            zone, "async_set_zone_mode", side_effect=prob.Invalid("Boom")
        ),
        pytest.raises(ServiceValidationError, match="validation_error"),
    ):
        await zone.async_set_temperature(temperature=20)


async def test_zone_scene_restoration(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test HA scene restore never leaves an override behind (issue 1432).

    HA replays captured climate state as hvac_mode -> temperature ->
    preset_mode.  For a zone that was following its schedule this
    sequence must be lossless, even when the schedule has moved on.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock()
    mock_device.id = "04:000002"
    mock_device.tcs = MagicMock()
    mock_device.tcs.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO}
    )
    mock_device.set_mode = AsyncMock()
    mock_device.reset_mode = AsyncMock()
    mock_device.set_frost_mode = AsyncMock()
    mock_device.config = MagicMock(
        return_value={"min_temp": 5, "max_temp": 35}
    )

    zone = RamsesZone(mock_coordinator, mock_device, mock_description)
    zone.async_write_ha_state = MagicMock()

    # A. Schedule unchanged: replaying heat/21/none creates no override
    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 21.0, SZ_MODE: ZoneMode.SCHEDULE}
    )
    mock_device.setpoint = MagicMock(return_value=21.0)

    await zone.async_set_hvac_mode(HVACMode.HEAT)  # captured heat
    await zone.async_set_temperature(temperature=21.0)  # captured 21
    await zone.async_set_preset_mode(PRESET_NONE)  # captured none

    # the only command sent is preset none returning to the schedule;
    # no override is ever created
    mock_device.set_frost_mode.assert_not_awaited()
    mock_device.reset_mode.assert_not_awaited()
    assert mock_device.set_mode.await_count == 1
    _, kwargs = mock_device.set_mode.await_args
    assert kwargs["mode"] == ZoneMode.SCHEDULE

    # B. Schedule moved 15 -> 18: the stale target briefly creates an
    # advanced override, but the preset-none restore returns the zone
    # to its (moved) schedule
    mock_device.set_mode.reset_mock()
    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 18.0, SZ_MODE: ZoneMode.SCHEDULE}
    )
    mock_device.setpoint = MagicMock(return_value=18.0)

    await zone.async_set_hvac_mode(HVACMode.HEAT)  # captured heat
    await zone.async_set_temperature(temperature=15.0)  # captured 15
    await zone.async_set_preset_mode(PRESET_NONE)  # captured none

    assert mock_device.set_mode.await_count == 2
    _, first_kwargs = mock_device.set_mode.await_args_list[0]
    assert first_kwargs["mode"] == ZoneMode.ADVANCED  # transient
    assert first_kwargs["setpoint"] == 15.0
    # ...undone by the preset restore: the net result is the schedule
    _, last_kwargs = mock_device.set_mode.await_args_list[1]
    assert last_kwargs["mode"] == ZoneMode.SCHEDULE

    # C. Re-applying OFF to a zone already in a frost hold is a no-op
    mock_device.set_mode.reset_mock()
    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 21.0, SZ_MODE: ZoneMode.SCHEDULE}
    )
    await zone.async_set_hvac_mode(HVACMode.OFF)
    mock_device.set_frost_mode.assert_awaited_once()

    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 5.0, SZ_MODE: ZoneMode.PERMANENT}
    )
    mock_device.setpoint = MagicMock(return_value=5.0)
    await zone.async_set_hvac_mode(HVACMode.OFF)
    mock_device.set_frost_mode.assert_awaited_once()  # still just once

    # D. OFF -> HEAT restore returns the zone to its schedule
    mock_device.reset_mode.reset_mock()
    mock_device.set_mode.reset_mock()
    await zone.async_set_hvac_mode(HVACMode.HEAT)
    mock_device.reset_mode.assert_awaited_once()
    mock_device.set_mode.assert_not_awaited()  # no invented setpoint


async def test_zone_extended_coverage(
    mock_coordinator: MagicMock, mock_description: MagicMock, freezer: Any
) -> None:
    """Test extended Zone logic for presets and config edges.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    :param freezer: The freezer fixture.
    """
    mock_device = MagicMock()
    mock_device.id = "04:123456"
    mock_device.tcs = MagicMock()

    mock_device.tcs.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO}
    )
    mock_device.setpoint = MagicMock(return_value=20.0)

    # Needs async mocks for the awaits
    mock_device.set_mode = AsyncMock()

    zone = RamsesZone(mock_coordinator, mock_device, mock_description)

    # 1. Preset Temporary (1 hour duration)
    with patch.object(zone, "async_set_zone_mode") as mock_set:
        await zone.async_set_preset_mode(PRESET_TEMPORARY)
        mock_set.assert_called_with(
            mode=ZoneMode.TEMPORARY, setpoint=20.0, duration=td(hours=1)
        )

    # 2. Preset Permanent
    with patch.object(zone, "async_set_zone_mode") as mock_set:
        await zone.async_set_preset_mode(PRESET_PERMANENT)
        mock_set.assert_called_with(
            mode=ZoneMode.PERMANENT, setpoint=20.0, duration=None
        )

    # 3. HVAC Mode logic when Config is None (fallback to default 5.0 °C)
    mock_device.config = MagicMock(return_value=None)
    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 4.0, SZ_MODE: ZoneMode.PERMANENT}
    )
    # 4.0 °C <= 5.0 °C default min_temp, permanent hold -> HVACMode.OFF
    assert zone.hvac_mode == HVACMode.OFF

    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 4.0, SZ_MODE: ZoneMode.ADVANCED}
    )
    # a non-permanent override at/below min_temp is not a frost hold
    assert zone.hvac_mode == HVACMode.HEAT

    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 20.0, SZ_MODE: ZoneMode.ADVANCED}
    )
    # 20.0 °C > 5.0 °C default min_temp -> HVACMode.HEAT
    assert zone.hvac_mode == HVACMode.HEAT


async def test_controller_immediate_update_on_commands(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test that controller writes state immediately after commands."""
    mock_device = MagicMock(spec=Evohome)
    mock_device.id = "01:123456"
    # Ensure device methods are AsyncMocks so they can be awaited
    mock_device.set_mode = AsyncMock()
    mock_device.reset_mode = AsyncMock()
    mock_device.get_faultlog = AsyncMock()

    controller = RamsesController(
        mock_coordinator, mock_device, mock_description
    )
    # Mock the HA state writer to verify it gets called
    controller.async_write_ha_state = MagicMock()

    # 1. Set HVAC Mode (calls set_mode)
    await controller.async_set_hvac_mode(HVACMode.OFF)
    mock_device.set_mode.assert_awaited()
    controller.async_write_ha_state.assert_called()
    controller.async_write_ha_state.reset_mock()

    # 2. Set Preset Mode (calls set_mode)
    await controller.async_set_preset_mode(PRESET_AWAY)
    mock_device.set_mode.assert_awaited()
    controller.async_write_ha_state.assert_called()
    controller.async_write_ha_state.reset_mock()

    # 3. Reset System Mode
    await controller.async_reset_system_mode()
    mock_device.reset_mode.assert_awaited()
    controller.async_write_ha_state.assert_called()
    controller.async_write_ha_state.reset_mock()


async def test_zone_immediate_update_on_commands(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test that the zone writes HA state immediately after commands."""
    mock_device = MagicMock()
    mock_device.id = "04:123456"
    mock_device.tcs = MagicMock()
    mock_device.tcs.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO}
    )

    # Ensure device methods are AsyncMocks
    mock_device.set_mode = AsyncMock()
    mock_device.reset_mode = AsyncMock()
    mock_device.set_config = AsyncMock()
    mock_device.reset_config = AsyncMock()
    mock_device.set_schedule = AsyncMock()
    # Correctly mock this as async since it is now awaited
    mock_device.set_frost_mode = AsyncMock()

    zone = RamsesZone(mock_coordinator, mock_device, mock_description)
    zone.async_write_ha_state = MagicMock()

    # 1. Set HVAC Mode: AUTO (calls reset_mode)
    await zone.async_set_hvac_mode(HVACMode.AUTO)
    mock_device.reset_mode.assert_awaited()
    zone.async_write_ha_state.assert_called()
    zone.async_write_ha_state.reset_mock()

    # 2. Set HVAC Mode: HEAT from a frost hold returns the zone to its
    # schedule (calls reset_mode); re-applying HEAT would be a no-op
    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 5.0, SZ_MODE: ZoneMode.PERMANENT}
    )
    mock_device.config = MagicMock(
        return_value={"min_temp": 5, "max_temp": 35}
    )
    mock_device.reset_mode.reset_mock()
    await zone.async_set_hvac_mode(HVACMode.HEAT)
    mock_device.reset_mode.assert_awaited()
    zone.async_write_ha_state.assert_called()
    zone.async_write_ha_state.reset_mock()
    mock_device.mode = MagicMock(return_value=None)

    # 3. Set Preset Mode (calls set_mode)
    # Note: Requires target_temperature logic, so we ensure it's not None
    with patch.object(RamsesZone, "native_target_temperature", new=20.0):
        await zone.async_set_preset_mode(PRESET_TEMPORARY)
    mock_device.set_mode.assert_awaited()
    zone.async_write_ha_state.assert_called()
    zone.async_write_ha_state.reset_mock()

    # 4. Set Temperature (calls set_mode)
    await zone.async_set_temperature(temperature=21.0)
    mock_device.set_mode.assert_awaited()
    zone.async_write_ha_state.assert_called()
    zone.async_write_ha_state.reset_mock()

    # 5. Reset Zone Config
    await zone.async_reset_zone_config()
    mock_device.reset_config.assert_awaited()
    zone.async_write_ha_state.assert_called()
    zone.async_write_ha_state.reset_mock()

    # 6. Set Zone Config
    await zone.async_set_zone_config(min_temp=10)
    mock_device.set_config.assert_awaited()
    zone.async_write_ha_state.assert_called()
    zone.async_write_ha_state.reset_mock()

    # 7. Set Zone Schedule
    await zone.async_set_zone_schedule("{}")
    mock_device.set_schedule.assert_awaited()
    zone.async_write_ha_state.assert_called()
    zone.async_write_ha_state.reset_mock()


async def test_zone_set_hvac_mode_error(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test error handling specifically for set_hvac_mode (HVACMode.OFF)."""
    mock_device = MagicMock()
    mock_device.id = "04:ERROR_MODE"
    # Ensure set_frost_mode fails with a transport exception
    mock_device.set_frost_mode = AsyncMock(
        side_effect=ProtocolSendFailed("Transport failed")
    )

    zone = RamsesZone(mock_coordinator, mock_device, mock_description)

    with pytest.raises(HomeAssistantError, match="Failed to set hvac mode"):
        await zone.async_set_hvac_mode(HVACMode.OFF)


async def test_extra_schema_validation(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test schema validation failures raise ServiceValidationError."""
    # 1. Controller: async_set_system_mode
    mock_ctl_device = MagicMock(spec=Evohome)
    mock_ctl_device.id = "01:000001"
    mock_ctl_device.zones = []
    controller = RamsesController(
        mock_coordinator, mock_ctl_device, mock_description
    )

    with (
        patch(
            "custom_components.ramses_cc.climate.SCH_SET_SYSTEM_MODE_EXTRA",
            side_effect=prob.Invalid("Invalid system mode extra"),
        ),
        pytest.raises(ServiceValidationError, match="validation_error"),
    ):
        await controller.async_set_system_mode(SystemMode.AUTO)

    # 2. Zone: async_set_zone_mode
    mock_zone_device = MagicMock()
    mock_zone_device.id = "04:000001"
    zone = RamsesZone(mock_coordinator, mock_zone_device, mock_description)

    with (
        patch(
            "custom_components.ramses_cc.climate.SCH_SET_ZONE_MODE_EXTRA",
            side_effect=prob.Invalid("Invalid zone mode extra"),
        ),
        pytest.raises(ServiceValidationError, match="validation_error"),
    ):
        await zone.async_set_zone_mode(mode=ZoneMode.TEMPORARY)


async def test_hvac_set_fan_mode_success_and_validation(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test RamsesHvac async_set_fan_mode success and input validation.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.set_fan_mode = AsyncMock()

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()

    # 1. Success Path
    await hvac.async_set_fan_mode("low")
    mock_device.set_fan_mode.assert_awaited_once_with("low")
    # No optimistic state write — stale-until-broadcast is by design (1116)
    hvac.async_write_ha_state.assert_not_called()

    # 2. Validation Error (Invalid Mode)
    with pytest.raises(ServiceValidationError, match="invalid_fan_mode"):
        await hvac.async_set_fan_mode("invalid_mode")

    # 3. Validation Error (fan_modes is None)
    # Temporarily override the class attribute for this instance
    cast(Any, hvac)._attr_fan_modes = None
    with pytest.raises(ServiceValidationError, match="invalid_fan_mode"):
        await hvac.async_set_fan_mode("low")


async def test_hvac_set_fan_mode_errors(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test RamsesHvac async_set_fan_mode error handling.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)

    # 1. AttributeError (simulating missing set_fan_mode in ramses_rf)
    mock_device.set_fan_mode = MagicMock(
        side_effect=AttributeError("Missing method")
    )

    with pytest.raises(
        HomeAssistantError,
        match="Underlying ramses_rf library lacks set_fan_mode",
    ):
        await hvac.async_set_fan_mode("low")

    # 2. Transport/Protocol Error
    # We simply overwrite the mock for the next test case; no deletion needed!
    mock_device.set_fan_mode = AsyncMock(
        side_effect=ProtocolSendFailed("Comms down")
    )

    with pytest.raises(HomeAssistantError, match="Failed to set fan mode"):
        await hvac.async_set_fan_mode("low")


@pytest.mark.parametrize(
    ("fan_mode", "cmd_string", "should_succeed"),
    [
        # 1. Valid CLI shorthand (Parsed cleanly by Command.from_cli)
        (
            "low",
            "W 37:111111 30:123456 22F1 000406",
            True,
        ),
        # 2. Raw log packet frame with leading space
        (
            "medium",
            " I --- 29:123150 29:099029 --:------ 22F1 003 000506",
            True,
        ),
        # 3. Raw log packet frame with "W" verb
        (
            "high",
            " W --- 29:123150 29:099029 --:------ 22F1 003 000606",
            True,
        ),
        # 4. Completely invalid garbage string
        (
            "auto",
            "THIS_IS_NOT_A_VALID_COMMAND",
            False,
        ),
        # 5. Malformed packet with missing device addresses
        (
            "low",
            " I --- 22F1 003 000406",
            False,
        ),
        # 6. Wrong verb letter
        (
            "medium",
            " X --- 29:123150 29:099029 --:------ 22F1 003 000506",
            False,
        ),
        # 7. Too much metadata / incorrect structure
        (
            "high",
            " W --- 29:123150 29:099029 --:------ 22F1 003 000606 GARBAGE",
            False,
        ),
    ],
)
async def test_hvac_set_fan_mode_custom_command_variations(
    mock_coordinator: MagicMock,
    mock_description: MagicMock,
    fan_mode: str,
    cmd_string: str,
    should_succeed: bool,
) -> None:
    """Test RamsesHvac async_set_fan_mode custom command logic."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem.return_value = "37:111111"

    # Explicitly mock the gateway and its async send command
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()

    # Inject parameterized custom command into the mocked coordinator.
    # Phase 4: commands live in coordinator.remotes (populated from schema
    # _commands), not in options[known_list].
    mock_coordinator.options = {}
    mock_coordinator.remotes = {"37:111111": {fan_mode: cmd_string}}

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()

    if should_succeed:
        await hvac.async_set_fan_mode(fan_mode)

        # Verify it was transmitted via the gateway
        mock_device._gateway.async_send_raw_command.assert_awaited_once()
        # Verify the fallback 2-byte default method was NOT called
        mock_device.set_fan_mode.assert_not_called()
        # No optimistic state write — by design (issue 1116)
        hvac.async_write_ha_state.assert_not_called()
    else:
        with pytest.raises(HomeAssistantError, match="Failed to set fan mode"):
            await hvac.async_set_fan_mode(fan_mode)

        # Verify it aborted before sending
        mock_device._gateway.async_send_raw_command.assert_not_called()


async def test_hvac_set_fan_mode_reads_from_remotes(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test that async_set_fan_mode reads from coordinator.remotes (schema _commands)."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem.return_value = "37:111111"
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()

    # Set up remotes (schema _commands) with a custom command for "low"
    mock_coordinator.remotes = {
        "37:111111": {"low": "W 37:111111 30:123456 22F1 000406"}
    }
    # Phase 4: known_list fallback removed — remotes is the only source.
    mock_coordinator.options = {}

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()

    await hvac.async_set_fan_mode("low")

    # Should have sent the command from remotes (schema _commands)
    mock_device._gateway.async_send_raw_command.assert_awaited_once()
    sent_cmd = mock_device._gateway.async_send_raw_command.call_args[0][0]
    assert "000406" in str(sent_cmd), "Should use remotes command"
    mock_device.set_fan_mode.assert_not_called()


async def test_hvac_set_fan_mode_rem_not_faked_raises(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """async_set_fan_mode REM fallback raises if bound REM is not faked."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem.return_value = "37:111111"
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()

    mock_coordinator.remotes = {
        "37:111111": {"low": "W 37:111111 30:123456 22F1 000406"}
    }
    mock_coordinator.options = {SZ_KNOWN_LIST: {}}

    # Bound REM device exists but is NOT faked
    rem_dev = MagicMock()
    rem_dev.is_faked = False
    mock_coordinator.get_device = MagicMock(return_value=rem_dev)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()
    hvac._bound_rem = "37:111111"

    with pytest.raises(HomeAssistantError, match="not configured for faking"):
        await hvac.async_set_fan_mode("low")

    # Should NOT have sent the command
    mock_device._gateway.async_send_raw_command.assert_not_awaited()


async def test_hvac_set_fan_mode_rem_faked_sends(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """async_set_fan_mode REM fallback sends when bound REM IS faked."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem.return_value = "37:111111"
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()

    mock_coordinator.remotes = {
        "37:111111": {"low": "W 37:111111 30:123456 22F1 000406"}
    }
    mock_coordinator.options = {SZ_KNOWN_LIST: {}}

    # Bound REM device exists and IS faked
    rem_dev = MagicMock()
    rem_dev.is_faked = True
    mock_coordinator.get_device = MagicMock(return_value=rem_dev)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()
    hvac._bound_rem = "37:111111"

    await hvac.async_set_fan_mode("low")

    # Should have sent the command
    mock_device._gateway.async_send_raw_command.assert_awaited_once()
    mock_device.set_fan_mode.assert_not_called()


async def test_hvac_set_fan_mode_rem_not_found_sends(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """async_set_fan_mode REM fallback sends when bound REM device not found.

    If get_device returns None (device not in registry), we can't check
    is_faked — fall through to sending, matching the remote.py behaviour
    where the check is only done when the device object is available.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem.return_value = "37:111111"
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()

    mock_coordinator.remotes = {
        "37:111111": {"low": "W 37:111111 30:123456 22F1 000406"}
    }
    mock_coordinator.options = {SZ_KNOWN_LIST: {}}

    # Bound REM device not found in registry
    mock_coordinator.get_device = MagicMock(return_value=None)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()
    hvac._bound_rem = "37:111111"

    await hvac.async_set_fan_mode("low")

    # Should have sent the command (no is_faked check possible)
    mock_device._gateway.async_send_raw_command.assert_awaited_once()


async def test_hvac_set_fan_mode_unrecognized_format_raises(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """async_set_fan_mode raises on unrecognized command format.

    When a fan_mode IS found in the FAN's _commands but its value is
    neither a dict template ({verb, code, payload}) nor a raw packet
    string, the code must raise a clear error instead of silently
    falling through to the ramses_rf native set_fan_mode (which would
    reject custom names with a confusing 'not valid for scheme'
    error).  See issue 985.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem.return_value = "37:111111"
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()
    mock_device.set_fan_mode = AsyncMock()

    # FAN has a command with an unrecognized format (dict with a
    # code key so it classifies as 'mode' and appears in fan_modes,
    # but missing verb/payload so _is_command_dict returns False)
    mock_coordinator.remotes = {
        "30:123456": {"laag": {"code": "22F1"}},
    }
    mock_coordinator.options = {SZ_KNOWN_LIST: {}}

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()
    hvac._bound_rem = "37:111111"

    with pytest.raises(
        HomeAssistantError, match="unrecognized command format"
    ):
        await hvac.async_set_fan_mode("laag")

    # Should NOT have sent the command
    mock_device._gateway.async_send_raw_command.assert_not_awaited()
    # Should NOT have fallen through to the ramses_rf native method
    mock_device.set_fan_mode.assert_not_called()


# ---------------------------------------------------------------------------
# Phase 3d.6: _commands override vs native CQRS builder precedence tests
# ---------------------------------------------------------------------------


async def test_set_fan_mode_with_fan_commands_override(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """FAN's _commands (dict template) wins over native set_fan_mode.

    Precedence: FAN _commands > REM _commands > known_list > native.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem.return_value = "37:111111"
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()
    mock_device.set_fan_mode = AsyncMock()

    # FAN has _commands as dict template (Phase 3b format)
    mock_coordinator.remotes = {
        "30:123456": {
            "boost": {"verb": "W", "code": "22F1", "payload": "000706"}
        },
        # REM also has a command for "boost" — FAN should win
        "37:111111": {"boost": "W 37:111111 30:123456 22F1 000999"},
    }
    mock_coordinator.options = {SZ_KNOWN_LIST: {}}

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()
    hvac._bound_rem = "37:111111"

    await hvac.async_set_fan_mode("boost")

    # Should have sent via async_send_raw_command (FAN template), NOT native
    mock_device._gateway.async_send_raw_command.assert_awaited_once()
    cmd = mock_device._gateway.async_send_raw_command.call_args.args[0]
    assert "000706" in str(cmd), "Should use FAN template"
    mock_device.set_fan_mode.assert_not_called()


async def test_set_fan_mode_with_rem_commands_override(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """REM's _commands (packet string) wins over native set_fan_mode.

    When FAN has no _commands but bound REM does, REM command is used.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem.return_value = "37:111111"
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()
    mock_device.set_fan_mode = AsyncMock()

    # FAN has no _commands; REM has packet string
    mock_coordinator.remotes = {
        "37:111111": {"low": "W 37:111111 30:123456 22F1 000406"},
    }
    mock_coordinator.options = {SZ_KNOWN_LIST: {}}

    # REM is faked
    rem_dev = MagicMock()
    rem_dev.is_faked = True
    mock_coordinator.get_device = MagicMock(return_value=rem_dev)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()
    hvac._bound_rem = "37:111111"

    await hvac.async_set_fan_mode("low")

    # Should have sent via async_send_raw_command (REM packet string), NOT native
    mock_device._gateway.async_send_raw_command.assert_awaited_once()
    sent_cmd = mock_device._gateway.async_send_raw_command.call_args[0][0]
    assert "000406" in str(sent_cmd), "Should use REM command"
    mock_device.set_fan_mode.assert_not_called()


async def test_set_fan_mode_native_fallback(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """No _commands on FAN or REM → native set_fan_mode is called.

    This is the lowest priority fallback (ramses_rf's own method,
    which internally uses CQRS build_set_fan_mode in 0.58.3).
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem.return_value = "37:111111"
    mock_device.set_fan_mode = AsyncMock()

    # No _commands anywhere
    mock_coordinator.remotes = {}
    mock_coordinator.options = {SZ_KNOWN_LIST: {}}

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()

    await hvac.async_set_fan_mode("auto")

    # Should have called native set_fan_mode, NOT async_send_raw_command
    mock_device.set_fan_mode.assert_awaited_once_with("auto")


async def test_set_fan_mode_fan_commands_wins_over_rem_and_native(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Full precedence: FAN _commands > REM _commands > native.

    All three sources have a command for the same mode — FAN wins.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem.return_value = "37:111111"
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()
    mock_device.set_fan_mode = AsyncMock()

    mock_coordinator.remotes = {
        # FAN dict template (Phase 3b)
        "30:123456": {
            "low": {"verb": "W", "code": "22F1", "payload": "000406"}
        },
        # REM packet string (Phase 3a) — different payload
        "37:111111": {"low": "W 37:111111 30:123456 22F1 000999"},
    }
    # Phase 4: known_list fallback removed — remotes is the only source.
    mock_coordinator.options = {}

    # REM is faked (so REM path would work if FAN didn't have the command)
    rem_dev = MagicMock()
    rem_dev.is_faked = True
    mock_coordinator.get_device = MagicMock(return_value=rem_dev)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()
    hvac._bound_rem = "37:111111"

    await hvac.async_set_fan_mode("low")

    # FAN template should win (payload 000406)
    mock_device._gateway.async_send_raw_command.assert_awaited_once()
    cmd = mock_device._gateway.async_send_raw_command.call_args.args[0]
    assert "000406" in str(cmd), "FAN template should win"
    assert "000999" not in str(cmd), "REM command should not be used"
    mock_device.set_fan_mode.assert_not_called()


async def test_set_fan_mode_with_fan_raw_string_commands_defensive_guard(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """FAN's _commands with raw packet string sends packet directly.

    Defensive guard for issue #995: when a user defines raw packet strings
    directly under FAN._commands, async_set_fan_mode should parse and send
    them rather than falling through to native set_fan_mode scheme validation.
    """
    # Arrange
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:022222"
    mock_device.get_bound_rem.return_value = "29:091138"
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()
    mock_device.set_fan_mode = AsyncMock()

    # FAN has raw packet string directly under _commands (issue #995 scenario)
    mock_coordinator.remotes = {
        "32:022222": {
            "laag": " I --- 29:123150 29:099029 --:------ 22F1 003 000206"
        },
    }
    mock_coordinator.options = {}

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()

    # Act
    await hvac.async_set_fan_mode("laag")

    # Assert
    mock_device._gateway.async_send_raw_command.assert_awaited_once()
    cmd = mock_device._gateway.async_send_raw_command.call_args.args[0]
    assert "000206" in str(cmd)
    mock_device.set_fan_mode.assert_not_called()


# ---------------------------------------------------------------------------
# Phase 3a: fan_modes property tests
# ---------------------------------------------------------------------------


def test_fan_modes_includes_custom_commands_from_remotes(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """fan_modes property extends base modes with custom command names."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem = MagicMock(return_value="37:111111")

    mock_coordinator.remotes = {
        "37:111111": {
            "boost": "W 37:111111 30:123456 22F1 000406",
            "speed_1": "W 37:111111 30:123456 22F1 000407",
        }
    }

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac._bound_rem = "37:111111"

    modes = hvac.fan_modes
    assert modes is not None
    # Base modes are present
    assert "off" in modes
    assert "low" in modes
    assert "medium" in modes
    assert "high" in modes
    # Custom commands are appended
    assert "boost" in modes
    assert "speed_1" in modes
    # No duplicates
    assert len(modes) == len(set(modes))


def test_fan_modes_no_bound_rem_returns_base_only(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """fan_modes returns base modes when no bound REM exists."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem = MagicMock(return_value=None)

    mock_coordinator.remotes = {"37:111111": {"boost": "packet"}}

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac._bound_rem = None

    modes = hvac.fan_modes
    assert modes is not None
    assert "boost" not in modes
    assert "low" in modes


def test_fan_modes_empty_remotes_returns_base_only(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """fan_modes returns base modes when remotes has no commands for bound REM."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem = MagicMock(return_value="37:111111")

    mock_coordinator.remotes = {}

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac._bound_rem = "37:111111"

    modes = hvac.fan_modes
    assert modes is not None
    assert "low" in modes
    assert "boost" not in modes


def test_fan_modes_no_duplicates_when_command_matches_base_mode(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """fan_modes doesn't duplicate a custom command that matches a base mode name."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem = MagicMock(return_value="37:111111")

    # "low" is both a base mode and a custom command
    mock_coordinator.remotes = {
        "37:111111": {"low": "W 37:111111 30:123456 22F1 000406"},
    }

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac._bound_rem = "37:111111"

    modes = hvac.fan_modes
    assert modes is not None
    assert modes.count("low") == 1


def test_fan_modes_excludes_non_mode_commands(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """fan_modes only includes 22F1 (mode) commands, not 2411/22F7/22F3."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:153289"
    mock_device.get_bound_rem = MagicMock(return_value=None)

    mock_coordinator.remotes = {
        "32:153289": {
            # 22F1 — should appear in fan_modes
            "high": {"code": "22F1", "payload": "000307", "verb": "I"},
            "low": {"code": "22F1", "payload": "000107", "verb": "I"},
            # 2411 — should NOT appear
            "request_filter_time": {
                "code": "2411",
                "payload": "000031",
                "verb": "RQ",
            },
            "set_moist_sense": {
                "code": "2411",
                "payload": "000052",
                "verb": "W",
            },
            # 22F7 — should NOT appear
            "bypass_open": {"code": "22F7", "payload": "00FFEF", "verb": "W"},
            # 22F3 — should NOT appear
            "high_15": {"code": "22F3", "payload": "00FF01", "verb": "W"},
            # 10D0 — should NOT appear
            "reset_filter": {"code": "10D0", "payload": "000000", "verb": "W"},
        }
    }

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac._bound_rem = None

    modes = hvac.fan_modes
    assert modes is not None
    # Mode commands present
    assert "high" in modes
    assert "low" in modes
    # Non-mode commands excluded
    assert "request_filter_time" not in modes
    assert "set_moist_sense" not in modes
    assert "bypass_open" not in modes
    assert "high_15" not in modes
    assert "reset_filter" not in modes


def test_fan_modes_excludes_non_mode_packet_strings(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """fan_modes filters packet strings by code too."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:153289"
    mock_device.get_bound_rem = MagicMock(return_value="37:111111")

    mock_coordinator.remotes = {
        "37:111111": {
            # 22F1 packet string — should appear
            "boost": "W 37:111111 32:153289 22F1 000406",
            # 2411 packet string — should NOT appear
            "get_param": "RQ 37:111111 32:153289 2411 002 0031",
        }
    }

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac._bound_rem = "37:111111"

    modes = hvac.fan_modes
    assert modes is not None
    assert "boost" in modes
    assert "get_param" not in modes


def test_command_type_explicit_tag_overrides_inference(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Explicit 'type' field in dict template overrides code-based inference."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:153289"
    mock_device.get_bound_rem = MagicMock(return_value=None)

    mock_coordinator.remotes = {
        "32:153289": {
            # 22F1 but tagged as 'config' — should NOT appear in fan_modes
            "weird_config": {
                "code": "22F1",
                "payload": "000307",
                "verb": "I",
                "type": "config",
            },
            # 2411 but tagged as 'mode' — SHOULD appear in fan_modes
            "weird_mode": {
                "code": "2411",
                "payload": "000031",
                "verb": "RQ",
                "type": "mode",
            },
        }
    }

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac._bound_rem = None

    modes = hvac.fan_modes
    assert modes is not None
    assert "weird_mode" in modes
    assert "weird_config" not in modes


def test_fan_modes_strategy_mode_override_with_different_code(
    hass: HomeAssistant,
    mock_coordinator: MagicMock,
    mock_description: MagicMock,
) -> None:
    """A _commands entry that matches a strategy mode name is included
    even if its code is not 22F1 (user override of strategy mode)."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:153289"
    mock_device.get_bound_rem = MagicMock(return_value=None)
    mock_device.get_configured_strategy = MagicMock(
        return_value=OrconStrategy()
    )

    mock_coordinator.remotes = {
        "32:153289": {
            # "high" is an Orcon strategy mode name, but the user
            # overrode it with a 2411 command — still a mode override
            "high": {
                "code": "2411",
                "payload": "000043",
                "verb": "W",
            },
            # "request_filter_time" is NOT a strategy mode name,
            # and code is 2411 — should be excluded
            "request_filter_time": {
                "code": "2411",
                "payload": "000031",
                "verb": "RQ",
            },
        }
    }
    mock_coordinator.options = {}

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.hass = hass
    hvac._bound_rem = None

    modes = hvac.fan_modes
    assert modes is not None
    # "high" is a strategy mode name → included as override
    assert "high" in modes
    # "request_filter_time" is not a strategy mode and code is 2411 → excluded
    assert "request_filter_time" not in modes


# ---------------------------------------------------------------------------
# Phase 3a: set_fan_mode intercept — additional edge case tests
# ---------------------------------------------------------------------------


async def test_set_fan_mode_standard_mode_not_intercepted(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Standard fan modes call device.set_fan_mode, not the custom command path."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem = MagicMock(return_value="37:111111")
    mock_device.set_fan_mode = AsyncMock()
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()

    # remotes has a custom command, but NOT for "low"
    mock_coordinator.remotes = {
        "37:111111": {"boost": "W 37:111111 30:123456 22F1 000406"}
    }

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()

    await hvac.async_set_fan_mode("low")

    # Standard path: set_fan_mode called, async_send_raw_command NOT called
    mock_device.set_fan_mode.assert_awaited_once_with("low")
    mock_device._gateway.async_send_raw_command.assert_not_called()


async def test_set_fan_mode_custom_command_sends_via_gateway(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Custom fan mode sends raw packet via gateway, not device.set_fan_mode."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem = MagicMock(return_value="37:111111")
    mock_device.set_fan_mode = AsyncMock()
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()

    mock_coordinator.remotes = {
        "37:111111": {"boost": "W 37:111111 30:123456 22F1 000406"}
    }

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()

    await hvac.async_set_fan_mode("boost")

    # Intercept path: async_send_raw_command called, set_fan_mode NOT called
    mock_device._gateway.async_send_raw_command.assert_awaited_once()
    mock_device.set_fan_mode.assert_not_called()
    # No optimistic state write — by design (issue 1116)
    hvac.async_write_ha_state.assert_not_called()


async def test_set_fan_mode_custom_command_from_remotes(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """remotes (schema _commands) is the source for custom commands (Phase 4)."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem = MagicMock(return_value="37:111111")
    mock_device.set_fan_mode = AsyncMock()
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()

    mock_coordinator.remotes = {
        "37:111111": {"boost": "W 37:111111 30:123456 22F1 000AAA"}
    }
    # Phase 4: known_list fallback removed — remotes is the only source.
    mock_coordinator.options = {}

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()

    await hvac.async_set_fan_mode("boost")

    mock_device._gateway.async_send_raw_command.assert_awaited_once()
    sent_cmd = mock_device._gateway.async_send_raw_command.call_args[0][0]
    assert "000AAA" in str(sent_cmd), "Should use remotes command"


async def test_set_fan_mode_validation_uses_dynamic_fan_modes(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """set_fan_mode accepts custom command names because fan_modes is dynamic."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem = MagicMock(return_value="37:111111")
    mock_device.set_fan_mode = AsyncMock()
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()

    mock_coordinator.remotes = {
        "37:111111": {"my_custom_mode": "W 37:111111 30:123456 22F1 000406"}
    }

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()

    # "my_custom_mode" is NOT in the static _attr_fan_modes, but IS in the
    # dynamic fan_modes property (extended from remotes). This should NOT
    # raise ServiceValidationError.
    await hvac.async_set_fan_mode("my_custom_mode")

    mock_device._gateway.async_send_raw_command.assert_awaited_once()
    mock_device.set_fan_mode.assert_not_called()


async def test_set_fan_mode_unknown_custom_mode_raises_validation_error(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """A mode not in base fan_modes and not in remotes raises validation error."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem = MagicMock(return_value="37:111111")
    mock_device.set_fan_mode = AsyncMock()

    mock_coordinator.remotes = {
        "37:111111": {"boost": "W 37:111111 30:123456 22F1 000406"}
    }

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)

    # "turbo" is not a base mode and not in remotes
    with pytest.raises(ServiceValidationError, match="invalid_fan_mode"):
        await hvac.async_set_fan_mode("turbo")


async def test_hvac_set_preset_mode(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test RamsesHvac async_set_preset_mode success and error handling."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()

    # 1. Validation Error (preset_modes is currently None)
    with pytest.raises(ServiceValidationError, match="invalid_preset_mode"):
        await hvac.async_set_preset_mode("eco")

    # Temporarily override the class attribute to test the execution paths
    cast(Any, hvac)._attr_preset_modes = ["eco", "away"]

    # 2. Validation Error (Invalid Mode requested)
    with pytest.raises(ServiceValidationError, match="invalid_preset_mode"):
        await hvac.async_set_preset_mode("invalid_preset")

    # 3. AttributeError (simulating missing set_preset_mode in ramses_rf)
    mock_device.set_preset_mode = MagicMock(
        side_effect=AttributeError("Missing method")
    )
    with pytest.raises(
        HomeAssistantError,
        match="Underlying ramses_rf lacks set_preset_mode",
    ):
        await hvac.async_set_preset_mode("eco")

    # 4. Success Path
    mock_device.set_preset_mode = AsyncMock()
    await hvac.async_set_preset_mode("away")
    mock_device.set_preset_mode.assert_awaited_once_with("away")
    hvac.async_write_ha_state.assert_called_once()

    # 5. Generic Error Path
    mock_device.set_preset_mode = AsyncMock(
        side_effect=TransportError("Comms down")
    )
    with pytest.raises(HomeAssistantError, match="Failed to set preset mode"):
        await hvac.async_set_preset_mode("eco")


async def test_climate_cooling_support(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Test climate cooling action, mode, and mode setting."""
    # Arrange Controller
    mock_controller_dev = MagicMock(spec=Evohome)
    mock_controller_dev.id = "01:123456"
    mock_controller_dev.zones = []
    mock_controller_dev.set_mode = AsyncMock()
    mock_controller_dev.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO}
    )
    controller = RamsesController(
        mock_coordinator, mock_controller_dev, mock_description
    )
    controller.async_write_ha_state = MagicMock()

    # Act & Assert Controller cooling demand and idle actions
    mock_controller_dev.thermal_demand = MagicMock(
        return_value=ThermalDemandDTO(
            thermal_demand=0.75, mode=ThermalMode.COOL
        )
    )
    assert controller.hvac_action == HVACAction.COOLING

    mock_controller_dev.thermal_demand = MagicMock(
        return_value=ThermalDemandDTO(
            thermal_demand=0.0, mode=ThermalMode.COOL
        )
    )
    assert controller.hvac_action == HVACAction.IDLE

    # Act & Assert Controller cooling mode
    mock_controller_dev.thermal_mode = MagicMock(return_value=ThermalMode.COOL)
    assert controller.hvac_mode == HVACMode.COOL
    assert HVACMode.COOL in controller.hvac_modes

    # Act & Assert Controller set hvac_mode to COOL
    await controller.async_set_hvac_mode(HVACMode.COOL)
    mock_controller_dev.set_mode.assert_awaited_with(
        SystemMode.AUTO, until=None
    )

    # Arrange Zone
    mock_zone_dev = MagicMock(spec=Zone)
    mock_zone_dev.id = "04:123456"
    mock_zone_dev.index = "01"
    mock_zone_dev.tcs = mock_controller_dev
    mock_zone_dev.config = MagicMock(
        return_value={"min_temp": 5, "max_temp": 35}
    )
    mock_zone_dev.mode = MagicMock(
        return_value={SZ_MODE: ZoneMode.SCHEDULE, SZ_SETPOINT: 21.0}
    )
    mock_zone_dev.set_mode = AsyncMock()
    zone = RamsesZone(mock_coordinator, mock_zone_dev, mock_description)
    zone.async_write_ha_state = MagicMock()

    # Act & Assert Zone cooling demand and idle actions
    mock_zone_dev.thermal_demand = MagicMock(
        return_value=ThermalDemandDTO(
            thermal_demand=0.5, mode=ThermalMode.COOL
        )
    )
    assert zone.hvac_action == HVACAction.COOLING

    mock_zone_dev.thermal_demand = MagicMock(
        return_value=ThermalDemandDTO(
            thermal_demand=0.0, mode=ThermalMode.COOL
        )
    )
    assert zone.hvac_action == HVACAction.IDLE

    # Act & Assert Zone cooling mode
    mock_zone_dev.thermal_mode = MagicMock(return_value=ThermalMode.COOL)
    assert zone.hvac_mode == HVACMode.COOL
    assert HVACMode.COOL in zone.hvac_modes

    # Act & Assert Zone set hvac_mode to COOL: re-applying the reported
    # mode is a no-op, and no setpoint is ever invented (issue 1432)
    await zone.async_set_hvac_mode(HVACMode.COOL)
    assert mock_zone_dev.set_mode.await_count == 0
    mock_zone_dev.reset_mode.assert_not_awaited()

    # COOL from a non-cool state returns the zone to its schedule
    mock_zone_dev.thermal_mode = MagicMock(return_value=ThermalMode.HEAT)
    await zone.async_set_hvac_mode(HVACMode.COOL)
    mock_zone_dev.reset_mode.assert_awaited_once()
    assert mock_zone_dev.set_mode.await_count == 0


@pytest.mark.parametrize(
    ("fan_info_input", "expected_action", "expected_mode", "expected_icon"),
    [
        # 1. Standard off
        ("off", HVACAction.OFF, HVACMode.OFF, "mdi:hvac-off"),
        # 2. Auto mode (Issue #500 HomeKit compatibility)
        ("auto", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        # 3. Common speeds
        ("low", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("medium", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("high", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("boost", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("away", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("trickle", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        # 4. Standard 31DA semantic fan info strings
        ("speed 1, low", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("speed 2, medium", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("speed 3, high", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("speed 4", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("speed 5", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("speed 6", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("speed 7", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("speed 8", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("speed 9", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("speed 10", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        # 5. Temporary overrides
        (
            "speed 1 temporary override",
            HVACAction.FAN,
            HVACMode.AUTO,
            "mdi:hvac",
        ),
        (
            "speed 2 temporary override",
            HVACAction.FAN,
            HVACMode.AUTO,
            "mdi:hvac",
        ),
        (
            "speed 3 temporary override",
            HVACAction.FAN,
            HVACMode.AUTO,
            "mdi:hvac",
        ),
        (
            "speed 4 temporary override",
            HVACAction.FAN,
            HVACMode.AUTO,
            "mdi:hvac",
        ),
        (
            "speed 5 temporary override",
            HVACAction.FAN,
            HVACMode.AUTO,
            "mdi:hvac",
        ),
        (
            "speed 6 temporary override",
            HVACAction.FAN,
            HVACMode.AUTO,
            "mdi:hvac",
        ),
        (
            "speed 7 temporary override",
            HVACAction.FAN,
            HVACMode.AUTO,
            "mdi:hvac",
        ),
        (
            "speed 8 temporary override",
            HVACAction.FAN,
            HVACMode.AUTO,
            "mdi:hvac",
        ),
        (
            "speed 9 temporary override",
            HVACAction.FAN,
            HVACMode.AUTO,
            "mdi:hvac",
        ),
        (
            "speed 10 temporary override",
            HVACAction.FAN,
            HVACMode.AUTO,
            "mdi:hvac",
        ),
        # 6. Custom timer and bypass remote commands
        ("high_15", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("high_30", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("high_60", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("low_15", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("low_30", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("low_60", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("medium_15", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("medium_30", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("medium_60", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("bypass_open", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("bypass_close", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        ("bypass_auto", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        # 7. Unknown or quirk string
        ("-unknown 0x36-", HVACAction.FAN, HVACMode.AUTO, "mdi:hvac"),
        # 8. Uninitialised / None
        (None, None, None, "mdi:hvac"),
    ],
)
async def test_hvac_fan_info_combinations(
    mock_coordinator: MagicMock,
    mock_description: MagicMock,
    fan_info_input: str | None,
    expected_action: HVACAction | None,
    expected_mode: HVACMode | None,
    expected_icon: str,
) -> None:
    # Arrange
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.fan_info = MagicMock(return_value=fan_info_input)
    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)

    # Act & Assert
    assert hvac.hvac_action == expected_action
    assert hvac.hvac_mode == expected_mode
    assert hvac.fan_mode == fan_info_input
    assert hvac.icon == expected_icon


async def test_hvac_async_set_hvac_mode(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    # Arrange
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_set_fan_mode = AsyncMock()

    # Act & Assert - OFF
    await hvac.async_set_hvac_mode(HVACMode.OFF)
    hvac.async_set_fan_mode.assert_awaited_with(FAN_OFF)

    # Act & Assert - AUTO
    hvac.async_set_fan_mode.reset_mock()
    await hvac.async_set_hvac_mode(HVACMode.AUTO)
    hvac.async_set_fan_mode.assert_awaited_with(FAN_AUTO)

    # Act & Assert - Invalid mode (e.g. HEAT) raises ServiceValidationError
    with pytest.raises(ServiceValidationError, match="invalid_hvac_mode"):
        await hvac.async_set_hvac_mode(HVACMode.HEAT)


async def test_hvac_turn_on_off(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """The power button (turn_on/turn_off) maps to the AUTO/OFF HVAC modes."""
    # Arrange
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_set_hvac_mode = AsyncMock()

    # Assert - HA only accepts climate.turn_on/turn_off with these features
    assert hvac.supported_features & ClimateEntityFeature.TURN_ON
    assert hvac.supported_features & ClimateEntityFeature.TURN_OFF

    # Act & Assert - turn_off
    await hvac.async_turn_off()
    hvac.async_set_hvac_mode.assert_awaited_once_with(HVACMode.OFF)

    # Act & Assert - turn_on
    hvac.async_set_hvac_mode.reset_mock()
    await hvac.async_turn_on()
    hvac.async_set_hvac_mode.assert_awaited_once_with(HVACMode.AUTO)


async def test_zone_get_set_schedule_exceptions(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    # Arrange
    mock_device = MagicMock()
    mock_device.id = "04:123456"
    mock_device.tcs = MagicMock()
    mock_device.get_schedule = AsyncMock(side_effect=TypeError("Bad type"))
    mock_device.set_schedule = AsyncMock(side_effect=ValueError("Bad value"))
    zone = RamsesZone(mock_coordinator, mock_device, mock_description)

    # Act & Assert - get_schedule TypeError
    with pytest.raises(ServiceValidationError, match="error_get_schedule"):
        await zone.async_get_zone_schedule()

    # Act & Assert - set_schedule ValueError
    with pytest.raises(ServiceValidationError, match="error_set_schedule"):
        await zone.async_set_zone_schedule({"bad": "payload"})


async def test_hvac_custom_command_parse_failure(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    # Arrange
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()
    mock_coordinator.remotes = {
        "30:123456": {
            "custom_fan": {"verb": " I", "code": "22F1", "payload": "00"}
        }
    }
    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()

    # Act & Assert - parse_packet_string returns None -> ValueError caught and wrapped as HomeAssistantError
    with (
        patch(
            "custom_components.ramses_cc.climate.parse_packet_string",
            return_value=None,
        ),
        pytest.raises(HomeAssistantError, match="Failed to parse packet_str"),
    ):
        await hvac.async_set_fan_mode("custom_fan")


async def test_hvac_set_preset_mode_missing_method(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    # Arrange
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    if hasattr(mock_device, "set_preset_mode"):
        del mock_device.set_preset_mode
    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac._attr_preset_modes = ["eco"]

    # Act & Assert - AttributeError caught and wrapped as HomeAssistantError
    with pytest.raises(
        HomeAssistantError, match="lacks set_preset_mode capability"
    ):
        await hvac.async_set_preset_mode("eco")


# ---------------------------------------------------------------------------
# Strategy-based fan_modes (issue 1089)
# ---------------------------------------------------------------------------


async def test_fan_modes_no_scheme_returns_base_modes(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    # Arrange — device with no configured strategy
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:123456"
    mock_device.get_bound_rem = MagicMock(return_value=None)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)

    # Act
    modes = hvac.fan_modes

    # Assert — only the hardcoded base modes, no strategy modes
    assert modes is not None
    assert "off" in modes
    assert "auto" in modes
    assert "low" in modes
    assert "away" not in modes  # Orcon-only mode
    assert "laag" not in modes  # Orcon Dutch alias


async def test_fan_modes_orcon_includes_strategy_modes_and_aliases(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    # Arrange — Orcon-scheme device, HA language set to Dutch
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:123456"
    mock_device.get_configured_strategy = MagicMock(
        return_value=OrconStrategy()
    )
    mock_device.get_bound_rem = MagicMock(return_value=None)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.hass = MagicMock()
    hvac.hass.config.language = "nl"

    # Act
    modes = hvac.fan_modes

    # Assert — base modes + Orcon canonical modes + Dutch aliases
    assert modes is not None
    # Base modes
    assert "off" in modes
    assert "auto" in modes
    assert "low" in modes
    assert "medium" in modes
    assert "high" in modes
    # Orcon canonical modes (not in base list)
    assert "away" in modes
    assert "auto_alt" in modes
    assert "boost" in modes
    # Orcon Dutch aliases (bug 995) — visible because HA lang is "nl"
    assert "laag" in modes
    assert "hoog" in modes
    assert "afwezig" in modes
    assert "uit" in modes


async def test_fan_modes_orcon_hides_aliases_when_language_not_dutch(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    # Arrange — Orcon-scheme device, HA language set to English
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:123456"
    mock_device.get_configured_strategy = MagicMock(
        return_value=OrconStrategy()
    )
    mock_device.get_bound_rem = MagicMock(return_value=None)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.hass = MagicMock()
    hvac.hass.config.language = "en"

    # Act
    modes = hvac.fan_modes

    # Assert — canonical modes present, Dutch aliases hidden
    assert modes is not None
    assert "away" in modes
    assert "boost" in modes
    assert "laag" not in modes
    assert "hoog" not in modes
    assert "afwezig" not in modes
    assert "uit" not in modes


async def test_fan_modes_itho_includes_strategy_modes(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    # Arrange — Itho-scheme device, HA language English
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:123456"
    mock_device.get_configured_strategy = MagicMock(
        return_value=IthoStrategy()
    )
    mock_device.get_bound_rem = MagicMock(return_value=None)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.hass = MagicMock()
    hvac.hass.config.language = "en"

    # Act
    modes = hvac.fan_modes

    # Assert — base modes + Itho canonical modes, no Dutch aliases
    assert modes is not None
    assert "trickle" in modes  # Itho-only mode
    assert "away" not in modes  # Orcon-only, not in Itho
    assert "laag" not in modes  # Dutch alias, hidden (lang=en)


async def test_fan_modes_itho_dutch_aliases_when_language_nl(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    # Arrange — Itho-scheme device, HA language Dutch
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:123456"
    mock_device.get_configured_strategy = MagicMock(
        return_value=IthoStrategy()
    )
    mock_device.get_bound_rem = MagicMock(return_value=None)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.hass = MagicMock()
    hvac.hass.config.language = "nl"

    # Act
    modes = hvac.fan_modes

    # Assert — Itho has laag/hoog/uit but not afwezig (no "away" mode)
    assert modes is not None
    assert "trickle" in modes
    assert "laag" in modes  # Dutch alias for low
    assert "hoog" in modes  # Dutch alias for high
    assert "uit" in modes  # Dutch alias for off
    assert "afwezig" not in modes  # Itho has no "away" mode


async def test_fan_modes_unknown_scheme_returns_base_modes(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    # Arrange — device with an unknown scheme (no configured strategy)
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:123456"
    mock_device.get_configured_strategy = MagicMock(return_value=None)
    mock_device.get_bound_rem = MagicMock(return_value=None)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)

    # Act
    modes = hvac.fan_modes

    # Assert — falls back to base modes only
    assert modes is not None
    assert "off" in modes
    assert "auto" in modes
    assert "trickle" not in modes  # Itho-only
    assert "away" not in modes  # Orcon-only


async def test_fan_modes_orcon_accepts_dutch_alias_in_set_fan_mode(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    # Arrange — Orcon-scheme device, HA language Dutch so alias is
    # in fan_modes and passes HA validation
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:123456"
    mock_device.get_configured_strategy = MagicMock(
        return_value=OrconStrategy()
    )
    mock_device.set_fan_mode = AsyncMock()
    mock_device.get_bound_rem = MagicMock(return_value=None)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.hass = MagicMock()
    hvac.hass.config.language = "nl"
    hvac.async_write_ha_state = MagicMock()

    # Act — "laag" is in fan_modes (Dutch alias), so HA accepts it
    assert "laag" in (hvac.fan_modes or [])
    await hvac.async_set_fan_mode("laag")

    # Assert — ramses_rf receives the alias; strategy.fan_mode_to_hex
    # resolves it to the correct hex code
    mock_device.set_fan_mode.assert_awaited_once_with("laag")


async def test_zone_extra_state_attributes_with_ufh_circuits(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    # Arrange
    mock_zone = MagicMock(spec=Zone)
    mock_zone.id = "01:123456_01"
    mock_zone.index = "01"
    mock_zone.name = "Living Room"
    mock_zone.tcs = MagicMock(spec=Evohome)
    mock_zone.tcs.id = "01:123456"
    mock_zone.mode = {"mode": "follow_schedule"}
    mock_zone.thermal_demand = 0.45
    mock_zone.params = {}
    mock_zone.heating_type = "underfloor"
    mock_zone.config = {}
    mock_zone.setpoint_bounds = (5.0, 35.0)
    mock_zone.schedule = []
    mock_zone.schedule_version = 1

    circuit_dto1 = UfhCircuitDTO(
        ufh_index="00",
        zone_index="01",
        heat_demand=0.55,
        cooling_demand=0.0,
        circuit_mode=ThermalMode.HEAT,
        setpoint=21.0,
        min_temp=15.0,
        max_temp=28.0,
        flags=0,
    )
    circuit_dto2 = UfhCircuitDTO(
        ufh_index="01",
        zone_index="01",
        heat_demand=0.35,
        cooling_demand=None,
        circuit_mode=ThermalMode.OFF,
        setpoint=18.0,
        min_temp=15.0,
        max_temp=28.0,
        flags=0,
    )
    mock_zone.circuits = [circuit_dto1, circuit_dto2]

    zone_entity = RamsesZone(mock_coordinator, mock_zone, mock_description)

    # Act
    attrs = zone_entity.extra_state_attributes

    # Assert
    assert "circuits" in attrs
    assert len(attrs["circuits"]) == 2
    assert attrs["circuits"][0]["ufh_index"] == "00"
    assert attrs["circuits"][0]["circuit_mode"] == "heat"
    assert attrs["circuits"][0]["heat_demand"] == 0.55
    assert attrs["circuits"][1]["ufh_index"] == "01"
    assert attrs["circuits"][1]["circuit_mode"] == "off"

    assert attrs["circuit_heat_demands"] == {"00": 0.55, "01": 0.35}
    assert attrs["circuit_cooling_demands"] == {"00": 0.0}
    assert attrs["circuit_modes"] == {"00": "heat", "01": "off"}


async def test_zone_extra_state_attributes_without_circuits(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    # Arrange
    mock_zone = MagicMock(spec=Zone)
    mock_zone.id = "01:123456_02"
    mock_zone.index = "02"
    mock_zone.name = "Bedroom"
    mock_zone.tcs = MagicMock(spec=Evohome)
    mock_zone.tcs.id = "01:123456"
    mock_zone.mode = None
    mock_zone.thermal_demand = None
    mock_zone.params = None
    mock_zone.heating_type = None
    mock_zone.config = None
    mock_zone.setpoint_bounds = None
    mock_zone.schedule = None
    mock_zone.schedule_version = None
    mock_zone.circuits = []

    zone_entity = RamsesZone(mock_coordinator, mock_zone, mock_description)

    # Act
    attrs = zone_entity.extra_state_attributes

    # Assert
    assert "circuits" not in attrs
    assert "circuit_heat_demands" not in attrs
    assert "circuit_cooling_demands" not in attrs
    assert "circuit_modes" not in attrs


# ---------------------------------------------------------------------------
# No optimistic state update after set_fan_mode (issue 1116)
#
# Ventilators don't ack 22F1 — fan_info won't refresh until the next
# 31D9/31DA broadcast.  Per maintainer guidance this stale-until-broadcast
# behaviour is by design, so set_fan_mode must NOT write an optimistic
# value into _last_known_fan_info.  The selector is normalised from the
# descriptive fan_info via the device strategy (issue 1118).
# ---------------------------------------------------------------------------


async def test_set_fan_mode_native_no_optimistic_update(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Native set_fan_mode does not set _last_known_fan_info optimistically.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.set_fan_mode = AsyncMock()
    mock_device.fan_info = MagicMock(return_value=None)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()

    # Before: no cached fan_info
    assert hvac._last_known_fan_info is None

    await hvac.async_set_fan_mode("high")

    # After: still no cached fan_info — no optimistic update (by design)
    assert hvac._last_known_fan_info is None
    hvac.async_write_ha_state.assert_not_called()
    mock_device.set_fan_mode.assert_awaited_once()


async def test_set_fan_mode_fan_template_sends_without_optimistic(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """FAN _commands dict template path sends but sets no optimistic cache.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem.return_value = "37:111111"
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()
    mock_device.set_fan_mode = AsyncMock()
    mock_device.fan_info = MagicMock(return_value=None)

    mock_coordinator.remotes = {
        "30:123456": {
            "high": {"verb": "I", "code": "22F1", "payload": "000304"}
        },
    }
    mock_coordinator.options = {SZ_KNOWN_LIST: {}}

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()

    assert hvac._last_known_fan_info is None

    await hvac.async_set_fan_mode("high")

    # Sent via gateway, but no optimistic cache (by design)
    assert hvac._last_known_fan_info is None
    hvac.async_write_ha_state.assert_not_called()
    mock_device._gateway.async_send_raw_command.assert_awaited_once()
    mock_device.set_fan_mode.assert_not_called()


async def test_set_fan_mode_rem_packet_sends_without_optimistic(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """REM _commands packet string path sends but sets no optimistic cache.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem.return_value = "37:111111"
    mock_device._gateway = MagicMock()
    mock_device.gateway = mock_device._gateway
    mock_device._gateway.async_send_raw_command = AsyncMock()
    mock_device.set_fan_mode = AsyncMock()
    mock_device.fan_info = MagicMock(return_value=None)

    mock_coordinator.remotes = {
        "37:111111": {
            "low": "I 37:111111 30:123456 --:------ 22F1 003 000104"
        },
    }
    mock_coordinator.options = {SZ_KNOWN_LIST: {}}

    rem_dev = MagicMock()
    rem_dev.is_faked = True
    mock_coordinator.get_device = MagicMock(return_value=rem_dev)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()
    hvac._bound_rem = "37:111111"

    assert hvac._last_known_fan_info is None

    await hvac.async_set_fan_mode("low")

    # Sent via gateway, but no optimistic cache (by design)
    assert hvac._last_known_fan_info is None
    hvac.async_write_ha_state.assert_not_called()
    mock_device._gateway.async_send_raw_command.assert_awaited_once()
    mock_device.set_fan_mode.assert_not_called()


async def test_fan_mode_reflects_broadcast_only(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """fan_mode follows the broadcast fan_info, not an optimistic value.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.set_fan_mode = AsyncMock()
    # Initially no broadcast
    mock_device.fan_info = MagicMock(return_value=None)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac.async_write_ha_state = MagicMock()

    await hvac.async_set_fan_mode("high")
    # No broadcast yet — fan_mode stays None (no optimistic update)
    assert hvac._last_known_fan_info is None
    assert hvac.fan_mode is None

    # Later, the FAN broadcasts its real state
    mock_device.fan_info = MagicMock(return_value="medium")
    assert hvac.fan_mode == "medium"
    assert hvac._last_known_fan_info == "medium"


# ---------------------------------------------------------------------------
# fan_mode selector normalisation (issue 1118)
#
# ramses_rf keeps the descriptive 31DA fan_info ("speed 1, low" etc.) as
# parsed.  ramses_cc normalises it to the canonical name only for the
# selector (fan_mode) so the dropdown matches; the descriptive value is
# preserved as the fan_info state attribute.
# ---------------------------------------------------------------------------


def test_normalise_fan_info_descriptive_to_canonical() -> None:
    """Descriptive 31DA fan_info maps to the canonical fan_mode name."""
    strategy = OrconStrategy()
    assert _normalise_fan_info_for_selector("speed 1, low", strategy) == "low"
    assert (
        _normalise_fan_info_for_selector("speed 2, medium", strategy)
        == "medium"
    )
    assert (
        _normalise_fan_info_for_selector("speed 3, high", strategy) == "high"
    )


def test_normalise_fan_info_no_strategy_passes_through() -> None:
    """Without a strategy the descriptive value passes through unchanged."""
    assert (
        _normalise_fan_info_for_selector("speed 1, low", None)
        == "speed 1, low"
    )
    assert _normalise_fan_info_for_selector(None, None) is None


def test_normalise_fan_info_descriptive_no_match_passes_through() -> None:
    """Descriptive values whose suffix is not a canonical mode pass through."""
    strategy = OrconStrategy()
    # "speed 4" has no ", " suffix and is not a canonical Orcon mode
    assert _normalise_fan_info_for_selector("speed 4", strategy) == "speed 4"
    # "speed 1 temporary override" — suffix not canonical
    assert (
        _normalise_fan_info_for_selector(
            "speed 1 temporary override", strategy
        )
        == "speed 1 temporary override"
    )


def test_normalise_fan_info_already_canonical_passes_through() -> None:
    """Canonical names pass through unchanged."""
    strategy = OrconStrategy()
    assert _normalise_fan_info_for_selector("low", strategy) == "low"
    assert _normalise_fan_info_for_selector("auto", strategy) == "auto"
    assert _normalise_fan_info_for_selector("boost", strategy) == "boost"


async def test_fan_mode_normalised_and_fan_info_attribute_preserved(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """fan_mode is canonical; fan_info attribute keeps the descriptive value.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:123456"
    mock_device.get_configured_strategy = MagicMock(
        return_value=OrconStrategy()
    )
    mock_device.get_bound_rem = MagicMock(return_value=None)
    mock_device.fan_info = MagicMock(return_value="speed 1, low")

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)

    # Selector is normalised to the canonical name (matches the dropdown)
    assert hvac.fan_mode == "low"
    # Descriptive value is preserved as the fan_info state attribute
    attrs = hvac.extra_state_attributes
    assert attrs["fan_info"] == "speed 1, low"


async def test_fan_mode_no_scheme_passes_descriptive_through(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Without a scheme, fan_mode returns the descriptive fan_info as-is.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:123456"
    mock_device.get_bound_rem = MagicMock(return_value=None)
    mock_device.fan_info = MagicMock(return_value="speed 1, low")

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)

    assert hvac.fan_mode == "speed 1, low"
    attrs = hvac.extra_state_attributes
    assert attrs["fan_info"] == "speed 1, low"


async def test_hvac_falls_back_to_fan_mode_when_fan_info_none(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """RamsesHvac falls back to device.fan_mode when fan_info is None (issue 1416)."""
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:231719"
    mock_device.get_configured_strategy = MagicMock(
        return_value=OrconStrategy()
    )
    mock_device.get_bound_rem = MagicMock(return_value="29:151989")
    mock_device.fan_info = MagicMock(return_value=None)
    mock_device.fan_mode = MagicMock(return_value="high")

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)

    assert hvac.fan_mode == "high"
    assert hvac.hvac_mode == HVACMode.AUTO
    assert hvac.hvac_action == HVACAction.FAN
    assert hvac.icon == "mdi:hvac"
    assert "fan_info" not in hvac.extra_state_attributes

    mock_device.fan_mode = MagicMock(return_value="off")
    assert hvac.fan_mode == "off"
    assert hvac.hvac_mode == HVACMode.OFF
    assert hvac.hvac_action == HVACAction.OFF
    assert hvac.icon == "mdi:hvac-off"


# ---------------------------------------------------------------------------
# fan_modes dropdown filtering: only 22F1 commands (issue 1116)
#
# Non-22F1 commands (22F3 timers, 22F7 bypass, 2411 config, 10D0/31DA
# info) must NOT appear in the fan_modes dropdown.
# ---------------------------------------------------------------------------


async def test_fan_modes_filters_out_non_22f1_commands(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """fan_modes excludes 22F3/22F7/2411/10D0 commands from FAN _commands.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem.return_value = None
    mock_device.fan_info = MagicMock(return_value=None)

    # FAN _commands with a mix of 22F1, 22F3, 22F7, 2411, 10D0
    mock_coordinator.remotes = {
        "30:123456": {
            "high": {"verb": "I", "code": "22F1", "payload": "000304"},
            "low": {"verb": "I", "code": "22F1", "payload": "000104"},
            "timer_15": {
                "verb": "I",
                "code": "22F3",
                "payload": "00120F03040404",
            },
            "bypass_auto": {
                "verb": "W",
                "code": "22F7",
                "payload": "00FFEF",
            },
            "request_filter": {
                "verb": "RQ",
                "code": "2411",
                "payload": "000031",
            },
            "reset_filter": {
                "verb": "W",
                "code": "10D0",
                "payload": "00FF",
            },
        },
    }

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    modes = hvac.fan_modes

    # 22F1 modes are included
    assert "high" in modes
    assert "low" in modes

    # Non-22F1 commands are excluded
    assert "timer_15" not in modes
    assert "bypass_auto" not in modes
    assert "request_filter" not in modes
    assert "reset_filter" not in modes


async def test_fan_modes_filters_rem_packet_strings(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """fan_modes excludes non-22F1 REM packet strings.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "30:123456"
    mock_device.get_bound_rem.return_value = "37:111111"
    mock_device.fan_info = MagicMock(return_value=None)

    mock_coordinator.remotes = {
        "37:111111": {
            "auto": "I 37:111111 30:123456 --:------ 22F1 003 000404",
            "timer_10": "I 37:111111 30:123456 --:------ 22F3 007 00020A03040000",
            "bypass": "W 37:111111 30:123456 --:------ 22F7 003 00FFEF",
        },
    }

    rem_dev = MagicMock()
    rem_dev.is_faked = True
    mock_coordinator.get_device = MagicMock(return_value=rem_dev)

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    hvac._bound_rem = "37:111111"
    modes = hvac.fan_modes

    # 22F1 packet string is included
    assert "auto" in modes

    # Non-22F1 packet strings are excluded
    assert "timer_10" not in modes
    assert "bypass" not in modes


async def test_fan_modes_includes_22f1_only_from_mixed_rem(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """fan_modes includes only 22F1 from a REM with mixed command types.

    Mirrors the real-world Orcon schema from issue 1116.

    :param mock_coordinator: The mock coordinator fixture.
    :param mock_description: The mock description fixture.
    """
    mock_device = MagicMock(spec=HvacVentilator)
    mock_device.id = "32:136873"
    mock_device.get_bound_rem.return_value = "37:050704"
    mock_device.fan_info = MagicMock(return_value=None)

    # Real-world schema from issue 1116
    mock_coordinator.remotes = {
        "32:136873": {
            "auto": {"verb": "I", "code": "22F1", "payload": "000404"},
            "away": {"verb": "I", "code": "22F1", "payload": "000004"},
            "boost": {"verb": "I", "code": "22F1", "payload": "000604"},
            "high": {"verb": "I", "code": "22F1", "payload": "000304"},
            "low": {"verb": "I", "code": "22F1", "payload": "000104"},
            "medium": {"verb": "I", "code": "22F1", "payload": "000204"},
            "timer_10mins": {
                "verb": "I",
                "code": "22F3",
                "payload": "00020A03040000",
            },
            "timer_15mins": {
                "verb": "I",
                "code": "22F3",
                "payload": "00020F03040000",
            },
            "timer_30mins": {
                "verb": "I",
                "code": "22F3",
                "payload": "00021E03040000",
            },
            "timer_60mins": {
                "verb": "I",
                "code": "22F3",
                "payload": "00023C03040000",
            },
        },
    }

    hvac = RamsesHvac(mock_coordinator, mock_device, mock_description)
    modes = hvac.fan_modes

    # All 22F1 modes present
    for mode in ("auto", "away", "boost", "high", "low", "medium"):
        assert mode in modes, f"{mode} should be in fan_modes"

    # All 22F3 timers excluded
    for timer in (
        "timer_10mins",
        "timer_15mins",
        "timer_30mins",
        "timer_60mins",
    ):
        assert timer not in modes, f"{timer} should NOT be in fan_modes"


async def test_zone_bool_setpoint_is_not_off_or_zero(
    mock_coordinator: MagicMock, mock_description: MagicMock
) -> None:
    """Verify a bool setpoint sentinel is not rendered as Off / 0 °C.

    Regression test for ramses-rf/ramses_cc#1381: a TRV reporting a
    local OFF sends 2309 with 0x7EFF, which decodes to setpoint False.
    The zone must not flip to HVACMode.OFF or cache a 0.0 °C target.
    """
    mock_device = MagicMock()
    mock_device.id = "01:050858_03"
    mock_device.tcs = MagicMock()
    mock_device.tcs.system_mode = MagicMock(
        return_value={SZ_SYSTEM_MODE: SystemMode.AUTO}
    )
    mock_device.config = MagicMock(
        return_value={"min_temp": 5, "max_temp": 35}
    )
    mock_device.setpoint_bounds = MagicMock(return_value=None)
    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: False, SZ_MODE: ZoneMode.SCHEDULE}
    )
    mock_device.setpoint = MagicMock(return_value=False)
    mock_device.thermal_mode = MagicMock(return_value=None)

    zone = RamsesZone(mock_coordinator, mock_device, mock_description)

    # The bool sentinel reads as unknown, never Off
    assert zone.hvac_mode is None

    # False must not be cached as a 0.0 °C target
    assert zone.target_temperature is None

    # A real setpoint still drives both properties afterwards
    mock_device.mode = MagicMock(
        return_value={SZ_SETPOINT: 18.5, SZ_MODE: ZoneMode.SCHEDULE}
    )
    mock_device.setpoint = MagicMock(return_value=18.5)
    assert zone.hvac_mode == HVACMode.HEAT
    assert zone.target_temperature == 18.5
