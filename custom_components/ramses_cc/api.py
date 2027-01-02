"""Public read API of ramses_cc for other integrations.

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

Changes are told about by an event entity, see
:func:`get_change_event_entity_id`.  Writing is not part of this API
yet, see ramses-rf/ramses_cc issue 1519.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import CHANGE_EVENT_UNIQUE_ID, CONF_SCHEMA, DOMAIN
from .schemas import order_schema, strip_traits_for_validation

if TYPE_CHECKING:
    from ramses_rf.devices import Device
    from ramses_rf.systems import DhwZone, System, Zone
    from ramses_tx.dtos import PacketDTO

    from .coordinator import RamsesCoordinator
    from .entity import RamsesEntity

__all__ = [
    "API_VERSION",
    "add_msg_handler",
    "get_active_hgi_id",
    "get_change_event_entity_id",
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


def get_change_event_entity_id(hass: HomeAssistant) -> str | None:
    """Return the id of the event entity that tells about changes.

    Each of its ``changed`` events has ``categories``: one or more of
    ``schema``, ``options``, ``discovery`` and ``gateway``.  Read again
    through this module for what is new.  A reload of the config entry is
    not an event.

    :param hass: The Home Assistant instance.
    :type hass: HomeAssistant
    :returns: The entity id, also while the entry is not loaded; None
        before the entity was first added.
    :rtype: str | None
    """
    return er.async_get(hass).async_get_entity_id(
        Platform.EVENT, DOMAIN, CHANGE_EVENT_UNIQUE_ID
    )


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
