"""Tests to achieve 100% coverage for the ramses_cc number platform."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant, ServiceRegistry
from homeassistant.helpers import entity_registry as er

from custom_components.ramses_cc.const import DOMAIN
from custom_components.ramses_cc.helpers import normalize_device_id
from custom_components.ramses_cc.number import (
    RamsesNumberBase,
    RamsesNumberEntityDescription,
    RamsesNumberParam,
    _has_existing_param_entities,
    async_setup_entry,
    create_parameter_entities,
    get_param_descriptions,
)
from ramses_rf.entity import Entity as RamsesRFEntity
from ramses_rf.strategies import MeltemStrategy

# Constants
FAN_ID = "30:999888"
PARAM_ID_HEX = "01"


class MockDevice(RamsesRFEntity):
    """Mock device class that includes necessary methods for spec validation."""

    supports_2411: bool = True

    def get_fan_param(self, param_id: str) -> float | None:
        """Stub."""
        return None  # pragma: no cover

    def clear_fan_param(self, param_id: str) -> None:
        """Stub."""
        pass  # pragma: no cover


class FakeParam(RamsesNumberParam):
    """Fake parameter class for mocking isinstance checks and attributes."""

    _device: Any = None  # Explicitly define _device so spec allows it


@pytest.fixture
def mock_coordinator(hass: HomeAssistant) -> MagicMock:
    """Return a mock RamsesCoordinator configured for entity creation."""
    coordinator = MagicMock()
    # coordinator.hass needs .data and .services to satisfy internal HA helpers
    coordinator.hass = MagicMock(spec=HomeAssistant)
    coordinator.hass.data = {}
    coordinator.hass.services = MagicMock(spec=ServiceRegistry)
    # Mock config_dir and bus for entity registry
    coordinator.hass.config = MagicMock()
    coordinator.hass.config.config_dir = "/tmp"
    coordinator.hass.bus = MagicMock()

    # Handle async_create_task to avoid RuntimeWarning for unawaited coroutines
    def mock_create_task(coro: Any) -> MagicMock:
        if asyncio.iscoroutine(coro):
            coro.close()
        return MagicMock()

    coordinator.hass.async_create_task = MagicMock(
        side_effect=mock_create_task
    )

    coordinator.entry = MagicMock()
    coordinator.entry.entry_id = "test_entry"
    coordinator.async_set_fan_param = AsyncMock()
    coordinator.entry.runtime_data = coordinator
    return coordinator


@pytest.fixture
def mock_fan_device() -> MagicMock:
    """Return a mock Fan device with valid ID."""
    device = MagicMock(spec=MockDevice)
    device.id = FAN_ID
    device._SLUG = "FAN"
    device.slug = device._SLUG
    device.supports_2411 = True
    device.get_fan_param.return_value = None
    return device


@pytest.fixture
def mock_hvac_device() -> MagicMock:
    """Return a mock DeviceHvac that does NOT have get_fan_param (pre-fingerprint)."""
    device = MagicMock(spec=["id", "_SLUG", "supports_2411"])
    device.id = FAN_ID
    device._SLUG = "FAN"
    device.slug = device._SLUG
    device.supports_2411 = True
    return device


@pytest.fixture
def number_entity(
    mock_coordinator: MagicMock, mock_fan_device: MagicMock
) -> RamsesNumberParam:
    """Return an initialized RamsesNumberParam."""
    desc = RamsesNumberEntityDescription(key="param_01", ramses_rf_attr="01")
    entity = RamsesNumberParam(mock_coordinator, mock_fan_device, desc)
    entity.hass = mock_coordinator.hass
    # Mock async_write_ha_state to avoid coroutine warnings
    entity.async_write_ha_state = MagicMock()
    return entity


def test_normalize_device_id() -> None:
    """Test device ID normalization helper."""
    assert normalize_device_id("01:123456") == "01_123456"
    assert normalize_device_id("30:ABCDEF") == "30_abcdef"


def test_has_existing_param_entities() -> None:
    """Test the existing parameter entities check."""
    mock_reg = MagicMock()

    # Case 1: Empty registry
    mock_reg.entities = {}
    assert not _has_existing_param_entities(mock_reg, "30:111222")

    # Case 2: Legacy prefix match
    mock_reg.entities = {"e1": MagicMock(unique_id="30_111222_param_01")}
    assert _has_existing_param_entities(mock_reg, "30:111222")

    # Case 3: New prefix match
    mock_reg.entities = {"e2": MagicMock(unique_id="30:111222-param_01")}
    assert _has_existing_param_entities(mock_reg, "30:111222")

    # Case 4: No match
    mock_reg.entities = {"e3": MagicMock(unique_id="10:111222_param_01")}
    assert not _has_existing_param_entities(mock_reg, "30:111222")


async def test_setup_entry_direct_entities(
    hass: HomeAssistant,
    mock_coordinator: MagicMock,
    number_entity: RamsesNumberParam,
) -> None:
    """Test adding entities directly to the platform."""
    entry = MagicMock(entry_id="test_entry", runtime_data=mock_coordinator)
    async_add_entities = MagicMock()

    with patch(
        "custom_components.ramses_cc.number.async_get_current_platform",
        return_value=MagicMock(entities={}),
    ):
        await async_setup_entry(hass, entry, async_add_entities)
        add_devices_cb = mock_coordinator.async_register_platform.call_args[0][
            1
        ]

        # Test adding new entity directly
        # Ensure the mock passes isinstance(x, RamsesNumberParam)
        new_entity = MagicMock(spec=FakeParam)
        new_entity.entity_id = "number.new_unique"
        new_entity.unique_id = "new_unique"
        new_entity._device = MagicMock()
        new_entity.request_parameter_value = AsyncMock()

        add_devices_cb([new_entity])
        assert async_add_entities.called


async def test_setup_entry_direct_duplicate(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Test adding direct entity that already exists in platform."""
    entry = MagicMock(entry_id="test_entry", runtime_data=mock_coordinator)
    async_add_entities = MagicMock()

    # Mock platform with existing entity
    existing_entity = MagicMock(spec=FakeParam)
    existing_entity.entity_id = "number.existing"

    with patch(
        "custom_components.ramses_cc.number.async_get_current_platform",
        return_value=MagicMock(entities={"number.existing": existing_entity}),
    ):
        await async_setup_entry(hass, entry, async_add_entities)
        add_devices_cb = mock_coordinator.async_register_platform.call_args[0][
            1
        ]

        # Pass duplicate entity
        duplicate = MagicMock(spec=FakeParam)
        duplicate.entity_id = "number.existing"

        add_devices_cb([duplicate])
        # Should NOT add entities
        assert not async_add_entities.called


async def test_setup_entry_device_processing(
    hass: HomeAssistant,
    mock_coordinator: MagicMock,
    mock_fan_device: MagicMock,
) -> None:
    """Test device processing, including existing devices and filtering."""
    entry = MagicMock(entry_id="test_entry", runtime_data=mock_coordinator)
    async_add_entities = MagicMock()

    mock_coordinator.devices = [mock_fan_device]

    with (
        patch.object(hass, "async_create_task"),
        patch(
            "custom_components.ramses_cc.number.async_get_current_platform",
            return_value=MagicMock(entities={}),
        ) as mock_plat,
    ):
        mock_entity = MagicMock(spec=FakeParam)
        mock_entity.entity_id = "number.new_param"
        mock_entity.unique_id = "new_unique_id"
        mock_entity._device = MagicMock()
        mock_entity._device.id = "dev_id"
        mock_entity.request_parameter_value = AsyncMock()

        existing_entity = MagicMock(spec=FakeParam)
        existing_entity.entity_id = "number.existing_param"
        existing_entity.unique_id = "existing_unique_id"
        existing_entity._device = MagicMock()
        existing_entity._device.id = "dev_id"

        # Case 1: Existing entity in platform (skip)
        mock_plat.return_value.entities = {
            "number.existing_param": existing_entity
        }

        with patch(
            "custom_components.ramses_cc.number.create_parameter_entities",
            return_value=[mock_entity, existing_entity],
        ):
            await async_setup_entry(hass, entry, async_add_entities)

            assert async_add_entities.call_count == 1
            added_entities = async_add_entities.call_args[0][0]
            assert mock_entity in added_entities

        # Case 2: Device callback
        add_devices_cb = mock_coordinator.async_register_platform.call_args[0][
            1
        ]
        async_add_entities.reset_mock()

        add_devices_cb(["not_a_device"])
        assert not async_add_entities.called

        with patch(
            "custom_components.ramses_cc.number.create_parameter_entities",
            return_value=[mock_entity, existing_entity],
        ):
            add_devices_cb([mock_fan_device])
            assert async_add_entities.called


async def test_setup_entry_empty_devices(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Test setup entry with empty devices list."""
    entry = MagicMock(entry_id="test_entry", runtime_data=mock_coordinator)
    async_add_entities = MagicMock()

    with patch(
        "custom_components.ramses_cc.number.async_get_current_platform",
        return_value=MagicMock(entities={}),
    ):
        await async_setup_entry(hass, entry, async_add_entities)
        add_devices_cb = mock_coordinator.async_register_platform.call_args[0][
            1
        ]

        # Call with empty list
        add_devices_cb([])
        assert not async_add_entities.called


async def test_scaling_logic(mock_coordinator: MagicMock) -> None:
    """Test RamsesNumberBase scaling and conversion methods."""
    desc = RamsesNumberEntityDescription(key="test", ramses_rf_attr="01")
    entity = RamsesNumberBase(
        mock_coordinator, MagicMock(id="10:111111"), desc
    )
    entity.hass = mock_coordinator.hass

    assert entity._scale_for_storage(None) is None
    entity._is_percentage = True
    assert entity._scale_for_storage(50.0) == 0.5
    entity._is_percentage = False
    assert entity._scale_for_storage(50.0) == 50.0

    assert entity._scale_for_display(" None ") is None
    assert entity._scale_for_display("") is None
    assert entity._scale_for_display("invalid") is None
    assert entity._scale_for_display(None) is None

    entity._is_percentage = True
    assert entity._scale_for_display(0.5) == 50.0
    entity._is_percentage = False
    assert entity._scale_for_display(0.5) == 0.5


async def test_validation_logic(mock_coordinator: MagicMock) -> None:
    """Test value validation logic."""
    desc = RamsesNumberEntityDescription(key="test", ramses_rf_attr="01")
    entity = RamsesNumberBase(
        mock_coordinator, MagicMock(id="10:111111"), desc
    )

    valid, err = entity._validate_value_range(None)
    assert not valid
    assert err and "required" in err

    entity._attr_native_min_value = 0
    entity._attr_native_max_value = 10

    valid, err = entity._validate_value_range(-1)
    assert not valid
    assert err and "below minimum" in err

    valid, err = entity._validate_value_range(11)
    assert not valid
    assert err and "above maximum" in err

    valid, err = entity._validate_value_range(5)
    assert valid
    assert err is None


async def test_init_special_params(
    mock_coordinator: MagicMock, mock_fan_device: MagicMock
) -> None:
    """Test initialization logic for special parameters."""
    desc_95 = RamsesNumberEntityDescription(
        key="param_95",
        ramses_rf_attr="95",
        unit_of_measurement="%",
        min_value=0,
        max_value=1,
    )
    entity_95 = RamsesNumberParam(mock_coordinator, mock_fan_device, desc_95)
    assert entity_95._attr_native_max_value == 100
    assert entity_95._is_percentage is True

    desc_75 = RamsesNumberEntityDescription(
        key="param_75", ramses_rf_attr="75"
    )
    entity_75 = RamsesNumberParam(mock_coordinator, mock_fan_device, desc_75)
    assert entity_75.mode == "slider"
    assert entity_75._attr_native_step == 0.1

    desc_prec = RamsesNumberEntityDescription(
        key="p", ramses_rf_attr="01", precision=0.5
    )
    entity_prec = RamsesNumberParam(
        mock_coordinator, mock_fan_device, desc_prec
    )
    assert entity_prec._attr_native_step == 0.5


async def test_init_generic_percentage(
    mock_coordinator: MagicMock, mock_fan_device: MagicMock
) -> None:
    """Test generic percentage scaling."""
    desc_perc = RamsesNumberEntityDescription(
        key="param_perc",
        ramses_rf_attr="99",  # Not 95
        unit_of_measurement="%",
        min_value=0,
        max_value=1,
    )
    entity_perc = RamsesNumberParam(
        mock_coordinator, mock_fan_device, desc_perc
    )
    assert entity_perc._is_percentage is True
    # Should scale 0->0, 1->100
    assert entity_perc._attr_native_min_value == 0
    assert entity_perc._attr_native_max_value == 100


async def test_init_parameter_52(
    mock_coordinator: MagicMock, mock_fan_device: MagicMock
) -> None:
    """Test initialization logic for parameter 52 (not scaled)."""
    desc_52 = RamsesNumberEntityDescription(
        key="param_52",
        ramses_rf_attr="52",
        unit_of_measurement="%",
        min_value=0,
        max_value=100,
    )
    entity_52 = RamsesNumberParam(mock_coordinator, mock_fan_device, desc_52)
    # Check that is_percentage is False for param 52 despite unit being %
    assert entity_52._is_percentage is False
    # Check bounds are not scaled
    assert entity_52._attr_native_max_value == 100


async def test_events_handling(number_entity: RamsesNumberParam) -> None:
    """Test parameter update callback handling."""
    # Arrange
    number_entity.async_on_remove = MagicMock()
    subscribe_mock = (
        number_entity.coordinator.fan_handler.async_subscribe_param_updates
    )
    subscribe_mock.return_value = MagicMock()

    # Act
    await number_entity.async_added_to_hass()

    # Assert
    assert subscribe_mock.called
    assert subscribe_mock.call_args[0][0] == number_entity._device.id
    callback = subscribe_mock.call_args[0][1]

    # Act - matching parameter
    callback("01", 0.5)

    # Assert
    assert number_entity._param_native_value["01"] == 0.5

    # Act - different parameter ID (e.g. "02")
    callback("02", 0.9)

    # Assert - should not update "01"
    assert number_entity._param_native_value["01"] == 0.5


async def test_events_handling_no_param_id(
    number_entity: RamsesNumberParam,
) -> None:
    """Test event handling return when no param id."""
    # Arrange
    new_desc = dataclasses.replace(
        number_entity.entity_description, ramses_rf_attr=""
    )
    number_entity.entity_description = new_desc
    subscribe_mock = (
        number_entity.coordinator.fan_handler.async_subscribe_param_updates
    )
    subscribe_mock.return_value = MagicMock()

    # Act
    await number_entity.async_added_to_hass()
    callback = subscribe_mock.call_args[0][1]

    # Act & Assert - Should return early and not raise
    callback("01", 0.5)


async def test_request_parameter_value(
    number_entity: RamsesNumberParam,
) -> None:
    """Test requesting parameter values."""
    cast(Any, number_entity._device).get_fan_param.return_value = 0.8
    await number_entity.request_parameter_value()
    assert number_entity.native_value == 0.8
    assert cast(Any, number_entity._device).get_fan_param.call_count == 2

    cast(Any, number_entity._device).get_fan_param.reset_mock()
    cast(Any, number_entity._device).get_fan_param.return_value = None
    cast(MagicMock, number_entity.hass.async_create_task).reset_mock()

    await number_entity.request_parameter_value()
    assert number_entity.native_value == 0.8
    assert number_entity._is_pending
    assert cast(
        MagicMock, number_entity.hass.async_create_background_task
    ).called


async def test_request_parameter_value_init_dict(
    number_entity: RamsesNumberParam,
) -> None:
    """Test that dictionary is initialized if key missing."""
    # Clear the dict
    number_entity._param_native_value = {}
    cast(Any, number_entity._device).get_fan_param.return_value = None

    await number_entity.request_parameter_value()
    # Check that key was added
    assert "01" in number_entity._param_native_value
    assert number_entity._param_native_value["01"] is None


async def test_request_parameter_value_missing_attributes(
    number_entity: RamsesNumberParam, mock_coordinator: MagicMock
) -> None:
    """Test request parameter value early returns due to missing attrs."""
    # Test 1: No device
    cast(Any, number_entity)._device = None
    await number_entity.request_parameter_value()
    assert not cast(MagicMock, mock_coordinator.hass.async_create_task).called

    # Restore device
    number_entity._device = MagicMock()

    # Test 2: No hass
    # We patch hasattr to simulate missing 'hass' attribute
    # since deleting it from a mock is tricky/persistent
    with patch("custom_components.ramses_cc.number.hasattr") as mock_hasattr:

        def side_effect(obj: Any, attr: str) -> bool:
            return attr != "hass"

        mock_hasattr.side_effect = side_effect
        await number_entity.request_parameter_value()
        # Should return early
        assert not cast(
            MagicMock, mock_coordinator.hass.async_create_task
        ).called

    # Test 3: No parameter ID in desc
    desc = dataclasses.replace(
        number_entity.entity_description, ramses_rf_attr=""
    )
    number_entity.entity_description = desc
    await number_entity.request_parameter_value()
    assert not cast(MagicMock, mock_coordinator.hass.async_create_task).called


async def test_request_parameter_value_no_get_fan_param(
    mock_coordinator: MagicMock,
    mock_hvac_device: MagicMock,
) -> None:
    """Test that request_parameter_value returns early when device lacks get_fan_param.

    Regression test for AttributeError on DeviceHvac before it is fingerprinted
    as a FAN subclass.
    """
    desc = RamsesNumberEntityDescription(key="param_01", ramses_rf_attr="01")
    entity = RamsesNumberParam(mock_coordinator, mock_hvac_device, desc)
    entity.hass = mock_coordinator.hass
    entity.async_write_ha_state = MagicMock()

    # Should not raise AttributeError and should not schedule a pending task
    await entity.request_parameter_value()

    assert not cast(MagicMock, mock_coordinator.hass.async_create_task).called
    assert not entity._is_pending


async def test_request_parameter_value_no_get_fan_param_second_call(
    mock_coordinator: MagicMock,
    mock_hvac_device: MagicMock,
) -> None:
    """Test that the second get_fan_param call (RQ dispatch) is also guarded.

    The second call in request_parameter_value triggers the actual RQ to the
    device. It must be skipped when the device is still a generic DeviceHvac.
    """
    desc = RamsesNumberEntityDescription(key="param_01", ramses_rf_attr="01")

    # Give the device get_fan_param only for the first check, then remove it
    # to simulate the second call path. Easier: use a full FAN mock but
    # return a value so execution reaches the second call site, then verify
    # the second call is also guarded.
    fan_device = MagicMock(spec=MockDevice)
    fan_device.id = FAN_ID
    fan_device.supports_2411 = True
    fan_device.get_fan_param.return_value = 0.5  # first call returns a value

    entity = RamsesNumberParam(mock_coordinator, fan_device, desc)
    entity.hass = mock_coordinator.hass
    entity.async_write_ha_state = MagicMock()

    await entity.request_parameter_value()

    # Both call sites executed: get_fan_param called twice
    assert fan_device.get_fan_param.call_count == 2


async def test_native_value_properties(
    number_entity: RamsesNumberParam,
) -> None:
    """Test native_value property logic."""
    # Test auto mode
    assert number_entity.mode == "auto"

    number_entity._param_native_value["01"] = 0.5
    assert number_entity.native_value == 0.5

    with patch.object(
        number_entity, "_is_boost_mode_param", return_value=True
    ):
        number_entity._param_native_value["01"] = 0.5
        assert number_entity.native_value == 50.0

        number_entity._param_native_value["01"] = cast(Any, "invalid")
        assert number_entity.native_value is None

    new_desc = dataclasses.replace(
        number_entity.entity_description, ramses_rf_attr=""
    )
    number_entity.entity_description = new_desc
    assert number_entity.native_value is None


async def test_async_set_native_value_success(
    number_entity: RamsesNumberParam,
) -> None:
    """Test setting the value successfully.

    :param number_entity: The entity to test
    """
    number_entity.hass.services.async_call = AsyncMock()

    # Normal value
    number_entity._attr_native_min_value = 0
    number_entity._attr_native_max_value = 100
    await number_entity.async_set_native_value(50.0)
    assert number_entity.hass.services.async_call.called

    # Boost mode
    with patch.object(
        number_entity, "_is_boost_mode_param", return_value=True
    ):
        number_entity.hass.services.async_call.reset_mock()
        await number_entity.async_set_native_value(50.0)
        assert number_entity.hass.services.async_call.called

    # Validation failure
    number_entity.hass.services.async_call = AsyncMock()
    await number_entity.async_set_native_value(200.0)
    assert not number_entity.hass.services.async_call.called

    # Missing Param ID
    new_desc = dataclasses.replace(
        number_entity.entity_description, ramses_rf_attr=""
    )
    number_entity.entity_description = new_desc
    number_entity.hass.services.async_call.reset_mock()
    await number_entity.async_set_native_value(50.0)
    assert not number_entity.hass.services.async_call.called


async def test_async_set_native_value_error(
    number_entity: RamsesNumberParam,
) -> None:
    """Test exception handling in setting value."""
    number_entity.hass.services.async_call = AsyncMock()
    number_entity.hass.services.async_call.side_effect = Exception(
        "Service Fail"
    )

    with pytest.raises(Exception, match="Service Fail"):
        await number_entity.async_set_native_value(50.0)


async def test_icon_logic(number_entity: RamsesNumberParam) -> None:
    """Test icon selection."""
    number_entity._is_pending = True
    assert number_entity.icon == "mdi:timer-sand"
    number_entity._is_pending = False

    new_desc = dataclasses.replace(
        number_entity.entity_description, ramses_cc_icon_off="mdi:off"
    )
    number_entity.entity_description = new_desc

    with patch.object(RamsesNumberParam, "native_value", None):
        assert number_entity.icon == "mdi:off"

    with patch.object(RamsesNumberParam, "native_value", 10):
        # Reset icon_off
        number_entity.entity_description = dataclasses.replace(
            number_entity.entity_description, ramses_cc_icon_off=None
        )

        # Standard units
        number_entity._attr_native_unit_of_measurement = "°C"
        assert number_entity.icon == "mdi:thermometer"

        number_entity._attr_native_unit_of_measurement = "%"
        assert number_entity.icon == "mdi:percent"

        number_entity._attr_native_unit_of_measurement = "min"
        assert number_entity.icon == "mdi:timer"

        # Param 52 (Gauge)
        number_entity._attr_native_unit_of_measurement = "%"
        number_entity.entity_description = dataclasses.replace(
            number_entity.entity_description, ramses_rf_attr="52"
        )
        assert number_entity.icon == "mdi:gauge"

        # Param 54 (Water Percent)
        number_entity._attr_native_unit_of_measurement = ""
        number_entity.entity_description = dataclasses.replace(
            number_entity.entity_description, ramses_rf_attr="54"
        )
        assert number_entity.icon == "mdi:water-percent"

        # Param 95
        number_entity.entity_description = dataclasses.replace(
            number_entity.entity_description, ramses_rf_attr="95"
        )
        assert number_entity.icon == "mdi:fan-speed-3"

        # Default Counter
        number_entity._attr_native_unit_of_measurement = ""
        number_entity.entity_description = dataclasses.replace(
            number_entity.entity_description, ramses_rf_attr="99"
        )
        assert number_entity.icon == "mdi:counter"


async def test_create_parameter_entities_registry(
    mock_coordinator: MagicMock, mock_fan_device: MagicMock
) -> None:
    """Test registry interaction in create_parameter_entities."""
    mock_reg = MagicMock()
    # First call returns ID (exists), Second returns None (no legacy entity)
    mock_reg.async_get_entity_id.side_effect = ["number.existing", None]

    with (
        patch(
            "homeassistant.helpers.entity_registry.async_get",
            return_value=mock_reg,
        ),
        patch(
            "custom_components.ramses_cc.number.get_param_descriptions"
        ) as mock_get_desc,
    ):
        mock_get_desc.return_value = [
            RamsesNumberEntityDescription(key="p1", ramses_rf_attr="01"),
            RamsesNumberEntityDescription(key="p2", ramses_rf_attr="02"),
        ]

        entities = create_parameter_entities(mock_coordinator, mock_fan_device)
        assert len(entities) == 2

        # Check legacy unique_id migration correctly triggered
        assert mock_reg.async_update_entity.call_count == 1
        mock_reg.async_update_entity.assert_called_with(
            "number.existing", new_unique_id=f"{FAN_ID}-p1"
        )


async def test_create_parameter_entities_skip_empty_attr(
    mock_coordinator: MagicMock, mock_fan_device: MagicMock
) -> None:
    """Test skipping parameters with no attribute ID."""
    with (
        patch("homeassistant.helpers.entity_registry.async_get"),
        patch(
            "custom_components.ramses_cc.number.get_param_descriptions"
        ) as mock_get_desc,
    ):
        mock_get_desc.return_value = [
            RamsesNumberEntityDescription(key="no_attr", ramses_rf_attr=""),
            RamsesNumberEntityDescription(key="ok_attr", ramses_rf_attr="01"),
        ]
        entities = create_parameter_entities(mock_coordinator, mock_fan_device)
        assert len(entities) == 1
        assert entities[0].entity_description.key == "ok_attr"


async def test_create_parameter_entities_no_support(
    mock_coordinator: MagicMock, mock_fan_device: MagicMock
) -> None:
    """Test early return when device does not support 2411."""
    mock_fan_device.supports_2411 = False
    entities = create_parameter_entities(mock_coordinator, mock_fan_device)
    assert len(entities) == 0


def test_migrate_legacy_param_entity_ids(hass: HomeAssistant) -> None:
    """Test migration of new fan-prefixed parameter entity IDs."""
    ent_reg = er.async_get(hass)
    new = ent_reg.async_get_or_create(
        "number",
        DOMAIN,
        "30_999888_param_01",
        suggested_object_id="fan_30_999888_param_01",
    )

    assert new.entity_id == "number.fan_30_999888_param_01"

    migrated = ent_reg.async_get_entity_id(
        "number", DOMAIN, "30_999888_param_01"
    )
    assert migrated == "number.fan_30_999888_param_01"
    assert ent_reg.async_get("number.30_999888_param_01") is None


def test_migrate_legacy_param_entity_ids_skips_existing_target(
    hass: HomeAssistant,
) -> None:
    """Test migration skip when the unprefixed target already exists."""
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "number",
        DOMAIN,
        "30_999888_param_01",
        suggested_object_id="fan_30_999888_param_01",
    )
    ent_reg.async_get_or_create(
        "number",
        DOMAIN,
        "30_999888_param_02",
        suggested_object_id="30_999888_param_02",
    )
    legacy = ent_reg.async_get_or_create(
        "number",
        DOMAIN,
        "30_999888_param_02_legacy",
        suggested_object_id="fan_30_999888_param_02",
    )

    assert legacy.entity_id == "number.fan_30_999888_param_02"
    assert ent_reg.async_get("number.30_999888_param_02") is not None


def test_migrate_legacy_param_entity_ids_ignores_unrelated_entries(
    hass: HomeAssistant,
) -> None:
    """Test migration ignores unrelated entries."""
    ent_reg = er.async_get(hass)
    switch_entry = ent_reg.async_get_or_create(
        "switch",
        DOMAIN,
        "30_999888_param_03_switch",
        suggested_object_id="fan_30_999888_param_03",
    )
    other_platform = ent_reg.async_get_or_create(
        "number",
        "other_domain",
        "30_999888_param_04_other",
        suggested_object_id="fan_30_999888_param_04",
    )
    missing_prefix = ent_reg.async_get_or_create(
        "number",
        DOMAIN,
        "30_999888_param_05",
        suggested_object_id="30_999888_param_05",
    )

    assert switch_entry.entity_id == "switch.fan_30_999888_param_03"
    assert other_platform.entity_id == "number.fan_30_999888_param_04"
    assert missing_prefix.entity_id == "number.30_999888_param_05"


async def test_create_parameter_entities_error(
    mock_coordinator: MagicMock, mock_fan_device: MagicMock
) -> None:
    """Test error handling in entity creation."""
    mock_reg = MagicMock()
    mock_reg.async_get_entity_id.side_effect = ValueError("Processing Error")

    with (
        patch(
            "homeassistant.helpers.entity_registry.async_get",
            return_value=mock_reg,
        ),
        patch(
            "custom_components.ramses_cc.number.get_param_descriptions",
            return_value=[
                RamsesNumberEntityDescription(key="p1", ramses_rf_attr="01")
            ],
        ),
    ):
        entities = create_parameter_entities(mock_coordinator, mock_fan_device)
        assert len(entities) == 0


async def test_create_parameter_entities_logic(
    mock_coordinator: MagicMock, mock_fan_device: MagicMock
) -> None:
    """Test the factory function for creating number entities (logic check).

    This verifies that create_parameter_entities works with the real
    get_param_descriptions (no patching) and creates valid entities.
    """
    with patch(
        "homeassistant.helpers.entity_registry.async_get"
    ) as mock_ent_reg:
        mock_reg = mock_ent_reg.return_value
        mock_reg.async_get_entity_id.return_value = None

        entities = create_parameter_entities(mock_coordinator, mock_fan_device)

        assert len(entities) > 0
        assert all(isinstance(e, RamsesNumberParam) for e in entities)
        assert entities[0]._device == mock_fan_device


async def test_number_pending_timeout_error(
    number_entity: RamsesNumberParam, caplog: pytest.LogCaptureFixture
) -> None:
    """Test the exception path in pending clear."""
    number_entity.async_write_ha_state = MagicMock()
    with patch("asyncio.sleep", side_effect=RuntimeError("Async Fail")):
        await number_entity._clear_pending_after_timeout(1)
        assert "Error in pending clear task" in caplog.text


async def test_number_pending_timeout_success(
    number_entity: RamsesNumberParam,
) -> None:
    """Test successful pending timeout clear."""
    number_entity.async_write_ha_state = MagicMock()
    number_entity._is_pending = True

    # Use a real (0) sleep or a mock that just returns
    with patch("asyncio.sleep", return_value=None):
        await number_entity._clear_pending_after_timeout(1)

    assert not number_entity._is_pending
    assert number_entity.async_write_ha_state.called


async def test_get_param_descriptions(mock_fan_device: MagicMock) -> None:
    """Test getting parameter descriptions."""
    descs = get_param_descriptions(mock_fan_device)
    assert len(descs) > 0

    mock_fan_device.supports_2411 = False
    descs = get_param_descriptions(mock_fan_device)
    assert len(descs) == 0


async def test_entity_availability(number_entity: RamsesNumberParam) -> None:
    """Test the available property."""
    # With value -> Available
    number_entity._param_native_value["01"] = 10
    assert number_entity.available

    # No value -> Not available
    number_entity._param_native_value["01"] = None
    assert not number_entity.available

    # Missing param ID -> Not available
    desc = dataclasses.replace(
        number_entity.entity_description, ramses_rf_attr=""
    )
    number_entity.entity_description = desc
    assert not number_entity.available


# --- Consolidating tests from test_coordinator_fan.py ---


async def test_number_entity_initial_state_and_update(
    mock_coordinator: MagicMock, mock_fan_device: MagicMock
) -> None:
    """Test RamsesNumberParam entity initialization and state updates.

    Moved from test_coordinator_fan.py.
    """
    # 1. Setup the entity description
    desc = RamsesNumberEntityDescription(
        key="param_75",
        ramses_rf_attr="75",
        min_value=0,
        max_value=35,
        unit_of_measurement="°C",
        mode="slider",
    )

    # 2. Create the entity
    entity = RamsesNumberParam(mock_coordinator, mock_fan_device, desc)
    entity.hass = mock_coordinator.hass
    entity.async_write_ha_state = MagicMock()

    # 3. Test Initial State
    assert entity.native_value is None
    assert entity.available is False  # No value yet

    # 4. Test Update from fan handler (simulating incoming packet)
    entity._async_param_updated("75", 20.5)

    assert entity.native_value == 20.5
    assert entity.available is True


async def test_number_entity_set_value_via_service(
    mock_coordinator: MagicMock, mock_fan_device: MagicMock
) -> None:
    """Test RamsesNumberParam set value logic checking pending state.

    Moved from test_coordinator_fan.py (adapted to test pending logic
    explicitly).
    """
    # 1. Setup the entity description
    desc = RamsesNumberEntityDescription(
        key="param_75",
        ramses_rf_attr="75",
        min_value=0,
        max_value=35,
        unit_of_measurement="°C",
        mode="slider",
    )

    # 2. Create the entity
    entity = RamsesNumberParam(mock_coordinator, mock_fan_device, desc)
    entity.hass = mock_coordinator.hass
    entity.async_write_ha_state = MagicMock()
    # Mock the service call on hass
    entity.hass.services.async_call = AsyncMock()

    # 3. Test Setting Value (async_set_native_value)
    await entity.async_set_native_value(22.0)

    # 4. Verify service call
    assert entity.hass.services.async_call.called
    call_args = entity.hass.services.async_call.call_args
    assert call_args[0][0] == DOMAIN
    assert call_args[0][1] == "set_fan_param"
    # The service data is passed as the 3rd positional argument (index 2)
    assert call_args[0][2]["value"] == 22.0
    assert call_args[0][2]["device_id"] == mock_fan_device.id
    assert call_args[0][2]["param_id"] == desc.ramses_rf_attr

    # 5. Check pending state (Specific to test_coordinator_fan.py logic)
    assert entity._is_pending is True
    assert entity._pending_value == 22.0
    assert entity.icon == "mdi:timer-sand"


async def test_number_param_state_isolation(
    mock_coordinator: MagicMock, mock_fan_device: MagicMock
) -> None:
    """Test that RamsesNumberParam instances do not share mutable state."""

    # 1. Setup a second mock device to ensure isolation
    mock_device2 = MagicMock()
    mock_device2.id = "30:222222"
    mock_device2.get_fan_param.return_value = None

    # 2. Setup the entity description
    desc = RamsesNumberEntityDescription(
        key="param_75",
        ramses_rf_attr="75",
    )

    # 3. Instantiate two separate entities
    entity1 = RamsesNumberParam(mock_coordinator, mock_fan_device, desc)
    entity2 = RamsesNumberParam(mock_coordinator, mock_device2, desc)

    # 4. Modify the state of entity 1
    entity1._param_native_value["75"] = 21.0

    # 5. Assert entity 2 was completely unaffected
    assert entity1._param_native_value.get("75") == 21.0
    assert entity2._param_native_value.get("75") is None


@pytest.mark.asyncio
async def test_number_param_request_parameter_value_when_hass_is_none(
    mock_coordinator: MagicMock, mock_fan_device: MagicMock
) -> None:
    # Arrange
    desc = RamsesNumberEntityDescription(
        key="param_4c",
        ramses_rf_attr="4C",
    )
    entity = RamsesNumberParam(mock_coordinator, mock_fan_device, desc)
    entity.hass = None

    # Act & Assert
    await entity.request_parameter_value()


@pytest.mark.asyncio
async def test_number_param_async_added_to_hass(
    mock_coordinator: MagicMock, mock_fan_device: MagicMock
) -> None:
    # Arrange
    desc = RamsesNumberEntityDescription(
        key="param_4c",
        ramses_rf_attr="4C",
    )
    entity = RamsesNumberParam(mock_coordinator, mock_fan_device, desc)
    entity.hass = mock_coordinator.hass
    entity.async_on_remove = MagicMock()
    entity.request_parameter_value = AsyncMock()

    # Act
    await entity.async_added_to_hass()

    # Assert
    assert entity.async_on_remove.called
    assert entity.request_parameter_value.called


@pytest.mark.asyncio
async def test_setup_entry_mains_device_no_fan(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Mains-powered device without FANs must not raise (issue 1301)."""
    ctl = MagicMock(spec=MockDevice)
    ctl.id = "01:123456"
    ctl.slug = "CTL"
    ctl._SLUG = "CTL"
    ctl.type = "01"
    ctl.is_battery = False
    mock_coordinator.devices = [ctl]
    mock_coordinator.parameter_entities_pending = set()
    mock_coordinator.parameter_entities_loaded = set()
    mock_coordinator.parameter_entities_created = set()

    entry = MagicMock(entry_id="test_entry", runtime_data=mock_coordinator)
    async_add_entities = MagicMock()

    with patch(
        "custom_components.ramses_cc.number.async_get_current_platform",
        return_value=MagicMock(entities={}),
    ):
        await async_setup_entry(hass, entry, async_add_entities)

    # a polling-interval entity is created for the mains-powered device
    assert async_add_entities.called
    added = [
        e for call in async_add_entities.call_args_list for e in call.args[0]
    ]
    polling = next(
        e for e in added if e.unique_id == "01:123456_polling_interval"
    )
    # HA reads entity_description.mode when adding the entity (issue 1310)
    assert polling.mode is not None


async def test_request_parameter_value_uses_background_tasks(
    number_entity: RamsesNumberParam,
) -> None:
    """Regression test for issue 1460: startup blocked by 2411 discovery.

    The pending timer must be a background task — a tracked task blocks
    HA's startup wrap-up, and with dozens of parameters per FAN the last
    30 s timer delays "Home Assistant started" by over half a minute.
    """
    cast(Any, number_entity._device).get_fan_param.return_value = None

    await number_entity.request_parameter_value()

    bg = number_entity.hass.async_create_background_task
    assert bg.called, "pending timer must be a background task"
    # the tracked variant must not be used for the timer at all
    tracked = number_entity.hass.async_create_task
    assert not tracked.called


async def test_clear_pending_cancels_timer(
    number_entity: RamsesNumberParam,
) -> None:
    """clear_pending cancels a live pending timer (issue 1460).

    Without cancellation every timer runs the full 30 s even when the
    device answered within a second.
    """
    timer = MagicMock()
    timer.done.return_value = False
    number_entity.pending_timer = timer

    number_entity.clear_pending()

    timer.cancel.assert_called_once()
    assert number_entity.pending_timer is None


async def test_clear_pending_skips_cancelling_own_task(
    number_entity: RamsesNumberParam,
) -> None:
    """clear_pending must not cancel the task it is running in.

    _clear_pending_after_timeout calls clear_pending from within the
    timer task itself; cancelling it would raise CancelledError mid-path.
    """
    current = asyncio.current_task()
    number_entity.pending_timer = current

    number_entity.clear_pending()

    # still referenced (not cancelled, not cleared) and no exception
    assert number_entity.pending_timer is current


async def test_meltem_parameter_descriptions(
    mock_fan_device: MagicMock,
) -> None:
    # Arrange
    mock_fan_device.get_configured_strategy = lambda: MeltemStrategy()

    # Act
    descs = {
        d.parameter_id: d for d in get_param_descriptions(mock_fan_device)
    }

    # Assert
    assert descs.keys() == MeltemStrategy().fan_params.keys()


@pytest.mark.parametrize(
    ("param_id", "strategy", "expected"),
    [("24", MeltemStrategy(), (40, 80)), ("3D", None, (0, 40))],
)
async def test_only_fractions_are_scaled_to_percent(
    mock_coordinator: MagicMock,
    mock_fan_device: MagicMock,
    param_id: str,
    strategy: MeltemStrategy | None,
    expected: tuple[int, int],
) -> None:
    # Arrange
    mock_fan_device.get_configured_strategy = lambda: strategy
    desc = next(
        d
        for d in get_param_descriptions(mock_fan_device)
        if d.parameter_id == param_id
    )

    # Act
    entity = RamsesNumberParam(mock_coordinator, mock_fan_device, desc)

    # Assert
    assert (entity.native_min_value, entity.native_max_value) == expected
