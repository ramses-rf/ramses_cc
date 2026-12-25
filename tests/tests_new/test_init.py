"""Tests for the ramses_cc initialization and lifecycle."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, call, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.setup import async_setup_component
from syrupy.assertion import SnapshotAssertion
from syrupy.filters import props

from custom_components.ramses_cc import (
    _healed_serial_port_options,
    async_migrate_entry,
    async_register_domain_services,
    async_remove_config_entry_device,
    async_unload_entry,
    async_update_listener,
)
from custom_components.ramses_cc.const import (
    CONF_ADVANCED_FEATURES,
    CONF_FRESH_START,
    CONF_SCHEMA,
    CONF_SEND_PACKET,
    DEFAULT_PACKET_LOG_DIR,
    DOMAIN,
)
from ramses_tx import exceptions as exc

from ..virtual_rf import VirtualRf
from .common import configuration_fixture, storage_fixture
from .const import TEST_SYSTEMS

# Constants
DEVICE_ID = "32:123456"


async def async_flush_queues(gwy: Any) -> None:
    """Deterministically drain specific backend CQRS queues.

    Hardcoded references are used to avoid introspection side-effects
    (e.g., prematurely joining transport queues causing test teardown
    drops and lost connections).
    """
    queues: list[asyncio.Queue[Any]] = []

    # 1. Legacy / Top-level Gateway Queues
    if hasattr(gwy, "msg_queue") and isinstance(gwy.msg_queue, asyncio.Queue):
        queues.append(gwy.msg_queue)

    # 2. Engine Layer Queues
    engine = getattr(gwy, "_engine", None)
    if engine and hasattr(engine, "_msg_queue"):
        if isinstance(engine._msg_queue, asyncio.Queue):
            queues.append(engine._msg_queue)

    # 3. Phase 2.95+ Central Dispatcher Queues
    dispatcher = getattr(gwy, "dispatcher", None) or getattr(
        gwy, "central_dispatcher", None
    )
    if dispatcher:
        for q_name in (
            "_in_queue",
            "ssot_queue",
            "discovery_queue",
            "binding_queue",
            "faked_queue",
        ):
            if hasattr(dispatcher, q_name):
                q = getattr(dispatcher, q_name)
                if isinstance(q, asyncio.Queue):
                    queues.append(q)

    # Await specifically targeted queues
    for q in queues:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(q.join(), timeout=5.0)

    # Ensure the event loop has ticked enough to process immediate task
    # results from synchronous TopologyBuilder iterations.
    for _ in range(50):
        await asyncio.sleep(0)


@pytest.fixture
def mock_coordinator(hass: HomeAssistant) -> MagicMock:
    """Return a mock coordinator.

    :param hass: The Home Assistant instance.
    :return: A mock coordinator object.
    """
    coordinator = MagicMock()
    coordinator.hass = hass
    coordinator.async_unload_platforms = AsyncMock(return_value=True)
    coordinator.async_bind_device = AsyncMock()
    coordinator.async_force_update = AsyncMock()
    coordinator.async_sync_topology = AsyncMock()
    coordinator.async_send_packet = AsyncMock()
    coordinator.async_set_fan_param = AsyncMock()
    coordinator.async_get_fan_param = AsyncMock()
    coordinator.async_run_fan_param_sequence = AsyncMock()
    coordinator.async_remove_device = AsyncMock()
    coordinator.async_start = AsyncMock()
    coordinator.async_setup = AsyncMock()
    coordinator.entities = {}
    # Mock client for domain events
    coordinator.client = MagicMock()
    return coordinator


@pytest.mark.parametrize("instance", TEST_SYSTEMS)
async def test_entities(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    instance: str,
    rf: VirtualRf,
    snapshot: SnapshotAssertion,
) -> None:
    """Test State after setup of an instance of the integration."""

    hass_storage[DOMAIN] = storage_fixture(instance)

    config = configuration_fixture(instance)
    config[DOMAIN]["serial_port"] = rf.ports[0]

    # Convert legacy packet_log keys from fixtures to the new schema
    # dynamically
    if "packet_log" in config.get(DOMAIN, {}) and isinstance(
        config[DOMAIN]["packet_log"], dict
    ):
        packet_log = config[DOMAIN]["packet_log"]
        if "file_name" in packet_log:
            file_prefix = packet_log.pop("file_name").split(".")[0]
            packet_log["packet_log_prefix"] = file_prefix
        if "packet_log_path" not in packet_log:  # not expected
            packet_log["packet_log_path"] = hass.config.path(
                DEFAULT_PACKET_LOG_DIR
            )
        if "rotate_backups" in packet_log:
            packet_log["packet_log_retention_days"] = packet_log.pop(
                "rotate_backups"
            )

    # Ensure VirtualRf gateway is in known_list to prevent strict filtering
    # drops (known_list is still valid in YAML config — the coordinator
    # derives known_list from schema, but the YAML config's known_list is
    # passed to the config entry options and merged by normalise_config)
    config[DOMAIN].setdefault("known_list", {})["18:006402"] = {"class": "HGI"}

    # Patch 'available' to always be True during setup so historical packet
    # logs render fully populated states in the snapshot, bypassing 60-min
    # timeout.
    with (
        patch(
            "custom_components.ramses_cc.entity.RamsesEntity.available",
            new_callable=PropertyMock,
            return_value=True,
        ),
        patch(
            "custom_components.ramses_cc.binary_sensor.RamsesLogbookBinarySensor.available",
            new_callable=PropertyMock,
            return_value=True,
        ),
        patch(
            "custom_components.ramses_cc.binary_sensor.RamsesSystemBinarySensor.available",
            new_callable=PropertyMock,
            return_value=True,
        ),
    ):
        assert await async_setup_component(hass, DOMAIN, config)
        await hass.async_block_till_done()

        # Deterministically flush all background queues via hardcoded paths
        for entry_item in hass.config_entries.async_entries(DOMAIN):
            coord = getattr(entry_item, "runtime_data", None)
            if coord and getattr(coord, "client", None):
                await async_flush_queues(coord.client)
        await hass.async_block_till_done()

    entry = None
    try:
        entries = hass.config_entries.async_entries(DOMAIN)
        if entries:
            entry = entries[0]
            assert entry.state == ConfigEntryState.LOADED

        # The last_msg sensor is non-deterministic when the last message
        # was synthesized at runtime: its state is str(payload) and the 0010
        # echo embeds a timestamp in payload_data.  The sent/last_sent
        # attributes are volatile timestamps too.  Mask/exclude them but
        # keep entity presence and deterministic attrs.  Entity ids derive
        # from the "Last message sent" name, not the last_msg key.
        states = [
            State(
                s.entity_id,
                "<last_msg>",
                s.attributes,
                s.last_changed,
                s.last_updated,
            )
            if s.entity_id.endswith("_last_message_sent")
            else s
            for s in hass.states.async_all()
        ]
        assert states == snapshot(exclude=props("sent", "last_sent"))

    finally:  # Prevent useless errors in teardown
        if entry:
            assert await hass.config_entries.async_unload(entry.entry_id)
            # Give the transport's background _create_connection task time
            # to finish — ramses_tx creates it in PortTransport.__init__
            # and it can still be pending when the test framework checks
            # for lingering tasks.
            await asyncio.sleep(0.1)
            await hass.async_block_till_done()


async def test_setup_entry_assigns_runtime_data(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Test setup entry assigns coordinator instance to entry.runtime_data."""
    entry = MagicMock()
    entry.entry_id = "test_runtime_data_assign"
    entry.options = {}
    entry.runtime_data = None

    with (
        patch(
            "custom_components.ramses_cc.RamsesCoordinator",
            return_value=mock_coordinator,
        ),
        patch("custom_components.ramses_cc.async_register_domain_services"),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(),
        ),
    ):
        from custom_components.ramses_cc import async_setup_entry

        assert await async_setup_entry(hass, entry) is None
        assert entry.runtime_data is mock_coordinator
        mock_coordinator.async_setup.assert_awaited_once()
        mock_coordinator.async_start.assert_awaited_once()


async def test_zero_hass_data_dependency(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Test full setup and unload cycle operates without touching hass.data."""
    entry = MagicMock()
    entry.entry_id = "test_zero_hass_data"
    entry.options = {}
    entry.runtime_data = None

    with (
        patch(
            "custom_components.ramses_cc.RamsesCoordinator",
            return_value=mock_coordinator,
        ),
        patch("custom_components.ramses_cc.async_register_domain_services"),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(),
        ),
        patch.object(
            hass.config_entries,
            "async_unload_platforms",
            AsyncMock(return_value=True),
        ),
    ):
        from custom_components.ramses_cc import (
            async_setup_entry,
            async_unload_entry,
        )

        assert await async_setup_entry(hass, entry) is None
        assert DOMAIN not in hass.data
        assert entry.runtime_data is mock_coordinator

        assert await async_unload_entry(hass, entry) is None
        assert DOMAIN not in hass.data


async def test_setup_entry_transport_error(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Test setup fails with ConfigEntryNotReady on TransportError."""
    entry = MagicMock()
    entry.entry_id = "test_transport_error"
    # Ensure options are present to avoid KeyError
    entry.options = {}
    entry.runtime_data = None

    # Mock RamsesCoordinator class to return our mock_coordinator
    with (
        patch(
            "custom_components.ramses_cc.RamsesCoordinator",
            return_value=mock_coordinator,
        ),
        patch("custom_components.ramses_cc.async_register_domain_services"),
        # no events platform setup
    ):
        # Configure coordinator.async_setup to raise TransportError
        mock_coordinator.async_setup.side_effect = exc.TransportError("Boom")

        # Import the function to test
        from custom_components.ramses_cc import async_setup_entry

        # Expect ConfigEntryNotReady
        with pytest.raises(ConfigEntryNotReady):
            await async_setup_entry(hass, entry)

        # Verify no global state created
        assert DOMAIN not in hass.data

        # runtime_data must stay unset so a retry re-runs setup
        # (otherwise the "already set up" guard makes the retry a
        # no-op and leaves a zombie integration — observed when a
        # Zigbee pool child failed while ZHA was down).
        assert entry.runtime_data is None

        # A retry must actually re-run setup, not short-circuit.
        mock_coordinator.async_setup.side_effect = None
        mock_coordinator.async_setup.reset_mock()
        with patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(),
        ):
            assert await async_setup_entry(hass, entry) is None
        mock_coordinator.async_setup.assert_awaited_once()
        assert entry.runtime_data is mock_coordinator


async def test_setup_entry_start_failure_leaves_runtime_data_unset(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """A failed async_start must not make the retry look set up."""
    entry = MagicMock()
    entry.entry_id = "test_start_failure"
    entry.options = {}
    entry.runtime_data = None
    mock_coordinator.async_start.side_effect = ConfigEntryNotReady("Boom")

    with (
        patch(
            "custom_components.ramses_cc.RamsesCoordinator",
            return_value=mock_coordinator,
        ),
        patch("custom_components.ramses_cc.async_register_domain_services"),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(),
        ),
    ):
        from custom_components.ramses_cc import async_setup_entry

        with pytest.raises(ConfigEntryNotReady):
            await async_setup_entry(hass, entry)

        assert entry.runtime_data is None

        mock_coordinator.async_setup.reset_mock()
        mock_coordinator.async_start.reset_mock(side_effect=True)
        assert await async_setup_entry(hass, entry) is None

    mock_coordinator.async_setup.assert_awaited_once()
    mock_coordinator.async_start.assert_awaited_once()
    assert entry.runtime_data is mock_coordinator


async def test_setup_entry_source_invalid(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Test setup raises ConfigEntryError on TransportSourceInvalid."""
    entry = MagicMock()
    entry.entry_id = "test_source_invalid"
    entry.options = {}
    entry.runtime_data = None

    with (
        patch(
            "custom_components.ramses_cc.RamsesCoordinator",
            return_value=mock_coordinator,
        ),
        patch("custom_components.ramses_cc.async_register_domain_services"),
        # no events platform setup
    ):
        # Configure coordinator.async_setup to raise TransportSourceInvalid
        mock_coordinator.async_setup.side_effect = exc.TransportSourceInvalid(
            "Bad Path"
        )

        from custom_components.ramses_cc import async_setup_entry

        # Expect ConfigEntryError
        with pytest.raises(ConfigEntryError):
            await async_setup_entry(hass, entry)

        # Verify no global state created
        assert DOMAIN not in hass.data


async def test_setup_entry_already_setup(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Test setup returns True if entry is already set up."""
    entry = MagicMock()
    entry.entry_id = "test_already_setup"
    entry.runtime_data = mock_coordinator

    from custom_components.ramses_cc import async_setup_entry

    # Should return True immediately without re-instantiating coordinator
    assert await async_setup_entry(hass, entry) is None


async def test_async_update_listener(hass: HomeAssistant) -> None:
    """Test the update listener reloads the entry."""
    entry = MagicMock()
    entry.entry_id = "test_reload"
    entry.runtime_data = None

    with patch.object(
        hass.config_entries, "async_reload", AsyncMock()
    ) as mock_reload:
        await async_update_listener(hass, entry)
        mock_reload.assert_called_once_with(entry.entry_id)


async def test_async_update_listener_suppressed_updates(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Each suppressed write consumes one token; exhausted → reload.

    Regression test for issue 1279: suppression is a count of pending
    suppressed updates, not a timestamp — so a listener task that runs
    late (busy startup loop) still skips the reload for its own write,
    while the next *unsuppressed* update still triggers a reload.
    """
    entry = MagicMock()
    entry.entry_id = "test_suppressed_reload"
    entry.runtime_data = mock_coordinator
    mock_coordinator.suppress_reload = 2  # noqa: SLF001

    with patch.object(
        hass.config_entries, "async_reload", AsyncMock()
    ) as mock_reload:
        # Two queued listener runs for two suppressed writes: no reload
        await async_update_listener(hass, entry)
        await async_update_listener(hass, entry)
        mock_reload.assert_not_called()
        assert mock_coordinator.suppress_reload == 0  # noqa: SLF001

        # A further (unsuppressed) update must still reload the entry
        await async_update_listener(hass, entry)
        mock_reload.assert_called_once_with(entry.entry_id)


async def test_setup_entry_resets_stale_suppress_reload(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """A startup write before listener registration must not leak a credit.

    Regression test for issue 1513: writes made during async_setup() or
    async_start() queue no listener task (the update listener is only
    registered at the end of async_setup_entry), so their suppress_reload
    credit is never consumed.  Left in place, the stale credit suppresses
    the reload of the first legitimate external schema change.  Setup
    resets the counter just before registering the listener.
    """
    entry = MagicMock()
    entry.entry_id = "test_stale_suppress_reset"
    entry.options = {}
    entry.runtime_data = None

    # Simulate a write to the options during startup (before the listener
    # exists): the credit is taken but no listener will ever consume it
    mock_coordinator.suppress_reload = 0

    async def _write_during_start() -> None:
        mock_coordinator.suppress_reload = 1

    mock_coordinator.async_start = AsyncMock(side_effect=_write_during_start)

    with (
        patch(
            "custom_components.ramses_cc.RamsesCoordinator",
            return_value=mock_coordinator,
        ),
        patch("custom_components.ramses_cc.async_register_domain_services"),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(),
        ),
    ):
        from custom_components.ramses_cc import async_setup_entry

        assert await async_setup_entry(hass, entry) is None
        assert mock_coordinator.suppress_reload == 0  # noqa: SLF001


async def test_async_unload_entry_success(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Test successful unloading of a config entry."""
    entry = MagicMock()
    entry.entry_id = "test_unload_success"
    entry.runtime_data = mock_coordinator

    hass.services.async_register(DOMAIN, "test_service", lambda x: None)

    assert await async_unload_entry(hass, entry) is None
    assert DOMAIN not in hass.data


async def test_async_unload_entry_removes_domain_services(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Unload removes all domain services, including discovery scan ones.

    Discovery scan services are registered conditionally (passive scan
    enabled). If not removed on unload, they would linger with a stale
    coordinator reference when scan is disabled before a reload.
    """
    entry = MagicMock()
    entry.entry_id = "test_unload_services"
    entry.options = {CONF_ADVANCED_FEATURES: {"passive_scan": True}}
    entry.runtime_data = mock_coordinator

    async_register_domain_services(hass, entry, mock_coordinator)

    # Discovery scan services registered (passive scan enabled)
    assert hass.services.has_service(DOMAIN, "get_discovered_devices")
    assert hass.services.has_service(DOMAIN, "sync_topology")

    assert await async_unload_entry(hass, entry) is None

    # All domain services removed, including the conditional ones
    for svc in (
        "force_update",
        "sync_topology",
        "get_discovered_devices",
        "accept_discovered_device",
        "discard_discovered_device",
        "remove_discovered_device",
        "enable_discovered_device",
        "disable_discovered_device",
        "add_faked_rem",
    ):
        assert not hass.services.has_service(DOMAIN, svc), svc


async def test_async_unload_entry_failure(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Test unloading failure when platforms fail to unload."""
    entry = MagicMock()
    entry.entry_id = "test_unload_fail"
    entry.runtime_data = mock_coordinator

    # Simulate platform unload failure
    mock_coordinator.async_unload_platforms.return_value = False
    # replace by throwing/catching ConfigEntry* exception
    assert await async_unload_entry(hass, entry) is None
    # unload aborted, so coordinator still exists
    assert entry.runtime_data is mock_coordinator


async def test_init_service_wrappers(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Exercise the service wrapper functions in __init__.py."""
    entry = MagicMock()
    entry.options = {}  # No advanced features

    # Register the services
    async_register_domain_services(hass, entry, mock_coordinator)

    # 1. Bind Device
    await hass.services.async_call(
        DOMAIN,
        "bind_device",
        {"device_id": DEVICE_ID, "offer": {"1FC9": None}},
        blocking=True,
    )
    assert mock_coordinator.async_bind_device.called

    # 2. Force Update
    await hass.services.async_call(
        DOMAIN,
        "force_update",
        {},
        blocking=True,
    )
    assert mock_coordinator.async_force_update.called

    # 2b. Sync Topology
    await hass.services.async_call(
        DOMAIN,
        "sync_topology",
        {},
        blocking=True,
    )
    assert mock_coordinator.async_sync_topology.called

    # 3. Set Fan Param
    await hass.services.async_call(
        DOMAIN,
        "set_fan_param",
        {"device_id": DEVICE_ID, "param_id": "01", "value": 1.0},
        blocking=True,
    )
    assert mock_coordinator.async_set_fan_param.called

    # 4. Get Fan Param
    await hass.services.async_call(
        DOMAIN,
        "get_fan_param",
        {"device_id": DEVICE_ID, "param_id": "01"},
        blocking=True,
    )
    assert mock_coordinator.async_get_fan_param.called

    # 5. Update Fan Params
    await hass.services.async_call(
        DOMAIN,
        "update_fan_params",
        {"device_id": DEVICE_ID},
        blocking=True,
    )
    assert mock_coordinator.async_run_fan_param_sequence.called

    # 6. Check that Send Packet is NOT registered by default
    assert not hass.services.has_service(DOMAIN, "send_packet")

    # 7. Remove Device (always registered, no passive scan needed)
    await hass.services.async_call(
        DOMAIN,
        "remove_device",
        {"device_id": "04:056053"},
        blocking=True,
    )
    assert mock_coordinator.async_remove_device.called


async def test_init_service_wrappers_advanced(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Test registration of advanced services (send_packet)."""
    entry = MagicMock()
    # Enable advanced features
    entry.options = {CONF_ADVANCED_FEATURES: {CONF_SEND_PACKET: True}}

    async_register_domain_services(hass, entry, mock_coordinator)

    # Check that Send Packet IS registered
    assert hass.services.has_service(DOMAIN, "send_packet")

    # Call it to ensure wrapper works
    await hass.services.async_call(
        DOMAIN,
        "send_packet",
        {
            "device_id": DEVICE_ID,
            "verb": "RQ",
            "code": "1234",
            "payload": "00",
        },
        blocking=True,
    )
    assert mock_coordinator.async_send_packet.called


async def test_async_migrate_entry_v1_to_v3(hass: HomeAssistant) -> None:
    """Test the migration of a config entry from version 1 to 3 (chained)."""
    entry = MagicMock()
    entry.version = 1
    entry.entry_id = "test_migration_v1_v3"

    # Mocking legacy options that need to be cleaned up
    entry.options = {
        "packet_log": {
            "file_name": "packet.log",
            "buffer_capacity": 100,
        },
        "ramses_rf": {
            "use_database": True,
            "database_file": "ramses.db",
            "enforce_known_list": True,
        },
        "other_setting": "kept",
    }

    with patch.object(
        hass.config_entries, "async_update_entry"
    ) as mock_update:
        # Make async_update_entry actually update entry.version and entry.options
        # so the chained v2→v3 migration sees the updated state
        def _do_update(ent, **kwargs):
            if "version" in kwargs:
                ent.version = kwargs["version"]
            if "options" in kwargs:
                ent.options = kwargs["options"]

        mock_update.side_effect = _do_update
        result = await async_migrate_entry(hass, entry)

        assert result is True
        # v1→v2 is called first, then v2→v3 (no known_list, so just version bump)
        assert mock_update.call_count == 2
        # First call: v1→v2 (strip deprecated keys)
        assert mock_update.call_args_list[0] == call(
            entry,
            options={
                "packet_log": {
                    "buffer_capacity": 100,
                },
                "ramses_rf": {
                    "enforce_known_list": True,
                },
                "other_setting": "kept",
            },
            version=2,
        )
        # Second call: v2→v3 (no known_list to merge, passive scan enabled)
        assert mock_update.call_args_list[1] == call(
            entry,
            options={
                "packet_log": {
                    "buffer_capacity": 100,
                },
                "ramses_rf": {},
                "other_setting": "kept",
                "advanced_features": {"passive_scan": True},
            },
            version=3,
        )


async def test_async_migrate_entry_v2_to_v3(hass: HomeAssistant) -> None:
    """Test that a version 2 config entry is migrated to version 3 (Phase 4).

    v2→v3: merge known_list traits into schema, drop known_list and
    enforce_known_list (schema is now the sole source of truth).
    """
    entry = MagicMock()
    entry.version = 2
    entry.entry_id = "test_migration_v2_v3"
    entry.options = {
        "packet_log": {},
        "ramses_rf": {"enforce_known_list": True},
        "known_list": {
            "01:123456": {"class": "CTL", "alias": "Living Room"},
            "04:654321": {"faked": True},
        },
        "schema": {"01:123456": {}},
    }

    with patch.object(
        hass.config_entries, "async_update_entry"
    ) as mock_update:
        result = await async_migrate_entry(hass, entry)

        assert result is True
        mock_update.assert_called_once()
        call_kwargs = mock_update.call_args
        assert call_kwargs.kwargs.get("version") == 3

        migrated_options = call_kwargs.kwargs.get("options", {})
        # known_list must be dropped
        assert "known_list" not in migrated_options
        # enforce_known_list must be removed from ramses_rf
        assert "enforce_known_list" not in migrated_options.get(
            "ramses_rf", {}
        )
        # Traits must be merged into schema
        schema = migrated_options.get("schema", {})
        assert "01:123456" in schema
        assert schema["01:123456"].get("_class") == "CTL"
        assert schema["01:123456"].get("_alias") == "Living Room"
        # Device only in known_list gets a new schema entry
        assert "04:654321" in schema
        assert schema["04:654321"].get("_faked") is True
        # Passive scan must be enabled for upgrading users
        assert (
            migrated_options.get("advanced_features", {}).get("passive_scan")
            is True
        )


def test_healed_serial_port_options_from_mqtt_hints() -> None:
    """Test setup-time healing when MQTT hints exist in options."""

    healed = _healed_serial_port_options(
        {
            "serial_port": {},
            "ramses_rf": {"log_all_mqtt": True},
            "mqtt_topic": "RAMSES/GATEWAY_SIM",
        },
        mqtt_entries_present=False,
    )

    assert healed is not None
    assert healed["serial_port"] == {"port_name": "mqtt_ha"}
    assert healed["mqtt_use_ha"] is True


def test_healed_serial_port_options_no_heal_without_mqtt() -> None:
    """Test no healing occurs when MQTT is not implied."""

    healed = _healed_serial_port_options(
        {
            "serial_port": {},
            "ramses_rf": {"log_all_mqtt": False},
        },
        mqtt_entries_present=False,
    )

    assert healed is None


async def test_init_service_wrappers_passive_scan(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Test registration of passive scan services when enabled."""
    entry = MagicMock()
    entry.options = {
        CONF_ADVANCED_FEATURES: {"passive_scan": True},
    }

    # Add AsyncMocks for the passive scan service methods
    mock_coordinator.async_get_discovered_devices = AsyncMock()
    mock_coordinator.async_accept_discovered_device = AsyncMock()
    mock_coordinator.async_discard_discovered_device = AsyncMock()
    mock_coordinator.async_remove_discovered_device = AsyncMock()
    mock_coordinator.async_enable_discovered_device = AsyncMock()
    mock_coordinator.async_disable_discovered_device = AsyncMock()
    mock_coordinator.async_add_faked_rem = AsyncMock()
    mock_coordinator.async_discover_known_devices = AsyncMock()

    async_register_domain_services(hass, entry, mock_coordinator)

    # Verify all passive scan services are registered
    assert hass.services.has_service(DOMAIN, "get_discovered_devices")
    assert hass.services.has_service(DOMAIN, "accept_discovered_device")
    assert hass.services.has_service(DOMAIN, "discard_discovered_device")
    assert hass.services.has_service(DOMAIN, "remove_discovered_device")
    assert hass.services.has_service(DOMAIN, "enable_discovered_device")
    assert hass.services.has_service(DOMAIN, "disable_discovered_device")
    assert hass.services.has_service(DOMAIN, "add_faked_rem")
    assert hass.services.has_service(DOMAIN, "discover_known_devices")


async def test_init_service_wrappers_passive_scan_not_registered(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Test passive scan services are NOT registered when scan is disabled."""
    entry = MagicMock()
    entry.options = {
        CONF_ADVANCED_FEATURES: {"passive_scan": False},
    }

    async_register_domain_services(hass, entry, mock_coordinator)

    # Passive scan services should NOT be registered
    assert not hass.services.has_service(DOMAIN, "get_discovered_devices")
    assert not hass.services.has_service(DOMAIN, "accept_discovered_device")
    assert not hass.services.has_service(DOMAIN, "discard_discovered_device")
    assert not hass.services.has_service(DOMAIN, "add_faked_rem")

    # remove_device is always registered (not passive-scan-only)
    assert hass.services.has_service(DOMAIN, "remove_device")


async def test_init_passive_scan_service_wrappers_called(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Test that passive scan service wrappers actually call the coordinator."""
    entry = MagicMock()
    entry.options = {
        CONF_ADVANCED_FEATURES: {"passive_scan": True},
    }

    # Add AsyncMocks for all passive scan service methods
    mock_coordinator.async_get_discovered_devices = AsyncMock()
    mock_coordinator.async_accept_discovered_device = AsyncMock()
    mock_coordinator.async_discard_discovered_device = AsyncMock()
    mock_coordinator.async_remove_discovered_device = AsyncMock()
    mock_coordinator.async_enable_discovered_device = AsyncMock()
    mock_coordinator.async_disable_discovered_device = AsyncMock()
    mock_coordinator.async_add_faked_rem = AsyncMock()
    mock_coordinator.async_discover_known_devices = AsyncMock()

    async_register_domain_services(hass, entry, mock_coordinator)

    # Call each service and verify the coordinator method was called
    await hass.services.async_call(
        DOMAIN, "get_discovered_devices", {"status": "new"}, blocking=True
    )
    assert mock_coordinator.async_get_discovered_devices.called

    await hass.services.async_call(
        DOMAIN,
        "accept_discovered_device",
        {"device_id": "04:123456"},
        blocking=True,
    )
    assert mock_coordinator.async_accept_discovered_device.called

    await hass.services.async_call(
        DOMAIN,
        "discard_discovered_device",
        {"device_id": "04:123456"},
        blocking=True,
    )
    assert mock_coordinator.async_discard_discovered_device.called

    await hass.services.async_call(
        DOMAIN,
        "remove_discovered_device",
        {"device_id": "04:123456"},
        blocking=True,
    )
    assert mock_coordinator.async_remove_discovered_device.called

    await hass.services.async_call(
        DOMAIN,
        "enable_discovered_device",
        {"device_id": "04:123456"},
        blocking=True,
    )
    assert mock_coordinator.async_enable_discovered_device.called

    await hass.services.async_call(
        DOMAIN,
        "disable_discovered_device",
        {"device_id": "04:123456"},
        blocking=True,
    )
    assert mock_coordinator.async_disable_discovered_device.called

    await hass.services.async_call(
        DOMAIN,
        "add_faked_rem",
        {"device_id": "32:123456", "bound_to": "30:160000"},
        blocking=True,
    )
    assert mock_coordinator.async_add_faked_rem.called

    await hass.services.async_call(
        DOMAIN, "discover_known_devices", {}, blocking=True
    )
    assert mock_coordinator.async_discover_known_devices.called


async def test_fresh_start_wipes_storage(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """When CONF_FRESH_START is set, async_setup_entry deletes .storage and
    resets the flag before creating the coordinator.
    """
    entry = MagicMock()
    entry.entry_id = "test_fresh_start"
    entry.options = {CONF_FRESH_START: True}
    entry.runtime_data = None

    with (
        patch(
            "custom_components.ramses_cc.RamsesCoordinator",
            return_value=mock_coordinator,
        ),
        patch("custom_components.ramses_cc.async_register_domain_services"),
        patch("custom_components.ramses_cc.Store") as mock_store_cls,
        patch.object(hass.config_entries, "async_update_entry") as mock_update,
    ):
        mock_store = MagicMock()
        mock_store.async_remove = AsyncMock()
        mock_store_cls.return_value = mock_store

        from custom_components.ramses_cc import async_setup_entry

        with contextlib.suppress(Exception):
            await async_setup_entry(hass, entry)

    # .storage cache should have been invalidated
    assert mock_store.async_remove.called, "Expected .storage to be removed"

    # The flag should have been removed via async_update_entry
    mock_update.assert_called()
    update_kwargs = mock_update.call_args.kwargs
    assert CONF_FRESH_START not in update_kwargs.get("options", {})


async def test_no_fresh_start_preserves_storage(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Without CONF_FRESH_START, async_setup_entry does NOT delete .storage."""
    entry = MagicMock()
    entry.entry_id = "test_no_fresh_start"
    entry.options = {}
    entry.runtime_data = None

    with (
        patch(
            "custom_components.ramses_cc.RamsesCoordinator",
            return_value=mock_coordinator,
        ),
        patch("custom_components.ramses_cc.async_register_domain_services"),
        patch("custom_components.ramses_cc.Store") as mock_store_cls,
    ):
        mock_store = MagicMock()
        mock_store.async_remove = AsyncMock()
        mock_store_cls.return_value = mock_store

        from custom_components.ramses_cc import async_setup_entry

        with contextlib.suppress(Exception):
            await async_setup_entry(hass, entry)

    # .storage should NOT have been removed
    mock_store.async_remove.assert_not_called()


# ── YAML known_list cleanup (issue 1055) ──────────────────────────────


async def test_yaml_known_list_cleanup_backs_up_and_notifies(
    hass: HomeAssistant, tmp_path: Any
) -> None:
    """async_setup backs up known_list/block_list and creates a notification.

    Issue 1055: known_list and block_list were migrated to the config
    entry schema in Phase 4, but the YAML file was never cleaned up.
    This verifies that async_setup backs them up and notifies the user
    to remove them manually (configuration.yaml is NOT modified, to
    preserve user comments and formatting).
    """
    import yaml  # type: ignore[import-untyped, unused-ignore]

    domain_config = {
        "ramses_rf": {"enforce_known_list": True},
        "known_list": {
            "01:234567": {"class": "FAN"},
            "37:153226": {"class": "FAN", "alias": "Ventura"},
        },
        "block_list": {
            "04:999999": {},
        },
    }

    with (
        patch.object(
            hass.config,
            "path",
            side_effect=lambda x: str(tmp_path / x if "/" not in x else x),
        ),
        patch.object(
            hass.config_entries,
            "async_entries",
            return_value=[MagicMock()],
        ),
        patch(
            "custom_components.ramses_cc.notifications._pn_create",
        ) as mock_notify,
    ):
        from custom_components.ramses_cc import async_setup

        await async_setup(hass, {"ramses_cc": domain_config})

    # Verify backup was created with both known_list and block_list
    backup_dir = tmp_path / "ramses_cc_backups"
    backups = list(backup_dir.glob("backup_*_yaml_known_list.yaml"))
    assert len(backups) == 1
    backup_data = yaml.safe_load(backups[0].read_text(encoding="utf-8"))
    assert "known_list" in backup_data
    assert backup_data["known_list"]["37:153226"]["alias"] == "Ventura"
    assert "block_list" in backup_data
    assert "04:999999" in backup_data["block_list"]

    # Verify persistent notification was created
    mock_notify.assert_called_once()
    call_kwargs = mock_notify.call_args.kwargs
    assert "known_list" in call_kwargs["message"]
    assert "block_list" in call_kwargs["message"]
    assert (
        call_kwargs["notification_id"] == "ramses_cc_yaml_known_list_cleanup"
    )


async def test_yaml_cleanup_notifies_even_without_legacy_keys(
    hass: HomeAssistant, tmp_path: Any
) -> None:
    """Notification fires for any ramses_cc: block, not just legacy keys.

    The entire ramses_cc YAML configuration is deprecated — any
    ramses_cc: block in configuration.yaml should produce the
    notification, even without known_list/block_list/enforce_known_list
    (issues 1140, 1149).
    """
    domain_config = {"ramses_rf": {}}

    with (
        patch.object(
            hass.config,
            "path",
            side_effect=lambda x: str(tmp_path / x if "/" not in x else x),
        ),
        patch.object(
            hass.config_entries,
            "async_entries",
            return_value=[MagicMock()],
        ),
        patch(
            "custom_components.ramses_cc.notifications._pn_create",
        ) as mock_notify,
    ):
        from custom_components.ramses_cc import async_setup

        await async_setup(hass, {"ramses_cc": domain_config})

    # No backup (no legacy keys), but notification should still fire
    backup_dir = tmp_path / "ramses_cc_backups"
    assert not backup_dir.exists() or not list(
        backup_dir.glob("backup_*_yaml_known_list.yaml")
    )
    mock_notify.assert_called_once()
    call_kwargs = mock_notify.call_args.kwargs
    assert "ramses_cc:" in call_kwargs["message"]
    assert (
        call_kwargs["notification_id"] == "ramses_cc_yaml_known_list_cleanup"
    )


async def test_yaml_cleanup_notifies_with_schema_default_enforce(
    hass: HomeAssistant, tmp_path: Any
) -> None:
    """Notification fires even when enforce_known_list is the schema default.

    CONFIG_SCHEMA injects ``enforce_known_list: False`` via
    SCH_ENGINE_DICT's ``vol.Optional(..., default=False)``.  The
    notification should still fire because the entire ramses_cc: block
    is deprecated (issue 1149).
    """
    # Simulate what CONFIG_SCHEMA produces for a user who has a
    # ramses_cc: block but never wrote enforce_known_list themselves
    domain_config = {
        "ramses_rf": {"enforce_known_list": False},
    }

    with (
        patch.object(
            hass.config,
            "path",
            side_effect=lambda x: str(tmp_path / x if "/" not in x else x),
        ),
        patch.object(
            hass.config_entries,
            "async_entries",
            return_value=[MagicMock()],
        ),
        patch(
            "custom_components.ramses_cc.notifications._pn_create",
        ) as mock_notify,
    ):
        from custom_components.ramses_cc import async_setup

        await async_setup(hass, {"ramses_cc": domain_config})

    mock_notify.assert_called_once()


async def test_remove_config_entry_device_orphan(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """A registry-only orphan may be deleted via HA's device removal.

    The device is no longer referenced by the schema (e.g. leftover of
    a passive device scan, issue 1246) so the hook returns True and the
    shared cleanup runs.
    """
    mock_coordinator.options = {CONF_SCHEMA: {}}
    mock_coordinator.service_handler = MagicMock()
    mock_coordinator.service_handler.async_remove_ramses_device = AsyncMock()
    mock_coordinator.service_handler.hgi_removal_refusal = MagicMock(
        return_value=None
    )

    entry = MagicMock()
    entry.runtime_data = mock_coordinator

    device_entry = MagicMock()
    device_entry.identifiers = {(DOMAIN, "04:029030")}

    assert (
        await async_remove_config_entry_device(hass, entry, device_entry)
        is True
    )
    mock_coordinator.service_handler.async_remove_ramses_device.assert_awaited_once_with(
        "04:029030"
    )


async def test_remove_config_entry_device_hgi_orphan_allowed(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """A non-active HGI that exists only in the registry may be deleted.

    e.g. a leftover Sentinel HGI from an earlier experiment — the hook
    defers to ``hgi_removal_refusal``, which only protects the active
    gateway and selected pool members (PR 1249 discussion).
    """
    mock_coordinator.options = {CONF_SCHEMA: {}}
    mock_coordinator.service_handler = MagicMock()
    mock_coordinator.service_handler.async_remove_ramses_device = AsyncMock()
    mock_coordinator.service_handler.hgi_removal_refusal = MagicMock(
        return_value=None
    )

    entry = MagicMock()
    entry.runtime_data = mock_coordinator

    device_entry = MagicMock()
    device_entry.identifiers = {(DOMAIN, "18:006402")}

    assert (
        await async_remove_config_entry_device(hass, entry, device_entry)
        is True
    )
    mock_coordinator.service_handler.async_remove_ramses_device.assert_awaited_once_with(
        "18:006402"
    )


async def test_remove_config_entry_device_hgi_refused(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """A protected HGI must not be removable via the device registry."""
    mock_coordinator.options = {CONF_SCHEMA: {}}
    mock_coordinator.service_handler = MagicMock()
    mock_coordinator.service_handler.async_remove_ramses_device = AsyncMock()
    mock_coordinator.service_handler.hgi_removal_refusal = MagicMock(
        return_value="Cannot remove the active HGI gateway device"
    )

    entry = MagicMock()
    entry.runtime_data = mock_coordinator

    device_entry = MagicMock()
    device_entry.identifiers = {(DOMAIN, "18:006402")}

    assert (
        await async_remove_config_entry_device(hass, entry, device_entry)
        is False
    )
    mock_coordinator.service_handler.async_remove_ramses_device.assert_not_called()


async def test_remove_config_entry_device_in_schema_refused(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Devices still referenced by the schema are refused (issue 1246).

    Those must be removed via the ``ramses_cc.remove_device`` service
    so the schema is cleaned as well.
    """
    mock_coordinator.options = {CONF_SCHEMA: {"orphans_heat": ["04:029030"]}}
    mock_coordinator.service_handler = MagicMock()
    mock_coordinator.service_handler.async_remove_ramses_device = AsyncMock()
    mock_coordinator.service_handler.hgi_removal_refusal = MagicMock(
        return_value=None
    )

    entry = MagicMock()
    entry.runtime_data = mock_coordinator

    device_entry = MagicMock()
    device_entry.identifiers = {(DOMAIN, "04:029030")}

    assert (
        await async_remove_config_entry_device(hass, entry, device_entry)
        is False
    )
    mock_coordinator.service_handler.async_remove_ramses_device.assert_not_called()


async def test_remove_config_entry_device_no_coordinator(
    hass: HomeAssistant, mock_coordinator: MagicMock
) -> None:
    """Without a loaded coordinator the deletion is refused."""
    entry = MagicMock()
    entry.runtime_data = None

    device_entry = MagicMock()
    device_entry.identifiers = {(DOMAIN, "04:029030")}

    assert (
        await async_remove_config_entry_device(hass, entry, device_entry)
        is False
    )
