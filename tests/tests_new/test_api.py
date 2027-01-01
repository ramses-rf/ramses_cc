"""Tests for the public read API in api.py."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry  # type: ignore[import-untyped]

from custom_components.ramses_cc import api
from custom_components.ramses_cc.const import CONF_SCHEMA, DOMAIN
from custom_components.ramses_cc.discovery import (
    DeviceMetadata,
    DiscoveryManager,
)

discovery_scan = pytest.importorskip("ramses_rf.discovery_scan")

DEVICE_ID = "04:056053"
ZONE_ID = "01:145038_02"


@pytest.fixture
def coordinator() -> MagicMock:
    """Return a coordinator with a real discovery manager."""
    scan = MagicMock()
    scan.get_devices.return_value = [
        discovery_scan.DiscoveredDevice.stub(DEVICE_ID)
    ]
    manager = DiscoveryManager(MagicMock(), scan)
    manager.metadata[DEVICE_ID] = DeviceMetadata(
        schema_entry={DEVICE_ID: {"_class": "TRV"}}
    )
    manager.metadata[ZONE_ID] = DeviceMetadata(name_mismatch="Kitchen")

    coordinator = MagicMock()
    coordinator.discovery_manager = manager
    coordinator.entry.options = {CONF_SCHEMA: {DEVICE_ID: {"_class": "TRV"}}}
    return coordinator


@pytest.mark.parametrize(
    ("state", "expected"),
    [(ConfigEntryState.LOADED, True), (ConfigEntryState.NOT_LOADED, False)],
)
async def test_get_coordinator(
    hass: HomeAssistant, state: ConfigEntryState, expected: bool
) -> None:
    # Arrange
    entry = MockConfigEntry(domain=DOMAIN, state=state)
    entry.add_to_hass(hass)
    entry.runtime_data = MagicMock()

    # Act
    result = api.get_coordinator(hass)

    # Assert
    assert result is (entry.runtime_data if expected else None)


async def test_configured_options_without_loaded_entry(
    hass: HomeAssistant,
) -> None:
    # Arrange
    assert api.get_configured_options(hass) is None
    entry = MockConfigEntry(domain=DOMAIN, options={CONF_SCHEMA: {"a": {}}})
    entry.add_to_hass(hass)

    # Act
    options = api.get_configured_options(hass)
    assert options is not None
    options[CONF_SCHEMA]["a"]["changed"] = True

    # Assert
    assert entry.options[CONF_SCHEMA] == {"a": {}}


def test_collections_cannot_change_the_coordinator(
    coordinator: MagicMock,
) -> None:
    # Arrange
    coordinator._systems = ["system"]
    coordinator._dhws = ["dhw"]
    coordinator.zones = ["zone"]
    coordinator.devices = ["device"]
    coordinator.entities = {"id": "entity"}
    coordinator.removed_devices = {DEVICE_ID}

    # Act
    entities = api.get_entities(coordinator)

    # Assert
    assert api.get_systems(coordinator) == ("system",)
    assert api.get_dhws(coordinator) == ("dhw",)
    assert api.get_zones(coordinator) == ("zone",)
    assert api.get_devices(coordinator) == ("device",)
    assert api.get_removed_device_ids(coordinator) == {DEVICE_ID}
    assert dict(entities) == {"id": "entity"}
    with pytest.raises(TypeError):
        entities["other"] = "entity"  # type: ignore[index]


def test_options_and_schema_are_copies(coordinator: MagicMock) -> None:
    # Arrange
    options = api.get_options(coordinator)
    schema = api.get_schema(coordinator)

    # Act
    options[CONF_SCHEMA][DEVICE_ID]["_class"] = "changed"
    schema[DEVICE_ID]["_class"] = "changed"

    # Assert
    assert coordinator.entry.options[CONF_SCHEMA][DEVICE_ID] == {
        "_class": "TRV"
    }


@pytest.mark.parametrize(
    ("include_annotations", "expected"),
    [(False, [DEVICE_ID]), (True, [DEVICE_ID, ZONE_ID])],
)
def test_discovery_entries(
    coordinator: MagicMock, include_annotations: bool, expected: list[str]
) -> None:
    # Act
    entries = api.get_discovery_entries(
        coordinator, include_annotations=include_annotations
    )

    # Assert
    assert [e["device_id"] for e in entries] == expected


def test_discovery_data_is_a_copy(coordinator: MagicMock) -> None:
    # Arrange
    entry = api.get_discovery_entries(coordinator)[0]
    metadata = api.get_discovery_metadata(coordinator)

    # Act
    entry["schema_entry"][DEVICE_ID]["_class"] = "changed"
    metadata[DEVICE_ID]["schema_entry"][DEVICE_ID]["_class"] = "changed"

    # Assert
    stored = coordinator.discovery_manager.metadata[DEVICE_ID]
    assert stored.schema_entry == {DEVICE_ID: {"_class": "TRV"}}


def test_discovery_off(coordinator: MagicMock) -> None:
    # Arrange
    coordinator.discovery_manager = None

    # Act / Assert
    assert not api.is_discovery_enabled(coordinator)
    assert api.get_discovery_entries(coordinator) == []
    assert api.get_discovery_metadata(coordinator) == {}


def test_gateway_accessors(coordinator: MagicMock) -> None:
    # Arrange
    coordinator.active_hgi_id = "18:000001"
    coordinator.get_pool_child_status.return_value = [{"connected": True}]
    coordinator.get_device.return_value = "device"

    # Act
    status = api.get_pool_status(coordinator)
    status[0]["connected"] = False

    # Assert
    assert api.get_active_hgi_id(coordinator) == "18:000001"
    assert api.get_pool_status(coordinator) == [{"connected": True}]
    assert api.get_device(coordinator, DEVICE_ID) == "device"
    coordinator.get_device.assert_called_once_with(DEVICE_ID)


def test_all_names_exist() -> None:
    # Act / Assert
    assert api.API_VERSION == 1
    assert all(hasattr(api, name) for name in api.__all__)


async def test_client_accessors(coordinator: MagicMock) -> None:
    # Arrange
    client = coordinator.client
    client.schema = AsyncMock(return_value={"main_tcs": "01:145038"})
    client.tcs.id = "01:145038"
    client.device_registry.device_by_id = {DEVICE_ID: "device"}
    handler = AsyncMock()

    # Act
    unsubscribe = api.add_msg_handler(coordinator, handler)
    devices = api.get_registry_devices(coordinator)

    # Assert
    assert api.is_client_ready(coordinator)
    assert unsubscribe is client.add_msg_handler.return_value
    client.add_msg_handler.assert_called_once_with(handler, msg_filter=None)
    assert await api.get_runtime_schema(coordinator) == {
        "main_tcs": "01:145038"
    }
    assert api.get_main_tcs_id(coordinator) == "01:145038"
    assert dict(devices) == {DEVICE_ID: "device"}


async def test_client_not_ready(coordinator: MagicMock) -> None:
    # Arrange
    coordinator.client = None

    # Act / Assert
    assert not api.is_client_ready(coordinator)
    assert api.add_msg_handler(coordinator, AsyncMock()) is None
    assert await api.get_runtime_schema(coordinator) == {}
    assert api.get_main_tcs_id(coordinator) is None
    assert api.get_registry_devices(coordinator) == {}
