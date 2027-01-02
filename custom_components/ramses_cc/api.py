"""Public API of ramses_cc for other integrations.

Integrations such as ramses_extras use this module instead of reaching
into the coordinator.  Only the names in ``__all__`` are supported; the
rest of ramses_cc may change without notice.

The accessors return copies or read-only views, so that a consumer
cannot change the state of ramses_cc through them.  The ramses_rf
objects themselves (systems, zones and devices) are returned as they
are.

The ramses_rf client is not exposed: what consumers need of it has its
own accessor.  There is no user context in these functions, so a
consumer that passes the data on to a user must check the user's rights
itself.

The functions that write or send take the ``context`` of the user that
asked for it.  They apply the same administrator check as the services;
pass None for actions of the system, or after an own permission check.

Change notifications are not part of this API yet, see
ramses-rf/ramses_cc issue 1519.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal

import probatio as prob
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
)

from ramses_rf.address import Address
from ramses_rf.commands.core import Command as Intent
from ramses_rf.enums import Action
from ramses_rf.exceptions import CommandInvalid
from ramses_rf.schemas import SCH_GLOBAL_SCHEMAS
from ramses_tx import Priority
from ramses_tx.exceptions import (
    ProtocolSendFailed,
    ProtocolTimeoutError,
    TransportError,
)
from ramses_tx.typing import DeviceIdT

from .const import CONF_SCHEMA, DOMAIN, SZ_DEVICE_COMMENTS
from .discovery import DiscoveryStatus
from .schemas import (
    SCH_SEND_PACKET,
    order_schema,
    strip_traits_for_validation,
)
from .service_auth import async_verify_admin

if TYPE_CHECKING:
    from ramses_rf.devices import Device
    from ramses_rf.systems import DhwZone, System, Zone
    from ramses_tx.dtos import PacketDTO

    from .coordinator import RamsesCoordinator
    from .discovery import DeviceMetadata, DiscoveryManager
    from .entity import RamsesEntity

__all__ = [
    "API_VERSION",
    "add_msg_handler",
    "async_dismiss_weak_signal",
    "async_keep_device",
    "async_save_client_state",
    "async_send_packet",
    "async_set_bypass_position",
    "async_write_options",
    "async_write_schema",
    "get_active_hgi_id",
    "get_configured_options",
    "get_coordinator",
    "get_device",
    "get_devices",
    "get_dhws",
    "get_discovery_entries",
    "get_discovery_metadata",
    "get_entities",
    "get_main_tcs_id",
    "get_options",
    "get_pool_status",
    "get_registry_devices",
    "get_removed_device_ids",
    "get_runtime_schema",
    "get_schema",
    "get_systems",
    "get_zones",
    "is_client_ready",
    "is_discovery_enabled",
    "order_schema",
    "strip_traits_for_validation",
]

# Increased on every breaking change of this module; additions do not
# count, consumers detect those with hasattr().
API_VERSION: Final = 1

_BYPASS_MODES: Final = ("auto", "off", "on")


def get_coordinator(hass: HomeAssistant) -> RamsesCoordinator | None:
    """Return the coordinator of the loaded ramses_cc config entry.

    :param hass: The Home Assistant instance.
    :type hass: HomeAssistant
    :returns: The coordinator, or None when ramses_cc is not loaded.
    :rtype: RamsesCoordinator | None
    """
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        coordinator: RamsesCoordinator | None = getattr(
            entry, "runtime_data", None
        )
        if coordinator is not None:
            return coordinator
    return None


def get_configured_options(hass: HomeAssistant) -> dict[str, Any] | None:
    """Return the configured options, also when ramses_cc is not loaded.

    With a loaded ramses_cc, use :func:`get_options`.

    :param hass: The Home Assistant instance.
    :type hass: HomeAssistant
    :returns: A copy of the options of the ramses_cc config entry, or
        None when ramses_cc is not configured.
    :rtype: dict[str, Any] | None
    """
    if not (entries := hass.config_entries.async_entries(DOMAIN)):
        return None
    return deepcopy(dict(entries[0].options))


def get_systems(coordinator: RamsesCoordinator) -> tuple[System, ...]:
    """Return the discovered heating systems.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: The systems.
    :rtype: tuple[System, ...]
    """
    return tuple(coordinator._systems)


def get_zones(coordinator: RamsesCoordinator) -> tuple[Zone, ...]:
    """Return the discovered heating zones.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: The zones, without the hot water zones.
    :rtype: tuple[Zone, ...]
    """
    return tuple(coordinator.zones)


def get_dhws(coordinator: RamsesCoordinator) -> tuple[DhwZone, ...]:
    """Return the discovered hot water zones.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: The hot water zones.
    :rtype: tuple[DhwZone, ...]
    """
    return tuple(coordinator._dhws)


def get_devices(coordinator: RamsesCoordinator) -> tuple[Device, ...]:
    """Return the discovered devices.

    This can include devices that the user removed, as ramses_rf cannot
    forget a device until it restarts: see
    :func:`get_removed_device_ids`.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: The devices.
    :rtype: tuple[Device, ...]
    """
    return tuple(coordinator.devices)


def get_device(
    coordinator: RamsesCoordinator, device_id: str
) -> Device | None:
    """Return a device by its id.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :param device_id: The device, e.g. ``04:123456``.
    :type device_id: str
    :returns: The device, or None when it is not known.
    :rtype: Device | None
    """
    return coordinator.get_device(device_id)


def get_removed_device_ids(
    coordinator: RamsesCoordinator,
) -> frozenset[str]:
    """Return the devices that the user removed since the last restart.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: The device ids.
    :rtype: frozenset[str]
    """
    return frozenset(coordinator.removed_devices)


def get_entities(
    coordinator: RamsesCoordinator,
) -> Mapping[str, RamsesEntity]:
    """Return the entities of ramses_cc.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: A read-only view of the entities.
    :rtype: Mapping[str, RamsesEntity]
    """
    return MappingProxyType(coordinator.entities)


def get_options(coordinator: RamsesCoordinator) -> dict[str, Any]:
    """Return the options of the ramses_cc config entry.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: A copy of the persisted options.
    :rtype: dict[str, Any]
    """
    return deepcopy(dict(coordinator.entry.options))


def get_schema(coordinator: RamsesCoordinator) -> dict[str, Any]:
    """Return the system schema, including its ``_`` traits.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: A copy of the persisted schema.
    :rtype: dict[str, Any]
    """
    return deepcopy(dict(coordinator.entry.options.get(CONF_SCHEMA) or {}))


def get_active_hgi_id(coordinator: RamsesCoordinator) -> str | None:
    """Return the gateway that ramses_cc sends through.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: The device id of the gateway, if known.
    :rtype: str | None
    """
    return coordinator.active_hgi_id


def get_pool_status(
    coordinator: RamsesCoordinator,
) -> list[dict[str, object]]:
    """Return the status of each gateway of the gateway pool.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: One status per gateway; empty without a pool.
    :rtype: list[dict[str, object]]
    """
    return deepcopy(coordinator.get_pool_child_status())


def is_discovery_enabled(coordinator: RamsesCoordinator) -> bool:
    """Return whether the passive device scan is running.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: False when the scan is off or not started.
    :rtype: bool
    """
    return coordinator.discovery_manager is not None


def get_discovery_entries(
    coordinator: RamsesCoordinator, *, include_annotations: bool = False
) -> list[dict[str, Any]]:
    """Return the devices of the passive device scan.

    An annotation entry belongs to a child id (a zone, hot water or
    underfloor circuit id).  It is not a device: it only carries notes
    such as a name mismatch.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :param include_annotations: Also return the annotation entries.
    :type include_annotations: bool
    :returns: Copies of the scan data and metadata of each entry; empty
        when the scan is off.
    :rtype: list[dict[str, Any]]
    """
    if (manager := coordinator.discovery_manager) is None:
        return []
    entries = manager.get_devices()
    if include_annotations:
        entries += manager.get_annotation_entries()
    return [deepcopy(entry.to_dict()) for entry in entries]


def get_discovery_metadata(
    coordinator: RamsesCoordinator,
) -> dict[str, dict[str, Any]]:
    """Return the ramses_cc metadata of the passive device scan.

    Unlike :func:`get_discovery_entries` this has every id with stored
    metadata, including those that are not listed as a device.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: A copy of the metadata by id; empty when the scan is off.
    :rtype: dict[str, dict[str, Any]]
    """
    if (manager := coordinator.discovery_manager) is None:
        return {}
    return {
        device_id: deepcopy(meta.to_dict())
        for device_id, meta in manager.metadata.items()
    }


def is_client_ready(coordinator: RamsesCoordinator) -> bool:
    """Return whether the ramses_rf client has been created.

    Until then there are no packets and no runtime data.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: True once the client exists.
    :rtype: bool
    """
    return coordinator.client is not None


def add_msg_handler(
    coordinator: RamsesCoordinator,
    msg_handler: Callable[[PacketDTO], Awaitable[None]],
    *,
    msg_filter: Callable[[PacketDTO], bool] | None = None,
) -> Callable[[], None] | None:
    """Subscribe to the packets that ramses_rf processes.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :param msg_handler: Called for each packet.
    :type msg_handler: Callable[[PacketDTO], Awaitable[None]]
    :param msg_filter: Only packets for which this returns True.
    :type msg_filter: Callable[[PacketDTO], bool] | None
    :returns: A function that unsubscribes, or None when the client is
        not ready yet.
    :rtype: Callable[[], None] | None
    """
    if coordinator.client is None:
        return None
    return coordinator.client.add_msg_handler(
        msg_handler, msg_filter=msg_filter
    )


async def get_runtime_schema(
    coordinator: RamsesCoordinator,
) -> dict[str, Any]:
    """Return the schema that ramses_rf has built at runtime.

    Unlike :func:`get_schema` this is what was learned from the traffic,
    not what is configured.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: A copy of the schema; empty when the client is not ready.
    :rtype: dict[str, Any]
    """
    if coordinator.client is None:
        return {}
    return deepcopy(dict(await coordinator.client.schema()))


def get_main_tcs_id(coordinator: RamsesCoordinator) -> str | None:
    """Return the controller of the main heating system.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: The device id, or None without a heating system.
    :rtype: str | None
    """
    if coordinator.client is None or (tcs := coordinator.client.tcs) is None:
        return None
    return str(tcs.id)


def get_registry_devices(
    coordinator: RamsesCoordinator,
) -> Mapping[str, Device]:
    """Return every device that ramses_rf knows, by id.

    This can be more than :func:`get_devices`, which has the devices
    that ramses_cc has taken up.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: A read-only snapshot; empty when the client is not ready.
    :rtype: Mapping[str, Device]
    """
    if coordinator.client is None:
        return MappingProxyType({})
    return MappingProxyType(
        {
            str(device_id): device
            for device_id, device in (
                coordinator.client.device_registry.device_by_id.items()
            )
        }
    )


async def async_write_options(
    coordinator: RamsesCoordinator,
    options: Mapping[str, Any],
    *,
    reload: bool,
    context: Context | None,
) -> None:
    """Save the options of the ramses_cc config entry.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :param options: The full options, as from :func:`get_options`.
    :type options: Mapping[str, Any]
    :param reload: Reload ramses_cc to apply them.  Without a reload
        the running coordinator takes them over, which is not enough
        for changes of the transport or of the entities.
    :type reload: bool
    :param context: The context of the user, or None.
    :type context: Context | None
    :raises Unauthorized: When the user is not an administrator.
    :returns: None
    :rtype: None
    """
    await _async_verify(coordinator, context, "write_options")
    _write_options(coordinator, options, reload=reload)


async def async_write_schema(
    coordinator: RamsesCoordinator,
    schema: Mapping[str, Any],
    *,
    reload: bool,
    context: Context | None,
) -> dict[str, Any]:
    """Validate and save the system schema.

    This is a low-level full-schema primitive, not the schema editor as
    a service.  It does not reconcile ``device_comments``, scan state or
    discovery metadata with devices that were moved or removed.  A
    caller that changes the topology must keep that metadata consistent:
    topology sync can treat stale zone information in ``device_comments``
    as RF evidence and undo the write.  Higher-level device and zone
    mutation operations are planned separately.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :param schema: The full schema, as from :func:`get_schema`.
    :type schema: Mapping[str, Any]
    :param reload: Reload ramses_cc to apply it, see
        :func:`async_write_options`.
    :type reload: bool
    :param context: The context of the user, or None.
    :type context: Context | None
    :raises Unauthorized: When the user is not an administrator.
    :raises ServiceValidationError: When the schema is not valid.
    :returns: The schema as it was saved, with its keys ordered.
    :rtype: dict[str, Any]
    """
    await _async_verify(coordinator, context, "write_schema")
    new_schema = order_schema(deepcopy(dict(schema)))
    checked = {k: v for k, v in new_schema.items() if k != SZ_DEVICE_COMMENTS}
    try:
        SCH_GLOBAL_SCHEMAS(strip_traits_for_validation(checked))
    # Whatever goes wrong, the schema is not saved.
    except Exception as err:
        raise ServiceValidationError(
            f"The schema is not valid: {getattr(err, 'msg', err)}"
        ) from err
    options = get_options(coordinator)
    options[CONF_SCHEMA] = new_schema
    _write_options(coordinator, options, reload=reload)
    return deepcopy(new_schema)


async def async_save_client_state(coordinator: RamsesCoordinator) -> None:
    """Save the state of ramses_cc, such as the discovery metadata.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :returns: None
    :rtype: None
    """
    await coordinator.async_save_client_state()


async def async_send_packet(
    coordinator: RamsesCoordinator,
    *,
    device_id: str,
    verb: str,
    code: str,
    payload: str,
    from_id: str | None = None,
    context: Context | None,
) -> None:
    """Send a packet, as the ``send_packet`` action does.

    Unlike the action, this does not need the advanced feature that
    makes that action available.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :param device_id: The destination.
    :type device_id: str
    :param verb: ``I``, ``RQ``, ``RP`` or ``W``.
    :type verb: str
    :param code: The packet code, e.g. ``22F1``.
    :type code: str
    :param payload: The payload in hex.
    :type payload: str
    :param from_id: The source, by default the gateway.
    :type from_id: str | None
    :param context: The context of the user, or None.
    :type context: Context | None
    :raises Unauthorized: When the user is not an administrator.
    :raises ServiceValidationError: When the packet is not valid.
    :raises HomeAssistantError: When it cannot be sent.
    :returns: None
    :rtype: None
    """
    await _async_verify(coordinator, context, "send_packet")
    data = {
        "device_id": device_id,
        "verb": verb,
        "code": code,
        "payload": payload,
    }
    if from_id:
        data["from_id"] = from_id
    try:
        data = SCH_SEND_PACKET(data)
    except prob.Invalid as err:
        raise ServiceValidationError(f"Invalid packet: {err}") from err
    await coordinator.service_handler.async_send_packet(
        ServiceCall(
            coordinator.hass, DOMAIN, "send_packet", data, context=context
        )
    )


async def async_set_bypass_position(
    coordinator: RamsesCoordinator,
    device_id: str,
    mode: Literal["auto", "off", "on"],
    *,
    context: Context | None,
) -> None:
    """Set the bypass of a ventilation unit.

    The command comes from the bound remote of the unit.  When there is
    none, it comes from the gateway, unless the unit is known to accept
    writes only from a bound remote.  Units do not reply to the command.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :param device_id: The ventilation unit.
    :type device_id: str
    :param mode: The bypass mode: ``auto``, ``off`` or ``on``.
    :type mode: Literal["auto", "off", "on"]
    :param context: The context of the user, or None.
    :type context: Context | None
    :raises Unauthorized: When the user is not an administrator.
    :raises ServiceValidationError: When the mode or unit is not valid,
        or the unit cannot accept the command from the available source.
    :raises HomeAssistantError: When it cannot be sent.
    :returns: None
    :rtype: None
    """
    await _async_verify(coordinator, context, "set_bypass_position")
    if mode not in _BYPASS_MODES:
        raise ServiceValidationError(
            f"Invalid bypass mode: {mode!r}; use auto, off or on"
        )
    if (client := coordinator.client) is None:
        raise HomeAssistantError("RAMSES RF client is not initialized")
    device = client.device_registry.device_by_id.get(DeviceIdT(device_id))
    if device is None:
        raise ServiceValidationError(f"Unknown device: {device_id}")

    get_bound_rem = getattr(device, "get_bound_rem", None)
    src_id = get_bound_rem() if callable(get_bound_rem) else None
    if not src_id:
        get_strategy = getattr(device, "get_strategy", None)
        strategy = get_strategy() if callable(get_strategy) else None
        if getattr(strategy, "requires_bound_remote", False) is True:
            raise ServiceValidationError(
                f"{device_id} only accepts bypass commands from a bound "
                "remote, but none is bound"
            )
        src_id = getattr(getattr(device, "hgi", None), "id", None)
    if not src_id:
        raise ServiceValidationError(
            f"{device_id} cannot receive bypass commands: no bound "
            "remote or gateway source"
        )

    intent = Intent(
        src=Address(DeviceIdT(src_id)),
        dst=Address(DeviceIdT(device_id)),
        action=Action.SET_BYPASS_POSITION,
        data={"bypass_mode": mode},
    )
    try:
        await client.dispatcher.send(
            intent, priority=Priority.HIGH, wait_for_reply=False
        )
    except (CommandInvalid, ValueError) as err:
        raise ServiceValidationError(
            f"Cannot set the bypass of {device_id}: {err}"
        ) from err
    except (
        ProtocolSendFailed,
        ProtocolTimeoutError,
        TimeoutError,
        TransportError,
    ) as err:
        raise HomeAssistantError(f"Failed to set the bypass: {err}") from err


async def async_dismiss_weak_signal(
    coordinator: RamsesCoordinator,
    device_id: str,
    *,
    suppress: bool,
    context: Context | None,
) -> bool:
    """Dismiss the weak signal warning of a device, or suppress it.

    Suppressing is stored in the schema entry of the device.  A device
    without one can only be dismissed, until its signal recovers and
    degrades again.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :param device_id: The device.
    :type device_id: str
    :param suppress: Also suppress future warnings.
    :type suppress: bool
    :param context: The context of the user, or None.
    :type context: Context | None
    :raises Unauthorized: When the user is not an administrator.
    :raises ServiceValidationError: When the scan does not know it.
    :returns: True when future warnings are suppressed.
    :rtype: bool
    """
    await _async_verify(coordinator, context, "dismiss_weak_signal")
    _, meta = _scan_metadata(coordinator, device_id)
    meta.weak_signal = None
    options = get_options(coordinator)
    entry = (options.get(CONF_SCHEMA) or {}).get(device_id)
    suppressed = False
    if suppress and isinstance(entry, dict):
        entry["_suppress_weak_signal"] = True
        _write_options(coordinator, options, reload=False)
        suppressed = True
    else:
        meta.weak_signal_dismissed = True
    await coordinator.async_save_client_state()
    return suppressed


async def async_keep_device(
    coordinator: RamsesCoordinator,
    device_id: str,
    *,
    context: Context | None,
) -> None:
    """Keep a silent device: it is not reported again for some days.

    :param coordinator: The ramses_cc coordinator.
    :type coordinator: RamsesCoordinator
    :param device_id: The device.
    :type device_id: str
    :param context: The context of the user, or None.
    :type context: Context | None
    :raises Unauthorized: When the user is not an administrator.
    :raises ServiceValidationError: When the scan or the schema does not
        have the device.
    :returns: None
    :rtype: None
    """
    await _async_verify(coordinator, context, "keep_device")
    manager, meta = _scan_metadata(coordinator, device_id)
    options = get_options(coordinator)
    entry = (options.get(CONF_SCHEMA) or {}).get(device_id)
    if not isinstance(entry, dict):
        raise ServiceValidationError(f"Not in the schema: {device_id}")
    meta.orphaned = None
    if meta.status == DiscoveryStatus.LOST:
        meta.set_status(DiscoveryStatus.ACCEPTED)
    entry["_suppress_not_seen"] = manager.days_to_keep(device_id)
    _write_options(coordinator, options, reload=False)
    await coordinator.async_save_client_state()


async def _async_verify(
    coordinator: RamsesCoordinator, context: Context | None, action: str
) -> None:
    """Apply the admin check of the services to an action of a user."""
    if context is not None:
        await async_verify_admin(coordinator.hass, context, action)


def _write_options(
    coordinator: RamsesCoordinator,
    options: Mapping[str, Any],
    *,
    reload: bool,
) -> None:
    """Persist the options, with or without a reload."""
    new_options = deepcopy(dict(options))
    if reload:
        coordinator.hass.config_entries.async_update_entry(
            coordinator.entry, options=new_options
        )
        return
    coordinator.options = deepcopy(new_options)
    coordinator.persist_options_no_reload(new_options)


def _scan_metadata(
    coordinator: RamsesCoordinator, device_id: str
) -> tuple[DiscoveryManager, DeviceMetadata]:
    """Return the scan and its metadata of a device, or raise."""
    manager = coordinator.discovery_manager
    meta = manager.metadata.get(device_id) if manager else None
    if manager is None or meta is None:
        raise ServiceValidationError(
            f"Not known by the device scan: {device_id}"
        )
    return manager, meta
