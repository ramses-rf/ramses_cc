"""Coordinator for RAMSES integration."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import logging
import re
from collections import deque
from collections.abc import (
    Awaitable,
    Callable,
    Coroutine,
    Mapping,
    Sequence,
)
from contextlib import suppress
from copy import deepcopy
from datetime import datetime as dt, timedelta as td
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Final, TypeVar, cast

import probatio as prob
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.helpers.event import (
    async_call_later,
    async_track_time_interval,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from serialx import SerialException

from ramses_rf.config import strip_and_map_traits as _strip_and_map_traits
from ramses_rf.const import (
    DEV_TYPE_MAP,
    SZ_ACTUATORS,
    SZ_NAME,
    SZ_SENSOR,
    SZ_ZONE_INDEX,
    SZ_ZONES,
    DevType,
)
from ramses_rf.devices import (
    CLASS_BY_SLUG,
    Controller,
    Device,
    DeviceHvac,
    HvacRemoteBase,
    HvacVentilator,
    UfhCircuit,
    UfhController,
)
from ramses_rf.entity import Entity as RamsesRFEntity
from ramses_rf.gateway import Gateway, GatewayConfig
from ramses_rf.parsers.decoder import decode_packet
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
from ramses_rf.systems import DhwZone, Evohome, System, Zone
from ramses_rf.topology import Child
from ramses_tx.address import is_hgi_id
from ramses_tx.config import EngineConfig
from ramses_tx.const import HGI_ID_PATTERN, SZ_ACTIVE_HGI, Code
from ramses_tx.dtos import CommandDTO, PacketDTO
from ramses_tx.exceptions import TransportError as _TransportError
from ramses_tx.schemas import extract_serial_port
from ramses_tx.transport.helpers import redact_url
from ramses_tx.typing import DeviceIdT, PortConfigT, SerPortNameT

from .const import (
    CONF_ADDITIONAL_PORTS,
    CONF_ADVANCED_FEATURES,
    CONF_AUTO_NOTIFY,
    CONF_COMMANDS,
    CONF_GATEWAY_OFFLINE_NOTIFY,
    CONF_GATEWAY_TIMEOUT,
    CONF_LOST_THRESHOLD,
    CONF_MQTT_HGI_ID,
    CONF_MQTT_TOPIC,
    CONF_MQTT_USE_HA,
    CONF_PASSIVE_SCAN,
    CONF_RAMSES_RF,
    CONF_SCAN_INTERVAL,
    CONF_SCHEMA,
    CONF_SSOT_MIGRATED,
    CONF_WAIT_ONLINE_TIMEOUT,
    DEFAULT_HGI_ID,
    DEFAULT_MQTT_TOPIC,
    DEFAULT_PACKET_LOG_DIR,
    DEFAULT_PACKET_LOG_PREFIX,
    DEFAULT_PACKET_LOG_RETENTION_DAYS,
    DEFAULT_WAIT_ONLINE_TIMEOUT,
    DOMAIN,
    DOMAIN_ZHA,
    SIGNAL_NEW_DEVICES,
    SIGNAL_UPDATE,
    STORAGE_KEY,
    STORAGE_VERSION,
    SZ_CLIENT_STATE,
    SZ_DEVICE_COMMENTS,
    SZ_ENFORCE_KNOWN_LIST,
    SZ_OWNER,
    SZ_PACKET_LOG,
    SZ_PACKET_LOG_PATH,
    SZ_PACKET_LOG_PREFIX,
    SZ_PACKET_LOG_RETENTION_DAYS,
    SZ_PACKETS,
    SZ_PORT_NAME,
    SZ_SCHEMA,
    SZ_SERIAL_PORT,
    SZ_TR_BOUND,
    SZ_TR_CLASS,
    SZ_TR_COMMANDS,
    SZ_TR_DISABLED,
    SZ_TR_FAKED,
    SZ_TR_NAME,
    SZ_TR_OWNER,
    SZ_TR_SKIPPED,
    build_hgi_comment,
    ensure_hgi_comment_warning,
)
from .discovery import DiscoveryManager, DiscoveryStatus
from .fan_handler import RamsesFanHandler
from .helpers import (
    add_to_include_lists,
    clear_async_attr_cache,
    device_entries_for_config_entry,
    device_parent_fan,
    device_slug,
    engine_transport,
    gateway_engine,
)
from .mqtt_bridge import RamsesMqttBridge
from .mqtt_pool_bridge import RamsesMqttPoolBridge
from .notifications import (
    async_dismiss as async_dismiss_notification,
    async_notify as async_create_notification,
)
from .schemas import (
    _SCHEMA_EXTENSION_KEYS,
    device_in_schema,
    drop_invalid_composite_keys,
    eligible_devices,
    merge_schemas,
    remove_device_from_schema,
    removed_child_ids,
    strip_and_orchestrate,
    sync_learned_topology,
)
from .services import RamsesServiceHandler
from .store import RamsesStore

if TYPE_CHECKING:
    from homeassistant.helpers.device_registry import ChildDeviceInfo

    from ramses_rf.discovery_scan import DiscoveredDevice

    from .entity import RamsesEntity
    from .number import RamsesNumberParam

_LOGGER = logging.getLogger(__name__)


def _device_info_kwargs(info: Any) -> dict[str, Any]:
    """Return a device info as a plain dict for unpacking.

    HA 2026.12 turned DeviceInfo/ChildDeviceInfo into dataclasses and
    deprecated unpacking them; use their ``as_dict()`` where available
    and fall back to a plain dict copy on older versions.
    """
    if hasattr(info, "as_dict"):
        return info.as_dict()
    return dict(info)


# Step 5: this polling loop is now a safety net for the event-driven
# schema_updated callback (see _on_rf_schema_updated).  It still covers
# periodic packet-state persistence (a separate concern from topology
# sync) and any topology change that doesn't go through
# DeviceRegistry.handle_topology_event.
# Increased from 5m to 30m (issue ramses-rf/ramses_rf#1027): topology
# changes are already saved near-real-time via the debounced
# _on_rf_schema_updated callback, and a final save happens on shutdown
# via _async_save_on_unload (triggered by async_unload_entry).  The
# interval is now just a safety net for packet-state persistence,
# cutting flash writes by ~83% on HA OS (RPi / HA Yellow eMMC).
SAVE_STATE_INTERVAL: Final[td] = td(minutes=30)
# Step 5: trailing-debounce window for the ramses_rf schema_updated
# callback.  Coalesces bursts of topology events into a single save.
# 2 seconds is long enough to absorb a multi-zone 000C sequence or a
# discovery scan processing several 1FC9 packets, short enough that a
# user-initiated binding is reflected in the config entry near-real-time.
_SCHEMA_UPDATED_DEBOUNCE: Final[td] = td(seconds=2)
# Trailing-debounce window for the DiscoveryScan new-device callback.
# Coalesces a burst of first-seen devices (e.g. cached packets replayed
# at startup) into a single discovery checkpoint.
_NEW_DEVICE_DEBOUNCE: Final[td] = td(seconds=2)
_DEVICE_ID_RE: Final[re.Pattern[str]] = re.compile(
    r"^[0-9A-F]{2}:[0-9A-F]{6}$", re.I
)
# _TCS_ORPHAN_PREFIXES is imported from .schemas (single definition
# shared with strip_traits_for_validation).
_EXTRACT_DEVICE_ID_RE: Final[re.Pattern[str]] = re.compile(
    r"[0-9A-F]{2}:[0-9A-F]{6}", re.I
)
# A Zigbee pool child can only connect while ZHA is running.  When ZHA
# is unavailable at setup (e.g. its coordinator is offline) the child
# stays dead for the pool's lifetime — poll for the gateway and reload
# the entry once it appears.  Attempts are capped to avoid a reload
# loop when ZHA is up but the device still cannot be reached.  The
# counter survives reloads (the coordinator is recreated each time).
_ZIGBEE_REJOIN_POLL: Final[float] = 15.0
_ZIGBEE_REJOIN_MAX_ATTEMPTS: Final[int] = 3
_zigbee_rejoin_attempts: dict[str, int] = {}

# Connection watchdog (issue ramses-rf/ramses_cc#1433): the protocol
# connection state is polled so that unexpected transport loss is
# reported truthfully — an intentional shutdown/reload must never log
# "Connection lost".  A loss that recovers within the grace period is a
# "hiccup": silent at drop time, logged (and counted) on recovery.  A
# repeating hiccup pattern usually indicates flaky hardware (USB cable,
# power, broker), so a persistent notification is created once the
# rolling 24 h count reaches the threshold.
_CONN_WATCH_INTERVAL: Final[float] = 5.0
_CONN_LOSS_GRACE: Final[float] = 120.0
_CONN_HICCUP_WINDOW: Final[float] = 86400.0
_CONN_HICCUP_THRESHOLD: Final[int] = 5


@lru_cache(maxsize=128)
def _normalize_class_slug(value: str) -> str:
    """Normalize a class value to a short DevType slug.

    Handles three input forms:
    1. Already a DevType slug (e.g. 'FAN', 'REM') — returned as-is.
    2. Lowercase DevType slug (e.g. 'fan', 'rem') — uppercased.
    3. Entity slug (e.g. 'ventilator', 'switch', 'co2_sensor') —
       mapped to the corresponding DevType slug via DEV_TYPE_MAP.

    Unknown values are returned as-is (ramses_rf will fall back to the
    default class, and _validate_schema_for_ramserf will log a warning).
    """
    if not value or not isinstance(value, str):
        return value
    # Already a valid DevType slug?
    if value in CLASS_BY_SLUG:
        return value
    # Try uppercase (fan -> FAN)
    if value.upper() in CLASS_BY_SLUG:
        return value.upper()
    # Try entity slug -> DevType slug (ventilator -> FAN)
    try:
        slug = str(DEV_TYPE_MAP.slug(value))
        if slug in CLASS_BY_SLUG:
            return slug
    except KeyError:
        pass
    return value  # unknown — keep as-is


def _zone_ids_for_packet(dto: PacketDTO, gateway: Gateway | None) -> list[str]:
    """Return the virtual zone ids a packet is routed to by ramses_rf.

    A zone's id (``<tcs_id>_<zone_index>``) never appears as a packet
    address, so the addr1/addr2 signals alone can never reach zone
    entities — they only refreshed on the coordinator heartbeat
    (ramses-rf/ramses_cc#1381).  Mirror ramses_rf's logical routing:
    when a packet carries a zone index and the controller is its source
    or destination, the addressed zone(s) should be signalled too.

    :param dto: The received packet DTO.
    :type dto: PacketDTO
    :param gateway: The ramses_rf gateway used to resolve the TCS.
    :type gateway: Gateway | None
    :return: Zone ids (e.g. ``01:050858_03``) to signal.
    :rtype: list[str]
    """
    if gateway is None:
        return []

    # The controller may sit in any address field (e.g. addr3 when a TRV
    # reports to it as `I --- 04:x --:------ 01:x`).
    systems = getattr(gateway.device_registry, "system_by_id", {})
    tcs = (
        systems.get(dto.addr1)
        or systems.get(dto.addr2)
        or systems.get(dto.addr3)
    )
    if tcs is None:
        return []

    try:
        payloads = decode_packet(dto)
    except Exception as err:  # an undecodable packet targets no zone
        _LOGGER.debug("Zone dispatch skipped for %s: %s", dto.code, err)
        return []

    if not isinstance(payloads, list):
        payloads = [payloads]

    zone_ids: list[str] = []
    for payload in payloads:
        index = (
            payload.get(SZ_ZONE_INDEX)
            if isinstance(payload, dict)
            else getattr(payload, SZ_ZONE_INDEX, None)
        )
        if index is None:
            continue
        index_str = f"{index:02X}" if isinstance(index, int) else str(index)
        zone = tcs.zone_by_index.get(index_str)
        if zone is not None and zone.id not in zone_ids:
            zone_ids.append(zone.id)
    return zone_ids


# Generic Type for Entity Discovery to satisfy Pylance covariance
_T_Entity = TypeVar("_T_Entity", bound=RamsesRFEntity)


class _MqttHgiDiscoveryCallback:
    """Receive HGI discovery notifications from the MQTT pool bridge.

    Implements the ``MqttDiscoveryCallback`` protocol from
    ``ramses_tx.transport.callbacks``.

    - ``on_unknown_hgi``: an *unknown* HGI observed on the wildcard
      topic is flagged for review by the discovery manager, and joins
      the running pool: receive-only until the user accepts it.
    - ``on_mqtt_capable``: a *configured* HGI observed online via LWT
      has its ``_comment`` updated to include ``mqtt`` in its
      supported transports (e.g. ``"Supports: usb, mqtt"``).  The HGI
      is already a pool member — no discovery candidate is created.
    """

    def __init__(self, coordinator: RamsesCoordinator) -> None:
        self._coordinator = coordinator

    def on_unknown_hgi(
        self,
        hgi_id: DeviceIdT,
        *,
        topic: str | None = None,
    ) -> None:
        """Report an unknown HGI observed on the wildcard topic.

        Inserts the HGI into the schema as a discovery candidate
        (``_class: HGI``, no ``_owner``) so the discovery manager's
        periodic checkpoint can prompt the user to accept or reject
        it.  Its packets are received from now on; it cannot send
        until the user accepts it (sets ``_owner``).
        """
        hgi_str = str(hgi_id)
        if hgi_str == DEFAULT_HGI_ID:
            # The sentinel (18:000730) is an internal placeholder for
            # the local gateway's source address — it is not a real
            # HGI and must never become a pool candidate.
            _LOGGER.debug(
                "MqttPoolBridge: ignoring sentinel HGI %s on topic %s",
                hgi_str,
                topic,
            )
            return
        # Insert into schema as a discovery candidate (no _owner).
        # This makes sync_with_schema → check_for_new_devices flag
        # it for review on the next checkpoint cycle.
        raw_schema = self._coordinator.entry.options.get(CONF_SCHEMA, {})
        if not isinstance(raw_schema, dict):
            return
        schema = deepcopy(raw_schema)
        # The primary HGI is the active local gateway — it can never
        # be "declined", so it is auto-owned instead of offered as a
        # discovery candidate (issue 1020/R102).
        is_primary = hgi_str == self._coordinator.get_primary_hgi_id()
        # Only add if not already present (don't overwrite existing
        # entries — the user may have already rejected it).
        if hgi_str not in schema:
            _LOGGER.info(
                "MqttPoolBridge: unknown HGI %s observed on topic %s "
                "(adding as discovery candidate)",
                hgi_str,
                topic,
            )
            schema[hgi_str] = {
                "_class": DevType.HGI,
                "_comment": build_hgi_comment(["mqtt"]),
            }
            if is_primary:
                schema[hgi_str][SZ_TR_OWNER] = schema.get(SZ_OWNER) or "me"
            # No _owner — this is a discovery candidate.
            new_options = dict(self._coordinator.entry.options)
            new_options[CONF_SCHEMA] = schema
            self._coordinator.options = new_options
            self._coordinator.persist_options_no_reload(new_options)
            _LOGGER.info(
                "MqttPoolBridge: added HGI %s to schema as "
                "discovery candidate (no _owner)",
                hgi_str,
            )
            self._add_to_running_pool(hgi_str, accepted=is_primary)
        elif (
            is_primary
            and isinstance(schema[hgi_str], dict)
            and SZ_TR_OWNER not in schema[hgi_str]
            and not schema[hgi_str].get("_removed_from_pool")
        ):
            # Primary stored as an ownerless candidate by an earlier
            # run — backfill _owner now that it is seen online.
            schema[hgi_str][SZ_TR_OWNER] = schema.get(SZ_OWNER) or "me"
            _comment = str(schema[hgi_str].get("_comment", "")).lower()
            if "mqtt" not in _comment:
                schema[hgi_str]["_comment"] = build_hgi_comment(
                    ["usb", "mqtt"] if "usb" in _comment else ["mqtt"]
                )
            new_options = dict(self._coordinator.entry.options)
            new_options[CONF_SCHEMA] = schema
            self._coordinator.options = new_options
            self._coordinator.persist_options_no_reload(new_options)
            _LOGGER.info(
                "MqttPoolBridge: primary HGI %s auto-owned "
                "(was stored as ownerless candidate)",
                hgi_str,
            )
        else:
            # HGI already in schema — update _comment to include
            # "mqtt" if not already present (the HGI may have been
            # added by the serial probe with only "usb" in _comment).
            self._mark_hgi_mqtt_capable(hgi_str)

    def _add_to_running_pool(self, hgi_id: str, *, accepted: bool) -> None:
        """Receive from a newly found HGI without waiting for a reload.

        A reload makes every HGI of the schema a pool member.  Without
        this, the packets of one found since then are dropped, so a
        first setup sees no devices until something reloads the entry.

        :param hgi_id: The HGI, already added to the schema.
        :param accepted: Whether it may also send.
        """
        bridge = self._coordinator.mqtt_bridge
        client = self._coordinator.client
        if (
            not isinstance(bridge, RamsesMqttPoolBridge)
            or client is None
            or hgi_id not in self._coordinator.extract_pool_hgis_from_schema()
        ):
            return
        # ramses_rf derives its filters from the schema only when the
        # client is created: allow the HGI before its packets come in.
        add_to_include_lists(client, hgi_id)
        client.config.known_list.setdefault(hgi_id, {"class": DevType.HGI})
        bridge.add_hgi(hgi_id, accepted=accepted)

    def on_mqtt_capable(
        self,
        hgi_id: DeviceIdT,
        *,
        topic: str | None = None,
    ) -> None:
        """Report that a configured HGI is online via MQTT LWT.

        Updates the HGI's ``_comment`` to include ``mqtt`` in its
        supported transports.  Unlike :meth:`on_unknown_hgi`, this
        does **not** add the HGI to the schema as a discovery
        candidate — the HGI is already a pool member.
        """
        hgi_str = str(hgi_id)
        _LOGGER.debug(
            "MqttPoolBridge: configured HGI %s online via MQTT "
            "(topic %s) — marking as MQTT-capable",
            hgi_str,
            topic,
        )
        self._mark_hgi_mqtt_capable(hgi_str)

    def _mark_hgi_mqtt_capable(self, hgi_id: str) -> None:
        """Update an existing HGI's _comment to include 'mqtt'.

        Called when an LWT is seen for an HGI that's already in the
        schema (e.g. added by the serial probe with _comment
        'Supports: usb').  Updates _comment to 'Supports: usb, mqtt'
        or 'Supports: mqtt' depending on the existing value.
        """
        raw_schema = self._coordinator.entry.options.get(CONF_SCHEMA, {})
        if not isinstance(raw_schema, dict):
            return
        entry = raw_schema.get(hgi_id)
        if not isinstance(entry, dict):
            return
        existing = str(entry.get("_comment", "")).lower()
        if "mqtt" in existing:
            return  # Already marked as MQTT-capable.
        schema = deepcopy(raw_schema)
        schema_entry = schema[hgi_id]
        if "usb" in existing:
            schema_entry["_comment"] = build_hgi_comment(["usb", "mqtt"])
        else:
            schema_entry["_comment"] = build_hgi_comment(["mqtt"])
        new_options = dict(self._coordinator.entry.options)
        new_options[CONF_SCHEMA] = schema
        self._coordinator.options = new_options
        self._coordinator.persist_options_no_reload(new_options)
        _LOGGER.info(
            "MqttPoolBridge: updated HGI %s _comment to '%s' "
            "(MQTT capability detected via LWT)",
            hgi_id,
            schema_entry["_comment"],
        )


class RamsesCoordinator(DataUpdateCoordinator):
    """Central coordinator for the RAMSES integration."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the RAMSES coordinator and its data structures."""
        self.hass = hass
        self.entry = entry
        self.options = deepcopy(dict(entry.options))
        self.store = RamsesStore(hass)

        # Initialize handlers
        self.fan_handler = RamsesFanHandler(self)
        self.service_handler = RamsesServiceHandler(self)
        self.mqtt_bridge: RamsesMqttBridge | RamsesMqttPoolBridge | None = None
        self._excluded_serial_hgi_ids: set[str] = set()
        self._is_serial_active: bool = False
        self.discovery_manager: DiscoveryManager | None = None
        self._cached_discovery_state: dict[str, Any] | None = None
        self.suppress_reload: int = 0  # count of pending suppressed updates
        self.skip_topology_sync: bool = False
        self._skip_discovery_save: bool = False
        self._discovery_filter_ids: set[str] | None = None
        self._skip_discovery_restore: bool = False
        # Step 5: trailing-debounce task for the ramses_rf schema_updated
        # callback.  Coalesces bursts of topology events (e.g. a discovery
        # scan processing many 1FC9 packets) into a single save cycle.
        # Cancelled on unload and rescheduled on each new event.
        self._schema_updated_debounce_task: asyncio.Task[None] | None = None
        # Trailing-debounce task for the DiscoveryScan new-device
        # callback (real-time discovery notification, issue 1257/2.1).
        self._new_device_debounce_task: asyncio.Task[None] | None = None
        # Device IDs explicitly removed by the user via remove_device.
        # sync_learned_topology must NOT re-add these (ramses_rf has no
        # remove_device API, so the learned schema still references them).
        # Cleared on restart (the cached schema won't have them either,
        # because merge_schemas filters in SSOT mode).
        self.removed_devices: set[str] = set()

        # Redact port details for safe exchange of logs
        print_options = deepcopy(dict(self.options))  # need an extra copy
        ser_port = print_options.get(SZ_SERIAL_PORT, None)
        if isinstance(ser_port, dict):
            _port_name = ser_port.get(SZ_PORT_NAME, "")
            if isinstance(_port_name, str):
                print_options[SZ_SERIAL_PORT][SZ_PORT_NAME] = redact_url(
                    _port_name
                )
        elif isinstance(ser_port, str):
            print_options[SZ_SERIAL_PORT] = redact_url(ser_port)
        # Redact any mqtt:// URLs in additional_ports
        _additional = print_options.get(CONF_ADDITIONAL_PORTS, [])
        if isinstance(_additional, list):
            print_options[CONF_ADDITIONAL_PORTS] = [
                redact_url(p)
                if isinstance(p, str) and p.startswith("mqtt://")
                else p
                for p in _additional
            ]
        _LOGGER.debug("Config = %s", print_options)

        self.client: Gateway | None = None
        self._port_name: str | None = None
        self._is_connected: bool | None = None
        # Connection watchdog (issue ramses-rf/ramses_cc#1433):
        # _shutdown_intentional suppresses the false "Connection lost"
        # warning during unload/reload; _conn_loss_since/_conn_loss_warned
        # track an ongoing unexpected interruption; _conn_hiccups holds
        # the monotonic timestamps of brief interruptions (recovered
        # within the grace period) for the rolling 24 h count.
        self._conn_watch_task: asyncio.Task[None] | None = None
        self._shutdown_intentional: bool = False
        self._conn_loss_since: float | None = None
        self._conn_loss_warned: bool = False
        self._conn_hiccups: deque[float] = deque()
        self._conn_hiccup_notified: bool = False
        self.remotes: dict[str, dict[str, Any]] = {}
        # Track device IDs that have _commands in the schema at load time.
        # Used by _sync_remotes_to_schema to prevent resurrecting
        # user-deleted _commands from .storage[remotes].
        self._devices_with_commands: set[str] = set()

        self._platform_setup_tasks: dict[str, asyncio.Task[Any]] = {}
        self.entities: dict[str, RamsesEntity] = {}  # domain entities
        self.device_info_cache: dict[str, DeviceInfo | ChildDeviceInfo] = {}
        self._device_models: dict[str, str | None] = {}
        self._disabled_device_ids: set[str] = (
            set()
        )  # _disabled devices (no entities)

        # Discovered client objects...
        self.devices: list[Device] = []
        self._systems: list[System] = []
        self.zones: list[Zone] = []
        self._dhws: list[DhwZone] = []
        self._circuits: list[UfhCircuit] = []
        self.parameter_entities_pending: set[str] = set()
        self.parameter_entities_loaded: set[str] = set()
        self.parameter_entities_created: dict[str, RamsesNumberParam] = {}

        # Gateway health: _gateway_offline_notified prevents re-creating
        # the persistent notification on every heartbeat.  The actual
        # check uses ramses_rf's Gateway.is_active (SSOT).
        # _health_check_count skips the first few checks to avoid a
        # false "offline" notification during startup (is_active returns
        # False before any packets have arrived).
        self._gateway_offline_notified: bool = False
        self._health_check_count: int = 0
        # Schema orphans: _schema_orphans_notified prevents re-creating
        # the persistent notification on every discovery cycle.
        self._schema_orphans_notified: bool = False
        self._scan: Any = None

        # Initialize platforms dictionary to store platform references
        self.platforms: dict[str, Any] = {}

        # used in async_learn_command sessions
        self.learn_device_id: str | None = None
        self._learn_lock = asyncio.Lock()

        # Load scan interval from options, default to 60s if missing
        scan_interval = entry.options.get(CONF_SCAN_INTERVAL, 60)
        _LOGGER.debug(
            "Coordinator initialized with scan_interval: %s seconds",
            scan_interval,
        )

        # Initialize the DataUpdateCoordinator
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=td(seconds=scan_interval),
        )

    def persist_options_no_reload(self, options: Mapping[str, Any]) -> None:
        """Persist options without triggering a config-entry reload.

        ``async_update_entry`` schedules the update listener as a task
        and returns True only when the options actually changed.  Counting
        the real updates — instead of stamping a 5-second timestamp —
        keeps suppression in step with the queued listener task, so a
        late-running listener or an early flag reset can no longer cause
        a spurious reload (issue 1279).

        The credit is taken *before* the call: HA creates listener tasks
        with ``eager_start=True``, so the listener body runs synchronously
        inside ``async_update_entry`` and must already see the pending
        credit.  When the options did not change (returns False, no
        listener queued) the credit is rolled back.

        :param options: The full options mapping to persist.
        """
        self.suppress_reload += 1
        if not self.hass.config_entries.async_update_entry(
            self.entry, options=options
        ):
            self.suppress_reload -= 1

    @property
    def active_hgi_id(self) -> str | None:
        """Return the active HGI gateway device ID if available.

        :return: Active HGI device ID string or None.
        :rtype: str | None
        """
        if not self.client:
            return None
        gwy: Gateway = self.client
        engine = gateway_engine(gwy)
        transport = engine_transport(gwy)
        active_hgi_id: str | None = None
        if transport is not None:
            with suppress(AttributeError, KeyError, TypeError):
                active_hgi_id = transport.get_extra_info(SZ_ACTIVE_HGI)
        if not active_hgi_id:
            active_hgi_id = getattr(
                engine, "hgi_id", getattr(engine, "_hgi_id", None)
            )
        if not active_hgi_id and gwy.hgi:
            active_hgi_id = gwy.hgi.id
        return active_hgi_id

    @property
    def serial_port_hgi_map(self) -> dict[str, str]:
        """Return a mapping of serial port names to discovered HGI IDs.

        Built at runtime from the pool's serial (non-callback) children.
        Each serial child knows its port_name and, after identity
        discovery (``!I`` or ``_PUZZ``), its hgi_id.  This lets the
        config_flow show which HGI is physically on which port —
        information that's only available after the transport
        connects and probes the device (issue 1185).

        :return: Dict mapping port names (e.g. ``/dev/ttyACM0``) to
            HGI IDs (e.g. ``18:149488``).  Empty if no serial children
            or no HGI IDs discovered yet.
        :rtype: dict[str, str]
        """
        result: dict[str, str] = {}
        if not self.client:
            return result
        try:
            gwy: Gateway = self.client
            tpt = engine_transport(gwy)
            children = getattr(tpt, "children", getattr(tpt, "_children", ()))
            for child in children:
                child_hgi = getattr(child, "hgi_id", None)
                is_callback = getattr(child, "callback_driven", False)
                is_connected = getattr(child, "is_connected", False)
                port_name = getattr(child, "port_name", None)
                if (
                    child_hgi
                    and not is_callback
                    and is_connected
                    and isinstance(child_hgi, str)
                    and isinstance(port_name, str)
                    and port_name.startswith("/dev/")
                ):
                    result[port_name] = child_hgi
        except Exception:  # noqa: BLE001
            pass
        return result

    @property
    def is_pool_enabled(self) -> bool:
        """Return True if the coordinator is configured for multi-HGI pooling.

        Checks for additional serial ports, MQTT additional ports, or
        MQTT HGI IDs in the options (issue 1119).
        """
        additional_ports: list[str] = self.options.get(
            CONF_ADDITIONAL_PORTS, []
        )
        if additional_ports:
            return True
        # MQTT primary or MQTT HGI ID configured.
        if self.options.get(CONF_MQTT_HGI_ID) or self.options.get(
            CONF_MQTT_USE_HA
        ):
            return True
        # Check schema for multiple accepted HGIs.
        schema = self.options.get(CONF_SCHEMA, {})
        if not isinstance(schema, dict):
            return False
        root_owner = schema.get(SZ_OWNER, "me")
        accepted_hgis = [
            k
            for k, v in schema.items()
            if isinstance(v, dict)
            and is_hgi_id(k)
            and v.get(SZ_TR_OWNER) == root_owner
            and v.get("_class") == DevType.HGI
            and not v.get("_removed_from_pool")
        ]
        if len(accepted_hgis) > 1:
            return True
        # Schema-driven pool (issue 1185): ownerless HGIs are also pool
        # children (receive-only discovery candidates), so the pooled
        # transport exists whenever the schema holds pool-eligible HGIs
        # and MQTT is in play — even with fewer than two accepted
        # members.  Without this the pool status entities are never
        # created for a schema-only pool.
        serial_port = self.options.get(SZ_SERIAL_PORT, {})
        port_name = (
            serial_port.get(SZ_PORT_NAME, "")
            if isinstance(serial_port, dict)
            else str(serial_port)
        )
        schema_mqtt_preferred = any(
            isinstance(v, dict)
            and str(v.get("_preferred_type", "")).lower() == "mqtt"
            for k, v in schema.items()
            if is_hgi_id(k)
        )
        mqtt_in_play = (
            str(port_name).startswith("mqtt://")
            or str(port_name) == "mqtt_ha"
            or schema_mqtt_preferred
        )
        return bool(mqtt_in_play and self.extract_pool_hgis_from_schema())

    def get_pool_child_status(self) -> list[dict[str, object]]:
        """Return per-child pool status for monitoring (issue 1119).

        Used by the per-HGI binary sensors and the aggregate pool
        status sensor to report connectivity, availability, and
        send-readiness of each pool child.

        :return: List of per-child status dicts (see
            :meth:`PooledTransport.get_pool_child_status`).  Empty
            if no pool transport is active.
        """
        if not self.client:
            return []
        try:
            gwy: Gateway = self.client
            tpt = engine_transport(gwy)
            if tpt is not None and hasattr(tpt, "get_pool_child_status"):
                return tpt.get_pool_child_status()
        except Exception:  # noqa: BLE001
            pass
        return []

    def _get_saved_packets(
        self, client_state: dict[str, Any]
    ) -> dict[str, dict[str, Any] | str]:
        """Filter cached packets to remove expired or unwanted entries.

        Extracts device IDs dynamically to enforce the known list, ensuring
        compatibility with varying packet string formats and JSON DTOs.
        """
        msg_code_filter = ["313F"]
        # known_list is derived from schema, no longer stored in
        # config entry options.  Use the schema-derived known_list for
        # packet filtering.
        config_schema = self.options.get(CONF_SCHEMA, {})
        known_list = self.derive_known_list_from_schema(config_schema)
        enforce_known_list = True  # always-on

        # Ensure the primary HGI is in the known_list even if it's not
        # in the schema yet (e.g. clean schema, discovery candidate
        # pending review).  The primary HGI is the one configured in
        # serial_port — it must be in the known_list for packets to
        # work.  It's added without _owner (discovery candidate) so
        # it appears in "Review Discovered Devices".
        primary_hgi_for_known_list = self.get_primary_hgi_id()
        if (
            primary_hgi_for_known_list
            and primary_hgi_for_known_list not in known_list
        ):
            known_list[primary_hgi_for_known_list] = {"class": DevType.HGI}
            _LOGGER.info(
                "Added primary HGI %s to known_list (not in schema yet "
                "— discovery candidate pending review)",
                primary_hgi_for_known_list,
            )

        # For serial/USB, the HGI ID isn't known until the first packet
        # (returns None above).  Extract it from stored packets — the
        # last packet's addr1/src starting with 18: is the real HGI ID.
        # This prevents ramses_rf from using the 18:000730 sentinel
        # when the real HGI is 18:130236 (issue: sentinel shows up
        # instead of real HGI after clean schema).
        if not primary_hgi_for_known_list:
            stored_packets = client_state.get(SZ_PACKETS, {})
            last_hgi_id: str | None = None
            for _dtm, packet in stored_packets.items():
                if not isinstance(packet, dict):
                    continue
                addr = packet.get("addr1") or packet.get("src")
                if (
                    isinstance(addr, str)
                    and is_hgi_id(addr)
                    and addr != DEFAULT_HGI_ID
                ):
                    last_hgi_id = addr
            if last_hgi_id and last_hgi_id not in known_list:
                known_list[last_hgi_id] = {"class": DevType.HGI}
                _LOGGER.info(
                    "Added last-known HGI %s to known_list "
                    "(extracted from stored packets — serial HGI "
                    "discovery candidate pending review)",
                    last_hgi_id,
                )

        packets: dict[str, dict[str, Any] | str] = {}
        now = dt_util.now()

        # Iterate over packets from storage
        for dtm, packet in client_state.get(SZ_PACKETS, {}).items():
            try:
                dt_obj = dt.fromisoformat(dtm)
                if dt_obj.tzinfo is None:
                    dt_obj = dt_obj.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
            except ValueError:
                _LOGGER.warning(
                    "Ignoring cached packet with invalid timestamp: %s", dtm
                )
                continue

            # 1. Check age (keep last 24 hours)
            if dt_obj <= now - td(days=1):
                continue

            # Handle new PacketDTO dictionary format natively
            if isinstance(packet, dict):
                # 2. Filter out unwanted message codes
                if packet.get("code") in msg_code_filter:
                    continue

                # 3. Enforce known list dynamically
                if enforce_known_list:
                    found_devices = []
                    # Check raw L3 addresses (addr1/2/3) first — these are
                    # the pre-0.60 PacketDTO keys that ramses_rf's get_state()
                    # provides for known_list enforcement (PR 782).
                    # Fall back to logical src/dst for ramses_rf versions
                    # that only have PR 780 (no addr1/2/3 keys yet).
                    for key in ("addr1", "addr2", "addr3", "src", "dst"):
                        addr = packet.get(key)
                        if not addr:
                            continue
                        if (
                            isinstance(addr, dict)
                            and addr.get("device_type") is not None
                            and addr.get("device_id") is not None
                        ):
                            # Reconstruct address string safely
                            found_devices.append(
                                f"{addr['device_type']:02d}:{addr['device_id']:06d}"
                            )
                        else:  # simple string passed in PacketDTO
                            found_devices.append(addr)

                    # If the packet contains no known_list devices, discard it
                    if not any(dev in known_list for dev in found_devices):
                        continue

            # Fallback for users migrating from pre-0.60 string-based caches
            else:
                # 2. Filter out unwanted message codes
                # String containment is safer against changes than packet[41:45]
                if any(f" {code} " in packet for code in msg_code_filter):
                    continue

                # 3. Enforce known list dynamically
                if enforce_known_list:
                    # Extract all potential device IDs from the string
                    found_devices = _EXTRACT_DEVICE_ID_RE.findall(packet)

                    # If the packet contains no known_list devices, discard it
                    if not any(dev in known_list for dev in found_devices):
                        continue

            packets[dtm] = packet

        return packets

    async def async_setup(self) -> None:
        """Set up the RAMSES client and load configuration.

        Loads storage, restores remote commands, and initializes Gateway
        client.
        """
        storage = await self.store.async_load()
        _LOGGER.debug("Storage = %s", storage)

        # 1. Load Remotes
        # Precedence (highest wins):
        #   1. Schema _commands (SSOT — user edits, learn_command writes here)
        #   2. .storage[remotes] (cache — learn_command writes here first)
        # known_list[dev][commands] pre-0.60 fallback removed —
        # the v2→v3 config entry migration merges these into schema.
        self.remotes = storage.get(SZ_REMOTES, {})

        # 1a. Merge schema _commands into remotes (SSOT — highest precedence)
        config_schema = self.options.get(CONF_SCHEMA, {})
        if isinstance(config_schema, dict):
            remotes_from_schema = {
                dev_id: entry.get(SZ_TR_COMMANDS, {})
                for dev_id, entry in config_schema.items()
                if isinstance(entry, dict) and SZ_TR_COMMANDS in entry
            }
            if remotes_from_schema:
                self.remotes = self.remotes | remotes_from_schema
                _LOGGER.debug(
                    "Loaded %d device(s) with _commands from schema",
                    len(remotes_from_schema),
                )
            # Track which devices have _commands in the schema at load
            # time, so _sync_remotes_to_schema can skip them if _commands
            # is later absent (user deletion → don't resurrect from remotes).
            self._devices_with_commands = set(remotes_from_schema.keys())

        # 1a-2. Migration: ensure HGI _comment fields have the warning
        # suffix.  Comments created before build_hgi_comment() was added
        # lack the warning.  This is a one-time migration — after the
        # first run, all comments will have the suffix and
        # ensure_hgi_comment_warning() is a no-op.
        config_schema = self.options.get(CONF_SCHEMA, {})
        if isinstance(config_schema, dict):
            _hgi_comments_migrated = False
            # Deep copy so mutating _entry["_comment"] doesn't
            # mutate the live options dict (issue 1119 — shallow
            # copy left _entry as a reference into the original).
            _migrated_schema = deepcopy(config_schema)
            for _dev_id, _entry in _migrated_schema.items():
                if not (
                    isinstance(_dev_id, str)
                    and is_hgi_id(_dev_id)
                    and _dev_id != DEFAULT_HGI_ID
                    and isinstance(_entry, dict)
                    and _entry.get("_class", "").upper() == DevType.HGI
                ):
                    continue
                _old_comment = str(_entry.get("_comment", ""))
                _new_comment = ensure_hgi_comment_warning(_old_comment)
                if _new_comment != _old_comment:
                    _entry["_comment"] = _new_comment
                    _hgi_comments_migrated = True
            if _hgi_comments_migrated:
                _new_options = dict(self.entry.options)
                _new_options[CONF_SCHEMA] = _migrated_schema
                self.persist_options_no_reload(_new_options)
                _LOGGER.info(
                    "Migrated HGI _comment fields to include warning suffix"
                )

        client_state: dict[str, Any] = storage.get(SZ_CLIENT_STATE, {})

        # 1b. Migration: when passive scan is enabled, check if known_list
        # has devices not in schema and migrate them.  For pre-0.60 setups
        # (passive scan off), the derivation logic already handles
        # known_list-only devices, so no migration is needed.
        #
        # This is a ONE-TIME pre-0.60 migration, tracked via the
        # CONF_SSOT_MIGRATED flag in the config entry options.  After the
        # migration (or after a schema wipe, which implies the user is on
        # the SSOT model), known_list entries not in the schema are just
        # trait overrides (class, alias, faked, bound, commands) waiting
        # to be applied when devices are (re-)accepted — they must NEVER
        # be migrated into the schema again, and must NOT be wiped (they
        # hold valuable user data such as remote command mappings).
        #
        # When the schema is empty (no real device entries), the user has
        # intentionally wiped it — clear stale discovery state so devices
        # are re-discoverable as NEW.
        # known_list is no longer stored in the config entry
        # (removed by v2→v3 migration).  The schema is the sole source.
        config_schema = self.options.get(CONF_SCHEMA, {})
        advanced = self.entry.options.get(CONF_ADVANCED_FEATURES, {})
        schema_is_ssot = bool(advanced.get(CONF_PASSIVE_SCAN, True))
        if schema_is_ssot:
            schema_device_ids = self.extract_schema_device_ids(config_schema)
            migration_done = bool(advanced.get(CONF_SSOT_MIGRATED, False))

            # Check if schema is effectively empty (no real device entries,
            # only extension keys like _disabled, _skipped, orphans lists).
            # Foreign-owned devices (_owner: not-me) are preserved across
            # schema wipes (issue 1020) but do not count as "real" devices
            # for the fresh-start check — the user wiped their own devices
            # and expects discovery metadata to be cleared so they are
            # re-discovered as NEW.
            foreign_ids = self.extract_foreign_device_ids(config_schema)
            schema_has_devices = bool(schema_device_ids - foreign_ids)

            if not schema_has_devices:
                # Schema is empty — either a fresh SSOT start or the user
                # wiped it.  Devices are (re-)discovered by the passive scan.
                if not migration_done:
                    self._async_mark_ssot_migrated()

                # Clear stale discovery metadata from .storage so the scan
                # starts fresh and devices are re-discovered as NEW.
                # Without this, the scan imports old devices with
                # ACCEPTED/DISCARDED status and get_devices(status=NEW)
                # returns empty.
                from .discovery import SZ_DISCOVERY

                if storage.get(SZ_DISCOVERY):
                    # Use the raw HA Store to clear the discovery key,
                    # bypassing our store wrapper which preserves discovery
                    # when None is passed.
                    from homeassistant.helpers.storage import Store as _HAStore

                    raw_store = _HAStore(
                        self.hass, STORAGE_VERSION, STORAGE_KEY
                    )
                    raw_data = await raw_store.async_load() or {}
                    if SZ_DISCOVERY in raw_data:
                        raw_data.pop(SZ_DISCOVERY, None)
                        await raw_store.async_save(raw_data)
                        _LOGGER.info(
                            "Cleared stale discovery metadata from .storage "
                            "(schema empty, devices re-discovered as NEW)"
                        )
                    # Also prevent the scan from restoring from the stale
                    # in-memory cache by setting a flag
                    self._skip_discovery_restore = True

                    # Dismiss any stale discovery notifications so the
                    # user doesn't click a notification that leads to
                    # an empty review form (the devices haven't been
                    # re-discovered by the scan yet).
                    async_dismiss_notification(self.hass, "discovery")
                    async_dismiss_notification(
                        self.hass, "discovery_mismatches"
                    )
                    async_dismiss_notification(self.hass, "discovery_lost")

        # 2. Schema Handling
        _LOGGER.debug("CONFIG_SCHEMA: %s", config_schema)  # noqa: E501  # marker: after-migration

        # Sanitise main_tcs: must point to a key that exists in the schema
        # and looks like a CTL (01:).  A stale/corrupt main_tcs (e.g. a TRV
        # ID from a bad sync_learned_topology cycle) will crash ramses_rf.
        main_tcs = config_schema.get(SZ_MAIN_TCS)
        if main_tcs and (
            main_tcs not in config_schema
            or not isinstance(config_schema.get(main_tcs), dict)
            or not str(main_tcs).startswith("01:")
        ):
            _LOGGER.warning(
                "Sanitising invalid main_tcs=%r (not a valid CTL ID in "
                "schema), clearing it",
                main_tcs,
            )
            config_schema = dict(config_schema)
            config_schema.pop(SZ_MAIN_TCS, None)
            # Also remove the invalid device ID from the schema if it exists
            config_schema.pop(main_tcs, None)
            self.options[CONF_SCHEMA] = config_schema
            # Persist the sanitised schema to the config entry so the fix
            # survives reloads (self.options is in-memory only).
            new_options = {**self.entry.options, CONF_SCHEMA: config_schema}
            self.persist_options_no_reload(new_options)

        # Repair invalid composite child keys (``<ctl>_<idx>`` etc.) at
        # the top level of the schema.  These can never be valid —
        # children belong under their parent entry — but earlier
        # versions could persist them (ramses-rf/ramses_cc issue 1435),
        # after which ramses_rf validation fails and the config entry
        # cannot set up at all.  Drop them with a warning so users
        # already in the corrupted state recover without manual schema
        # surgery.
        if isinstance(config_schema, dict):
            repaired_schema, dropped_keys = drop_invalid_composite_keys(
                config_schema
            )
            if dropped_keys:
                _LOGGER.warning(
                    "Dropping invalid composite child keys from the "
                    "schema top level: %s — child zones/circuits belong "
                    "under their parent controller entry.  The affected "
                    "zones can be re-learned or re-added normally.",
                    dropped_keys,
                )
                config_schema = repaired_schema
                self.options[CONF_SCHEMA] = config_schema
                new_options = {
                    **self.entry.options,
                    CONF_SCHEMA: config_schema,
                }
                self.persist_options_no_reload(new_options)
                async_create_notification(
                    self.hass,
                    "schema_repair",
                    title="Schema repaired",
                    message=(
                        "RAMSES RF dropped invalid top-level schema "
                        f"key(s): {', '.join(dropped_keys)}. Zone and "
                        "circuit entries belong under their parent "
                        "controller, not at the schema top level.  The "
                        "affected zones can be re-learned or re-added "
                        "normally; check your zones and re-configure "
                        "any that are missing."
                    ),
                )

        # Backfill _owner on pre-owner-gating schema entries (issue
        # 1257, 2.3).  Schemas saved before owner tracking have device
        # entries without _owner — without this stamp, eligible_devices()
        # would gate them out of entity creation on upgrade.  HGI
        # discovery candidates (18: with _class: HGI or
        # _removed_from_pool) stay ownerless until the user accepts them
        # (issue 1119).  sync_learned_topology applies the same rule.
        if isinstance(config_schema, dict):
            root_owner = config_schema.get(SZ_OWNER) or "me"
            owner_backfilled = False
            for dev_id, dev_entry in config_schema.items():
                if not (
                    isinstance(dev_id, str)
                    and _DEVICE_ID_RE.match(dev_id)
                    and isinstance(dev_entry, dict)
                    and SZ_TR_OWNER not in dev_entry
                ):
                    continue
                if dev_entry.get(SZ_TR_SKIPPED):
                    # Explicitly deferred in review — stamping the root
                    # owner would silently accept the device and drop it
                    # from the review queue (issue 1474).
                    continue
                if is_hgi_id(dev_id) and (
                    dev_entry.get("_class", "").upper() == DevType.HGI
                    or dev_entry.get("_removed_from_pool")
                ):
                    continue
                dev_entry[SZ_TR_OWNER] = root_owner
                owner_backfilled = True
            if owner_backfilled:
                if SZ_OWNER not in config_schema:
                    config_schema[SZ_OWNER] = root_owner
                self.options[CONF_SCHEMA] = config_schema
                # Persist so later self.options rebuilds from
                # entry.options don't lose the stamps.  The entry may
                # not be registered yet during early setup/tests.
                if (
                    self.hass.config_entries.async_get_entry(
                        self.entry.entry_id
                    )
                    is not None
                ):
                    new_options = {
                        **self.entry.options,
                        CONF_SCHEMA: config_schema,
                    }
                    self.persist_options_no_reload(new_options)
                _LOGGER.info(
                    "Backfilled _owner=%s on pre-owner-gating schema "
                    "entries (owner-gated entity creation, issue 1257)",
                    root_owner,
                )

        cached_schema = client_state.get(SZ_SCHEMA, {})
        if isinstance(cached_schema, dict):
            # The cache may carry the same corruption (it is rewritten
            # on the next save cycle, so no need to persist this).
            cached_schema, _dropped = drop_invalid_composite_keys(
                cached_schema
            )
            if _dropped:
                _LOGGER.info(
                    "Dropped invalid composite child keys from cached "
                    "schema: %s",
                    _dropped,
                )
        _LOGGER.debug("CACHED_SCHEMA: %s", cached_schema)

        # For serial/USB with a clean schema, the HGI ID isn't known
        # until the first packet.  Extract it from stored packets and
        # add it to the schema as a discovery candidate (no _owner) so
        # ramses_rf includes it in the known_list.  This prevents
        # ramses_rf from using the 18:000730 sentinel when the real
        # HGI is 18:130236.
        # Skip this for MQTT primary — the HGI ID is in the URL and
        # will be added by the primary HGI logic.  Extracting from
        # stored packets would re-add stale HGIs from old sessions
        # after a schema clear.
        _serial_port_opt = self.options.get(SZ_SERIAL_PORT, {})
        if isinstance(_serial_port_opt, dict):
            _primary_port_name = _serial_port_opt.get(SZ_PORT_NAME, "")
        else:
            _primary_port_name = str(_serial_port_opt)
        _is_serial_primary = isinstance(_primary_port_name, str) and (
            _primary_port_name.startswith("/dev/")
            or _primary_port_name.startswith("socket://")
            or _primary_port_name.startswith("rfc2217://")
        )
        if _is_serial_primary and not any(
            is_hgi_id(k)
            and isinstance(v, dict)
            and v.get("_class", "").upper() == DevType.HGI
            for k, v in config_schema.items()
        ):
            stored_packets = client_state.get(SZ_PACKETS, {})
            last_hgi_id: str | None = None
            for _dtm, packet in stored_packets.items():
                if not isinstance(packet, dict):
                    continue
                addr = packet.get("addr1") or packet.get("src")
                if (
                    isinstance(addr, str)
                    and is_hgi_id(addr)
                    and addr != DEFAULT_HGI_ID
                ):
                    last_hgi_id = addr
            if last_hgi_id and last_hgi_id not in config_schema:
                config_schema = dict(config_schema)
                config_schema[last_hgi_id] = {"_class": DevType.HGI}
                _LOGGER.info(
                    "Added last-known HGI %s to schema before client "
                    "init (extracted from stored packets — serial HGI "
                    "discovery candidate pending review)",
                    last_hgi_id,
                )
                # Persist it so sync_learned_topology doesn't re-add
                # with _owner.
                new_options = {
                    **self.entry.options,
                    CONF_SCHEMA: config_schema,
                }
                self.persist_options_no_reload(new_options)

        # Try merging schemas
        if cached_schema and (
            merged_schema := merge_schemas(
                config_schema, cached_schema, schema_is_ssot=schema_is_ssot
            )
        ):
            try:
                self.client = self._create_client(merged_schema)
            except (LookupError, prob.MultipleInvalid) as err:
                _LOGGER.warning(
                    "Failed to initialise with merged schema: %s", err
                )

        # Fallback to config schema
        if not self.client:
            try:
                self.client = self._create_client(config_schema)
            except (ValueError, prob.Invalid) as err:
                _LOGGER.error(
                    "Critical error: Failed to initialise client with "
                    "config schema: %s",
                    err,
                )
                raise ValueError(
                    f"Failed to initialise RAMSES client: {err}"
                ) from err

        # 3. Packet Handling (Refactored)
        cached_packets = self._get_saved_packets(client_state)
        _LOGGER.info("Starting with %s cached packets", len(cached_packets))

        start_kwargs: dict[str, Any] = {"cached_packets": cached_packets}

        await self.client.start(**start_kwargs)
        self._async_set_connection_state(True)
        self.entry.async_on_unload(self._async_stop_client)

        # Watch the protocol connection state so that unexpected
        # transport loss is reported truthfully (issue
        # ramses-rf/ramses_cc#1433).  Use async_create_background_task:
        # the loop runs until unload, which is typically never — a
        # tracked task would block HA's startup wrap-up phase.
        self._conn_watch_task = self.hass.async_create_background_task(
            self._async_connection_watchdog(), "ramses_cc:connection_watchdog"
        )

        # Cancel non-critical tasks (pending timers) on HA stop to avoid
        # "still running after final writes stage" warnings (issue 802)
        unsub_stop = self.hass.bus.async_listen(
            EVENT_HOMEASSISTANT_STOP, self._async_on_ha_stop
        )
        self.entry.async_on_unload(unsub_stop)

        # No suppress_reload reset needed — the counter drains as each
        # queued update-listener task runs; clearing it early was the
        # race that caused spurious startup reloads (issue 1279).

    def _async_mark_ssot_migrated(
        self, *, schema: dict[str, Any] | None = None
    ) -> None:
        """Mark the one-time SSOT migration as done in the config entry.

        Sets ``CONF_SSOT_MIGRATED=True`` in ``advanced_features`` so the
        pre-0.60 known_list→orphans migration never runs again.  From now
        on, known_list entries that aren't in the schema are treated as
        trait overrides (class, alias, faked, bound, commands) for
        devices that will be (re-)discovered by the passive scan.

        Uses ``suppress_reload`` to prevent the update listener from
        triggering a reload during setup.
        """
        advanced = dict(self.entry.options.get(CONF_ADVANCED_FEATURES, {}))
        if advanced.get(CONF_SSOT_MIGRATED):
            return  # already marked
        advanced[CONF_SSOT_MIGRATED] = True
        new_options = {**self.entry.options, CONF_ADVANCED_FEATURES: advanced}
        if schema is not None:
            new_options[CONF_SCHEMA] = schema
        # Suppress the reload that the update listener (scheduled as an
        # async task by async_update_entry) would otherwise trigger.
        self.persist_options_no_reload(new_options)
        _LOGGER.info("SSOT migration marked as done in config entry")

    async def async_start(self) -> None:
        """Start the coordinator and initiate the first refresh.

        Starts discovery loops, saves initial state, and triggers the
        first data update.
        """
        # Note: self.client.start() should have been called in async_setup

        # 1. Trigger the first discovery immediately
        #    Called directly so entities are found BEFORE finishing setup
        _LOGGER.debug("Coordinator: Starting initial discovery...")
        await self.discover_new_entities()

        # 2. Schedule the Discovery Loop
        #    Runs independently of DataUpdateCoordinator's internal timer.
        self.entry.async_on_unload(
            async_track_time_interval(
                self.hass,
                self._async_discovery_task,
                td(seconds=self.entry.options.get(CONF_SCAN_INTERVAL, 60)),
            )
        )

        # 3. Start passive device scan if enabled
        advanced = self.entry.options.get(CONF_ADVANCED_FEATURES, {})
        if advanced.get(CONF_PASSIVE_SCAN, True) and self.client:
            await self._async_start_discovery_scan()

        # Trigger the first update immediately (calls _async_update_data)
        # Raises ConfigEntryNotReady if it fails, which is handled by HA
        await self.async_config_entry_first_refresh()

        # Defer SIGNAL_UPDATE so that the Gateway's async _msg_handler
        # (CQRS ingestion) has completed.  The protocol calls extra
        # handlers synchronously before the Gateway's create_task'd
        # coroutine runs, and the coroutine has internal await points
        # that yield to the event loop before _cqrs_ingestion_engine
        # executes.
        @callback
        def _on_packet(dto: PacketDTO) -> None:
            """Emit SIGNAL_UPDATE after ramses_rf has ingested the packet."""

            async def _signal_after_ingestion() -> None:
                await asyncio.sleep(
                    0
                )  # yield to ramses_rf's create_task'd ingestion
                src_id = dto.addr1
                async_dispatcher_send(self.hass, f"{SIGNAL_UPDATE}_{src_id}")
                if dto.addr2 and dto.addr2 != dto.addr1:
                    async_dispatcher_send(
                        self.hass, f"{SIGNAL_UPDATE}_{dto.addr2}"
                    )
                for zone_id in _zone_ids_for_packet(dto, self.client):
                    async_dispatcher_send(
                        self.hass, f"{SIGNAL_UPDATE}_{zone_id}"
                    )

            self.hass.async_create_task(_signal_after_ingestion())

        if self.client:
            self.entry.async_on_unload(self.client.add_msg_handler(_on_packet))

        # Step 5: subscribe to ramses_rf topology events so schema changes
        # (binding, class promotion, circuit creation) are written back to
        # the config entry near-real-time instead of waiting up to
        # SAVE_STATE_INTERVAL for the polling fallback.  The callback is
        # debounced (see _on_rf_schema_updated) and the polling loop below
        # stays as a reduced-frequency safety net.
        if self.client:
            self.client.set_schema_updated_callback(self._on_rf_schema_updated)
            self.entry.async_on_unload(
                self._unregister_schema_updated_callback
            )

        # Keep the dedicated interval for saving client state to disk
        self.entry.async_on_unload(
            async_track_time_interval(
                self.hass, self.async_save_client_state, SAVE_STATE_INTERVAL
            )
        )
        # On unload, save state but skip topology sync — the learned topology
        # from the dying coordinator should NOT overwrite a fresh-start schema
        # that the user (or simulator) has just cleared.
        self.entry.async_on_unload(self._async_save_on_unload)

    async def _register_pool_hgis(self, scan: Any) -> None:
        """Register pool member HGIs and schema HGIs in the discovery scan.

        Called at startup and from sync_topology so that HGIs that come
        online after startup (e.g. a new ESP on MQTT) are registered
        without requiring a restart (issue 1119).

        :param scan: The DiscoveryScan instance to register HGIs in.
        """
        if not self.client:
            return

        transport = engine_transport(self.client)
        registered: list[str] = []

        # 1. Register HGIs learned by the pool from packets
        if transport is not None:
            pool_hgi_ids = transport.get_extra_info("pool_hgi_ids")
            if pool_hgi_ids:
                for hgi_id in pool_hgi_ids:
                    if str(hgi_id) == DEFAULT_HGI_ID:
                        continue
                    if hasattr(scan, "register_known_hgi"):
                        scan.register_known_hgi(hgi_id)
                    registered.append(hgi_id)

        # 2. Register schema HGIs (18: devices with _class: HGI) that
        #    are pool members but whose HGI ID wasn't learned from
        #    packets (e.g. USB HGI with skip_signature=True).
        #    Also clear _suppress_not_seen (int form) from schema —
        #    the HGI is connected, so the temporary suppress set by
        #    review_device_health is no longer needed (issue 988).
        #    Use a deep copy so HA detects the change and persists it.
        import copy

        schema = copy.deepcopy(self.entry.options.get(CONF_SCHEMA, {}))
        schema_changed = False

        # Ensure the primary HGI is in the schema with _class: HGI and
        # _owner: root_owner.  With a clean schema (e.g. after the user
        # cleared it for testing), the primary HGI won't be in the schema
        # until sync_learned_topology runs (30-min cycle).  Without this,
        # enforce_known_list blocks all commands because the known_list
        # is derived from the schema and the primary HGI is missing.
        primary_hgi = self.get_primary_hgi_id()
        # Skip enrichment if the HGI was explicitly removed from the
        # pool by the user (issue 1171).  The _removed_from_pool trait
        # is set by the config flow when the user unchecks an HGI.
        # It is cleared when the user re-adds the HGI via the pool UI.
        if (
            primary_hgi
            and primary_hgi in schema
            and isinstance(schema[primary_hgi], dict)
            and schema[primary_hgi].get("_removed_from_pool")
        ):
            _LOGGER.info(
                "Primary HGI %s has _removed_from_pool — skipping enrichment",
                primary_hgi,
            )
        elif (
            primary_hgi
            and is_hgi_id(primary_hgi)
            and primary_hgi not in schema
        ):
            # Don't add the primary HGI to the schema at startup —
            # it will be added by the LWT callback (MQTT) or the
            # pool_hgi_ids path (serial) when the HGI actually
            # comes online.  The known_list already includes it
            # (from the URL extraction in _load_client_state), so
            # packets are accepted.  This prevents stale HGIs from
            # appearing in "Review Discovered Devices" when nothing
            # is plugged in (issue 1171).
            _LOGGER.info(
                "Primary HGI %s not yet in schema — will be added "
                "when it comes online (no premature discovery "
                "candidate)",
                primary_hgi,
            )
        elif (
            primary_hgi
            and primary_hgi in schema
            and isinstance(schema[primary_hgi], dict)
            and schema[primary_hgi].get("_class", "").upper() == DevType.HGI
            and SZ_TR_OWNER not in schema[primary_hgi]
        ):
            # Auto-set _owner for the primary HGI.  The primary HGI is
            # the gateway that HA is actively using — it cannot be
            # "declined" without removing the transport from the config,
            # and it must be able to send commands immediately (not wait
            # for user review).  This is especially important after a
            # clean-schema restart where the user expects the primary
            # HGI to be operational right away (issue 1020/R102).
            #
            # Secondary/non-primary HGIs remain as discovery candidates
            # (no _owner) until the user accepts them via "Review
            # Discovered Devices" — only the primary is auto-owned.
            root_owner = schema.get(SZ_OWNER, "me")
            schema[primary_hgi][SZ_TR_OWNER] = root_owner
            schema_changed = True
            _LOGGER.info(
                "Primary HGI %s auto-owned (_owner=%s) — primary "
                "transport is always the local gateway",
                primary_hgi,
                root_owner,
            )

        # Add non-primary pool children's HGI IDs as discovery
        # candidates.  When a serial port is manually added to the
        # pool and the transport probes it with !I, the HGI ID is
        # learned.  If it's not already in the schema, add it as a
        # discovery candidate (no _owner) so the user can review and
        # accept it — just like MQTT HGIs are handled by
        # _MqttHgiDiscoveryCallback.on_unknown_hgi.
        # This does NOT auto-add the port to additional_ports — the
        # user must manually add serial ports via Manage Pool.  It
        # only adds the discovered HGI ID to the schema for review.
        if transport is not None:
            pool_hgi_ids = transport.get_extra_info("pool_hgi_ids")
            if pool_hgi_ids:
                for hgi_id in pool_hgi_ids:
                    hgi_str = str(hgi_id)
                    if (
                        is_hgi_id(hgi_str)
                        and hgi_str != DEFAULT_HGI_ID
                        and hgi_str != primary_hgi
                        and hgi_str not in schema
                    ):
                        schema[hgi_str] = {
                            "_class": DevType.HGI,
                            "_comment": build_hgi_comment(["usb"]),
                        }
                        schema_changed = True
                        _LOGGER.info(
                            "Pool child HGI %s discovered via serial "
                            "probe — added to schema as discovery "
                            "candidate (no _owner — pending review)",
                            hgi_str,
                        )
                    # Also add the HGI to the ramses_rf known_list at
                    # runtime so the device_id filter accepts packets
                    # from it immediately (without waiting for a reload).
                    # The known_list is derived from the schema at
                    # startup, but serial HGIs are discovered at runtime
                    # via the !I/_PUZZ signature probe — the Gateway is
                    # already created by then.  Without this, ramses_rf
                    # logs "FILTER EXCEPTION: Device XXX failed filter
                    # checks: it is not an allowed device_id" and drops
                    # all packets from the serial HGI (issue 1185).
                    if is_hgi_id(hgi_str) and self.client is not None:
                        try:
                            gwy_cfg = self.client.config
                            if (
                                hasattr(gwy_cfg, "known_list")
                                and hgi_str not in gwy_cfg.known_list
                            ):
                                gwy_cfg.known_list[hgi_str] = {
                                    "class": DevType.HGI
                                }
                                _LOGGER.info(
                                    "Pool child HGI %s added to "
                                    "ramses_rf known_list at runtime "
                                    "(serial discovery — prevents "
                                    "filter exception)",
                                    hgi_str,
                                )
                        except Exception:  # noqa: BLE001
                            pass

        for dev_id, entry in schema.items():
            if (
                is_hgi_id(dev_id)
                and isinstance(entry, dict)
                and entry.get("_class", "").upper() == DevType.HGI
            ):
                if dev_id not in registered:
                    # register_known_hgi was added in ramses_rf 0.60.5+;
                    # guard for older published versions (manifest pins 0.60.4)
                    if hasattr(scan, "register_known_hgi"):
                        scan.register_known_hgi(dev_id)
                    registered.append(dev_id)
                # Clear temporary _suppress_not_seen (int form only,
                # not True which is permanent user suppression)
                suppress_val = entry.get("_suppress_not_seen")
                if suppress_val is not None and suppress_val is not True:
                    entry.pop("_suppress_not_seen", None)
                    schema_changed = True
                    _LOGGER.info(
                        "HGI %s is connected, cleared "
                        "_suppress_not_seen=%s from schema",
                        dev_id,
                        suppress_val,
                    )

        if registered:
            _LOGGER.info(
                "Registered %d HGI(s) in scan: %s",
                len(registered),
                registered,
            )
        if schema_changed:
            new_options = dict(self.entry.options)
            new_options[CONF_SCHEMA] = schema
            try:
                self.persist_options_no_reload(new_options)
                _LOGGER.info(
                    "Persisted schema changes (cleared "
                    "_suppress_not_seen from HGI entries)"
                )
            except Exception as err:
                _LOGGER.warning(
                    "Failed to persist _suppress_not_seen clear: %s",
                    err,
                )

    async def _async_start_discovery_scan(self) -> None:
        """Start the passive device scan engine and discovery manager."""
        from ramses_rf.discovery_scan import DiscoveryScan

        if not self.client:
            _LOGGER.warning(
                "Cannot start discovery scan: client not initialized"
            )
            return

        advanced = self.entry.options.get(CONF_ADVANCED_FEATURES, {})
        scan = DiscoveryScan(self.client)
        self._scan = scan
        self.discovery_manager = DiscoveryManager(
            self.hass,
            scan,
            auto_notify=advanced.get(CONF_AUTO_NOTIFY, True),
            lost_threshold_days=advanced.get(CONF_LOST_THRESHOLD, 7),
            active_hgi_id=self.active_hgi_id,
        )

        # Register pool member HGIs and schema HGIs that are connected but
        # may not have sent any packets (e.g. USB HGI with
        # skip_signature=True).  Without this, they won't appear in scan
        # results and may be flagged as "lost" by the discovery manager
        # (issue 1119).
        await self._register_pool_hgis(scan)

        # Restore persisted state (unless schema was wiped — start fresh)
        stored = await self.store.async_load()
        from .discovery import SZ_DISCOVERY

        if stored.get(SZ_DISCOVERY) and not self._skip_discovery_restore:
            self.discovery_manager.restore_state(stored[SZ_DISCOVERY])
        elif self._skip_discovery_restore:
            _LOGGER.info(
                "Skipping discovery state restore (schema was wiped, "
                "starting with empty discovery)"
            )
        else:
            _LOGGER.info(
                "No discovery state in storage, starting with empty discovery"
            )

        # Sync discovery metadata with current schema: mark devices as
        # REMOVED if in discovery but not in schema (manually removed).
        # Ensures they will be re-discovered if still present.
        # NOTE: use extract_schema_device_ids (unstripped) so that HGI
        # (18:) entries are included — strip_and_orchestrate drops them
        # because ramses_rf doesn't need them, but discovery tracking
        # must know they're in the schema (issue 987).
        # Use self.entry.options (live) — see _async_discovery_checkpoint.
        schema = self.entry.options.get(CONF_SCHEMA, {})
        schema_device_ids = self.extract_schema_device_ids(schema)
        foreign_device_ids = self.extract_foreign_device_ids(schema)
        self.discovery_manager.sync_with_schema(
            schema_device_ids, foreign_device_ids, schema
        )

        # Real-time notification: ramses_rf fires the callback the
        # moment an unknown device enters the scan, so new devices are
        # flagged within seconds instead of waiting for the periodic
        # checkpoint (issue 1257, item 2.1).  Requires ramses_rf
        # >= 0.60.10 — on older versions the getattr returns None and
        # the 10-second one-shot below covers the startup burst.
        set_cb = getattr(scan, "set_new_device_callback", None)
        if set_cb is not None:
            set_cb(self._on_scan_new_device)
            self.entry.async_on_unload(lambda: set_cb(None))
        else:
            # Run an immediate check after 10 seconds so new devices
            # from cached packets are detected quickly (fallback for
            # ramses_rf versions without set_new_device_callback).
            unsub = async_call_later(
                self.hass, 10, self._async_discovery_checkpoint
            )
            self.entry.async_on_unload(unsub)

        # Periodic checkpoint remains the safety net for new/lost
        # devices, class mismatches and discovery-state persistence.
        self.entry.async_on_unload(
            async_track_time_interval(
                self.hass,
                self._async_discovery_checkpoint,
                td(minutes=5),
            )
        )
        self.entry.async_on_unload(self._async_stop_discovery_scan)
        _LOGGER.info("Passive device scan started")

    def _on_scan_new_device(self, device: DiscoveredDevice) -> None:
        """Handle a new-device notification from ramses_rf's scan.

        Called synchronously on the event loop each time DiscoveryScan
        first tracks an unknown device.  Schedules a trailing-debounced
        discovery checkpoint so a burst of new devices (e.g. packet-log
        replay at startup) results in a single check + notification.
        """
        del device  # the checkpoint diffs the full scan, not just this
        if self._new_device_debounce_task is not None:
            self._new_device_debounce_task.cancel()
        # async_create_background_task (not async_create_task) so the
        # debounce sleep does not block hass.async_block_till_done()
        # in tests (same rationale as _on_rf_schema_updated, issue 930).
        self._new_device_debounce_task = (
            self.hass.async_create_background_task(
                self._debounced_new_device_check(),
                "ramses_cc:new_device_check",
            )
        )

    async def _debounced_new_device_check(self) -> None:
        """Trailing-debounce worker for ``_on_scan_new_device``."""
        try:
            await asyncio.sleep(_NEW_DEVICE_DEBOUNCE.total_seconds())
        except asyncio.CancelledError:
            # Superseded by a newer device (or cancelled on unload).
            return
        self._new_device_debounce_task = None
        if self.discovery_manager is None:
            return
        _LOGGER.debug(
            "New device(s) seen by scan — running discovery checkpoint"
        )
        await self._async_discovery_checkpoint()

    async def _async_discovery_checkpoint(self, _: dt | None = None) -> None:
        """Periodic checkpoint: check for new/lost devices and save state."""
        if not self.discovery_manager:
            return
        # Sync discovery metadata with the scan's device list
        # NOTE: use extract_schema_device_ids (unstripped) so that HGI
        # (18:) entries are included — strip_and_orchestrate drops them
        # because ramses_rf doesn't need them, but discovery tracking
        # must know they're in the schema (issue 987).
        # IMPORTANT: use self.entry.options (live) not self.options (stale
        # copy from __init__).  When the user accepts devices or adds
        # _class via the review_discovered form, the config entry is
        # updated but the reload is suppressed (accept flow).  Using the
        # stale copy would cause check_missing_class to re-flag devices
        # whose _class was just written (issue 984).
        schema = self.entry.options.get(CONF_SCHEMA, {})
        schema_device_ids = self.extract_schema_device_ids(schema)
        foreign_device_ids = self.extract_foreign_device_ids(schema)
        self.discovery_manager.sync_with_schema(
            schema_device_ids, foreign_device_ids, schema
        )
        # Check ramses_rf known_list for contradiction-based class changes
        # (e.g. FAN→DIS) before running mismatch checks, so rf-flagged
        # mismatches are included in the notification.
        self._check_rf_contradictions()
        # Check for mismatches between discovery and schema
        # (schema is authoritative — this only logs warnings + notification)
        if isinstance(schema, dict):
            self.discovery_manager.check_all_mismatches(
                schema,
                zones=self.zones,
                devices=self.devices if self.client else None,
            )
        self.discovery_manager.check_for_new_devices()
        self.discovery_manager.check_for_lost_devices(
            schema if isinstance(schema, dict) else None
        )
        await self.async_save_client_state()

        # Re-check for new devices after async_save_client_state, which
        # runs sync_learned_topology and may add the HGI to the schema
        # (e.g. on the first checkpoint after a clean start).  Without
        # this, the HGI wouldn't be flagged for review until the next
        # 5-minute checkpoint cycle.
        new_schema = self.entry.options.get(CONF_SCHEMA, {})
        if isinstance(new_schema, dict) and new_schema != schema:
            new_schema_device_ids = self.extract_schema_device_ids(new_schema)
            new_foreign_ids = self.extract_foreign_device_ids(new_schema)
            self.discovery_manager.sync_with_schema(
                new_schema_device_ids, new_foreign_ids, new_schema
            )
            self.discovery_manager.check_for_new_devices()

    async def _async_stop_discovery_scan(self) -> None:
        """Stop the discovery scan engine.

        Saves discovery state before stopping so it can be restored on reload.

        This callback runs FIRST in the unload chain (LIFO order), before
        _async_save_on_unload.  It must therefore check entry.options
        itself to detect schema changes — it cannot rely on the flags
        that _async_save_on_unload sets later.  For the same reason it
        turns off the topology sync itself: the learned topology is from
        before the change that caused the reload, and would undo it.

        Three cases:
        - Schema is empty (full wipe): skip discovery save entirely so
          stale ACCEPTED metadata doesn't override the config flow's clear.
        - Schema has fewer devices (per-device removal): filter the
          discovery state to only include devices still in the schema,
          so removed devices are re-discovered as NEW after reload.
        - Schema unchanged: save normally.
        """
        if self.discovery_manager:
            # Use live entry.options (not stale self.options) to detect
            # schema changes made by the config flow before the reload.
            schema = self.entry.options.get(CONF_SCHEMA, {})
            # Use the full extraction that walks all device locations
            # (appliance_control, DHW valves, zones, UFH, orphans, etc.)
            # — the simplified top-level-only extraction misses devices
            # nested inside TCS structures, causing their ACCEPTED metadata
            # to be filtered out during save and re-notified after reload
            # (ramses-rf/ramses_cc#917).
            schema_device_ids = RamsesCoordinator.extract_schema_device_ids(
                schema
            )

            if not schema_device_ids:
                # Full wipe — skip discovery save entirely
                _LOGGER.info(
                    "Stopping discovery scan: schema is empty, skipping "
                    "discovery state save (user wiped schema)"
                )
                self._skip_discovery_save = True
            else:
                # Export and cache state before stopping, so
                # async_save_client_state (which runs later in the unload
                # chain) still has it available
                self._cached_discovery_state = (
                    self.discovery_manager.export_state()
                )

                # Per-device removal: filter discovery state so removed
                # devices are re-discovered as NEW.  Set the filter IDs
                # here (before the save) so this first save is also correct,
                # not just the second save from _async_save_on_unload.
                self._discovery_filter_ids = schema_device_ids

                cached_count = len(
                    self._cached_discovery_state.get("devices", {})
                )
                filtered_count = len(
                    {
                        d
                        for d in self._cached_discovery_state.get(
                            "devices", {}
                        )
                        if d in schema_device_ids
                    }
                )
                _LOGGER.info(
                    "Stopping discovery scan: caching %d metadata entries "
                    "for save (%d in schema)",
                    cached_count,
                    filtered_count,
                )

            self.skip_topology_sync = True
            try:
                await self.async_save_client_state()
            finally:
                self._skip_discovery_save = False
                self._discovery_filter_ids = None
            self.discovery_manager.stop()
            self.discovery_manager = None

    # ── Schema-as-single-source-of-truth ──────────────────────────────

    # Keys that ramses_cc adds to the schema dict but ramses_rf doesn't
    # understand.  They are stripped before passing the schema to the Gateway.
    # _SCHEMA_EXTENSION_KEYS is imported from .schemas (shared definition).

    @staticmethod
    def _validate_schema_for_ramserf(schema: dict[str, Any]) -> None:
        """Validate the schema against ramses_rf's strict validator.

        Strips ramses_cc-only extension keys and validates the result
        against ``SCH_GLOBAL_SCHEMAS`` (which uses ``prob.PREVENT_EXTRA``).
        Logs a warning and raises ``ValueError`` if the schema is invalid,
        so the caller can decide whether to save the (invalid) schema or
        skip the save to avoid corrupting the config entry.

        Also checks ``_class`` values against ramses_rf's ``CLASS_BY_SLUG``
        and warns if any are not valid DevType slugs (e.g. 'ventilator'
        instead of 'FAN').  Invalid ``_class`` values are not rejected
        (ramses_rf falls back to the default class), but the warning helps
        users fix their configuration.

        This is a safety net — the schema should always be valid after
        ``strip_schema_extensions``, but bugs in sync_learned_topology
        or add_faked_rem could introduce invalid keys.  Catching them
        here prevents a reload failure on the next restart.
        """
        # Check _class values against valid DevType slugs
        for dev_id, entry in schema.items():
            if not isinstance(entry, dict) or not isinstance(dev_id, str):
                continue
            cls = entry.get(SZ_TR_CLASS)
            if isinstance(cls, str) and cls and cls not in CLASS_BY_SLUG:
                _LOGGER.warning(
                    "Schema entry for %s has _class='%s' which is not a "
                    "valid DevType slug. Valid slugs: %s. "
                    "ramses_rf will fall back to the default class. "
                    "Please update the schema to use a valid slug.",
                    dev_id,
                    cls,
                    ", ".join(sorted(str(s) for s in CLASS_BY_SLUG)),
                )

        try:
            stripped = RamsesCoordinator.strip_schema_extensions(schema)
            from ramses_rf.schemas import SCH_GLOBAL_SCHEMAS

            SCH_GLOBAL_SCHEMAS(stripped)
        except prob.Invalid as err:
            _LOGGER.error(
                "Schema validation failed before save: %s. Stripped: %s",
                err,
                RamsesCoordinator.strip_schema_extensions(schema),
            )
            raise ValueError(f"Schema validation failed: {err}") from err

    @staticmethod
    def extract_schema_device_ids(schema: dict[str, Any]) -> set[str]:
        """Extract ALL device IDs from a schema dict.

        Returns every device ID referenced in the schema, including
        foreign-owned devices (``_owner`` != root ``_owner``).  This is
        used by the discovery manager to check whether a device is
        already in the schema (and thus should NOT be flagged as "new").

        Unlike ``derive_known_list_from_schema``, this does NOT exclude
        foreign-owned devices — they are in the schema, just not in the
        known_list passed to ramses_rf.  Excluding them here would cause
        them to be re-flagged as "new device discovered" on every scan
        cycle (issue 1003).

        :param schema: The global schema dict (may contain extension keys).
        :return: Set of all device IDs in the schema.
        """
        device_ids: set[str] = set()

        # Main TCS (the CTL)
        if ctl_id := schema.get(SZ_MAIN_TCS):
            device_ids.add(ctl_id)

        for key, value in schema.items():
            # Skip non-device-id keys and our extension keys
            if key in _SCHEMA_EXTENSION_KEYS:
                continue
            if key in (
                SZ_MAIN_TCS,
                SZ_ORPHANS_HEAT,
                SZ_ORPHANS_HVAC,
                "transport_constructor",
            ):
                continue
            if not _DEVICE_ID_RE.match(str(key)):
                continue

            # key is a device_id (CTL or FAN)
            device_ids.add(str(key))

            if not isinstance(value, dict):
                continue

            # Heat TCS structure
            if isinstance(value.get(SZ_SYSTEM), dict):
                if app_id := value[SZ_SYSTEM].get(SZ_APPLIANCE_CONTROL):
                    device_ids.add(app_id)

            if isinstance(value.get(SZ_DHW_SYSTEM), dict):
                dhw = value[SZ_DHW_SYSTEM]
                if sensor_id := dhw.get(SZ_SENSOR):
                    device_ids.add(sensor_id)
                if valve_id := dhw.get(SZ_DHW_VALVE):
                    device_ids.add(valve_id)
                if valve_id := dhw.get(SZ_HTG_VALVE):
                    device_ids.add(valve_id)

            if isinstance(value.get(SZ_UFH_SYSTEM), dict):
                for ufc_id in value[SZ_UFH_SYSTEM]:
                    if _DEVICE_ID_RE.match(str(ufc_id)):
                        device_ids.add(str(ufc_id))

            if isinstance(value.get(SZ_ZONES), dict):
                for zone_data in value[SZ_ZONES].values():
                    if not isinstance(zone_data, dict):
                        continue
                    if sensor_id := zone_data.get(SZ_SENSOR):
                        device_ids.add(sensor_id)
                    for act_id in zone_data.get(SZ_ACTUATORS, []):
                        device_ids.add(act_id)

            for orphan_id in value.get(SZ_ORPHANS, []):
                device_ids.add(orphan_id)

            # HVAC structure
            for remote_id in value.get(SZ_REMOTES, []):
                device_ids.add(remote_id)
            for sensor_id in value.get(SZ_SENSORS, []):
                device_ids.add(sensor_id)

        # Global orphans
        for orphan_id in schema.get(SZ_ORPHANS_HEAT, []):
            device_ids.add(orphan_id)
        for orphan_id in schema.get(SZ_ORPHANS_HVAC, []):
            device_ids.add(orphan_id)

        return device_ids

    @staticmethod
    def extract_foreign_device_ids(schema: dict[str, Any]) -> set[str]:
        """Extract device IDs with a foreign _owner (neighbour's devices).

        These are excluded from discovery — the scan engine sees all RF
        traffic, but foreign devices should not be offered for review.
        """
        root_owner = schema.get(SZ_OWNER)
        if not root_owner:
            return set()
        foreign: set[str] = set()
        for key, value in schema.items():
            if (
                isinstance(value, dict)
                and _DEVICE_ID_RE.match(str(key))
                and isinstance(value.get(SZ_TR_OWNER), str)
                and value[SZ_TR_OWNER] != root_owner
            ):
                foreign.add(str(key))
        return foreign

    def extract_pool_hgis_from_schema(
        self, options: Mapping[str, Any] | None = None
    ) -> list[str]:
        """Extract HGI IDs from the schema for MQTT pool membership.

        Per issue 1119, HGIs (18: devices with _class: HGI) that have
        _owner matching the root _owner are accepted pool members.
        HGIs with a different _owner are foreign (excluded).  HGIs
        without _owner are discovery candidates — they are included
        as receive-only children so their packets are received and
        the scan engine can discover them, but they cannot send
        commands until the user accepts them (sets _owner).

        HGIs with ``_preferred_type: "usb"`` are included in
        the MQTT bridge so their MQTT capability can be detected via
        LWT.  The pool's deduplication filter handles any duplicate
        packets that arrive from both USB and MQTT transports.

        :param options: Options to read the schema from; defaults to
            the config entry's options.
        :return: List of HGI device IDs for MQTT pool membership
            (accepted members + discovery candidates).
        """
        opts: Mapping[str, Any] = (
            options if options is not None else self.entry.options
        )
        schema = opts.get(CONF_SCHEMA, {})
        if not isinstance(schema, dict):
            return []
        root_owner = schema.get(SZ_OWNER)
        # No early return when root_owner is absent: the ``owner is not
        # None`` check below already prevents the None==None bug, and
        # ownerless HGIs must still be included as receive-only
        # discovery candidates (they cannot TX until _owner is set —
        # _get_accepted_hgi_ids keeps them unaccepted).  Profile loads
        # that rebuild the schema may transiently drop the root _owner
        # key; without this the pool would silently lose all its
        # schema-derived children and the pool status entities would
        # never be created (issue 1185).

        # HGI IDs that belong to Zigbee pool members must not
        # be added to the MQTT bridge — a Zigbee-mode device has no
        # MQTT capability to detect, and adding it would create a
        # phantom duplicate child.  Detect them via the HGI ID derived
        # from any zigbee:// port (primary or additional).
        zigbee_hgis: set[str] = set()
        try:
            from urllib.parse import urlparse

            from ramses_tx.transport.zigbee.transport import (
                _hgi_id_from_ieee,
            )

            _zigbee_ports = list(opts.get(CONF_ADDITIONAL_PORTS, []))
            _primary = opts.get(SZ_SERIAL_PORT, {}).get(SZ_PORT_NAME)
            if isinstance(_primary, str):
                _zigbee_ports.append(_primary)
            for p in _zigbee_ports:
                if isinstance(p, str) and p.startswith("zigbee://"):
                    ieee = urlparse(p).netloc
                    hgi = _hgi_id_from_ieee(ieee)
                    if hgi:
                        zigbee_hgis.add(hgi)
        except ImportError:
            pass

        pool_hgis: list[str] = []
        for dev_id, entry in schema.items():
            if not (
                is_hgi_id(dev_id)
                and dev_id != DEFAULT_HGI_ID
                and isinstance(entry, dict)
                and entry.get("_class", "").upper() == DevType.HGI
                and not entry.get("_disabled")
                and not entry.get("_removed_from_pool")
            ):
                continue
            # Exclude only when a zigbee:// port exists — a bare
            # _preferred_type: zigbee without a port is a stale or
            # invalid selection; keeping the HGI in the MQTT pool is
            # the safe fallback rather than leaving it transport-less.
            if dev_id in zigbee_hgis:
                continue  # Zigbee-only member — no MQTT bridge child
            # USB-preferred HGIs are included in the MQTT
            # bridge's LWT tracking so their MQTT capability can be
            # detected (the ESP publishes on both USB and MQTT).
            # The pool's deduplication filter handles any duplicate
            # packets that arrive from both transports.
            owner = entry.get(SZ_TR_OWNER)
            if owner is not None and owner == root_owner:
                # Accepted pool member — full send + receive.
                # Guard against None == None: when the schema has no
                # root _owner, no HGI is "accepted" via this branch
                # (issue 1119).
                pool_hgis.append(dev_id)
            elif owner is None:
                # Discovery candidate — receive-only so packets are
                # received and the scan engine can discover the HGI.
                # The user must accept it (set _owner) before it can
                # send commands (issue 1119).
                # Note: _removed_from_pool HGIs are excluded above
                # so they don't reappear as discovery candidates
                # after explicit removal (issue 1171).
                pool_hgis.append(dev_id)
            # HGIs with a foreign owner are excluded
        return pool_hgis

    def _get_accepted_hgi_ids(
        self, options: Mapping[str, Any] | None = None
    ) -> set[str]:
        """Return the set of accepted HGI IDs (including primary).

        Accepted HGIs have ``_owner`` matching the root ``_owner``.
        Ownerless discovery candidates are excluded — they are
        receive-only and cannot transmit until accepted.

        :param options: Options to read the schema from; defaults to
            the config entry's options.
        :return: Set of accepted HGI device IDs.
        """
        opts: Mapping[str, Any] = (
            options if options is not None else self.entry.options
        )
        schema = opts.get(CONF_SCHEMA, {})
        if not isinstance(schema, dict):
            return set()
        root_owner = schema.get(SZ_OWNER)
        primary_hgi = self.get_primary_hgi_id(opts)
        accepted: set[str] = set()
        if primary_hgi and primary_hgi != DEFAULT_HGI_ID:
            accepted.add(primary_hgi)
        # When the schema has no root _owner, no schema-derived HGI can
        # be proven to be owned by "me" — only the primary (configured
        # transport) is accepted.  Ownerless candidates remain
        # receive-only (issue 1119).
        if root_owner is None:
            return accepted
        for dev_id, entry in schema.items():
            if not (
                is_hgi_id(dev_id)
                and dev_id != DEFAULT_HGI_ID
                and isinstance(entry, dict)
                and entry.get("_class", "").upper() == DevType.HGI
                and not entry.get("_disabled")
            ):
                continue
            if entry.get(SZ_TR_OWNER) == root_owner and not entry.get(
                "_removed_from_pool"
            ):
                accepted.add(dev_id)
        return accepted

    async def async_apply_pool_options(
        self, options: Mapping[str, Any]
    ) -> bool:
        """Apply pool-composition options to the running pool.

        Called by the options flow before saving: compares the pool
        membership implied by *options* against the running
        ``PooledTransport`` and applies what the runtime API supports
        (issue 1261): accepted-set updates, MQTT callback-child
        add/remove, transport-child removal, and HGI identity moves.

        :param options: The about-to-be-saved options mapping.
        :return: True when the running pool fully matches *options* —
            the caller may then save with the reload suppressed.
            False when a rebuild is required (a new serial/Zigbee
            transport, engine-level option changes, or no pool
            running).
        """
        client = self.client
        pool = engine_transport(client) if client is not None else None
        if pool is None or not hasattr(pool, "add_callback_child"):
            return False

        cur = self.entry.options
        # Engine-level keys are bound at construction — a change to
        # the primary port or MQTT wiring always requires a rebuild.
        for key in (
            SZ_SERIAL_PORT,
            CONF_MQTT_TOPIC,
            CONF_MQTT_USE_HA,
            CONF_MQTT_HGI_ID,
        ):
            if options.get(key) != cur.get(key):
                return False

        serial_cfg = options.get(SZ_SERIAL_PORT, {})
        primary_port = (
            str(serial_cfg.get(SZ_PORT_NAME) or "")
            if isinstance(serial_cfg, dict)
            else ""
        )
        is_mqtt_primary = (
            primary_port.startswith("mqtt://")
            or primary_port == "mqtt_ha"
            or bool(options.get(CONF_MQTT_USE_HA))
        )

        additional = options.get(CONF_ADDITIONAL_PORTS, [])
        if not isinstance(additional, list):
            additional = []

        # Desired transport-driven children: the primary serial/Zigbee
        # port plus the non-MQTT additional ports (mqtt:// URLs are
        # folded into callback children instead).
        desired_ports: set[str] = set()
        if primary_port and not is_mqtt_primary:
            desired_ports.add(primary_port)
        for port in additional:
            if (
                isinstance(port, str)
                and not port.startswith("mqtt://")
                and port != "mqtt_ha"
            ):
                desired_ports.add(port)

        children = [
            c
            for c in getattr(pool, "_children", ())
            if not getattr(c, "removed", False)
        ]
        live_ports = {
            str(getattr(c, "port_name", "") or "")
            for c in children
            if not getattr(c, "callback_driven", False)
        }
        if desired_ports - live_ports:
            # A new serial/Zigbee transport cannot be constructed at
            # runtime — transport-driven children are
            # construction-only (issue 1119).
            return False

        # Desired callback-driven children: schema MQTT pool members
        # and candidates, plus HGI IDs embedded in mqtt:// ports and
        # the primary when it is MQTT.
        desired_cb = set(self.extract_pool_hgis_from_schema(options))
        for port in additional:
            if isinstance(port, str) and port.startswith("mqtt://"):
                m = re.search(rf"({HGI_ID_PATTERN})(?:/|$)", port)
                if m and m.group(1) != DEFAULT_HGI_ID:
                    desired_cb.add(m.group(1))
        if is_mqtt_primary:
            primary_hgi = self.get_primary_hgi_id(options)
            if primary_hgi and primary_hgi != DEFAULT_HGI_ID:
                desired_cb.add(primary_hgi)

        bridge = self.mqtt_bridge
        if not isinstance(bridge, RamsesMqttPoolBridge):
            bridge = None
        if (
            desired_cb
            and bridge is None
            and not (self.hass.config_entries.async_entries("mqtt"))
        ):
            # No bridge attached and no way to build one live.
            return False

        desired_accepted = self._get_accepted_hgi_ids(options)

        # --- feasibility passed; apply mutations --------------------

        if desired_cb and bridge is None:
            # The pool was built serial-only — attach the HA-native
            # MQTT bridge to it now so discovered MQTT HGIs can be
            # accepted without a rebuild.
            mqtt_topic = str(
                options.get(CONF_MQTT_TOPIC) or DEFAULT_MQTT_TOPIC
            )
            bridge = RamsesMqttPoolBridge(
                self.hass,
                mqtt_topic,
                [],
                discovery_callback=_MqttHgiDiscoveryCallback(self),
                wait_online_timeout=float(
                    options.get(
                        CONF_WAIT_ONLINE_TIMEOUT,
                        DEFAULT_WAIT_ONLINE_TIMEOUT,
                    )
                ),
                accepted_hgi_ids=desired_accepted,
            )
            try:
                await bridge.async_attach_to_pool(
                    pool,
                    callback_child_start_index=len(pool._children),
                )
            except Exception:  # noqa: BLE001 — caller reloads instead
                bridge.close()
                return False
            self.mqtt_bridge = bridge
            self.entry.async_on_unload(bridge.close)
            _LOGGER.info(
                "Pool: attached MQTT bridge to running pool for %s",
                sorted(desired_cb),
            )

        # Refresh the accepted set before adding children so new
        # children get the right acceptance flag (set_accepted_hgis
        # tolerates HGIs without a pool child).
        pool.set_accepted_hgis(desired_accepted)
        if bridge is not None:
            bridge.set_accepted_hgis(desired_accepted)

        # _preferred_type usb → mqtt: release MQTT-feed exclusions
        # the new schema no longer justifies.  The periodic check
        # only un-excludes when the serial leg disconnects, so without
        # this a live preference switch would keep dropping MQTT RX
        # until the USB side dies (issue 1261).
        if bridge is not None and self._excluded_serial_hgi_ids:
            schema = options.get(CONF_SCHEMA, {})
            root_owner = (
                schema.get(SZ_OWNER) if isinstance(schema, dict) else None
            )
            still_usb: set[str] = set()
            if isinstance(schema, dict) and root_owner is not None:
                still_usb = {
                    dev_id
                    for dev_id, entry in schema.items()
                    if is_hgi_id(dev_id)
                    and dev_id != DEFAULT_HGI_ID
                    and isinstance(entry, dict)
                    and entry.get("_class", "").upper() == DevType.HGI
                    and entry.get(SZ_TR_OWNER) == root_owner
                    and not entry.get("_disabled")
                    and not entry.get("_removed_from_pool")
                    and str(entry.get("_preferred_type", "")).lower() == "usb"
                }
            for hgi_id in list(self._excluded_serial_hgi_ids):
                if hgi_id not in still_usb:
                    bridge.unexclude_hgi_id(hgi_id)
                    self._excluded_serial_hgi_ids.discard(hgi_id)

        live_cb: dict[str, Any] = {
            str(c.hgi_id): c
            for c in children
            if getattr(c, "callback_driven", False)
            and getattr(c, "hgi_id", None) is not None
        }
        for hgi_id in sorted(desired_cb - set(live_cb)):
            if bridge is None or not bridge.add_hgi(
                hgi_id, accepted=hgi_id in desired_accepted
            ):
                return False
            _LOGGER.info("Pool: added MQTT child for %s at runtime", hgi_id)

        # Callback children keyed by HGI after the add pass — used for
        # move targets (a serial child can share the same HGI ID and
        # would win a plain lookup) and for stale-child removal.
        cb_children: dict[str, Any] = {
            str(c.hgi_id): c
            for c in getattr(pool, "_children", ())
            if not getattr(c, "removed", False)
            and getattr(c, "callback_driven", False)
            and getattr(c, "hgi_id", None) is not None
        }

        # Tombstone transport children whose port was removed, moving
        # a surviving HGI identity onto its callback child first
        # (preserves route quality — issue 1261).
        for child in children:
            if getattr(child, "callback_driven", False):
                continue
            port_name = str(getattr(child, "port_name", "") or "")
            if port_name in desired_ports:
                continue
            child_hgi = getattr(child, "hgi_id", None)
            hgi_str = str(child_hgi) if child_hgi is not None else None
            if hgi_str is not None and hgi_str in desired_cb:
                dst = cb_children.get(hgi_str)
                if dst is not None:
                    pool.move_hgi(child.child_id, dst.child_id)
            if bridge is not None and hgi_str is not None:
                bridge.unexclude_hgi_id(hgi_str)
                self._excluded_serial_hgi_ids.discard(hgi_str)
            pool.remove_child(child.child_id)
            _LOGGER.info(
                "Pool: removed transport child %d (%s) at runtime",
                child.child_id,
                redact_url(port_name),
            )

        # Tombstone callback children whose HGI left the MQTT set.
        # Callback children only exist via the bridge's adapter — if
        # the bridge is missing, removing them directly would leave a
        # stale _hgi_to_child mapping still routing RX to the
        # tombstone; reload instead.
        stale_cb = [h for h in cb_children if h not in desired_cb]
        if stale_cb and bridge is None:
            return False
        if bridge is not None:
            for hgi_str in stale_cb:
                bridge.remove_hgi(hgi_str)
                _LOGGER.info(
                    "Pool: removed MQTT child for %s at runtime",
                    hgi_str,
                )

        return True

    def _auto_accept_primary_hgi(self) -> None:
        """Auto-accept the primary serial HGI as a pool member.

        If the primary port is serial/USB and the HGI ID is known from
        the runtime port mapping, set ``_owner`` on the HGI in the
        schema so it appears as an accepted pool member.  This ensures
        the pool menu reflects the active primary HGI instead of
        showing "0 pool members" when there is clearly a working HGI
        on the primary port (issue 1171).

        Safe to call repeatedly — does nothing if the HGI is already
        accepted or the primary is not serial.
        """
        if getattr(self, "_primary_auto_accepted", False):
            return
        serial_port_cfg = self.options.get(SZ_SERIAL_PORT, {})
        if not isinstance(serial_port_cfg, dict):
            return
        port_name = serial_port_cfg.get(SZ_PORT_NAME, "")
        if not (
            isinstance(port_name, str)
            and (
                port_name.startswith("/dev/")
                or port_name.startswith("socket://")
                or port_name.startswith("rfc2217://")
            )
        ):
            return
        # Get the HGI ID from the runtime port mapping.
        port_hgi_map = self.serial_port_hgi_map
        primary_hgi = port_hgi_map.get(port_name)
        if not primary_hgi:
            return
        # Check if the HGI is in the schema without _owner.
        schema = self.entry.options.get(CONF_SCHEMA, {})
        if not isinstance(schema, dict):
            return
        entry = schema.get(primary_hgi)
        if not isinstance(entry, dict):
            return
        if entry.get(SZ_TR_OWNER):
            # Already accepted — mark as done.
            self._primary_auto_accepted = True
            return
        if entry.get("_removed_from_pool"):
            # Explicitly removed — don't re-add (issue 1183).
            self._primary_auto_accepted = True
            return
        # Set _owner to accept the primary HGI.
        root_owner = schema.get(SZ_OWNER) or "me"
        new_schema = deepcopy(schema)
        new_schema[primary_hgi][SZ_TR_OWNER] = root_owner
        if SZ_OWNER not in new_schema:
            new_schema[SZ_OWNER] = root_owner
        new_options = dict(self.entry.options)
        new_options[CONF_SCHEMA] = new_schema
        self.options = new_options
        self.persist_options_no_reload(new_options)
        self._primary_auto_accepted = True
        _LOGGER.info(
            "Auto-accepted primary HGI %s as pool member "
            "(serial primary on %s)",
            primary_hgi,
            port_name,
        )

    def get_primary_hgi_id(
        self, options: Mapping[str, Any] | None = None
    ) -> str | None:
        """Return the primary HGI ID from the transport config.

        For MQTT transports, the HGI ID is extracted from the URL path
        or from CONF_MQTT_HGI_ID.  For wildcard MQTT (no HGI ID in URL),
        falls back to the first accepted HGI in the schema.  For serial/
        USB, it's unknown until the first packet (returns None).

        :param options: Options to read the transport config and
            schema from; defaults to the coordinator's options and the
            config entry's schema.
        """
        opts: Mapping[str, Any] = (
            options if options is not None else self.options
        )
        # The schema fallback historically reads the live config
        # entry, not the coordinator's (possibly stale) copy.
        schema_opts: Mapping[str, Any] = (
            options if options is not None else self.entry.options
        )
        serial_port_cfg = opts.get(SZ_SERIAL_PORT, {})
        if not isinstance(serial_port_cfg, dict):
            serial_port_cfg = {}
        port_name = serial_port_cfg.get(SZ_PORT_NAME, "")
        is_mqtt_ha = (
            isinstance(port_name, str) and port_name == "mqtt_ha"
        ) or opts.get(CONF_MQTT_USE_HA)
        if isinstance(port_name, str):
            if port_name.startswith("mqtt://"):
                # Check CONF_MQTT_HGI_ID first
                hgi_id = opts.get(CONF_MQTT_HGI_ID)
                if hgi_id and hgi_id != DEFAULT_HGI_ID:
                    return str(hgi_id)
                # Extract from URL path
                import re as _re

                m = _re.search(rf"({HGI_ID_PATTERN})(?:/|$)", port_name)
                if m and m.group(1) != DEFAULT_HGI_ID:
                    return m.group(1)
                # Wildcard MQTT — fall back to the first accepted HGI
                # in the schema (the one the user has been using).
                # Skip HGIs with _removed_from_pool (issue 1171).
                schema = schema_opts.get(CONF_SCHEMA, {})
                if isinstance(schema, dict):
                    root_owner = schema.get(SZ_OWNER)
                    if root_owner:
                        for dev_id, entry in schema.items():
                            if (
                                is_hgi_id(dev_id)
                                and dev_id != DEFAULT_HGI_ID
                                and isinstance(entry, dict)
                                and entry.get("_class", "").upper()
                                == DevType.HGI
                                and entry.get(SZ_TR_OWNER) == root_owner
                                and not entry.get("_disabled")
                                and not entry.get("_removed_from_pool")
                            ):
                                return dev_id
            elif is_mqtt_ha:
                # HA-native MQTT — check CONF_MQTT_HGI_ID first
                hgi_id = opts.get(CONF_MQTT_HGI_ID)
                if hgi_id and hgi_id != DEFAULT_HGI_ID:
                    return str(hgi_id)
                # Fall back to the first accepted HGI in the schema.
                # Skip HGIs with _removed_from_pool (issue 1171).
                schema = schema_opts.get(CONF_SCHEMA, {})
                if isinstance(schema, dict):
                    root_owner = schema.get(SZ_OWNER)
                    if root_owner:
                        for dev_id, entry in schema.items():
                            if (
                                is_hgi_id(dev_id)
                                and dev_id != DEFAULT_HGI_ID
                                and isinstance(entry, dict)
                                and entry.get("_class", "").upper()
                                == DevType.HGI
                                and entry.get(SZ_TR_OWNER) == root_owner
                                and not entry.get("_disabled")
                                and not entry.get("_removed_from_pool")
                            ):
                                return dev_id
        return None

    def _get_serial_hgi_id(
        self,
        primary_hgi_id: str | None,
        serial_port_count: int = 1,
    ) -> str | None:
        """Resolve the HGI ID of the device on the primary serial port.

        The config-derived ``primary_hgi_id`` may name a *remote MQTT*
        gateway (CONF_MQTT_HGI_ID or the first schema HGI fallback), not
        the dongle on the serial port.  Passing it as
        ``configured_hgi_id`` makes the serial child impersonate that
        gateway when ``!I`` fails — its live MQTT feed is then wrongly
        excluded as a "serial duplicate".

        Only an accepted, enabled, USB-preferred schema entry is an
        authoritative serial identity.  A config-derived or unmarked HGI
        is not sufficient: it may be the first remote MQTT gateway in the
        schema.  With one serial port, exactly one eligible USB HGI may be
        inferred; otherwise the child must identify itself via
        ``!I``/``_PUZZ``.  HGI80 users can provide the Gap-B fallback by
        explicitly selecting USB as that HGI's preferred transport.

        :param primary_hgi_id: Config-derived primary HGI ID.
        :param serial_port_count: Number of actual serial pool children.
        """
        schema = self.entry.options.get(CONF_SCHEMA, {})
        if not isinstance(schema, dict):
            return None
        root_owner = schema.get(SZ_OWNER)
        usb_hgis = sorted(
            dev_id
            for dev_id, entry in schema.items()
            if root_owner is not None
            and is_hgi_id(dev_id)
            and dev_id != DEFAULT_HGI_ID
            and isinstance(entry, dict)
            and entry.get("_class", "").upper() == DevType.HGI
            and entry.get(SZ_TR_OWNER) == root_owner
            and not entry.get("_disabled")
            and not entry.get("_removed_from_pool")
            and str(entry.get("_preferred_type", "")).lower() == "usb"
        )
        if primary_hgi_id in usb_hgis:
            return primary_hgi_id
        if serial_port_count == 1 and len(usb_hgis) == 1:
            return usb_hgis[0]
        return None

    @staticmethod
    def build_explicit_mqtt_url(primary_url: str, hgi_id: str) -> str | None:
        """Construct an explicit per-HGI MQTT URL from a wildcard URL.

        Given ``mqtt://broker:1883`` (wildcard) or
        ``mqtt://broker:1883/RAMSES/GATEWAY`` and an HGI ID like
        ``18:149488``, returns
        ``mqtt://broker:1883/RAMSES/GATEWAY/18:149488``.

        If the URL already contains a different HGI ID (e.g.
        ``/RAMSES/GATEWAY/18:130236``), it is replaced with the new one.

        :param primary_url: The primary MQTT URL (may be wildcard or
            already contain an HGI ID).
        :param hgi_id: The HGI device ID (e.g. ``18:149488``).
        :return: Explicit MQTT URL with the HGI ID in the path, or None
            if the URL already contains the same HGI ID.
        """
        if not primary_url or not hgi_id:
            return None
        # If the URL already has this HGI ID in the path, no change needed
        if hgi_id in primary_url:
            return None
        try:
            import re as _re
            from urllib.parse import urlparse, urlunparse

            parsed = urlparse(primary_url)
            path = parsed.path or "/RAMSES/GATEWAY"
            path = path.rstrip("/")
            # If the path already ends with an HGI ID (18:NNNNNN),
            # replace it with the new one
            path = _re.sub(rf"/{HGI_ID_PATTERN}$", "", path)
            if not path:
                path = "/RAMSES/GATEWAY"
            # Append the new HGI ID
            path = f"{path}/{hgi_id}"
            return urlunparse(parsed._replace(path=path))
        except (ValueError, AttributeError):
            return None

    @staticmethod
    def strip_schema_extensions(schema: dict[str, Any]) -> dict[str, Any]:
        """Return a copy of *schema* with ramses_cc-only keys removed.

        Thin wrapper around ``strip_and_orchestrate()`` (in schemas.py) —
        the shared stage-1 + stage-3 stripping logic used by both the
        coordinator (gateway feeding) and config_flow (validation).

        See ``strip_and_orchestrate`` for the full documentation of what
        stage 3 orchestration does (orphan routing, disabled/skipped/foreign
        filtering, HGI dropping, ``None`` stripping, TCS orphan safety net).
        """
        return strip_and_orchestrate(schema)

    @staticmethod
    def _extract_device_ids_from_stripped(
        stripped_schema: dict[str, Any],
    ) -> set[str]:
        """Extract device IDs from stripped schema (post-stripping).

        This is used as a safety net to ensure every device in the schema
        is also in the known_list.  It walks the same locations as
        ``derive_known_list_from_schema`` but operates on the already-stripped
        schema (where trait-only devices have been moved to orphan lists).
        """
        device_ids: set[str] = set()
        ctl_id = stripped_schema.get(SZ_MAIN_TCS)
        if ctl_id:
            device_ids.add(ctl_id)

        for key, value in stripped_schema.items():
            if key in _SCHEMA_EXTENSION_KEYS:
                continue
            if key in (
                SZ_MAIN_TCS,
                SZ_ORPHANS_HEAT,
                SZ_ORPHANS_HVAC,
                "transport_constructor",
            ):
                continue
            if not _DEVICE_ID_RE.match(str(key)):
                continue
            device_ids.add(str(key))
            if not isinstance(value, dict):
                continue
            if isinstance(value.get(SZ_SYSTEM), dict):
                if app_id := value[SZ_SYSTEM].get(SZ_APPLIANCE_CONTROL):
                    device_ids.add(app_id)
            if isinstance(value.get(SZ_DHW_SYSTEM), dict):
                dhw = value[SZ_DHW_SYSTEM]
                if sensor_id := dhw.get(SZ_SENSOR):
                    device_ids.add(sensor_id)
                if valve_id := dhw.get(SZ_DHW_VALVE):
                    device_ids.add(valve_id)
                if valve_id := dhw.get(SZ_HTG_VALVE):
                    device_ids.add(valve_id)
            if isinstance(value.get(SZ_UFH_SYSTEM), dict):
                for ufc_id in value[SZ_UFH_SYSTEM]:
                    if _DEVICE_ID_RE.match(str(ufc_id)):
                        device_ids.add(str(ufc_id))
            if isinstance(value.get(SZ_ZONES), dict):
                for zone_data in value[SZ_ZONES].values():
                    if not isinstance(zone_data, dict):
                        continue
                    if sensor_id := zone_data.get(SZ_SENSOR):
                        device_ids.add(sensor_id)
                    for act_id in zone_data.get(SZ_ACTUATORS, []):
                        device_ids.add(act_id)
            for orphan_id in value.get(SZ_ORPHANS, []):
                device_ids.add(orphan_id)
            for remote_id in value.get(SZ_REMOTES, []):
                device_ids.add(remote_id)
            for sensor_id in value.get(SZ_SENSORS, []):
                device_ids.add(sensor_id)

        for orphan_id in stripped_schema.get(SZ_ORPHANS_HEAT, []):
            device_ids.add(orphan_id)
        for orphan_id in stripped_schema.get(SZ_ORPHANS_HVAC, []):
            device_ids.add(orphan_id)
        return device_ids

    @staticmethod
    def derive_known_list_from_schema(
        schema: dict[str, Any],
    ) -> dict[str, Any]:
        """Derive a known_list from the schema structure.

        Walks the schema (same logic as ``_extract_device_ids_from_schema``
        in services.py) and returns a known_list dict where each device ID
        maps to a traits dict with _ traits extracted from the schema entry.

        the schema is the sole source of truth.  There are no user
        overrides from the config entry — all traits live in the schema as
        _ prefixed keys (_class, _alias, _faked, _bound, _scheme).

        :param schema: The global schema dict (may contain extension keys).
        :return: A known_list dict suitable for ``GatewayConfig.known_list``.
        """
        # Collect all device IDs from the schema structure.
        # Reuse extract_schema_device_ids (which includes foreign-owned
        # devices) and then filter below.
        device_ids = RamsesCoordinator.extract_schema_device_ids(schema)

        # Build the known_list.
        # _skipped devices are excluded (foreign/neighbour — filter rejects).
        # _disabled devices are INCLUDED so ramses_rf doesn't reject packets
        # with DeviceNotFoundError on incoming messages (prevent log spam).
        # Entity creation for _disabled is suppressed in discovery.
        # _owner: devices whose _owner != root _owner are "foreign"
        # — excluded from known_list and added to block_list in _create_client.
        root_owner = schema.get(SZ_OWNER)
        excluded: set[str] = set()
        disabled: set[str] = set()
        foreign: set[str] = set()
        for key, value in schema.items():
            if isinstance(value, dict) and _DEVICE_ID_RE.match(str(key)):
                if value.get(SZ_TR_SKIPPED) is True:
                    excluded.add(str(key))
                elif value.get(SZ_TR_DISABLED) is True:
                    disabled.add(str(key))
                # Check ownership: if root _owner is set and this device has a
                # different _owner, it's foreign → block_list (not known_list).
                if root_owner and isinstance(value.get(SZ_TR_OWNER), str):
                    if value[SZ_TR_OWNER] != root_owner:
                        foreign.add(str(key))

        known_list: dict[str, Any] = {}
        for device_id in device_ids:
            if device_id in excluded:
                continue
            if device_id in foreign:
                continue  # foreign owner → block_list, not known_list
            # Extract _ traits from device's top-level schema entry.
            # Use ramses_rf's strip_and_map_traits as base (maps _bound→bound,
            # _scheme→scheme, _alias→alias, _faked→faked, _class→class), then
            # apply ramses_cc-specific special cases on top.
            entry = schema.get(device_id)
            traits: dict[str, Any] = {}
            if isinstance(entry, dict):
                mapped = _strip_and_map_traits(entry)
                # strip_and_map_traits maps _class→class, _alias→alias,
                # _faked→faked, _bound→bound, _scheme→scheme.  But it
                # doesn't handle ramses_cc-specific special cases:
                #   - class normalization (ventilator → FAN)
                #   - _name → alias (with setdefault, lower priority)
                #   - bound only if _class is set (SCH_TRAITS_HVAC constraint)
                #   - faked only if True
                # So we rebuild traits from the mapped dict with these cases.
                if mapped.get("class"):
                    traits["class"] = _normalize_class_slug(mapped["class"])
                if mapped.get("alias"):
                    traits["alias"] = mapped["alias"]
                if entry.get(SZ_TR_NAME):
                    # _name maps to alias for ramses_rf (display name)
                    traits.setdefault("alias", entry[SZ_TR_NAME])
                if mapped.get("faked") is True:
                    traits["faked"] = True
                if mapped.get("bound"):
                    # ramses_rf 0.58.2+ accepts 'bound' as str | list[str]
                    # (verified config.py:89-93).  str is for REM/DIS pointing
                    # to their FAN; list is for FAN pointing to its REMs
                    # (multi-REM binding).  Both are passed through.
                    traits["bound"] = mapped["bound"]
                if mapped.get("scheme"):
                    traits["scheme"] = mapped["scheme"]
                ht = mapped.get("heartbeat_timeout")
                if isinstance(ht, bool):
                    if not ht:
                        traits["heartbeat_timeout"] = 0
                elif isinstance(ht, int) and ht >= 0:
                    traits["heartbeat_timeout"] = ht
                pi = mapped.get("polling_interval")
                if isinstance(pi, dict):
                    traits["polling_interval"] = pi
                elif (
                    isinstance(pi, int)
                    and not isinstance(pi, bool)
                    and pi >= 0
                ):
                    from ramses_rf.pipeline.polling import (
                        DEFAULT_POLLING_SCHEDULES,
                    )

                    cls_slug = str(traits.get("class") or "DEFAULT")
                    sched = DEFAULT_POLLING_SCHEDULES.get(
                        cls_slug, DEFAULT_POLLING_SCHEDULES["DEFAULT"]
                    )
                    traits["polling_interval"] = {
                        str(code): pi for code in sched
                    }
                if isinstance(mapped.get("is_battery"), bool):
                    traits["is_battery"] = mapped["is_battery"]
                if isinstance(mapped.get("locked"), bool):
                    traits["locked"] = mapped["locked"]
            known_list[device_id] = traits

        # Normalize class slugs in known_list (ventilator -> FAN, etc.)
        for _dev_id, traits in known_list.items():
            if isinstance(traits, dict) and isinstance(
                traits.get("class"), str
            ):
                traits["class"] = _normalize_class_slug(traits["class"])

        # Sanitize: ramses_rf's SCH_TRAITS_HEAT does not accept 'bound'
        # (only SCH_TRAITS_HVAC has it).  Remove 'bound' from:
        # - heat-prefix devices without an explicit class (default to heat)
        # - any device with a heat class (e.g. CTL, TRV, BDR) — even if the
        #   device ID prefix is non-heat (32: with _class=CTL from R24's
        #   class mismatch test)
        # Note: DIS, SW2, PIR are HVAC classes (in HVVAC_SLUGS) and DO
        # accept 'bound'.
        _hvac_slugs = set(str(s) for s in DEV_TYPE_MAP.HVAC_SLUGS)
        _hvac_prefixes = ("32:", "29:", "37:", "63:")
        for _device_id, traits in known_list.items():
            if not isinstance(traits, dict) or "bound" not in traits:
                continue
            cls = traits.get("class")
            if cls:
                # Explicit class: keep bound only for HVAC classes
                if str(cls) in _hvac_slugs:
                    continue  # HVAC class — bound is valid
                # Heat class (CTL, TRV, BDR, etc.) → remove bound
                traits.pop("bound", None)
            else:
                # No explicit class: ramses_rf defaults based on prefix.
                # HVAC prefixes (32:, 29:, 37:, 63:) → SCH_TRAITS_HVAC
                # Heat prefixes (01:, 04:, etc.) → SCH_TRAITS_HEAT
                if _device_id[:3] in _hvac_prefixes:
                    continue  # HVAC prefix — bound is valid
                traits.pop("bound", None)

        return known_list

    # Compatibility alias: released ramses_extras calls
    # coordinator._derive_known_list_from_schema.  Keep until a full
    # release cycle after extras migrates (item 2.21).
    _derive_known_list_from_schema = derive_known_list_from_schema

    @staticmethod
    def _sync_remotes_to_schema(
        schema: dict[str, Any],
        remotes: dict[str, dict[str, Any]],
        known_command_devices: set[str] | None = None,
    ) -> dict[str, Any]:
        """Copy learned commands from ``remotes`` into schema ``_commands``.

        This is the Phase 3a SSOT migration for commands: the ``remotes``
        dict (from ``.storage``) is the pre-0.60 command store, the schema
        ``_commands`` trait is the new one.  Once commands are in the
        schema, the ``remotes`` entries become a cache/fallback.

        Only copies commands that are NOT already in the schema — schema
        is authoritative, ``remotes`` fills gaps.

        If ``known_command_devices`` is provided, devices in this set that
        don't have ``_commands`` in their schema entry are skipped — the
        user previously had ``_commands`` and deleted them, so re-adding
        from ``remotes`` would resurrect user-deleted commands.  Devices
        NOT in this set are migrated normally (first-time migration).

        :param schema: The schema to enrich.
        :param remotes: The remotes dict from ``.storage`` or in-memory.
        :param known_command_devices: Device IDs that previously had
            ``_commands`` in the schema.  Prevents resurrection of
            user-deleted ``_commands``.
        :return: The schema with ``_commands`` merged in.
        """
        if not remotes or not isinstance(remotes, dict):
            return schema

        changed = False
        migrated_count = 0
        new_schema = dict(schema)
        for device_id, commands in remotes.items():
            if not commands or not isinstance(commands, dict):
                continue
            entry = new_schema.get(device_id)
            if not isinstance(entry, dict):
                # Create a root entry for this device if it doesn't exist
                entry = {}
                new_schema[device_id] = entry
            if SZ_TR_COMMANDS in entry:
                continue  # already has _commands — schema is authoritative
            # Skip if the user previously had _commands and deleted them
            if (
                known_command_devices is not None
                and device_id in known_command_devices
            ):
                _LOGGER.debug(
                    "SSOT Phase 3a: skipping %s — _commands was previously "
                    "in schema but is now absent (user deletion)",
                    device_id,
                )
                continue
            entry[SZ_TR_COMMANDS] = dict(commands)
            changed = True
            migrated_count += 1
            _LOGGER.info(
                "SSOT Phase 3a: copied %d command(s) from remotes to "
                "schema _commands for %s",
                len(commands),
                device_id,
            )

        if changed:
            _LOGGER.info(
                "SSOT Phase 3a migration: copied commands from remotes to "
                "schema for %d device(s).",
                migrated_count,
            )
            from .schemas import order_schema

            return order_schema(new_schema)
        return schema

    @staticmethod
    def _migrate_rem_commands_to_fan(
        schema: dict[str, Any],
    ) -> dict[str, Any]:
        """Migrate ``_commands`` from REM entries to FAN entries (Phase 3b).

        For each FAN entry with ``_bound``, copies ``_commands`` from the
        bound REM entries to the FAN entry as ``{verb, code, payload}`` dict
        templates.  REM ``_commands`` (packet strings) are NOT deleted —
        they stay for backward compatibility (downgrade path: v2 code
        ignores FAN ``_commands``, reads REM ``_commands``).

        Only copies commands that are NOT already on the FAN entry —
        FAN ``_commands`` is authoritative.

        :param schema: The schema to migrate.
        :return: The schema with FAN ``_commands`` populated.
        """
        changed = False
        new_schema = dict(schema)

        for fan_id, entry in new_schema.items():
            if not isinstance(entry, dict) or entry.get(SZ_TR_CLASS) != "FAN":
                continue

            # Normalise any existing raw string commands on the FAN to
            # dict templates
            fan_commands = entry.get(SZ_TR_COMMANDS)
            if isinstance(fan_commands, dict):
                from .remote import _is_command_dict, _parse_packet_to_template

                for cmd_name, cmd_val in list(fan_commands.items()):
                    if cmd_name.startswith("_"):
                        continue
                    if isinstance(cmd_val, str) and not _is_command_dict(
                        cmd_val
                    ):
                        try:
                            fan_commands[cmd_name] = _parse_packet_to_template(
                                cmd_val
                            )
                            changed = True
                            _LOGGER.info(
                                "Phase 3b: converted raw command '%s' on "
                                "FAN %s to dict template",
                                cmd_name,
                                fan_id,
                            )
                        except (ValueError, IndexError) as err:
                            _LOGGER.debug(
                                "Phase 3b: kept raw command '%s' on FAN %s: %s",
                                cmd_name,
                                fan_id,
                                err,
                            )

            # Get bound REMs
            bound = entry.get(SZ_TR_BOUND, [])
            if isinstance(bound, str):
                bound_rems = [bound]
            elif isinstance(bound, list):
                bound_rems = bound
            else:
                bound_rems = []

            # Collect commands from bound REMs (skip _comment etc.)
            rem_commands: dict[str, str] = {}
            for rem_id in bound_rems:
                rem_entry = new_schema.get(rem_id)
                if isinstance(rem_entry, dict):
                    rem_cmds = rem_entry.get(SZ_TR_COMMANDS, {})
                    if isinstance(rem_cmds, dict):
                        for cmd_name, cmd_val in rem_cmds.items():
                            if cmd_name.startswith("_"):
                                continue  # skip metadata (_comment, etc.)
                            if cmd_name not in rem_commands:
                                rem_commands[cmd_name] = str(cmd_val)

            if rem_commands:
                if not isinstance(fan_commands, dict):
                    fan_commands = {}

                from .remote import _parse_packet_to_template

                for cmd_name, packet_str in rem_commands.items():
                    if cmd_name in fan_commands:
                        # FAN already has this command — skip (authoritative)
                        continue
                    try:
                        fan_commands[cmd_name] = _parse_packet_to_template(
                            packet_str
                        )
                        changed = True
                        _LOGGER.info(
                            "Phase 3b migration: copied command '%s' from "
                            "REM to FAN %s as dict template",
                            cmd_name,
                            fan_id,
                        )
                    except (ValueError, IndexError) as err:
                        _LOGGER.warning(
                            "Phase 3b migration: failed to parse packet "
                            "'%s' for command '%s' on FAN %s: %s",
                            packet_str,
                            cmd_name,
                            fan_id,
                            err,
                        )

            if changed and isinstance(fan_commands, dict):
                entry[SZ_TR_COMMANDS] = fan_commands

            # Auto-inject _comment hint on FAN if it has commands without one
            if (
                isinstance(fan_commands, dict)
                and fan_commands
                and "_comment" not in fan_commands
            ):
                fan_commands["_comment"] = (
                    "Commands on FAN (Phase 3b) — target entity for "
                    "automations"
                )
                entry[SZ_TR_COMMANDS] = fan_commands
                changed = True

            # Auto-inject _comment hint on bound REMs that have commands
            for rem_id in bound_rems:
                rem_entry = new_schema.get(rem_id)
                if isinstance(rem_entry, dict):
                    rem_cmds = rem_entry.get(SZ_TR_COMMANDS, {})
                    if (
                        isinstance(rem_cmds, dict)
                        and rem_cmds
                        and "_comment" not in rem_cmds
                    ):
                        rem_cmds["_comment"] = (
                            "Commands were moved to FAN — consider removing "
                            "from REM, or keep as downgrade backup"
                        )
                        rem_entry[SZ_TR_COMMANDS] = rem_cmds
                        changed = True

        if changed:
            _LOGGER.info(
                "Phase 3b migration: REM _commands → FAN dict templates"
            )
            from .schemas import order_schema

            return order_schema(new_schema)
        return schema

    async def async_update_schema_commands(
        self, device_id: str, commands: dict[str, str]
    ) -> None:
        """Write ``_commands`` for a device into the config entry schema.

        Called by ``remote.py`` after ``learn_command`` / ``add_command`` /
        ``delete_command`` so commands are persisted to the schema (SSOT)
        in addition to ``.storage[remotes]`` (cache).

        Uses ``async_update_entry`` with ``suppress_reload`` to avoid
        triggering a coordinator reload while the remote entity is mid-call.
        """
        # Use self.entry.options (live) — see _async_discovery_checkpoint.
        schema = self.entry.options.get(CONF_SCHEMA, {})
        if not isinstance(schema, dict):
            return
        # Use deepcopy so the new schema's entries are separate objects
        # from the old schema's entries.  Without this, modifying an entry
        # in place also modifies the old schema, and HA's async_update_entry
        # sees no difference (old == new) and skips the save.
        new_schema = deepcopy(schema)
        entry = new_schema.get(device_id)
        if not isinstance(entry, dict):
            entry = {}
            new_schema[device_id] = entry
        if commands:
            cmds = dict(commands)
            # Auto-inject _comment hint if missing
            if "_comment" not in cmds:
                dev_class = entry.get(SZ_TR_CLASS, "")
                if dev_class == "FAN":
                    cmds["_comment"] = (
                        "Commands on FAN (Phase 3b) — target entity for "
                        "automations"
                    )
                elif dev_class == "REM":
                    cmds["_comment"] = (
                        "Commands on REM (Phase 3a) — deprecated, use FAN "
                        "instead"
                    )
            entry[SZ_TR_COMMANDS] = cmds
        elif SZ_TR_COMMANDS in entry:
            del entry[SZ_TR_COMMANDS]
        new_options = dict(self.entry.options)
        new_options[CONF_SCHEMA] = new_schema
        self.options = new_options
        self.persist_options_no_reload(new_options)
        _LOGGER.debug(
            "Wrote %d command(s) to schema _commands for %s",
            len(commands),
            device_id,
        )

    def _create_client(self, schema: dict[str, Any]) -> Gateway:
        """Create and configure a new RAMSES client instance."""
        raw_config = self.options.get(CONF_RAMSES_RF, {}).copy()

        # enforce_known_list is always-on.  The config option was
        # removed (issue 677 fix held since 0.57.6).  This prevents ramses_rf
        # from auto-creating devices from traffic — the only path to entity
        # creation is through the schema (and accept_discovered_device when
        # passive scan is enabled).
        raw_config[SZ_ENFORCE_KNOWN_LIST] = True

        engine_kwargs: dict[str, Any] = {}
        gateway_kwargs: dict[str, Any] = {}

        engine_fields = {f.name for f in dataclasses.fields(EngineConfig)}
        gateway_fields = {f.name for f in dataclasses.fields(GatewayConfig)}

        for k, v in raw_config.items():
            if k in engine_fields:
                engine_kwargs[k] = v
            elif k in gateway_fields and k != "engine":
                gateway_kwargs[k] = v

        engine_kwargs["app_context"] = self.hass

        # ── Schema as single source of truth ──────────────────────────
        # known_list is derived solely from the schema — no user
        # overrides from config entry (removed in v2→v3 migration).
        derived_known_list = self.derive_known_list_from_schema(schema)
        # Track _disabled device IDs so discover_new_entities can skip them.
        # _disabled devices are in known_list (to avoid DeviceNotFoundError log
        # spam) but should not get HA entities.
        self._disabled_device_ids = {
            str(k)
            for k, v in schema.items()
            if isinstance(v, dict)
            and _DEVICE_ID_RE.match(str(k))
            and v.get(SZ_TR_DISABLED) is True
        }
        # Foreign devices (_owner doesn't match root _owner) go to block_list
        # instead of known_list.  This prevents DeviceNotFoundError log spam
        # for neighbour's / other-RF-library devices — ramses_rf silently
        # drops their packets at the filter level.
        #
        # Foreign HGI devices (18:) are also blocked.  A foreign HGI from a
        # different owner does not communicate with our controller — it is
        # on the same RF frequency but its traffic is addressed to the
        # neighbour's controller, not ours.  The issue 822 eavesdropping
        # exemption (let unknown HGIs through) only applies to HGIs that
        # are not in any list — a foreign HGI marked as such by the user
        # should be filtered out.  See issue ramses-rf/ramses_cc#1020.
        root_owner = schema.get(SZ_OWNER)
        block_list: dict[str, Any] = {}
        if root_owner:
            for k, v in schema.items():
                if (
                    isinstance(v, dict)
                    and _DEVICE_ID_RE.match(str(k))
                    and isinstance(v.get(SZ_TR_OWNER), str)
                    and v[SZ_TR_OWNER] != root_owner
                ):
                    block_list[str(k)] = {}
        # Also add _skipped devices to block_list (deferred decision — still
        # foreign until the user accepts them).
        for k, v in schema.items():
            if (
                isinstance(v, dict)
                and _DEVICE_ID_RE.match(str(k))
                and v.get(SZ_TR_SKIPPED) is True
                and str(k) not in block_list
            ):
                block_list[str(k)] = {}
        if block_list:
            gateway_kwargs["block_list"] = block_list
            _LOGGER.debug(
                "block_list: %s (root_owner=%s)",
                list(block_list.keys()),
                root_owner,
            )
        # Strip commands from traits (ramses_rf doesn't accept them)
        sanitized_known_list = {
            device_id: (
                {k: v for k, v in traits.items() if k != CONF_COMMANDS}
                if isinstance(traits, dict)
                else traits
            )
            for device_id, traits in derived_known_list.items()
        }
        # Device traits (class/alias/faked/bound/scheme) are consumed by
        # ramses_rf DeviceRegistry via GatewayConfig.known_list.
        gateway_kwargs["known_list"] = sanitized_known_list

        packet_log = self.options.get(SZ_PACKET_LOG)
        if packet_log is None:
            packet_log = {}
        if isinstance(packet_log, dict):
            # Apply the flow-advertised defaults for keys missing from
            # older saved options (issue 1205); explicit values — even
            # an empty path — are preserved.  The default path resolves
            # under the HA config dir (/config in a normal install).
            packet_log = {
                SZ_PACKET_LOG_PATH: self.hass.config.path(
                    DEFAULT_PACKET_LOG_DIR
                ),
                SZ_PACKET_LOG_PREFIX: DEFAULT_PACKET_LOG_PREFIX,
                SZ_PACKET_LOG_RETENTION_DAYS: DEFAULT_PACKET_LOG_RETENTION_DAYS,
                **packet_log,
            }
        engine_kwargs["packet_log"] = packet_log

        # Strip ramses_cc-only extension keys before passing to ramses_rf
        stripped = self.strip_schema_extensions(schema)

        # Clean up invalid zone sensor values — ramses_rf's SCH_TCS_ZONES_ZON
        # validates sensor against DEVICE_ID_REGEX.SEN (01|03|04|12|22|34).
        # Devices like 18: (HGI) are not valid zone sensors and would cause
        # setup to fail with "not a valid value for dictionary value".
        _VALID_SENSOR_RE = re.compile(r"^(01|03|04|12|22|34):[0-9A-Fa-f]{6}$")
        for _tcs_id, tcs_entry in stripped.items():
            if not isinstance(tcs_entry, dict):
                continue
            zones = tcs_entry.get("zones")
            if not isinstance(zones, dict):
                continue
            for zone in zones.values():
                if not isinstance(zone, dict):
                    continue
                sensor = zone.get("sensor")
                if sensor and not _VALID_SENSOR_RE.match(sensor):
                    _LOGGER.warning(
                        "Removing invalid zone sensor %s (not a valid SEN "
                        "prefix)",
                        sensor,
                    )
                    del zone["sensor"]

        _LOGGER.debug("Schema passed to ramses_rf: %s", stripped)
        _LOGGER.debug(
            "Known_list passed to ramses_rf: %s", sanitized_known_list
        )

        # Safety net: ensure every device_id in the stripped schema is also
        # in the known_list.  ramses_rf's check_filter_lists raises
        # DeviceNotFoundError if a device is in the schema but not in the
        # known_list.  This can happen when sync_learned_topology enriches
        # the config schema with devices that derive_known_list_from_schema
        # missed (e.g. HVAC devices added as empty dicts that get moved to
        # orphans by strip_schema_extensions).
        schema_device_ids = self._extract_device_ids_from_stripped(stripped)
        missing = schema_device_ids - set(sanitized_known_list.keys())
        if missing:
            _LOGGER.warning(
                "Schema has %d device(s) not in known_list, adding: %s",
                len(missing),
                sorted(missing),
            )
            for dev_id in sorted(missing):
                sanitized_known_list.setdefault(dev_id, {})

        gateway_kwargs["schema"] = stripped

        # The ramses_rf default database_path is relative ("ramses.db"), so
        # the SQLite snapshot file only lands in the config directory when
        # the runtime happens to start HA with the config dir as CWD — an
        # accident of the container image, not a contract.  Where the CWD is
        # not writable the file can never be created and every snapshot
        # errors (ramses_rf issue 1435).  Pin it inside the config dir,
        # unless the user configured a path (or None) themselves.
        gateway_kwargs.setdefault(
            "database_path", self.hass.config.path("ramses.db")
        )

        gateway_timeout = self.options.get(CONF_GATEWAY_TIMEOUT)
        if gateway_timeout is not None:
            gateway_kwargs["gateway_timeout"] = gateway_timeout

        # Detect the transport type from port_name / flags.
        _serial_port_opts = self.options.get(SZ_SERIAL_PORT, {})
        _port_name_raw = _serial_port_opts.get(SZ_PORT_NAME, "")
        _is_zigbee = isinstance(
            _port_name_raw, str
        ) and _port_name_raw.startswith("zigbee://")
        _is_mqtt_ha_port = (
            isinstance(_port_name_raw, str) and _port_name_raw == "mqtt_ha"
        )
        # A mqtt:// URL is a pre-0.60 paho-style config.  Inside HA, we
        # always use the HA MQTT integration (homeassistant.components.mqtt)
        # — no direct paho clients (issue 1119, plan § .  If an HA
        # MQTT integration is configured, treat mqtt:// URLs as HA MQTT
        # and extract the topic/HGI ID from the URL path.
        _is_mqtt_url = isinstance(
            _port_name_raw, str
        ) and _port_name_raw.startswith("mqtt://")
        _has_ha_mqtt = bool(self.hass.config_entries.async_entries("mqtt"))
        if _is_mqtt_url and _has_ha_mqtt:
            _is_mqtt_ha_port = True
            _LOGGER.info(
                "Legacy mqtt:// URL detected (%s); routing to HA MQTT "
                "integration (no paho inside HA — issue 1119)",
                redact_url(_port_name_raw),
            )
        _is_mqtt_flag = bool(self.options.get(CONF_MQTT_USE_HA))

        if not _port_name_raw:
            if _has_ha_mqtt:
                _LOGGER.warning(
                    "No serial_port configured; defaulting to Home Assistant "
                    "MQTT transport. Please re-open options & re-save."
                )
                _serial_port_opts[SZ_PORT_NAME] = "mqtt_ha"
                _port_name_raw = "mqtt_ha"
                _is_mqtt_ha_port = True
                _is_mqtt_flag = True
            else:
                raise ConfigEntryNotReady(
                    "No serial port configured. Open the Ramses RF options "
                    "flow to select a transport."
                )

        _is_mqtt_ha = _is_mqtt_flag or _is_mqtt_ha_port

        # Inject HGI into known_list for MQTT transports — the HGI is the
        # active gateway and must be in the known_list to avoid ramses_tx
        # warnings ("SHOULD be in the (enforced) known_list").  For serial/
        # USB transports, ramses_rf detects the HGI from traffic and the
        # warning is benign (the HGI is added to the include list after
        # detection).  For MQTT transports, the HGI ID is known upfront
        # (from CONF_MQTT_HGI_ID or embedded in the mqtt:// URL).
        hgi_id: str | None = None
        if _is_mqtt_ha:
            hgi_id = self.options.get(CONF_MQTT_HGI_ID)
            if hgi_id == DEFAULT_HGI_ID:
                hgi_id = None
            if not hgi_id and _is_mqtt_url:
                # Extract HGI ID from the mqtt:// URL path
                # (e.g. mqtt://user:pass@host:1883/topic/18:001234)
                import re as _re

                m = _re.search(rf"({HGI_ID_PATTERN})(?:/|$)", _port_name_raw)
                if m and m.group(1) != DEFAULT_HGI_ID:
                    hgi_id = m.group(1)
            if not hgi_id:
                # Fall back to the first accepted HGI in the schema
                # (skip DEFAULT_HGI_ID and _removed_from_pool)
                hgi_id = self.get_primary_hgi_id()
            if not hgi_id:
                # Last resort: use the sentinel.  The pool bridge will
                # still work — it subscribes to wildcard topics and can
                # discover real HGIs.  The sentinel won't appear in the
                # pool UI (filtered out by DEFAULT_HGI_ID check).
                hgi_id = DEFAULT_HGI_ID
            # Also extract the MQTT topic from the URL if not already set
            if not self.options.get(CONF_MQTT_TOPIC) and _is_mqtt_url:
                import re as _re

                # Topic is the path after the host:port, before the HGI ID
                # e.g. mqtt://host:1883/RAMSES/GATEWAY/18:001234 -> RAMSES/GATEWAY
                m = _re.search(
                    rf"mqtt://[^/]+/(.+?)/{HGI_ID_PATTERN}(?:/|$)",
                    _port_name_raw,
                )
                if m:
                    topic = m.group(1).rstrip("/")
                    if topic:
                        self.options[CONF_MQTT_TOPIC] = topic
                        _LOGGER.info(
                            "Extracted MQTT topic '%s' from mqtt:// URL",
                            topic,
                        )
        if hgi_id:
            device_entry = sanitized_known_list.setdefault(hgi_id, {})
            device_entry["class"] = DevType.HGI
            device_entry.setdefault("alias", "ramses_esp")

        if _is_zigbee:
            # ZigbeeTransport — handled natively by transport_factory.
            # No MQTT broker is required; no RamsesMqttBridge is created.
            # hass reaches ZigbeeTransport via app_context (PR #505).
            self._port_name = str(_port_name_raw)
            engine_config = EngineConfig(**engine_kwargs)
            gwy_config = GatewayConfig(engine=engine_config, **gateway_kwargs)

            return Gateway(
                port_name=_port_name_raw,
                config=gwy_config,
                loop=self.hass.loop,
            )

        # Determine if the primary port is a real serial port (not
        # mqtt_ha or mqtt://).  When mqtt_use_ha is True AND the
        # primary is serial, we need a hybrid pool (serial + MQTT).
        _is_primary_serial = isinstance(_port_name_raw, str) and (
            _port_name_raw.startswith("/dev/")
            or _port_name_raw.startswith("socket://")
            or _port_name_raw.startswith("rfc2217://")
        )

        # When mqtt_use_ha is True (either MQTT-only or hybrid), the
        # HA MQTT integration must be available.
        if _is_mqtt_ha and not self.hass.config_entries.async_entries("mqtt"):
            raise ConfigEntryNotReady(
                "Home Assistant MQTT integration is not set up"
            )

        if _is_mqtt_ha and not _is_primary_serial:
            # RamsesMqttBridge path — uses HA MQTT (MQTT-only pool)

            # Retrieve config options
            mqtt_topic = self.options.get(CONF_MQTT_TOPIC, DEFAULT_MQTT_TOPIC)
            # hgi_id was already determined above (with mqtt:// URL parsing).
            # In the _is_mqtt_ha branch it's set from CONF_MQTT_HGI_ID.
            assert hgi_id is not None

            # check for Zigbee additional ports.  When present,
            # use the hybrid pool constructor (MQTT callback + Zigbee
            # transport-driven children) instead of the MQTT-only bridge.
            _additional_ports_mqtt: list[str] = self.options.get(
                CONF_ADDITIONAL_PORTS, []
            )
            _zigbee_additional_mqtt: list[str] = [
                p
                for p in _additional_ports_mqtt
                if isinstance(p, str) and p.startswith("zigbee://")
            ]

            if _zigbee_additional_mqtt:
                # Hybrid pool: MQTT callback children + Zigbee transport
                # children.  The primary is MQTT (callback-driven), so
                # it goes into the MQTT HGI IDs, not the serial ports.
                # The MQTT bridge is created by the hybrid pool
                # constructor (not here) to avoid double-creation.
                schema_pool_hgis_hybrid = self.extract_pool_hgis_from_schema()
                all_hgi_ids_hybrid = [hgi_id] if hgi_id else []
                for extra_hgi in schema_pool_hgis_hybrid:
                    if extra_hgi not in all_hgi_ids_hybrid:
                        all_hgi_ids_hybrid.append(extra_hgi)

                engine_kwargs["hgi_id"] = hgi_id
                self._port_name = str(_port_name_raw or "mqtt")
                self._is_serial_active = False

                pool_constructor = (
                    self._create_hybrid_pool_transport_constructor(
                        port_name=str(_port_name_raw),
                        port_config=PortConfigT(
                            baudrate=115200,
                            dsrdtr=False,
                            rtscts=False,
                            timeout=0,
                            xonxoff=True,
                        ),
                        serial_additional=_zigbee_additional_mqtt,
                        mqtt_hgi_ids=all_hgi_ids_hybrid,
                        primary_hgi_id=None,
                        primary_is_mqtt=True,
                    )
                )
                engine_config = EngineConfig(**engine_kwargs)
                gwy_config = GatewayConfig(
                    engine=engine_config, **gateway_kwargs
                )
                return Gateway(
                    port_name=_port_name_raw or "mqtt",
                    config=gwy_config,
                    loop=self.hass.loop,
                    transport_constructor=pool_constructor,
                )

            # Check for additional configured HGIs from the schema.
            # Always use the pool bridge for MQTT — even with a single
            # HGI, the pool bridge subscribes to the wildcard topic and
            # can discover unknown HGIs via the discovery callback.
            schema_pool_hgis = self.extract_pool_hgis_from_schema()

            # when the primary is serial (not MQTT), the
            # primary HGI ID is NOT an MQTT pool member — it's the
            # serial primary.  Only add schema pool HGIs to the MQTT
            # bridge's configured list.  The serial primary is
            # handled by the serial transport constructor.
            is_primary_serial = isinstance(_port_name_raw, str) and (
                _port_name_raw.startswith("/dev/")
                or _port_name_raw.startswith("socket://")
                or _port_name_raw.startswith("rfc2217://")
            )
            if is_primary_serial:
                all_hgi_ids = list(schema_pool_hgis)
            else:
                all_hgi_ids = [hgi_id] if hgi_id else []
                for extra_hgi in schema_pool_hgis:
                    if extra_hgi not in all_hgi_ids:
                        all_hgi_ids.append(extra_hgi)

            _LOGGER.info(
                "MqttPoolBridge: %d configured HGI(s): %s",
                len(all_hgi_ids),
                all_hgi_ids,
            )
            self.mqtt_bridge = RamsesMqttPoolBridge(
                self.hass,
                mqtt_topic,
                all_hgi_ids,
                discovery_callback=_MqttHgiDiscoveryCallback(self),
                wait_online_timeout=float(
                    self.options.get(
                        CONF_WAIT_ONLINE_TIMEOUT,
                        DEFAULT_WAIT_ONLINE_TIMEOUT,
                    )
                ),
                accepted_hgi_ids=self._get_accepted_hgi_ids(),
            )
            self.entry.async_on_unload(self.mqtt_bridge.close)

            engine_kwargs["hgi_id"] = hgi_id
            _LOGGER.info(
                "MQTT bridge path: engine hgi_id=%s, port_name=%s",
                hgi_id,
                redact_url(_port_name_raw),
            )
            self._port_name = str(_port_name_raw or "mqtt")
            self._is_serial_active = False  # MQTT bridge, not serial

            # if the primary port is serial but we took the
            # MQTT bridge path, mark accepted HGIs as USB-capable.
            # Delay slightly to ensure the config entry store is ready.
            if isinstance(_port_name_raw, str) and (
                _port_name_raw.startswith("/dev/")
                or _port_name_raw.startswith("socket://")
                or _port_name_raw.startswith("rfc2217://")
            ):
                _LOGGER.info("Scheduling serial probe for USB detection in 5s")

                async def _delayed_probe() -> None:
                    await asyncio.sleep(5.0)
                    await self._async_probe_serial_ports(
                        _port_name_raw, self._get_serial_hgi_id(hgi_id)
                    )

                self.hass.async_create_background_task(
                    _delayed_probe(),
                    "ramses_serial_probe",
                )

            engine_config = EngineConfig(**engine_kwargs)
            gwy_config = GatewayConfig(engine=engine_config, **gateway_kwargs)
            return Gateway(
                port_name=_port_name_raw or "mqtt",
                config=gwy_config,
                loop=self.hass.loop,
                transport_constructor=(
                    self.mqtt_bridge.async_transport_factory
                ),
            )

        # Standard Serial/USB setup
        port_name, port_config = extract_serial_port(
            self.options[SZ_SERIAL_PORT]
        )
        self._port_name = str(port_name)
        self._is_serial_active = True  # Serial transport is actually used
        engine_kwargs["port_config"] = port_config

        # when mqtt_use_ha is True and primary is serial, we
        # fell through from the MQTT bridge path.  Set the engine
        # hgi_id so the protocol layer can patch outbound packets
        # correctly (18:000730 <-> real HGI ID).
        if hgi_id and hgi_id != DEFAULT_HGI_ID:
            engine_kwargs["hgi_id"] = hgi_id
            _LOGGER.info(
                "Serial/hybrid path: engine hgi_id=%s, port_name=%s",
                hgi_id,
                redact_url(port_name),
            )

        # schedule serial probe to mark accepted HGIs as
        # USB-capable and set _preferred_type for the primary HGI.
        # This runs in both the serial-only and hybrid paths.
        # Delay slightly to ensure the config entry store is ready.
        _primary_port_for_probe = str(port_name)
        _primary_hgi_for_probe = self._get_serial_hgi_id(
            hgi_id if hgi_id and hgi_id != DEFAULT_HGI_ID else None
        )

        async def _delayed_serial_probe() -> None:
            await asyncio.sleep(5.0)
            await self._async_probe_serial_ports(
                _primary_port_for_probe, _primary_hgi_for_probe
            )

        self.hass.async_create_background_task(
            _delayed_serial_probe(),
            "ramses_serial_probe",
        )

        # Gateway pool (multi-HGI) — issue 1119.
        # When additional_ports is set, OR when the schema has multiple
        # accepted HGIs (18: devices with _owner == root_owner and
        # _class: HGI), use a pooled_transport_factory that wraps the
        # primary port and all additional HGI ports into a single
        # PooledTransport.  The pool handles dedup, RSSI-based routing,
        # and accepted_hgis filtering.
        additional_ports: list[str] = self.options.get(
            CONF_ADDITIONAL_PORTS, []
        )

        # hybrid pool support (serial + MQTT via HA-native bridge).
        # Serial additional ports are transport-driven (serialx).
        # MQTT additional ports are callback-driven via the HA-native
        # RamsesMqttPoolBridge (homeassistant.components.mqtt) — never
        # paho inside HA (issue 1119).
        # Zigbee additional ports are transport-driven (ZigbeeTransport
        # via ZHA/zigpy). They are included in serial_additional because they
        # go through pooled_transport_factory as transport-driven children.
        serial_additional: list[str] = [
            p
            for p in additional_ports
            if isinstance(p, str)
            and not p.startswith("mqtt://")
            and p != "mqtt_ha"
        ]
        mqtt_additional: list[str] = [
            p
            for p in additional_ports
            if isinstance(p, str) and p.startswith("mqtt://")
        ]
        # Schema-derived HGI IDs for the MQTT bridge (HA-native).
        # These are HGI IDs (18:...), not port names — they are
        # callback-driven children via the RamsesMqttPoolBridge.
        # Only include schema HGIs when MQTT is actually configured
        # (mqtt_use_ha, mqtt:// URL, mqtt:// additional ports, or
        # mqtt_hgi_id set to a real HGI — the hybrid pool case where
        # the user has a serial primary + an ESP32 MQTT HGI).
        # Without this gate, stale schema HGIs from a previous MQTT
        # config would trigger MQTT bridge creation even on serial
        # primary with no MQTT broker (issue 1171).
        _mqtt_hgi_id_cfg = self.options.get(CONF_MQTT_HGI_ID)
        _has_mqtt_hgi_id = (
            isinstance(_mqtt_hgi_id_cfg, str)
            and _mqtt_hgi_id_cfg != DEFAULT_HGI_ID
        )
        # Also check if any schema HGI has _preferred_type: "mqtt".
        # When a non-primary HGI switches from USB to MQTT via the
        # pool management UI, its _preferred_type changes to "mqtt"
        # but no mqtt:// URL is added to additional_ports (the MQTT
        # bridge uses the HA MQTT integration's broker).  Without
        # this check, the MQTT bridge would not be created for that
        # HGI (issue 1171).
        _schema_mqtt_preferred: list[str] = []
        _schema = self.entry.options.get(CONF_SCHEMA, {})
        if isinstance(_schema, dict):
            _root_owner = _schema.get(SZ_OWNER)
            for _dev_id, _entry in _schema.items():
                if (
                    is_hgi_id(_dev_id)
                    and _dev_id != DEFAULT_HGI_ID
                    and isinstance(_entry, dict)
                    and _entry.get("_class", "").upper() == DevType.HGI
                    and not _entry.get("_disabled")
                    and not _entry.get("_removed_from_pool")
                    and str(_entry.get("_preferred_type", "")).lower()
                    == "mqtt"
                ):
                    _schema_mqtt_preferred.append(_dev_id)
        _has_mqtt = (
            _is_mqtt_ha
            or bool(mqtt_additional)
            or _has_mqtt_hgi_id
            or bool(_schema_mqtt_preferred)
        )
        # Guard: if MQTT is wanted but the HA MQTT integration is not
        # set up, skip MQTT bridge creation (issue 1171).
        if _has_mqtt and not self.hass.config_entries.async_entries("mqtt"):
            if _has_mqtt_hgi_id and not _is_mqtt_ha and not mqtt_additional:
                _LOGGER.warning(
                    "mqtt_hgi_id=%s is configured but the HA MQTT "
                    "integration is not set up.  MQTT pool bridge "
                    "will not be created — TX will use the serial "
                    "transport only.",
                    _mqtt_hgi_id_cfg,
                )
            _has_mqtt = False
        schema_mqtt_hgis: list[str] = (
            self.extract_pool_hgis_from_schema() if _has_mqtt else []
        )

        # Zigbee additional ports are now supported.
        # ZigbeeTransport uses ZHA's Python APIs directly (zha_gateway,
        # zigpy clusters) and requires the ZHA integration to be set up
        # in the same HA instance.  No MQTT broker is needed for Zigbee.
        zigbee_additional: list[str] = [
            p
            for p in additional_ports
            if isinstance(p, str) and p.startswith("zigbee://")
        ]
        if zigbee_additional:
            _LOGGER.info(
                "Zigbee pool children: %s",
                zigbee_additional,
            )

        # MQTT additional ports (mqtt:// URLs) are not used directly
        # inside HA — they would create paho transports.  Instead, the
        # HGI IDs embedded in those URLs are extracted and routed
        # through the HA-native RamsesMqttPoolBridge as callback-driven
        # children.  This is the no-paho invariant (issue 1119).
        mqtt_hgi_ids_from_urls: list[str] = []
        for mqtt_url in mqtt_additional:
            import re as _re

            m = _re.search(rf"({HGI_ID_PATTERN})(?:/|$)", mqtt_url)
            if m:
                hgi_id = m.group(1)
                if (
                    hgi_id != DEFAULT_HGI_ID
                    and hgi_id not in mqtt_hgi_ids_from_urls
                ):
                    mqtt_hgi_ids_from_urls.append(hgi_id)

        # Combine all MQTT HGI IDs (from schema and from mqtt:// URLs).
        all_mqtt_hgi_ids: list[str] = list(schema_mqtt_hgis)
        for hgi_id in mqtt_hgi_ids_from_urls:
            if hgi_id not in all_mqtt_hgi_ids:
                all_mqtt_hgi_ids.append(hgi_id)

        has_serial_pool = bool(serial_additional)
        has_mqtt_pool = bool(all_mqtt_hgi_ids)

        _LOGGER.debug(
            "Gateway pool check: serial_additional=%s, "
            "mqtt_hgi_ids=%s, port_name=%s",
            serial_additional,
            all_mqtt_hgi_ids,
            redact_url(port_name),
        )

        if has_serial_pool or has_mqtt_pool:
            pool_constructor = self._create_hybrid_pool_transport_constructor(
                port_name=port_name,
                port_config=port_config,
                serial_additional=serial_additional,
                mqtt_hgi_ids=all_mqtt_hgi_ids,
                primary_hgi_id=(
                    hgi_id if hgi_id and hgi_id != DEFAULT_HGI_ID else None
                ),
            )
            engine_config = EngineConfig(**engine_kwargs)
            gwy_config = GatewayConfig(engine=engine_config, **gateway_kwargs)
            return Gateway(
                port_name=port_name,
                config=gwy_config,
                loop=self.hass.loop,
                transport_constructor=pool_constructor,
            )

        engine_config = EngineConfig(**engine_kwargs)
        gwy_config = GatewayConfig(engine=engine_config, **gateway_kwargs)

        return Gateway(
            port_name=port_name,
            config=gwy_config,
            loop=self.hass.loop,
        )

    @callback
    def _async_set_connection_state(self, connected: bool) -> None:
        """Update connection state and log single-event transition.

        :param connected: True if connected to RAMSES gateway, False otherwise.
        :type connected: bool
        :return: None
        :rtype: None
        """
        if self._is_connected == connected:
            return

        # Redact credentials from mqtt:// URLs before logging (security).
        port_name = self._redacted_port_name()
        if connected:
            _LOGGER.info(
                "Connection to RAMSES RF gateway established on %s", port_name
            )
        else:
            _LOGGER.warning(
                "Connection to RAMSES RF gateway lost on %s", port_name
            )

        self._is_connected = connected

    @property
    def is_connected(self) -> bool:
        """Return True if coordinator is connected to the RAMSES transport.

        :return: True if connected, False otherwise.
        :rtype: bool
        """
        return self._is_connected is True

    async def _async_connection_watchdog(self) -> None:
        """Poll the protocol connection state until unload.

        The ramses_tx transports signal loss/recovery through the
        protocol's connection futures (reconnection re-invokes
        connection_made, which creates a fresh loss future).  Polling
        the future state avoids any plumbing into the library and
        tolerates transient MQTT/serial reconnects via the grace logic
        in _process_connection_state.
        """
        while True:
            await asyncio.sleep(_CONN_WATCH_INTERVAL)
            try:
                self._process_connection_state(self.hass.loop.time())
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Connection watchdog tick failed: %s", err)

    def _redacted_port_name(self) -> str:
        """Return the configured port name, redacted for logging."""
        port_name: str = self._port_name or "gateway"
        if isinstance(port_name, str):
            port_name = redact_url(port_name)
        return port_name

    def _process_connection_state(self, now: float) -> None:
        """Reconcile protocol connection state (watchdog tick).

        :param now: Monotonic timestamp of this tick (loop.time()).

        An unexpected drop is silent while recovery is still plausible;
        only a loss persisting past the grace period escalates to the
        "Connection lost" warning.  A drop that recovers within the
        grace period is a hiccup: counted, and logged on recovery with
        the rolling 24 h count.
        """
        if self._shutdown_intentional or self.client is None:
            return
        engine = gateway_engine(self.client)
        proto = getattr(engine, "_protocol", None)
        wait_lost = getattr(proto, "_wait_connection_lost", None)
        if wait_lost is None:
            return

        if wait_lost.done():
            if self._conn_loss_since is None:
                self._conn_loss_since = now
                _LOGGER.debug(
                    "Connection to RAMSES RF gateway interrupted on %s",
                    self._redacted_port_name(),
                )
            elif (
                not self._conn_loss_warned
                and now - self._conn_loss_since >= _CONN_LOSS_GRACE
            ):
                self._conn_loss_warned = True
                # The warning is truthful here: the transport has been
                # down beyond the grace period despite the library's
                # internal reconnect attempts.
                self._async_set_connection_state(False)
        elif self._conn_loss_since is not None:
            duration = now - self._conn_loss_since
            warned = self._conn_loss_warned
            self._conn_loss_since = None
            self._conn_loss_warned = False
            if warned:
                _LOGGER.info(
                    "Connection to RAMSES RF gateway restored on %s "
                    "after %.0f s",
                    self._redacted_port_name(),
                    duration,
                )
                self._async_set_connection_state(True)
            else:
                self._conn_hiccups.append(now)
                _LOGGER.info(
                    "Connection to RAMSES RF gateway recovered on %s "
                    "after %.0f s (brief interruption, %d in last 24 h)",
                    self._redacted_port_name(),
                    duration,
                    self._prune_conn_hiccups(now),
                )

        self._update_hiccup_notification(now)

    def _prune_conn_hiccups(self, now: float) -> int:
        """Drop hiccup timestamps outside the rolling window.

        :param now: Monotonic timestamp of this tick (loop.time()).
        :return: The number of hiccups inside the window.
        :rtype: int
        """
        while self._conn_hiccups and (
            now - self._conn_hiccups[0] > _CONN_HICCUP_WINDOW
        ):
            self._conn_hiccups.popleft()
        return len(self._conn_hiccups)

    def _update_hiccup_notification(self, now: float) -> None:
        """Notify when brief interruptions repeat suspiciously often.

        A repeating hiccup pattern almost always points at the user's
        own hardware or infrastructure, so the notification lists the
        likely causes.  It is dismissed automatically once the rolling
        24 h count decays below the threshold.

        :param now: Monotonic timestamp of this tick (loop.time()).
        """
        count = self._prune_conn_hiccups(now)
        if count >= _CONN_HICCUP_THRESHOLD and not self._conn_hiccup_notified:
            self._conn_hiccup_notified = True
            _LOGGER.warning(
                "Frequent RAMSES RF gateway connection interruptions "
                "(%d in last 24 h) on %s",
                count,
                self._redacted_port_name(),
            )
            async_create_notification(
                self.hass,
                "connection_unstable",
                title="RAMSES RF connection unstable",
                message=(
                    f"The connection to the RAMSES RF gateway on "
                    f"{self._redacted_port_name()} has dropped and "
                    f"recovered {count} times in the last 24 hours.\n\n"
                    "Brief interruptions recover automatically, but a "
                    "repeating pattern usually indicates a hardware or "
                    "infrastructure issue. Check:\n"
                    "- The USB cable, port and power supply of the "
                    "gateway device (try a different port or a powered "
                    "hub)\n"
                    "- USB power-management/autosuspend settings on "
                    "the host\n"
                    "- MQTT broker stability and network reachability "
                    "(when using mqtt://)\n\n"
                    "The notification clears automatically when the "
                    "interruptions stop."
                ),
            )
        elif count < _CONN_HICCUP_THRESHOLD and self._conn_hiccup_notified:
            self._conn_hiccup_notified = False
            async_dismiss_notification(self.hass, "connection_unstable")

    @property
    def learn_lock(self) -> asyncio.Lock:
        """Lock serialising learn sessions across all remote entities."""
        return self._learn_lock

    async def _async_probe_serial_ports(
        self, primary_port: str, primary_hgi_id: str | None = None
    ) -> None:
        """Mark the identified primary HGI as serial-capable.

        :param primary_port: Configured primary serial port.
        :param primary_hgi_id: Identity associated with the primary port.
        """
        if not primary_port or primary_port.startswith("mqtt"):
            return
        primary_hgi_id = primary_hgi_id or self.get_primary_hgi_id()
        if not primary_hgi_id:
            return

        # Mark only the HGI identified on the configured primary port.
        # Other schema HGIs may be remote MQTT nodes and must not be
        # labelled USB-capable merely because a serial primary exists.
        raw_schema = self.entry.options.get(CONF_SCHEMA, {})
        if not isinstance(raw_schema, dict):
            return
        # Deep copy the schema so that async_update_entry detects the
        # changes (shallow copy would modify the original in place,
        # making the new options identical to the old ones).
        schema_dict = deepcopy(raw_schema)
        root_owner = schema_dict.get(SZ_OWNER, "me")
        changed = False
        count = 0
        for dev_id, entry in schema_dict.items():
            if not isinstance(entry, dict):
                continue
            if not is_hgi_id(dev_id):
                continue
            if entry.get("_class", "").upper() != DevType.HGI:
                continue
            if dev_id != primary_hgi_id:
                continue
            # Skip foreign-owned HGIs (different _owner than root).
            hgi_owner = entry.get(SZ_TR_OWNER)
            if hgi_owner is not None and hgi_owner != root_owner:
                continue
            existing = str(entry.get("_comment", "")).lower()
            if "usb" not in existing:
                if "mqtt" in existing:
                    entry["_comment"] = build_hgi_comment(["usb", "mqtt"])
                else:
                    entry["_comment"] = build_hgi_comment(["usb"])
                changed = True
                count += 1
                _LOGGER.info(
                    "SerialProbe: marked %s as USB-capable (was: '%s')",
                    dev_id,
                    existing or "(none)",
                )
            # Set _preferred_type: usb only for accepted HGIs (with
            # _owner) that are the primary HGI AND don't already have
            # a _preferred_type set.  Don't override the user's choice
            # (e.g. if they set _preferred_type: mqtt because the HGI
            # is on a power adapter, not USB).
            if (
                primary_hgi_id
                and dev_id == primary_hgi_id
                and entry.get(SZ_TR_OWNER) is not None
                and entry.get("_preferred_type") is None
            ):
                entry["_preferred_type"] = "usb"
                changed = True
                _LOGGER.info(
                    "SerialProbe: set _preferred_type=usb for primary "
                    "HGI %s (serial primary)",
                    dev_id,
                )
        # Do NOT auto-add USB serial ports to additional_ports.
        # We cannot distinguish HGI dongles from other USB-serial
        # devices (e.g. modbus bridges) by VID/PID alone — they use
        # the same chipset (FTDI, CP2102, CH340).  Auto-adding all USB
        # ports would add non-HGI devices to the pool, causing
        # connection failures and "No such file" errors.
        # Instead, the user manually adds serial ports via the
        # Manage Pool > Add Serial Port flow.  The transport then
        # probes the port with !I — if it responds, the HGI ID is
        # learned and added to the schema as a discovery candidate
        # (no _owner) for the user to review, just like MQTT HGIs.
        # Own-build cases work as long as they run evofw3 (responds
        # to !I).  HGI80 uses SKIP policy but is a known device type.
        if changed:
            new_options = dict(self.entry.options)
            new_options[CONF_SCHEMA] = schema_dict
            self.options = new_options
            # Suppress reload — same pattern as sync_learned_topology.
            # The running coordinator already has the updated options
            # and a reload would be disruptive.  On the next startup,
            # the probe will find all HGIs already have "usb" in
            # _comment and won't trigger another update.
            self.persist_options_no_reload(new_options)
            _LOGGER.info(
                "SerialProbe: marked %d HGI(s) as USB-capable",
                count,
            )

    def _create_hybrid_pool_transport_constructor(
        self,
        *,
        port_name: str,
        port_config: PortConfigT,
        serial_additional: list[str],
        mqtt_hgi_ids: list[str],
        primary_hgi_id: str | None = None,
        primary_is_mqtt: bool = False,
    ) -> Callable[..., Awaitable[Any]]:
        """Create a transport_constructor for a hybrid serial+MQTT pool.

        Serial children (primary + serial additional) are transport-driven
        via ``pooled_transport_factory`` (serialx).  MQTT children are
        callback-driven via the HA-native ``RamsesMqttPoolBridge``
        (``homeassistant.components.mqtt``) — never paho inside HA
        (issue 1119).

        The resulting ``PooledTransport`` has:
        - indices 0..N-1: transport-driven serial children
        - indices N..N+M-1: callback-driven MQTT children (transport=None)

        :param port_name: The primary serial port name.
        :param port_config: The primary port configuration dict.
        :type port_config: PortConfigT
        :param serial_additional: Additional serial port names.
        :param mqtt_hgi_ids: MQTT HGI IDs for callback-driven children.
        :param primary_hgi_id: The primary port's HGI ID if known
            (from config/URL extraction).  Passed as
            ``configured_hgi_id`` so HGI80 devices that can't respond
            to ``!I`` still get a send-ready identity (Gap B, issue 1119).
        :param primary_is_mqtt: When True, the primary is MQTT
            (callback-driven).  Only the Zigbee additional ports go
            into the transport-driven children; the primary HGI ID
            goes into the MQTT callback children instead.
        :returns: An async transport constructor callable.
        """
        # Lazy import — the required pool APIs are available in
        # ramses-rf >= 0.60.6.
        try:
            from ramses_tx.transport import pooled_transport_factory
        except ImportError as err:
            raise ImportError(
                "Gateway pool requires ramses_tx with PooledTransport "
                "support (ramses-rf >= 0.60.6). "
                "Update ramses-rf or remove additional_ports from config."
            ) from err

        # Capture for closure.
        _port_name = port_name
        _port_config = port_config
        _serial_additional = serial_additional
        _mqtt_hgi_ids = mqtt_hgi_ids
        _primary_hgi_id = primary_hgi_id
        _primary_is_mqtt = primary_is_mqtt
        _hass = self.hass
        _self = self

        async def _hybrid_pool_constructor(
            protocol: Any,
            *,
            config: Any,
            extra: dict[str, object] | None = None,
            loop: asyncio.AbstractEventLoop | None = None,
            **kwargs: Any,
        ) -> Any:
            """Create a hybrid PooledTransport (serial + MQTT callback)."""
            # Serial children: primary + serial additional.
            # When primary_is_mqtt, the primary is callback-driven (MQTT),
            # so only the Zigbee additional ports go into transport-driven
            # children.
            if _primary_is_mqtt:
                serial_ports = list(_serial_additional)
            else:
                serial_ports = [_port_name, *_serial_additional]
            all_serial_configs: list[PortConfigT] = [
                deepcopy(_port_config) for _ in serial_ports
            ]

            # Gap A: per-child config overrides for serial children.
            # Serial children use ID_COMMAND signature policy with a 3s
            # startup grace to handle DTR reset on FTDI/nanoCUL/ESP32
            # devices , issue 1119).  ID_COMMAND sends ``!I\r``
            # over serial to discover the HGI ID directly from EEPROM —
            # no RF needed, so it works in multi-HGI pools where RF
            # learning is ambiguous (RF is a shared medium, so every
            # serial child receives packets from every HGI in range).
            # HGI80 devices auto-select SKIP (Gap C) because they can't
            # respond to ``!I`` — this is handled in PortTransport.
            # If ``!I`` fails, PortTransport falls back to
            # ``configured_hgi_id`` (Gap B) or ``_PUZZ`` signature probe.
            #
            # enable_reconnect=True allows USB unplugs to recover
            # transparently without a config-entry reload (issue 1119).
            # configured_hgi_id is set for the primary port when the
            # HGI ID is known from config — this makes HGI80 devices
            # send-ready immediately (Gap B, issue 1119).
            from ramses_tx.transport.base import SignaturePolicy

            if _primary_is_mqtt:
                # Zigbee children: no ID_COMMAND (not serial), no DTR
                # reset.  Use SKIP signature policy — the Zigbee HGI
                # identity is discovered from RF traffic, not !I.
                _base_override: dict[str, object] = {
                    "signature_policy": SignaturePolicy.SKIP,
                    "startup_grace": 3.0,
                    "timeout": 12.0,
                    "enable_reconnect": True,
                }
            else:
                _base_override = {
                    "signature_policy": SignaturePolicy.ID_COMMAND,
                    "startup_grace": 3.0,
                    # ID_COMMAND needs: grace (3s) + !I timeout (2s) +
                    # _PUZZ fallback (3s) = 8s.  The default port
                    # timeout is only 3s, which would time out before
                    # !I is even sent.
                    "timeout": 12.0,
                    "enable_reconnect": True,
                }
            per_child_overrides: list[dict[str, object]] = [
                dict(_base_override) for _ in range(len(serial_ports))
            ]
            # Pass configured_hgi_id for the primary port (index 0)
            # when the HGI ID is known from config.  This makes HGI80
            # devices send-ready without !I or _PUZZ (Gap B).  The
            # resolver prefers the schema's _preferred_type:"usb" HGI —
            # the config-derived primary id may name a remote MQTT
            # gateway whose feed would be wrongly excluded if a serial
            # child claimed it on !I failure.
            if not _primary_is_mqtt:
                _serial_port_count = sum(
                    1
                    for serial_port in serial_ports
                    if not str(serial_port).startswith("zigbee://")
                )
                _serial_hgi_id = _self._get_serial_hgi_id(
                    _primary_hgi_id, _serial_port_count
                )
                if _serial_hgi_id:
                    if _serial_hgi_id != _primary_hgi_id:
                        _LOGGER.info(
                            "Serial primary port: using schema's "
                            "_preferred_type=usb HGI %s as "
                            "configured_hgi_id (configured primary %s "
                            "is a remote MQTT gateway)",
                            _serial_hgi_id,
                            _primary_hgi_id,
                        )
                    per_child_overrides[0]["configured_hgi_id"] = (
                        _serial_hgi_id
                    )

            # MQTT callback-driven children (port names for the pool).
            callback_port_names = [
                f"mqtt_ha://{hgi_id}" for hgi_id in _mqtt_hgi_ids
            ]

            _LOGGER.info(
                "HybridPool: creating pool with %d serial children + "
                "%d MQTT callback children: serial=%s, mqtt=%s",
                len(serial_ports),
                len(callback_port_names),
                [
                    redact_url(p) if isinstance(p, str) else p
                    for p in serial_ports
                ],
                _mqtt_hgi_ids,
            )

            transport = await pooled_transport_factory(
                protocol,
                config=config,
                port_names=[SerPortNameT(p) for p in serial_ports],
                port_configs=all_serial_configs,
                extra=extra,
                loop=loop or _hass.loop,
                callback_port_names=callback_port_names,
                per_child_config_overrides=per_child_overrides,
                accepted_hgis=_self._get_accepted_hgi_ids(),
            )

            # If there are MQTT callback children, create the
            # RamsesMqttPoolBridge and attach it to the pool.
            if _mqtt_hgi_ids:
                from ramses_tx.transport.pooled import PooledTransport

                from .mqtt_pool_bridge import RamsesMqttPoolBridge

                mqtt_topic = _self.options.get(
                    CONF_MQTT_TOPIC, DEFAULT_MQTT_TOPIC
                )
                _self.mqtt_bridge = RamsesMqttPoolBridge(
                    _hass,
                    mqtt_topic,
                    _mqtt_hgi_ids,
                    discovery_callback=_MqttHgiDiscoveryCallback(_self),
                    wait_online_timeout=float(
                        _self.options.get(
                            CONF_WAIT_ONLINE_TIMEOUT,
                            DEFAULT_WAIT_ONLINE_TIMEOUT,
                        )
                    ),
                    accepted_hgi_ids=_self._get_accepted_hgi_ids(),
                )
                _self.entry.async_on_unload(_self.mqtt_bridge.close)

                # Attach the bridge to the existing pool's
                # callback-driven children (after serial children).
                await _self.mqtt_bridge.async_attach_to_pool(
                    cast(PooledTransport, transport),
                    callback_child_start_index=len(serial_ports),
                )

            _self._schedule_zigbee_rejoin(transport)
            return transport

        return _hybrid_pool_constructor

    def _schedule_zigbee_rejoin(self, transport: Any) -> None:
        """Reload the entry once ZHA appears if a zigbee:// child failed.

        A Zigbee pool child can only connect while ZHA is running.  When
        ZHA is unavailable at setup (e.g. its coordinator is offline)
        the child stays dead for the pool's lifetime.  This watcher
        polls for the ZHA gateway and reloads the entry once it appears
        so the child can connect.
        """
        failed = [
            child
            for child in getattr(
                transport, "children", getattr(transport, "_children", ())
            )
            if str(getattr(child, "port_name", "")).startswith("zigbee://")
            and not getattr(child, "callback_driven", False)
            and not child.is_connected
        ]
        if not failed:
            # All zigbee children connected — reset the attempt budget.
            _zigbee_rejoin_attempts.pop(self.entry.entry_id, None)
            return

        attempts = _zigbee_rejoin_attempts.get(self.entry.entry_id, 0)
        if attempts >= _ZIGBEE_REJOIN_MAX_ATTEMPTS:
            _LOGGER.warning(
                "Zigbee pool children still disconnected after %d reload "
                "attempts — giving up until next restart: %s",
                attempts,
                [str(child.port_name) for child in failed],
            )
            return
        existing = getattr(self, "_zigbee_rejoin_task", None)
        if existing is not None and not existing.done():
            _LOGGER.debug(
                "Zigbee rejoin watcher already pending — not scheduling "
                "another (pool recreated while ZHA still down)"
            )
            return

        _zigbee_rejoin_attempts[self.entry.entry_id] = attempts + 1
        _LOGGER.info(
            "Zigbee pool children disconnected — watching for ZHA to "
            "become available, then reloading (attempt %d/%d): %s",
            attempts + 1,
            _ZIGBEE_REJOIN_MAX_ATTEMPTS,
            [str(child.port_name) for child in failed],
        )

        async def _watch() -> None:
            """Poll for the ZHA gateway, then reload the entry once."""
            while True:
                await asyncio.sleep(_ZIGBEE_REJOIN_POLL)
                zha_data = self.hass.data.get(DOMAIN_ZHA)
                gateway = getattr(
                    getattr(zha_data, "gateway_proxy", None),
                    "gateway",
                    None,
                )
                if gateway is not None:
                    break
            _LOGGER.info(
                "ZHA gateway available — reloading entry %s to connect "
                "failed Zigbee pool children",
                self.entry.entry_id,
            )
            await self.hass.config_entries.async_reload(self.entry.entry_id)

        # Use async_create_background_task (not async_create_task): the
        # watch loop runs until ZHA appears, which may be never — a
        # tracked task would block HA's startup wrap-up phase
        # (hass.config.state stays non-RUNNING, so frontend cards latch
        # in "initializing") and delay shutdown.
        task = self.hass.async_create_background_task(
            _watch(), "ramses_cc:zigbee_rejoin_watch"
        )
        self._zigbee_rejoin_task = task

        def _cancel_watcher() -> None:
            """Cancel the watcher on entry unload.

            Must return ``None``: ``_async_process_on_unload`` treats a
            truthy return as a coroutine to await — ``task.cancel()``
            returns ``True``, which would raise ``TypeError`` mid-unload
            and abort the remaining unload callbacks.

            Skips self-cancellation when the unload runs inside this
            very task (the watcher reloads the entry itself) — the
            reload would otherwise die mid-flight.
            """
            if task is not asyncio.current_task():
                task.cancel()

        self.entry.async_on_unload(_cancel_watcher)

    async def _async_stop_client(self) -> None:
        """Safely stop RAMSES client, catching transport exceptions."""
        # Intentional shutdown/reload is not a connection loss (issue
        # ramses-rf/ramses_cc#1433): flag it before teardown so the
        # watchdog stays quiet, and close out the state at info level
        # rather than through the "Connection lost" warning path.
        self._shutdown_intentional = True
        if self._conn_watch_task is not None:
            self._conn_watch_task.cancel()
            self._conn_watch_task = None
        if self._is_connected:
            _LOGGER.info(
                "Connection to RAMSES RF gateway closed on %s "
                "(intentional shutdown or reload)",
                self._redacted_port_name(),
            )
        self._is_connected = False
        self._conn_loss_since = None
        self._conn_loss_warned = False
        if not self.client:
            return

        _LOGGER.debug("Coordinator: Initiating safe shutdown of RAMSES client")
        try:
            # This triggers ramses_tx teardown and logger buffer flushes
            await self.client.stop()
        except SerialException as err:
            _LOGGER.debug(
                "Serial port disconnected or busy during teardown: %s",
                err,
            )
        except (
            _TransportError,
            TimeoutError,
        ) as err:
            _LOGGER.debug(
                "Transport timeout/error during RAMSES client shutdown: %s",
                err,
            )
        except Exception as err:
            _LOGGER.warning(
                "Unexpected error while stopping RAMSES client: %s", err
            )

    async def _async_on_ha_stop(self, _event: Event) -> None:
        """Cancel non-critical tasks when HA stops (issue 802).

        This runs on EVENT_HOMEASSISTANT_STOP, before the 'final writes'
        stage, to cancel lingering pending_timer tasks that would
        otherwise delay shutdown.

        State saving on shutdown is handled by _async_save_on_unload,
        which runs via entry.async_on_unload when HA calls
        async_unload_entry during shutdown.
        """
        _LOGGER.debug("Coordinator: HA stop event, cancelling pending tasks")
        await self.service_handler.async_cleanup()

    def _unregister_schema_updated_callback(self) -> None:
        """Unregister the ramses_rf schema_updated callback (Step 5).

        Called on config entry unload.  Clears the callback so ramses_rf
        doesn't invoke it after the coordinator is gone.  Safe to call
        even if ``self.client`` is already None (e.g. setup failed
        before the gateway was created).
        """
        if self.client:
            self.client.set_schema_updated_callback(None)

    def _on_rf_schema_updated(self, schema: dict[str, Any]) -> None:
        """Handle updated topology or schema callback from ramses_rf (Step 5).

        Registered with ``Gateway.set_schema_updated_callback()`` in
        ``async_start``.  ramses_rf fires this on every successful
        topology mutation (BIND_DEVICE, UPDATE_DEVICE_CLASS,
        UPDATE_TRAITS, CREATE_CONTROLLER, CREATE_CIRCUIT) after
        ``DeviceRegistry.handle_topology_event`` has applied it.

        Debounced: coalesces bursts of topology events (e.g. a discovery
        scan processing many 1FC9 packets, or a multi-zone 000C sequence)
        into a single ``async_save_client_state`` call.  The schema dict
        passed in is intentionally discarded in favour of re-fetching via
        ``self.client.get_state()`` inside the save cycle — keeps a
        single code path and avoids drift between the event schema and
        the state-save schema.

        :param schema: The latest system schema dict from ramses_rf
            (unused here — see note above).
        :type schema: dict[str, Any]
        """
        if self.skip_topology_sync:
            # Coordinator is unloading/reloading — ignore stale events
            # that were in flight before unload set the guard.
            return
        if self._schema_updated_debounce_task is not None:
            self._schema_updated_debounce_task.cancel()
        # Use async_create_background_task (not async_create_task) so the
        # 2-second debounce sleep does not block hass.async_block_till_done()
        # — otherwise every test fixture that casts packets and calls
        # async_block_till_done() pays a ~2s penalty (issue 930).
        self._schema_updated_debounce_task = (
            self.hass.async_create_background_task(
                self._debounced_topology_sync(),
                "ramses_cc:debounced_topology_sync",
            )
        )

    async def _debounced_topology_sync(self) -> None:
        """Trailing-debounce worker for ``_on_rf_schema_updated``.

        Waits ``_SCHEMA_UPDATED_DEBOUNCE`` seconds, then runs a single
        ``async_save_client_state`` cycle.  If a new topology event
        arrives during the wait, the caller cancels this task and
        starts a fresh one — so only the last event in a burst actually
        triggers a save.
        """
        try:
            await asyncio.sleep(_SCHEMA_UPDATED_DEBOUNCE.total_seconds())
        except asyncio.CancelledError:
            # Superseded by a newer event (or cancelled on unload).
            # The caller that cancelled us owns the handle and will
            # either reschedule or leave it cleared.
            return
        # We survived the debounce window without being cancelled —
        # clear the handle and run the save.  A new event arriving
        # after this point will schedule a fresh debounce.
        self._schema_updated_debounce_task = None
        if self.skip_topology_sync:
            return
        # Check for contradiction-based reclassifications in ramses_rf's
        # known_list (e.g. a FAN that is actually a DIS).  ramses_rf
        # updates the known_list class in-memory; we surface it to the
        # discovery manager so the user gets a persistent notification.
        self._check_rf_contradictions()
        await self.async_save_client_state()
        # Topology events may have created/bound new devices — pick them
        # up immediately instead of waiting for the next periodic
        # discovery cycle (issue 1257, owner-gated discovery).
        await self.discover_new_entities()

    def _check_rf_contradictions(self) -> None:
        """Check ramses_rf known_list for contradiction-based class changes.

        ramses_rf's HvacTopologyHandler detects when a device's message
        patterns contradict its known_list class (e.g. a FAN that only
        sends RQ 31DA / I 22F1 is actually a DIS).  It updates the
        known_list class in-memory and emits a topology event.

        This method compares the ramses_rf known_list classes with the
        config entry schema's _class values.  When a mismatch is found,
        it flags ``class_mismatch`` on the discovery manager's device
        metadata so the existing persistent notification system fires.

        This is needed because:
        1. The scan engine does not re-classify known devices
           (``_is_known`` short-circuits re-classification), so the
           scan engine's ``likely_type`` stays frozen at the initial
           (possibly wrong) value.
        2. ramses_rf's HvacTopologyHandler has proper contradiction
           detection with thresholds (3+ non-FAN packets) and _locked
           trait support — much more reliable than the scan engine's
           per-packet _classify.
        """
        if not self.client or not self.discovery_manager:
            return

        # cast(object) — the declared DeviceListT may differ from the
        # runtime shape across ramses_rf versions, so the guards below
        # must stay meaningful to mypy.
        rf_known = cast(object, self.client.config.known_list)
        if not isinstance(rf_known, dict):
            return
        # Use self.entry.options (live) — see _async_discovery_checkpoint.
        config_schema = self.entry.options.get(CONF_SCHEMA, {})
        if not isinstance(config_schema, dict):
            return
        for dev_id, traits in rf_known.items():
            if not isinstance(traits, dict):
                continue
            rf_class = traits.get("class")
            if not isinstance(rf_class, str) or not rf_class:
                continue
            schema_entry = config_schema.get(dev_id)
            if not isinstance(schema_entry, dict):
                continue
            schema_class = schema_entry.get(SZ_TR_CLASS)
            if not isinstance(schema_class, str) or not schema_class:
                continue
            # Skip _faked devices — the integration transmits packets
            # with the device's address as the source, so observed
            # traffic cannot contradict the declared class.
            if schema_entry.get(SZ_TR_FAKED) is True:
                self.discovery_manager.clear_rf_class_mismatch(dev_id)
                continue
            rf_class_norm = _normalize_class_slug(rf_class)
            schema_class_norm = _normalize_class_slug(schema_class)
            # A REM suggestion is compatible with a declared DIS — a
            # display IS a remote plus display requests, so REM-class
            # traffic is a subset of DIS.  Flagging a DIS as REM would
            # be a downgrade, not a mismatch.
            # A FAN suggestion is compatible with a declared CO2 — at
            # the 32: prefix a FAN and a standalone CO2 sensor cannot
            # be distinguished by prefix alone, and a FAN with an
            # integrated CO2 sensor legitimately broadcasts I 1298
            # (ramses_rf issue 1287).  The reverse (rf_suggests=CO2 vs
            # schema=FAN) still flags: I 1298 evidence is definitive.
            classes_compatible = (
                rf_class_norm.upper() == schema_class_norm.upper()
                or (
                    rf_class_norm.upper() == "REM"
                    and schema_class_norm.upper() == "DIS"
                )
                or (
                    rf_class_norm.upper() == "FAN"
                    and schema_class_norm.upper() == "CO2"
                )
            )
            if not classes_compatible:
                # ramses_rf suggests a different class than the schema
                self.discovery_manager.flag_class_mismatch(
                    dev_id,
                    f"schema={schema_class_norm}, rf_suggests={rf_class_norm}",
                )
            else:
                # ramses_rf agrees with the schema again — clear a stale
                # rf_suggests= flag left by an earlier contradiction
                self.discovery_manager.clear_rf_class_mismatch(dev_id)

    async def _async_save_on_unload(self) -> None:
        """Save client state during unload, skipping topology sync.

        During unload (e.g. reload, fresh start), the learned topology from
        the dying coordinator must NOT be written back to the config entry —
        that would overwrite a freshly-cleared schema and defeat the fresh
        start.

        For discovery state: if the schema is empty (full wipe), skip saving
        entirely.  If devices were removed from the schema (per-device
        removal), filter out the removed devices from the discovery state
        so they're re-discovered as NEW after reload.

        IMPORTANT: use self.entry.options (the live config entry options)
        instead of self.options (a stale copy from __init__).  When a config
        flow saves new options and triggers a reload, self.options still
        reflects the OLD options.  Using the stale copy would cause the
        unload to skip saving discovery state even though the schema was
        just updated with accepted devices — the ACCEPTED metadata would
        be lost and devices would re-appear as NEW after reload.
        """
        self.skip_topology_sync = True

        # Step 5: cancel any in-flight debounced topology sync so it
        # doesn't race with this unload save.  The skip_topology_sync
        # guard above would also suppress it, but cancelling is cleaner
        # and avoids a stray async_save_client_state after unload.
        if self._schema_updated_debounce_task is not None:
            self._schema_updated_debounce_task.cancel()
            self._schema_updated_debounce_task = None
        # Same for an in-flight debounced new-device check.
        if self._new_device_debounce_task is not None:
            self._new_device_debounce_task.cancel()
            self._new_device_debounce_task = None

        # Compute the set of device IDs still in the schema.
        # Use entry.options (live) not self.options (stale copy).
        # Use the full extraction that walks all device locations
        # (appliance_control, DHW valves, zones, UFH, orphans, etc.)
        # — the simplified top-level-only extraction misses devices
        # nested inside TCS structures, causing their ACCEPTED metadata
        # to be filtered out during save and re-notified after reload
        # (ramses-rf/ramses_cc#917).
        schema = self.entry.options.get(CONF_SCHEMA, {})
        schema_device_ids = RamsesCoordinator.extract_schema_device_ids(schema)

        if not schema_device_ids:
            # Schema is empty (full wipe) — don't save discovery state at all
            self._skip_discovery_save = True
        else:
            # Per-device removal — filter discovery state during save
            self._discovery_filter_ids = schema_device_ids

        try:
            await self.async_save_client_state()
        finally:
            self.skip_topology_sync = False
            self._skip_discovery_save = False
            self._discovery_filter_ids = None

    async def async_save_client_state(self, _: dt | None = None) -> None:
        """Save the current state of the RAMSES client to persistent storage.

        :param _: Optional datetime argument from async_track_time_interval.
        """
        if not self.client:
            _LOGGER.debug("Cannot save state: Client not initialized")
            return

        # Support both async (new) and sync (old) client.get_state()
        result: Any = self.client.get_state()

        if inspect.isawaitable(result):
            schema, packets = await result
        else:
            schema, packets = result

        _LOGGER.info("Saving the client state cache (packets, schema)")

        # Sync learned topology from ramses_rf back to the config entry.
        # The learned schema (from gateway.schema()) may have richer topology
        # (zones, bindings) than the config entry schema. If so, write back.
        # Skip during unload (fresh start / reload) so we don't overwrite a
        # freshly-cleared schema with stale learned topology.
        if not self.skip_topology_sync:
            # Use self.entry.options (live) not self.options (stale copy
            # from __init__).  When the user adds _class via the
            # review_discovered form, the config entry is updated but the
            # reload is suppressed.  Using the stale copy here would cause
            # sync_learned_topology to overwrite the user's _class changes
            # with the stale schema (missing _class), re-triggering the
            # missing_class loop on every checkpoint (issue 984).
            config_schema = self.entry.options.get(CONF_SCHEMA, {})
            # Refresh device_comments with latest scan engine zone bindings.
            # Scan engine may have learned zone_index from broadcast traffic
            # (where dst is --:------) not captured when first accepted.
            # Ensures sync_learned_topology has up-to-date zone info.
            comments_refreshed = False
            if self.discovery_manager and isinstance(config_schema, dict):
                existing_comments = config_schema.get(SZ_DEVICE_COMMENTS, {})
                if isinstance(existing_comments, dict):
                    refreshed = self.discovery_manager.refresh_device_comments(
                        existing_comments, config_schema
                    )
                    if refreshed is not existing_comments:
                        config_schema = dict(config_schema)
                        config_schema[SZ_DEVICE_COMMENTS] = refreshed
                        comments_refreshed = True
            _LOGGER.debug(
                "sync_learned_topology: config_schema=%s", config_schema
            )
            _LOGGER.debug("sync_learned_topology: learned_schema=%s", schema)
            # Build scan_codes map for DHW valve inference (13: devices
            # that send 1100 are boiler relays, not zone actuators)
            scan_codes: dict[str, list[str]] = {}
            scan_domain_ids: dict[str, tuple[str | None, bool]] = {}
            if self.discovery_manager:
                sc = self.discovery_manager.get_scan_codes()
                if isinstance(sc, dict):
                    scan_codes = sc
                sdi = self.discovery_manager.get_scan_domain_ids()
                if isinstance(sdi, dict):
                    scan_domain_ids = sdi
            _LOGGER.debug("sync_learned_topology: scan_codes=%s", scan_codes)
            _LOGGER.debug(
                "sync_learned_topology: scan_domain_ids=%s", scan_domain_ids
            )
            # Devices the user removed or discarded via discovery must not
            # be re-placed either — that status is persisted in discovery
            # metadata, so it survives restarts unlike removed_devices
            # (issue 1238).
            blocked_devices = set(self.removed_devices)
            if self.discovery_manager:
                blocked_devices |= self.discovery_manager.get_blocked_ids()
            _LOGGER.info(
                "sync_learned_topology: removed_devices=%s",
                blocked_devices,
            )
            enriched = sync_learned_topology(
                config_schema,
                schema,
                scan_codes=scan_codes,
                scan_domain_ids=scan_domain_ids,
                removed_devices=blocked_devices,
                active_hgi_id=self.active_hgi_id,
            )
            _LOGGER.debug("sync_learned_topology: enriched=%s", enriched)
            if enriched is not None:
                # Backup before SSOT trait migration (known_list)
                # Only needed if user still has a known_list with traits
                # traits already in schema via v2→v3 migration.
                # Sync learned commands from .storage[remotes] into schema
                # _commands (Phase 3a SSOT migration for commands).
                # Backup first if we have remotes not yet migrated.
                if self.remotes:
                    has_unmigrated = any(
                        SZ_TR_COMMANDS
                        not in (e if isinstance(e, dict) else {})
                        for dev_id, e in enriched.items()
                        if dev_id in self.remotes and self.remotes.get(dev_id)
                    )
                    if has_unmigrated:
                        await self.store.async_save_backup(
                            enriched,
                            {},  # known_list removed in
                            reason="ssot_phase3a",
                        )
                    enriched = self._sync_remotes_to_schema(
                        enriched, self.remotes, self._devices_with_commands
                    )
                # Phase 3b: migrate REM _commands (packet strings) to FAN
                # _commands (dict templates).  REM entries are kept for
                # backward compatibility (downgrade path).
                enriched = self._migrate_rem_commands_to_fan(enriched)
                # Validate the stripped schema against ramses_rf's strict
                # validator before saving.  This catches root-level _ traits
                # or invalid device IDs early, instead of failing silently
                # when ramses_rf rejects the schema on the next reload.
                #
                # If validation fails, log the error and skip the config
                # entry update — saving an invalid schema would cause a
                # reload failure on the next restart.  The current config
                # entry schema stays as-is (stale but valid) rather than
                # being overwritten with an invalid one.  The rest of the
                # save cycle (packets, remotes, discovery state) continues.
                validation_ok = True
                try:
                    self._validate_schema_for_ramserf(enriched)
                except ValueError as err:
                    _LOGGER.error(
                        "Schema validation failed during save cycle — "
                        "skipping topology sync to avoid corrupting the "
                        "config entry: %s",
                        err,
                    )
                    validation_ok = False
                if validation_ok:
                    _LOGGER.info(
                        "Learned topology is richer than config, syncing back"
                    )
                    new_options = dict(self.entry.options)
                    new_options[CONF_SCHEMA] = enriched
                    self.options = new_options
                    # Suppress the reload that async_update_entry would
                    # trigger, since the running coordinator already has the
                    # updated options and a reload would tear down the
                    # transport while pending _send_cmd tasks are still in
                    # flight (causing lingering tasks).
                    #
                    # NOTE: async_update_entry schedules the update listener
                    # as an async task.  persist_options_no_reload counts
                    # each real update so the queued listener run skips the
                    # reload — no timing window to expire (issue 1279).
                    self.persist_options_no_reload(new_options)
            elif comments_refreshed:
                # No topology changes (enriched is None), but the scan engine
                # captured new zone bindings in device_comments.  Persist the
                # updated comments so they survive to the next sync cycle —
                # otherwise sync_learned_topology step 0b never sees the zone
                # info and can't create zones from broadcast traffic.
                _LOGGER.info(
                    "No topology changes, but device_comments refreshed "
                    "from scan engine — persisting updated comments"
                )
                # Also sync remotes to schema _commands (Phase 3a migration).
                # This runs even when topology isn't richer, so commands from
                # .storage[remotes] or known_list[commands] are migrated to
                # schema _commands on every save cycle.
                config_schema = self._sync_remotes_to_schema(
                    config_schema, self.remotes, self._devices_with_commands
                )
                # Phase 3b: also migrate REM → FAN dict templates
                config_schema = self._migrate_rem_commands_to_fan(
                    config_schema
                )
                new_options = dict(self.entry.options)
                new_options[CONF_SCHEMA] = config_schema
                self.options = new_options
                self.persist_options_no_reload(new_options)
            else:
                # No topology changes and no comments refreshed, but we
                # still need to sync remotes to schema _commands (Phase 3a
                # migration).  This ensures commands from .storage[remotes]
                # or known_list[commands] are migrated even when the learned
                # topology matches the config.
                if self.remotes:
                    migrated_schema = self._sync_remotes_to_schema(
                        config_schema,
                        self.remotes,
                        self._devices_with_commands,
                    )
                    # Phase 3b: also migrate REM → FAN dict templates
                    migrated_schema = self._migrate_rem_commands_to_fan(
                        migrated_schema
                    )
                    if migrated_schema is not config_schema:
                        _LOGGER.info(
                            "No topology changes, but remotes synced to "
                            "schema _commands — persisting"
                        )
                        new_options = dict(self.entry.options)
                        new_options[CONF_SCHEMA] = migrated_schema
                        self.options = new_options
                        try:
                            self.persist_options_no_reload(new_options)
                        except Exception as err:
                            _LOGGER.debug(
                                "Failed to persist remotes sync to schema: %s",
                                err,
                            )
        else:
            # During unload: save the config schema (not the learned schema)
            # to .storage, so the cached schema doesn't override a freshly-
            # cleared config schema on the next restart.  The learned schema
            # from the dying coordinator is stale topology that the user may
            # have just cleared — it must not survive in the cache.
            # Use self.entry.options (live) — see _async_discovery_checkpoint.
            schema = self.entry.options.get(CONF_SCHEMA, {})

        # Update _devices_with_commands to reflect the current schema state.
        # This tracks which devices have _commands so that on the next save
        # cycle, _sync_remotes_to_schema can skip devices that previously
        # had _commands but no longer do (user deletion → no resurrection).
        current_schema = self.entry.options.get(CONF_SCHEMA, {})
        if isinstance(current_schema, dict):
            self._devices_with_commands = {
                dev_id
                for dev_id, entry in current_schema.items()
                if isinstance(entry, dict) and SZ_TR_COMMANDS in entry
            }

        # Explicit intermediate dict to solve 'Never is not iterable'
        # Use _commands_for_save (includes _comment metadata) instead of
        # _commands (which has metadata stripped by _split_commands)
        remotes_from_entities: dict[str, Any] = {
            k: getattr(v, "_commands_for_save", getattr(v, "_commands", {}))
            for k, v in self.entities.items()
            if hasattr(v, "_commands")
        }
        remotes = self.remotes | remotes_from_entities

        discovery_state = None
        if not self._skip_discovery_save:
            discovery_state = (
                self.discovery_manager.export_state()
                if self.discovery_manager
                else getattr(self, "_cached_discovery_state", None)
            )
            # If a filter is set (per-device removal during unload), remove
            # devices not in the schema from the discovery state so they
            # are re-discovered as NEW after reload.
            if discovery_state and self._discovery_filter_ids is not None:
                import json as _json

                devices = discovery_state.get("devices", {})
                # Only ACCEPTED metadata is schema-dependent: a device the
                # user removed from the schema must lose that status and
                # re-discover as NEW.  Every other status is a user
                # decision or observation that must survive the reload —
                # DISCARDED/REMOVED tombstones (spam prevention), NEW
                # (else the device is re-notified, and unprotected against
                # auto-placement by topology sync), LOST.  Dropping them
                # here is why discarded/new devices came back as new
                # after every reload (issue 1523).
                keep_ids = {
                    dev_id
                    for dev_id, meta in devices.items()
                    if dev_id in self._discovery_filter_ids
                    or meta.get("status") != DiscoveryStatus.ACCEPTED
                }
                discovery_state["devices"] = {
                    dev_id: meta
                    for dev_id, meta in devices.items()
                    if dev_id in keep_ids
                }

                # Filter scan_state with the same keep-set (scan entries
                # carry no status of their own).
                scan_state = discovery_state.get("scan_state", "")
                if scan_state:
                    try:
                        scan_data = _json.loads(scan_state)
                        scan_data["devices"] = [
                            d
                            for d in scan_data.get("devices", [])
                            if d.get("device_id") in keep_ids
                        ]
                        discovery_state["scan_state"] = _json.dumps(scan_data)
                    except (ValueError, KeyError):
                        pass  # corrupt scan_state, leave as-is

        # Keep removal tombstones out of the persistent cache.  This
        # includes composite zone/DHW/circuit IDs that top-level SSOT
        # filtering cannot identify after restart.  Runtime tombstones are
        # empty after a restart, so also apply the persisted tombstones
        # from the config schema.
        removed_device_ids = set(self.removed_devices)
        for options in (self.options, self.entry.options):
            config_schema = options.get(CONF_SCHEMA)
            if isinstance(config_schema, dict):
                removed_device_ids.update(removed_child_ids(config_schema))
        if removed_device_ids and isinstance(schema, dict):
            for device_id in sorted(removed_device_ids):
                schema = remove_device_from_schema(schema, device_id)
                schema.pop(device_id, None)
                if schema.get(SZ_MAIN_TCS) == device_id:
                    schema.pop(SZ_MAIN_TCS, None)

        _LOGGER.info(
            "Saving state: discovery_manager=%s, cached=%s, devices=%d",
            bool(self.discovery_manager),
            bool(getattr(self, "_cached_discovery_state", None)),
            len(discovery_state.get("devices", {})) if discovery_state else 0,
        )

        await self.store.async_save(schema, packets, remotes, discovery_state)

    def get_device(self, device_id: str) -> Device | None:
        """Get a device by ID."""
        if device := next(
            (d for d in self.devices if d.id == device_id), None
        ):
            return device
        if self.client and hasattr(self.client, "device_registry"):
            return self.client.device_registry.device_by_id.get(
                DeviceIdT(device_id)
            )
        return None

    # Backward-compat alias: ramses_extras still calls _get_device()
    _get_device = get_device

    def async_register_platform(
        self,
        platform: EntityPlatform,
        add_new_devices: Callable[[RamsesRFEntity], None],
    ) -> None:
        """Register a platform that has entities with the coordinator.

        :param platform: The HA platform instance (e.g. climate, sensor).
        :param add_new_devices: Callback to add new devices to HA.
        """
        platform_str = str(getattr(platform, "domain", platform))
        _LOGGER.debug("Registering platform %s", platform_str)

        if platform_str not in self.platforms:
            self.platforms[platform_str] = []
        self.platforms[platform_str].append(platform)

        _LOGGER.debug(
            "Connecting signal for platform %s: %s",
            platform_str,
            SIGNAL_NEW_DEVICES.format(platform_str),
        )

        self.entry.async_on_unload(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_NEW_DEVICES.format(platform_str),
                add_new_devices,
            )
        )

    async def _async_setup_platform(self, platform: str) -> bool:
        """Set up a platform and return True if successful."""
        if platform not in self._platform_setup_tasks:
            self._platform_setup_tasks[platform] = self.hass.async_create_task(
                self.hass.config_entries.async_forward_entry_setups(
                    self.entry, [platform]
                )
            )
        try:
            await self._platform_setup_tasks[platform]
            _LOGGER.debug("Platform setup completed for %s", platform)
            return True
        except Exception as err:
            _LOGGER.error(
                "Error setting up %s platform: %s",
                platform,
                str(err),
                exc_info=True,
            )
            return False

    async def async_unload_platforms(self) -> bool:
        """Unload all platforms associated with this integration.

        :return: True if all platforms unloaded successfully.
        """
        # Cancel pending service handler tasks and scheduled callbacks
        await self.service_handler.async_cleanup()

        tasks: list[Coroutine[Any, Any, bool]] = [
            self.hass.config_entries.async_forward_entry_unload(
                self.entry, platform
            )
            for platform, task in self._platform_setup_tasks.items()
            if not task.cancel()
        ]
        result = all(await asyncio.gather(*tasks))
        _LOGGER.debug("Platform unload completed with result: %s", result)
        return result

    async def _async_update_device(self, device: RamsesRFEntity) -> None:
        """Update device information in the device registry.

        :param device: The RamsesRF entity to update.
        :type device: RamsesRFEntity
        :return: None
        :rtype: None
        """
        # Safely resolve device name, handling properties, methods, coroutines
        device_name: str | None = None
        name_attr = getattr(device, SZ_NAME, None)

        if name_attr:
            raw_name = name_attr
            if callable(raw_name):
                with suppress(TypeError):
                    raw_name = raw_name()

            if inspect.isawaitable(raw_name):
                raw_name = await raw_name

            device_name = str(raw_name) if raw_name else None

        suggested_area: str | None = None

        # Fallback names if the device doesn't supply a valid one
        # device.model is the 10E0 description, read from cached entity
        # state (None until a 10E0 packet is received).
        description: str | None = getattr(device, "model", None)
        if not isinstance(description, str) or not description:
            description = None

        if isinstance(device, UfhCircuit):
            zone_friendly_name: str | None = None
            if device.zone is not None:
                raw_zone_name = getattr(device.zone, SZ_NAME, None)
                if callable(raw_zone_name):
                    with suppress(TypeError):
                        raw_zone_name = raw_zone_name()
                if inspect.isawaitable(raw_zone_name):
                    raw_zone_name = await raw_zone_name
                zone_friendly_name = (
                    str(raw_zone_name) if raw_zone_name else None
                )

            if zone_friendly_name:
                device_name = (
                    f"{zone_friendly_name} Circuit {device.ufh_index}"
                )
                model = (
                    f"UFH Circuit {device.ufh_index} ({zone_friendly_name})"
                )
                suggested_area = zone_friendly_name
            else:
                device_name = f"UFH Circuit {device.id}"
                model = f"UFH Circuit {device.ufh_index}"
        elif isinstance(device, Zone):
            if not device_name:
                child_id: str = getattr(
                    device,
                    "zone_index",
                    getattr(device, "_child_id", ""),
                )
                with suppress(ValueError):
                    device_name = f"Zone {int(child_id, 16)}"
                if not device_name:
                    device_name = f"Zone {child_id}"
            model = description or device_slug(device)
        elif (
            isinstance(device, (System, Controller))
            or device_slug(device) == DevType.CTL
        ):
            if not device_name:
                device_name = f"Controller {device.id}"
            model = description or "Controller"
        elif not device_name:
            if device_slug(device):
                device_name = f"{device_slug(device)} {device.id}"
            else:
                device_name = str(device.id)

            model = description or device_slug(device)
        else:
            model = description or device_slug(device)

        device_registry = dr.async_get(self.hass)

        parent_ramses_device: RamsesRFEntity | None = None
        if isinstance(device, Zone) and device.tcs:
            parent_ramses_device = device.tcs
        elif isinstance(device, UfhCircuit) and device.ufc:
            parent_ramses_device = device.ufc

        if hasattr(dr, "ChildDeviceInfo") and parent_ramses_device is not None:
            parent_ramses_id = str(parent_ramses_device.id)
            parent_entry = device_registry.async_get_device_by_identifier(
                (DOMAIN, parent_ramses_id), self.entry.entry_id
            )
            if parent_entry is None:
                await self._async_update_device(parent_ramses_device)
                parent_entry = device_registry.async_get_device_by_identifier(
                    (DOMAIN, parent_ramses_id), self.entry.entry_id
                )

            if parent_entry is not None:
                _LOGGER.info(
                    "CHILD %s parent_device_id SET to %s",
                    model or device_name,
                    parent_entry.id,
                )
                child_kwargs: dict[str, Any] = {}
                if suggested_area is not None:
                    child_kwargs["suggested_area"] = suggested_area
                child_info = dr.ChildDeviceInfo(
                    identifiers={(DOMAIN, str(device.id))},
                    name=device_name,
                    parent_device_id=parent_entry.id,
                    **child_kwargs,
                )

                if self.device_info_cache.get(str(device.id)) == child_info:
                    return

                self.device_info_cache[str(device.id)] = child_info
                device_registry.async_get_or_create_child(
                    config_entry_id=self.entry.entry_id,
                    **_device_info_kwargs(child_info),
                )
                return

            _LOGGER.warning(
                "Parent device %s could not be registered for child %s",
                parent_ramses_id,
                device.id,
            )

        # Conditionally assemble kwargs to protect HA TypedDict strict checks
        kwargs: dict[str, Any] = {}
        if suggested_area is not None:
            kwargs["suggested_area"] = suggested_area

        # Backward compatibility for HA < 2026.9 without ChildDeviceInfo
        if not hasattr(dr, "ChildDeviceInfo"):
            via_device: tuple[str, str] | None = None
            if parent_ramses_device is not None:
                via_device = (DOMAIN, str(parent_ramses_device.id))
            elif isinstance(device, Child) and getattr(
                device, "parent", getattr(device, "_parent", None)
            ):
                parent = getattr(
                    device, "parent", getattr(device, "_parent", None)
                )
                child_parent_id = (
                    getattr(parent, "id", None) if parent else None
                )
                if child_parent_id:
                    via_device = (DOMAIN, str(child_parent_id))
            elif isinstance(device, DeviceHvac) and device_parent_fan(device):
                parent_fan = device_parent_fan(device)
                parent_fan_id = (
                    getattr(parent_fan, "id", None) if parent_fan else None
                )
                if parent_fan_id:
                    via_device = (DOMAIN, str(parent_fan_id))

            if via_device is not None:
                kwargs["via_device"] = via_device

        device_info = DeviceInfo(
            identifiers={(DOMAIN, str(device.id))},
            name=device_name,
            manufacturer=None,
            model=model,
            serial_number=str(device.id),
            **kwargs,
        )

        if self.device_info_cache.get(str(device.id)) == device_info:
            return

        self.device_info_cache[str(device.id)] = device_info

        device_registry.async_get_or_create(
            config_entry_id=self.entry.entry_id,
            **_device_info_kwargs(device_info),
        )

    async def _async_update_data(self) -> None:
        """Fetch data from the RAMSES RF client."""
        _LOGGER.debug("Coordinator: _async_update_data called (Heartbeat)")
        if not self.client:
            _LOGGER.debug(
                "Coordinator: (_async_update_data) Client None, skip update"
            )
            return None

        # Auto-accept the primary serial HGI as a pool member.
        # The primary HGI is discovered at runtime via the serial probe
        # (!I or _PUZZ).  If it's in the schema without _owner, set
        # _owner so it appears as an accepted pool member (issue 1171).
        self._auto_accept_primary_hgi()

        # Gateway health check: use ramses_rf's Gateway.is_active (SSOT)
        # to detect if the gateway has stopped receiving messages.
        # Creates a persistent notification so the user knows the
        # gateway is offline rather than wondering why entities have
        # no values.
        await self._check_gateway_health()

        # Coordinator only updates existing entities. If ramses_rf pushes
        # updates via callbacks, logic here is minimal. Poll values here
        # if needed.

        return None

    async def _check_gateway_health(self) -> None:
        """Check gateway health via ramses_rf's is_active and notify.

        Uses the gateway's ``is_active`` property (SSOT) which compares
        the last message timestamp against ``message_timeout`` (10 min
        default, configurable via ``gateway_timeout``).  Creates a
        persistent notification when the gateway goes inactive and
        dismisses it when it recovers.

        Skips the first few checks to avoid a false "offline" alarm
        during startup (is_active returns False before any packets
        have arrived).
        """
        gateway: Gateway | None = self.client
        if gateway is None or gateway.hgi is None:
            return

        # If the user has disabled the gateway-offline notification,
        # skip the health check entirely.  This is useful for networks
        # with very low traffic (e.g. a single PIV fan) where the
        # gateway is routinely inactive between packets.
        advanced = self.options.get(CONF_ADVANCED_FEATURES, {})
        if not advanced.get(CONF_GATEWAY_OFFLINE_NOTIFY, True):
            return

        # Grace period: skip the first 3 checks (covers ~3 minutes
        # at default scan_interval=60s) to allow the first packets
        # to arrive before declaring the gateway offline.
        self._health_check_count += 1
        if self._health_check_count <= 3:
            return

        try:
            is_active = await gateway.hgi.is_active()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Gateway health check failed: %s", err)
            return

        # is_active can return None (unknown — no packets received yet).
        # Treat None as "not offline" to avoid false alarms during startup
        # or after a reconnect before the first packet arrives.
        if is_active is False and not self._gateway_offline_notified:
            self._gateway_offline_notified = True
            timeout_mins = int(
                gateway.hgi.message_timeout.total_seconds() / 60
            )
            _LOGGER.warning(
                "Gateway appears offline: no packets received for %d+ min(s)",
                timeout_mins,
            )
            async_create_notification(
                self.hass,
                "gateway_offline",
                title="Gateway offline",
                message=(
                    f"The gateway has not received RF packets for "
                    f"{timeout_mins}+ minutes.\n\n"
                    "Entity values may be stale or unavailable. "
                    "Check:\n"
                    "- The ramses_esp / HGI80 device is powered and "
                    "connected\n"
                    "- The MQTT broker is reachable\n"
                    "- The gateway is publishing to the expected topic"
                    "\n\n"
                    "The notification will clear automatically when "
                    "packets resume."
                ),
            )
        elif is_active and self._gateway_offline_notified:
            self._gateway_offline_notified = False
            async_dismiss_notification(self.hass, "gateway_offline")
            _LOGGER.info("Gateway back online: packets received again")

    async def _async_discovery_task(self, _now: dt | None = None) -> None:
        """Execute periodic discovery task from the interval listener."""
        try:
            await self.discover_new_entities()
        except Exception as err:
            _LOGGER.error("Discovery error: %s", err, exc_info=True)

    async def discover_new_entities(self) -> None:
        """Discover new devices in the client and register them with HA."""
        if not self.client:
            return

        gateway: Gateway = self.client

        active_hgi_id = self.active_hgi_id
        if (
            isinstance(active_hgi_id, str)
            and _DEVICE_ID_RE.match(active_hgi_id)
            and active_hgi_id not in gateway.device_registry.device_by_id
        ):
            with suppress(Exception):
                gateway.device_registry.get_device(active_hgi_id)

        # Ensure the active HGI and all connected serial pool HGIs are
        # in the ramses_rf known_list at runtime.  Serial HGIs are
        # discovered at runtime via the !I/_PUZZ signature probe — after
        # the Gateway is already created.  Without this, ramses_rf's
        # device_id filter rejects packets from and commands via the
        # serial HGI ("FILTER EXCEPTION" / "Command excluded by
        # device_id filter", issue 1185 / silverrailscolo PR 1183).
        try:
            gwy_cfg = gateway.config
            if hasattr(gwy_cfg, "known_list"):
                # Add the active HGI
                if (
                    isinstance(active_hgi_id, str)
                    and is_hgi_id(active_hgi_id)
                    and active_hgi_id != DEFAULT_HGI_ID
                    and active_hgi_id not in gwy_cfg.known_list
                ):
                    gwy_cfg.known_list[active_hgi_id] = {"class": DevType.HGI}
                    _LOGGER.info(
                        "Active HGI %s added to ramses_rf known_list "
                        "at runtime (prevents filter exception)",
                        active_hgi_id,
                    )
                # Add all connected serial pool child HGIs
                tpt = engine_transport(gateway)
                for child in getattr(
                    tpt, "children", getattr(tpt, "_children", ())
                ):
                    child_hgi = getattr(child, "hgi_id", None)
                    is_callback = getattr(child, "callback_driven", False)
                    if (
                        child_hgi
                        and not is_callback
                        and isinstance(child_hgi, str)
                        and is_hgi_id(child_hgi)
                        and child_hgi != DEFAULT_HGI_ID
                        and child_hgi not in gwy_cfg.known_list
                    ):
                        gwy_cfg.known_list[child_hgi] = {"class": DevType.HGI}
                        _LOGGER.info(
                            "Pool child HGI %s added to "
                            "ramses_rf known_list at runtime "
                            "(prevents filter exception)",
                            child_hgi,
                        )
        except Exception:  # noqa: BLE001
            pass

        # if the serial primary discovered its HGI ID and
        # that HGI is also in the MQTT pool, exclude it from the MQTT
        # bridge to avoid duplicate packet ingestion (hybrid pool).
        # Only do this when the serial transport is actually active —
        # in an MQTT-only setup (or when the serial port doesn't
        # exist), the active HGI is an MQTT child and must NOT be
        # excluded from its own pool.
        #
        # Issue 1185: in a multi-serial pool (e.g. HGI80 + ESP32 on
        # USB), ALL serial HGIs must be excluded from MQTT, not just
        # the active one.  Otherwise the additional serial HGI's MQTT
        # packets are not skipped, causing duplicate ingestion.
        if (
            self._is_serial_active
            and self.mqtt_bridge is not None
            and hasattr(self.mqtt_bridge, "exclude_hgi_id")
        ):
            # Collect all serial HGI IDs from the pool children.
            # Serial children have a non-None transport_obj and are
            # not callback-driven.  Their HGI may be learned from
            # traffic (SKIP signature policy) or set at creation.
            serial_hgi_ids: set[str] = set()
            # Check pool children for learned HGI IDs.  The pool-wide
            # active_hgi_id may belong to an MQTT child when the serial
            # child is anonymous, so it is not serial identity evidence.
            # Only include *connected* serial children — a disconnected
            # child's HGI should be un-excluded from MQTT so its
            # packets can flow via MQTT again (issue 1185).
            serial_child_pkts: dict[str, int] = {}
            try:
                gwy2: Gateway = self.client
                tpt = engine_transport(gwy2)
                for child in getattr(
                    tpt, "children", getattr(tpt, "_children", ())
                ):
                    child_hgi = getattr(child, "hgi_id", None)
                    is_callback = getattr(child, "callback_driven", False)
                    is_connected = getattr(child, "is_connected", False)
                    pkts = getattr(child, "pkts_received", 0) or 0
                    if (
                        child_hgi
                        and not is_callback
                        and isinstance(child_hgi, str)
                        and is_connected
                    ):
                        serial_hgi_ids.add(child_hgi)
                        serial_child_pkts[child_hgi] = pkts
            except Exception:  # noqa: BLE001
                pass

            # Build schema updates in a single deepcopy pass, then
            # call async_update_entry once after the loop (issue 1171).
            raw_schema = self.entry.options.get(CONF_SCHEMA, {})
            schema_needs_update = False
            if isinstance(raw_schema, dict):
                schema_dict = deepcopy(raw_schema)
            else:
                schema_dict = {}
            root_owner = schema_dict.get(SZ_OWNER)
            usb_preferred_hgis = {
                dev_id
                for dev_id, entry in schema_dict.items()
                if root_owner is not None
                and is_hgi_id(dev_id)
                and dev_id != DEFAULT_HGI_ID
                and isinstance(entry, dict)
                and entry.get("_class", "").upper() == DevType.HGI
                and entry.get(SZ_TR_OWNER) == root_owner
                and not entry.get("_disabled")
                and not entry.get("_removed_from_pool")
                and str(entry.get("_preferred_type", "")).lower() == "usb"
            }
            for hgi_id_to_exclude in serial_hgi_ids:
                if hgi_id_to_exclude in self._excluded_serial_hgi_ids:
                    continue
                # A received packet proves only that the serial radio is
                # alive; it does not verify the child's HGI identity.  RF
                # packets are a shared medium and usually originate from
                # other device types.  Require both live serial RX and an
                # explicit, accepted _preferred_type:usb schema mapping
                # before allowing this child to mask the same HGI's MQTT
                # feed.  Otherwise deduplication is safer than exclusion.
                child_pkts = serial_child_pkts.get(hgi_id_to_exclude, 0)
                if child_pkts == 0:
                    _LOGGER.debug(
                        "Not excluding HGI %s from MQTT pool: its serial "
                        "child has delivered no packets yet",
                        hgi_id_to_exclude,
                    )
                    continue
                if hgi_id_to_exclude not in usb_preferred_hgis:
                    _LOGGER.debug(
                        "Not excluding HGI %s from MQTT pool: no accepted "
                        "_preferred_type=usb mapping proves this serial "
                        "identity",
                        hgi_id_to_exclude,
                    )
                    continue
                self.mqtt_bridge.exclude_hgi_id(hgi_id_to_exclude)
                self._excluded_serial_hgi_ids.add(hgi_id_to_exclude)
                # Update the schema _comment to note this HGI supports
                # USB.  If it was already discovered via MQTT, merge.
                # Note: _preferred_type is NOT auto-corrected — the
                # schema is user-controlled and leading (issue 1185).
                entry = schema_dict.get(hgi_id_to_exclude, {})
                if isinstance(entry, dict):
                    existing = entry.get("_comment", "")
                    if "usb" not in existing.lower():
                        if "mqtt" in existing.lower():
                            entry["_comment"] = build_hgi_comment(
                                ["usb", "mqtt"]
                            )
                        else:
                            entry["_comment"] = build_hgi_comment(["usb"])
                        schema_dict[hgi_id_to_exclude] = entry
                        schema_needs_update = True

            if schema_needs_update:
                new_options = dict(self.entry.options)
                new_options[CONF_SCHEMA] = schema_dict
                self.options = new_options
                self.persist_options_no_reload(new_options)

            # Un-exclude HGIs whose serial transport has disconnected
            # (e.g. USB unplugged).  Their MQTT packets should flow
            # again to avoid losing RX traffic (issue 1185).
            stale_exclusions = self._excluded_serial_hgi_ids - serial_hgi_ids
            for hgi_id_to_unexclude in stale_exclusions:
                if hasattr(self.mqtt_bridge, "unexclude_hgi_id"):
                    self.mqtt_bridge.unexclude_hgi_id(hgi_id_to_unexclude)
                self._excluded_serial_hgi_ids.discard(hgi_id_to_unexclude)

        if (
            self.discovery_manager is not None
            and self.discovery_manager.active_hgi_id != active_hgi_id
        ):
            self.discovery_manager.active_hgi_id = active_hgi_id

        # Owner-gated entity creation (issue 1257, step 2.3): only
        # devices eligible per the config schema may get entities —
        # accepted devices (_owner == root), in-schema HGIs, members of
        # accepted parents' lists and children bound to an eligible
        # parent.  Discovery candidates (entry without _owner) and
        # foreign devices (_owner != root) stay entity-less until
        # accepted.  When no usable schema is present, keep pre-0.60
        # behaviour (ungated) rather than blocking all entity creation.
        _schema = self.options.get(CONF_SCHEMA)
        eligible: set[str] | None = (
            eligible_devices(_schema)
            if isinstance(_schema, dict) and _schema
            else None
        )
        removed_children = (
            removed_child_ids(_schema) if isinstance(_schema, dict) else set()
        )
        if removed_children:
            # find_new_entities() deliberately preserves objects that vanish
            # from the current snapshot, but a removal tombstone is explicit:
            # stale child objects must not trigger registry refreshes later.
            self.zones = [
                z
                for z in self.zones
                if str(z.id).upper() not in removed_children
            ]
            self._dhws = [
                d
                for d in self._dhws
                if str(d.id).upper() not in removed_children
            ]
            self._circuits = [
                c
                for c in self._circuits
                if str(c.id).upper() not in removed_children
            ]

        # Devices removed from the schema by hand keep their HA registry
        # entries and entities — flag them for review instead of tearing
        # them down (issue 1257, flag-don't-teardown).
        if isinstance(_schema, dict):
            self._report_schema_orphans(_schema)

        # Snapshot lists to avoid RuntimeError if ramses_rf updates
        # continuously (fixes silent failure when list size changes).
        # Filter out the ramses_rf sentinel HGI (18:000730) — it's a
        # placeholder used when no real HGI is in the known_list, not
        # a real device.  The real HGI is identified from the _PUZZ
        # signature echo and should not be confused with this sentinel.
        current_devices = [
            d
            for d in gateway.device_registry.devices
            if d.id not in self._disabled_device_ids
            and d.id != DEFAULT_HGI_ID
            and (eligible is None or d.id in eligible)
        ]
        current_systems = [
            s
            for s in gateway.device_registry.systems
            if eligible is None or s.id in eligible
        ]

        # --- DIAGNOSTIC LOGGING ---
        # This will reveal if ramses_rf has actually found any devices.
        _LOGGER.info(
            "Discovery: Devices=%s, Systems=%s",
            len(current_devices),
            len(current_systems),
        )
        if len(current_devices) > 0:
            _LOGGER.debug(
                "Discovered Devices: %s", [d.id for d in current_devices]
            )

        async def async_add_entities(
            platform: str, devices: Sequence[RamsesRFEntity]
        ) -> None:
            if not devices:
                return
            await self._async_setup_platform(platform)
            async_dispatcher_send(
                self.hass, SIGNAL_NEW_DEVICES.format(platform), devices
            )

        def find_new_entities(
            known: list[_T_Entity], current: list[_T_Entity]
        ) -> tuple[list[_T_Entity], list[_T_Entity]]:
            # Compare by device.id, not identity: ramses_rf device classes
            # define no __eq__/__hash__, so `x not in known` falls back to
            # identity comparison.  When ramses_rf recreates a device object
            # (same device.id, new Python identity) during a schema reload
            # or sync_learned_topology, the identity check would treat it as
            # "new" and re-dispatch it to platforms, producing
            # "Platform ramses_cc does not generate unique IDs. ID ... already
            # exists - ignoring ..." in the HA log (climate entity collision
            # on reload).  Comparing by id keeps the recreated object out of
            # the "new" list (no re-dispatch) while swapping the fresh
            # instance into the known list so downstream code (e.g.
            # _async_update_device) doesn't hold a stale reference.
            known_by_id: dict[Any, _T_Entity] = {
                getattr(x, "id", id(x)): x for x in known
            }
            merged: dict[Any, _T_Entity] = {}
            new: list[_T_Entity] = []
            for x in current:
                x_id = getattr(x, "id", id(x))
                if x_id in merged:
                    continue  # dedupe within a single snapshot
                merged[x_id] = x
                if x_id not in known_by_id:
                    new.append(x)
            # preserve any known entities that disappeared from current
            # (they may reappear next cycle; dropping them here would
            # incorrectly re-dispatch them if they return)
            for k_id, k_obj in known_by_id.items():
                if k_id not in merged:
                    merged[k_id] = k_obj
            return list(merged.values()), new

        # Explicit typing bypasses list invariance issues without casting
        current_evo_systems: list[System] = [
            s for s in current_systems if isinstance(s, Evohome)
        ]
        self._systems, new_systems = find_new_entities(
            self._systems, current_evo_systems
        )

        current_zones: list[Zone] = [
            z
            for s in current_systems
            if isinstance(s, Evohome)
            for z in s.zones
            if str(z.id).upper() not in removed_children
        ]
        self.zones, new_zones = find_new_entities(self.zones, current_zones)

        current_dhws: list[DhwZone] = [
            s.dhw
            for s in current_systems
            if isinstance(s, Evohome)
            and s.dhw
            and str(s.dhw.id).upper() not in removed_children
        ]
        self._dhws, new_dhws = find_new_entities(self._dhws, current_dhws)

        self.devices, new_devices = find_new_entities(
            self.devices, current_devices
        )

        current_circuits: list[UfhCircuit] = [
            circuit
            for d in current_devices
            if isinstance(d, UfhController)
            for circuit in d.circuits
            if str(circuit.id).upper() not in removed_children
        ]
        self._circuits, new_circuits = find_new_entities(
            self._circuits, current_circuits
        )

        # Process new devices for fan logic: Systems/DHWs before Devices
        # to ensure via_device parents exist
        for device in (
            new_systems + new_dhws + new_zones + new_devices + new_circuits
        ):
            if isinstance(device, Device):
                await self.fan_handler.async_setup_fan_device(device)
            # Register device in registry once upon discovery
            await self._async_update_device(device)

        # Refresh device names for already-known zones.  Zone names arrive
        # via 0004 packets which may reach ramses_rf *after* the zone was
        # first created from the cached schema (issue 822).  Without this
        # refresh, the device registry keeps the fallback name (e.g.
        # "01:216136_01") forever.  _async_update_device's guard makes this
        # a cheap no-op once the real name is in place, and HA's
        # name/name_by_user split ensures user edits are never clobbered.
        for zone in self.zones:
            await self._async_update_device(zone)

        for circuit in self._circuits:
            await self._async_update_device(circuit)

        # Refresh the device-registry model when a device's 10E0 reply
        # first arrives: _async_update_device is otherwise only called at
        # discovery, which for FANs precedes the first 10E0, so the
        # registry model would keep the _SLUG fallback forever.
        for device in self.devices:
            model = getattr(device, "model", None)
            if not isinstance(model, str) or not model:
                model = None
            device_id = str(device.id)
            if model != self._device_models.get(device_id):
                self._device_models[device_id] = model
                await self._async_update_device(device)

        # Serial-silence watchdog: fail over to the MQTT feed when an
        # excluded HGI's serial leg is demonstrably dead (live MQTT RX
        # while its serial child delivers nothing — e.g. a wedged ESP32
        # USB stack).  Recovers automatically when serial revives.
        silence_check = getattr(self.mqtt_bridge, "serial_silence_check", None)
        if callable(silence_check) and silence_check():
            # An HGI just failed over to MQTT: actively probe the HVAC
            # devices so state repopulates now instead of waiting for
            # the next spontaneous broadcast or scheduled param fetch.
            self.hass.async_create_task(
                self._async_probe_devices_after_failover(),
                "ramses_cc:probe_after_failover",
            )

        new_entities = (
            new_systems + new_dhws + new_zones + new_devices + new_circuits
        )

        if not new_entities:
            return

        # Register new entities with platforms
        await async_add_entities(Platform.BINARY_SENSOR, new_entities)
        await async_add_entities(Platform.SENSOR, new_entities)

        await async_add_entities(
            Platform.CLIMATE,
            [d for d in new_devices if isinstance(d, HvacVentilator)],
        )
        # Phase 3b: remote entities on both REMs (HvacRemoteBase) and
        # FANs (HvacVentilator).  FAN entity is the primary target for
        # dict-template commands; REM entity stays for backward compat.
        await async_add_entities(
            Platform.REMOTE,
            [
                d
                for d in new_devices
                if isinstance(d, (HvacRemoteBase, HvacVentilator))
            ],
        )
        await async_add_entities(Platform.CLIMATE, new_systems)
        await async_add_entities(Platform.CLIMATE, new_zones)
        await async_add_entities(Platform.SELECT, new_systems)
        await async_add_entities(Platform.WATER_HEATER, new_dhws)
        await async_add_entities(Platform.NUMBER, new_entities)
        await async_add_entities(Platform.BUTTON, new_entities)

        # Trigger a save if we found something new
        await self.async_save_client_state()

    def _report_schema_orphans(self, schema: dict[str, Any]) -> None:
        """Flag HA registry devices that are no longer in the schema.

        When a device is removed from the schema manually (schema
        editor), its HA device-registry entry and entities persist —
        we flag them via a persistent notification rather than tearing
        them down (issue 1257).  Child ids (``01:xxx_06`` zones, ``_HW``
        DHW, UFH circuits) map to entries under their parent, so
        removing a parent orphans its children too.

        :param schema: The config-entry schema dict.
        """
        if self.entry.entry_id is None:
            return
        dev_reg = dr.async_get(self.hass)
        registry_entries = device_entries_for_config_entry(
            dev_reg, self.entry.entry_id
        )
        # HGI (18:) devices are transport/pool members configured via the
        # serial_port options, not schema devices — the active gateway and
        # pool HGIs must never be flagged as schema orphans.
        orphaned = sorted(
            ident
            for dev_entry in registry_entries
            for domain, ident in dev_entry.identifiers
            if domain == DOMAIN
            and not is_hgi_id(str(ident))
            and not device_in_schema(schema, ident)
        )
        _LOGGER.debug(
            "Schema orphan check: %d registry entries, orphaned=%s",
            len(registry_entries),
            orphaned,
        )
        if not orphaned:
            if self._schema_orphans_notified:
                self._schema_orphans_notified = False
                async_dismiss_notification(self.hass, "schema_orphans")
            return
        self._schema_orphans_notified = True
        async_create_notification(
            self.hass,
            "schema_orphans",
            title="Devices no longer in schema",
            message=(
                "The following devices were removed from the schema but "
                "still have entities in Home Assistant:\n\n"
                + "\n".join(f"- `{dev_id}`" for dev_id in orphaned)
                + "\n\nTo remove them from Home Assistant, delete them "
                "on the device page (Settings → Devices & Services → "
                "Ramses RF) or call the `ramses_cc.remove_device` "
                "service — children such as remotes and zones under a "
                "removed parent are listed separately."
            ),
        )

    async def _async_probe_devices_after_failover(self) -> None:
        """Poll HVAC devices after a serial→MQTT failover.

        While the serial leg was silent, entity state went stale and
        spontaneous broadcasts may be sparse.  An RQ 10E0 to each HVAC
        device immediately verifies the bidirectional MQTT path and
        gets replies (and entity updates) flowing again, instead of
        waiting for the next scheduled param fetch.
        """
        gateway = self.client
        if gateway is None:
            return
        for device in self.devices:
            if not isinstance(device, DeviceHvac) or getattr(
                device, "is_faked", False
            ):
                continue
            try:
                await gateway.async_send_raw_command(
                    CommandDTO(
                        verb="RQ",
                        addr1=DEFAULT_HGI_ID,
                        addr2=device.id,
                        addr3="--:------",
                        code=Code._10E0,
                        payload="00",
                    )
                )
            except Exception as err:
                _LOGGER.debug(
                    "Post-failover probe to %s failed: %s",
                    device.id,
                    err,
                )

    # Delegate service calls to the Service Handler
    async def async_bind_device(self, call: ServiceCall) -> None:
        """Delegate to Service Handler.

        :param call: The service call object containing parameters.
        """
        await self.service_handler.async_bind_device(call)

    async def async_force_update(self, _: ServiceCall) -> None:
        """Force an immediate update of all device states.

        Clears the resolve_async_attr cooldown cache on all entities so
        that freshly-received packet data is visible immediately rather
        than waiting for the 1-second cooldown to expire.

        :param _: Unused service call argument.
        """
        for entity in self.entities.values():
            clear_async_attr_cache(entity)
        await self.async_refresh()

    async def async_sync_topology(self, _: ServiceCall) -> None:
        """Sync learned topology to the config entry immediately.

        Triggers the same save + sync_learned_topology cycle that normally
        runs every 30 minutes (SAVE_STATE_INTERVAL), so users don't have to
        wait after ramses_rf has learned new topology (e.g. from 000C).

        Also runs the discovery mismatch checks (Phase 3c) so mismatches
        are detected immediately rather than waiting for the 30-minute
        checkpoint, and refreshes zone device names so 0004 zone_name
        packets are reflected in the device registry without waiting for
        the next discovery cycle.

        :param _: Unused service call argument.
        """
        _LOGGER.info("Manual topology sync requested (sync_topology service)")
        await self.async_save_client_state()
        # Re-register pool HGIs — a new ESP may have come online on MQTT
        # since startup (issue 1119).
        if self._scan is not None:
            await self._register_pool_hgis(self._scan)
        # Refresh zone device names — 0004 zone_name packets may have
        # updated zone_state.name since the zone was first created from
        # the cached schema (issue 822, 947).  Without this, the device
        # registry keeps the old name until the next discovery cycle.
        for zone in self.zones:
            await self._async_update_device(zone)
        # Run mismatch checks immediately (Phase 3c)
        if self.discovery_manager:
            # Check ramses_rf known_list for contradiction-based class
            # changes before running mismatch checks, so rf-flagged
            # mismatches are included in the notification.
            self._check_rf_contradictions()
            # Use self.entry.options (live) — see _async_discovery_checkpoint.
            schema = self.entry.options.get(CONF_SCHEMA, {})
            if isinstance(schema, dict):
                # Sync discovery metadata with schema (same as checkpoint)
                schema_device_ids = self.extract_schema_device_ids(schema)
                foreign_device_ids = self.extract_foreign_device_ids(schema)
                self.discovery_manager.sync_with_schema(
                    schema_device_ids, foreign_device_ids, schema
                )
                self.discovery_manager.check_all_mismatches(
                    schema,
                    zones=self.zones,
                    devices=self.devices if self.client else None,
                )
                # Check for new devices — a new HGI may have been
                # registered by _register_pool_hgis above (issue 1119).
                # This creates a notification so the user can confirm
                # or reject the new HGI (e.g. neighbour's ESP on the
                # same broker).
                self.discovery_manager.check_for_new_devices()

    async def async_send_packet(self, call: ServiceCall) -> None:
        """Delegate to Service Handler.

        :param call: The service call object containing parameters.
        """
        await self.service_handler.async_send_packet(call)

    async def async_probe_hvac_binding(
        self, call: ServiceCall
    ) -> dict[str, Any]:
        """Delegate to Service Handler for HVAC binding probing.

        :param call: The service call object containing parameters.
        """
        return await self.service_handler.async_probe_hvac_binding(call)

    async def async_discover_known_devices(self, call: ServiceCall) -> None:
        """Delegate to Service Handler.

        :param call: The service call object containing parameters.
        """
        await self.service_handler.async_discover_known_devices(call)

    async def async_get_discovered_devices(self, call: ServiceCall) -> None:
        """Delegate to Service Handler.

        :param call: The service call object containing parameters.
        """
        await self.service_handler.async_get_discovered_devices(call)

    async def async_accept_discovered_device(self, call: ServiceCall) -> None:
        """Delegate to Service Handler.

        :param call: The service call object containing parameters.
        """
        await self.service_handler.async_accept_discovered_device(call)

    async def async_discard_discovered_device(self, call: ServiceCall) -> None:
        """Delegate to Service Handler.

        :param call: The service call object containing parameters.
        """
        await self.service_handler.async_discard_discovered_device(call)

    async def async_remove_discovered_device(self, call: ServiceCall) -> None:
        """Delegate to Service Handler.

        :param call: The service call object containing parameters.
        """
        await self.service_handler.async_remove_discovered_device(call)

    async def async_enable_discovered_device(self, call: ServiceCall) -> None:
        """Delegate to Service Handler.

        :param call: The service call object containing parameters.
        """
        await self.service_handler.async_enable_discovered_device(call)

    async def async_disable_discovered_device(self, call: ServiceCall) -> None:
        """Delegate to Service Handler.

        :param call: The service call object containing parameters.
        """
        await self.service_handler.async_disable_discovered_device(call)

    async def async_add_faked_rem(self, call: ServiceCall) -> None:
        """Delegate to Service Handler.

        :param call: The service call object containing parameters.
        """
        await self.service_handler.async_add_faked_rem(call)

    async def async_remove_device(self, call: ServiceCall) -> None:
        """Delegate to Service Handler.

        :param call: The service call object containing parameters.
        """
        await self.service_handler.async_remove_device(call)

    async def async_unbind_device(self, call: ServiceCall) -> None:
        """Delegate to Service Handler.

        :param call: The service call object containing parameters.
        """
        await self.service_handler.async_unbind_device(call)

    async def async_set_polling_interval(self, call: ServiceCall) -> None:
        """Delegate to Service Handler.

        :param call: The service call object containing parameters.
        """
        await self.service_handler.async_set_polling_interval(call)

    async def async_get_fan_param(
        self, call: dict[str, Any] | ServiceCall
    ) -> None:
        """Delegate to Service Handler.

        :param call: The service call or dictionary containing parameters.
        """
        await self.service_handler.async_get_fan_param(call)

    async def async_run_fan_param_sequence(
        self, call: dict[str, Any] | ServiceCall
    ) -> None:
        """Delegate to Service Handler to run the fan parameter sequence.

        :param call: The service call or dictionary containing parameters.
        """
        await self.service_handler.async_run_fan_param_sequence(call)

    def get_all_fan_params(self, call: dict[str, Any] | ServiceCall) -> None:
        """Delegate to Service Handler.

        :param call: The service call or dictionary containing parameters.
        """
        # Note: get_all_fan_params is synchronous, wraps async call in a task.
        # Background task: the param sweep can run for many minutes on a
        # degraded transport — a tracked task would block HA's startup
        # wrap-up phase.
        self.hass.async_create_background_task(
            self.service_handler.async_run_fan_param_sequence(call),
            "ramses_cc:fan_param_sequence",
        )

    async def async_set_fan_param(
        self, call: dict[str, Any] | ServiceCall
    ) -> None:
        """Delegate to Service Handler.

        :param call: The service call or dictionary containing parameters.
        """
        await self.service_handler.async_set_fan_param(call)
