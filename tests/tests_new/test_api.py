"""Tests for the public API in api.py."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from pytest_homeassistant.common import (  # type: ignore[import-untyped]
    MockConfigEntry,
    MockUser,
)

from custom_components.ramses_cc import api
from custom_components.ramses_cc.const import CONF_SCHEMA, DOMAIN
from custom_components.ramses_cc.discovery import (
    DeviceMetadata,
    DiscoveryManager,
    DiscoveryStatus,
)
from ramses_rf.exceptions import CommandInvalid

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


@pytest.fixture
def writer(hass: HomeAssistant, coordinator: MagicMock) -> MagicMock:
    """Return a coordinator that can write and send."""
    coordinator.hass = hass
    coordinator.entry = MockConfigEntry(
        domain=DOMAIN, options=coordinator.entry.options
    )
    coordinator.entry.add_to_hass(hass)
    coordinator.async_save_client_state = AsyncMock()
    coordinator.service_handler.async_send_packet = AsyncMock()
    return coordinator


@pytest.mark.parametrize("reload", [True, False])
async def test_write_options(writer: MagicMock, reload: bool) -> None:
    # Arrange
    options = api.get_options(writer)
    options["scan_interval"] = 30

    # Act
    await api.async_write_options(writer, options, reload=reload, context=None)

    # Assert
    if reload:
        assert writer.entry.options["scan_interval"] == 30
        writer.persist_options_no_reload.assert_not_called()
    else:
        writer.persist_options_no_reload.assert_called_once_with(options)
        assert writer.options == options


@pytest.mark.parametrize("admin", [True, False])
async def test_write_needs_admin(
    hass: HomeAssistant, writer: MagicMock, admin: bool
) -> None:
    # Arrange
    user = MockUser(is_owner=admin).add_to_hass(hass)
    context = Context(user_id=user.id)

    # Act
    write = api.async_write_options(writer, {}, reload=False, context=context)

    # Assert
    if admin:
        await write
        writer.persist_options_no_reload.assert_called_once()
    else:
        with pytest.raises(Unauthorized):
            await write
        writer.persist_options_no_reload.assert_not_called()


async def test_write_schema(writer: MagicMock) -> None:
    # Arrange
    schema = {"orphans_heat": [DEVICE_ID], "_owner": "me"}

    # Act
    written = await api.async_write_schema(
        writer, schema, reload=True, context=None
    )

    # Assert
    assert list(written) == ["_owner", "orphans_heat"]
    assert writer.entry.options[CONF_SCHEMA] == written


async def test_write_invalid_schema(writer: MagicMock) -> None:
    # Arrange
    before = api.get_schema(writer)

    # Act / Assert
    with pytest.raises(ServiceValidationError):
        await api.async_write_schema(
            writer, {"bogus": 1}, reload=True, context=None
        )
    assert api.get_schema(writer) == before


async def test_send_packet(writer: MagicMock) -> None:
    # Act
    await api.async_send_packet(
        writer,
        device_id="32:153289",
        verb="I",
        code="22F1",
        payload="000307",
        from_id="29:123456",
        context=None,
    )

    # Assert
    call = writer.service_handler.async_send_packet.await_args.args[0]
    assert call.data["device_id"] == "32:153289"
    assert call.data["from_id"] == "29:123456"


async def test_send_invalid_packet(writer: MagicMock) -> None:
    # Act / Assert
    with pytest.raises(ServiceValidationError):
        await api.async_send_packet(
            writer,
            device_id="32:153289",
            verb="X",
            code="22F1",
            payload="00",
            context=None,
        )
    writer.service_handler.async_send_packet.assert_not_awaited()


async def test_set_bypass_position(writer: MagicMock) -> None:
    # Arrange
    device = MagicMock()
    device.get_bound_rem.return_value = "29:123456"
    writer.client.device_registry.device_by_id = {"32:153289": device}
    writer.client.dispatcher.send = AsyncMock()

    # Act
    with patch.object(api, "Intent") as intent:
        await api.async_set_bypass_position(
            writer, "32:153289", "auto", context=None
        )

    # Assert
    assert intent.call_args.kwargs["data"] == {"bypass_mode": "auto"}
    writer.client.dispatcher.send.assert_awaited_once()
    with pytest.raises(ServiceValidationError):
        await api.async_set_bypass_position(
            writer, "32:000000", "auto", context=None
        )
    writer.client = None
    with pytest.raises(HomeAssistantError):
        await api.async_set_bypass_position(
            writer, "32:153289", "auto", context=None
        )


@pytest.mark.parametrize("mode", [None, "bogus"])
async def test_set_bypass_position_invalid_mode(
    writer: MagicMock, mode: Any
) -> None:
    # Act / Assert
    with pytest.raises(ServiceValidationError, match="Invalid bypass mode"):
        await api.async_set_bypass_position(
            writer, "32:153289", mode, context=None
        )
    writer.client.dispatcher.send.assert_not_called()


async def test_set_bypass_position_requires_bound_remote(
    writer: MagicMock,
) -> None:
    # Arrange
    device = MagicMock()
    device.get_bound_rem.return_value = None
    device.get_strategy.return_value.requires_bound_remote = True
    device.hgi.id = "18:000001"
    writer.client.device_registry.device_by_id = {"32:153289": device}
    writer.client.dispatcher.send = AsyncMock()

    # Act / Assert
    with pytest.raises(ServiceValidationError, match="bound remote"):
        await api.async_set_bypass_position(
            writer, "32:153289", "auto", context=None
        )
    writer.client.dispatcher.send.assert_not_called()


async def test_set_bypass_position_uses_gateway_without_remote(
    writer: MagicMock,
) -> None:
    # Arrange
    device = MagicMock()
    device.get_bound_rem.return_value = None
    device.get_strategy.return_value.requires_bound_remote = False
    device.hgi.id = "18:000001"
    writer.client.device_registry.device_by_id = {"32:153289": device}
    writer.client.dispatcher.send = AsyncMock()

    # Act
    with patch.object(api, "Intent") as intent:
        await api.async_set_bypass_position(
            writer, "32:153289", "off", context=None
        )

    # Assert
    assert str(intent.call_args.kwargs["src"].id) == "18:000001"
    writer.client.dispatcher.send.assert_awaited_once()


@pytest.mark.parametrize(
    "send_error",
    [CommandInvalid("invalid command"), ValueError("invalid mode")],
)
async def test_set_bypass_position_translates_command_errors(
    writer: MagicMock, send_error: Exception
) -> None:
    # Arrange
    device = MagicMock()
    device.get_bound_rem.return_value = "29:123456"
    writer.client.device_registry.device_by_id = {"32:153289": device}
    writer.client.dispatcher.send = AsyncMock(side_effect=send_error)

    # Act / Assert
    with pytest.raises(ServiceValidationError, match="Cannot set the bypass"):
        await api.async_set_bypass_position(
            writer, "32:153289", "auto", context=None
        )


@pytest.mark.parametrize(
    ("suppress", "device_id", "expected"),
    [
        (True, DEVICE_ID, True),
        (False, DEVICE_ID, False),
        (True, ZONE_ID, False),
    ],
)
async def test_dismiss_weak_signal(
    writer: MagicMock, suppress: bool, device_id: str, expected: bool
) -> None:
    # Arrange
    meta = writer.discovery_manager.metadata[device_id]
    meta.weak_signal = "RSSI -95 dBm"

    # Act
    result = await api.async_dismiss_weak_signal(
        writer, device_id, suppress=suppress, context=None
    )

    # Assert
    assert result is expected
    assert meta.weak_signal is None
    assert meta.weak_signal_dismissed is not expected
    assert writer.persist_options_no_reload.called is expected
    writer.async_save_client_state.assert_awaited_once()


async def test_keep_device(writer: MagicMock) -> None:
    # Arrange
    meta = writer.discovery_manager.metadata[DEVICE_ID]
    meta.status = DiscoveryStatus.LOST
    meta.orphaned = "not seen"

    # Act
    await api.async_keep_device(writer, DEVICE_ID, context=None)

    # Assert
    assert meta.status == DiscoveryStatus.ACCEPTED
    assert meta.orphaned is None
    options = writer.persist_options_no_reload.call_args.args[0]
    assert options[CONF_SCHEMA][DEVICE_ID]["_suppress_not_seen"] > 0


@pytest.mark.parametrize("device_id", ["04:000000", ZONE_ID])
async def test_keep_unknown_device(writer: MagicMock, device_id: str) -> None:
    # Act / Assert
    with pytest.raises(ServiceValidationError):
        await api.async_keep_device(writer, device_id, context=None)
    writer.persist_options_no_reload.assert_not_called()
