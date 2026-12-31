"""Schemas for RAMSES integration."""

from __future__ import annotations

import logging
import re
from copy import deepcopy
from datetime import timedelta as td
from typing import Any, Final, cast

import probatio as vol  # type: ignore[import-untyped, unused-ignore]
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.helpers import config_validation as cv

from ramses_rf.config import (
    SZ_BOUND_TO,
    SZ_CLASS,
    sch_global_traits_dict_factory,
    strip_traits as _strip_traits_rf,
)
from ramses_rf.const import (
    SZ_ACTUATORS,
    SZ_CIRCUITS,
    SZ_CONFIG,
    SZ_SENSOR,
    SZ_ZONES,
    DevType,
)
from ramses_rf.helpers import deep_merge, is_subset, shrink
from ramses_rf.schemas import (
    SCH_GATEWAY_CONFIG,
    SCH_GLOBAL_SCHEMAS_DICT,
    SCH_RESTORE_CACHE_DICT,
    SZ_APPLIANCE_CONTROL,
    SZ_DHW_SYSTEM,
    SZ_MAIN_TCS,
    SZ_ORPHANS,
    SZ_ORPHANS_HEAT,
    SZ_ORPHANS_HVAC,
    SZ_REMOTES,
    SZ_RESTORE_CACHE,
    SZ_SENSORS,
    SZ_SYSTEM,
    SZ_UFH_SYSTEM,
)
from ramses_tx.address import is_hgi_id
from ramses_tx.const import (
    COMMAND_REGEX,
    DEFAULT_GAP_DURATION,
    # DEFAULT_NUM_REPEATS,  # use 3 in ramses_cc Actions, not 0 like ramses_tx
    MAX_GAP_DURATION,  # renamed from local MAX_DELAY_SECS
    MAX_NUM_REPEATS,
    MIN_GAP_DURATION,  # renamed from local MIN_DELAY_SECS
    MIN_NUM_REPEATS,
)
from ramses_tx.schemas import (
    SCH_ENGINE_DICT,
    SZ_PORT_CONFIG,
    SZ_SERIAL_PORT,
    extract_serial_port,
    sch_packet_log_dict_factory,
    sch_serial_port_dict_factory,
)

from .const import (
    ATTR_ACTIVE,
    ATTR_CO2_LEVEL,
    ATTR_COMMAND,
    ATTR_DELAY_SECS,
    ATTR_DEVICE_ID,
    ATTR_DIFFERENTIAL,
    ATTR_DURATION,
    ATTR_FORCE_IO,
    ATTR_INDOOR_HUMIDITY,
    ATTR_LOCAL_OVERRIDE,
    ATTR_MAX_TEMP,
    ATTR_MIN_TEMP,
    ATTR_MODE,
    ATTR_MULTIROOM,
    ATTR_NUM_ENTRIES,
    ATTR_NUM_REPEATS,
    ATTR_OPENWINDOW,
    ATTR_OVERRUN,
    ATTR_PERIOD,
    ATTR_POLLING_INTERVAL,
    ATTR_SCHEDULE,
    ATTR_SETPOINT,
    ATTR_TEMPERATURE,
    ATTR_TIMEOUT,
    ATTR_UNTIL,
    ATTR_VENTILATION_DEMAND,
    CONF_ADVANCED_FEATURES,
    CONF_AUTO_NOTIFY,
    CONF_COMMANDS,
    CONF_DEV_MODE,
    CONF_ENFORCE_SERVICE_ADMIN,
    CONF_LAST_MSG_SENSORS,
    CONF_LOST_THRESHOLD,
    CONF_MESSAGE_EVENTS,
    CONF_PASSIVE_SCAN,
    CONF_RAMSES_RF,
    CONF_SCHEMA,
    CONF_SEND_PACKET,
    CONF_UNKNOWN_CODES,
    DEFAULT_HGI_ID,
    HGI_PREFIX,
    # SVC_DISCOVER_KNOWN_DEVICES,
    SZ_DEVICE_COMMENTS,
    SZ_OWNER,
    SZ_REMOVED_CHILDREN,
    SZ_TR_BOUND,
    SZ_TR_CLASS,
    SZ_TR_COMMANDS,
    SZ_TR_DISABLED,
    SZ_TR_NAME,
    SZ_TR_OWNER,
    SZ_TR_SKIPPED,
    SZ_TR_UNBOUND,
    SystemMode,
    ZoneMode,
)
from .ha_compat import make_entity_service_schema

_SchemaT = dict[str, Any]

_LOGGER = logging.getLogger(__name__)

# Device ID regex (hex, case-insensitive — matches ramses_rf/coordinator).
_DEVICE_ID_RE: Final[re.Pattern[str]] = re.compile(
    r"^[0-9A-F]{2}:[0-9A-F]{6}$", re.I
)

# Composite child ids (``<device_id>_<idx>`` zones, ``_HW`` DHW zones,
# UFH circuits).  These are NEVER valid as top-level schema keys —
# children live under their parent entry.  Written by accident in
# ramses-rf/ramses_cc issue 1435, they fail ramses_rf validation.
_COMPOSITE_CHILD_KEY_RE: Final[re.Pattern[str]] = re.compile(
    r"^[0-9A-F]{2}:[0-9A-F]{6}_.+$", re.I
)


def removed_child_ids(schema: _SchemaT) -> set[str]:
    """Return the normalized composite child IDs tombstoned in a schema.

    ``remove_device`` persists zone, DHW-zone and UFH-circuit tombstones
    in ``removed_children`` so they survive restarts.  Runtime objects use
    canonical uppercase IDs, so normalize the persisted values before
    comparing or applying them.

    :param schema: The schema dict to inspect.
    :return: A set of uppercase composite child IDs, or an empty set when
        no valid tombstones are present.
    """
    removed_children = schema.get(SZ_REMOVED_CHILDREN)
    if not isinstance(removed_children, list):
        return set()
    return {
        child_id.upper()
        for child_id in removed_children
        if isinstance(child_id, str)
        and _COMPOSITE_CHILD_KEY_RE.match(child_id)
    }


def drop_invalid_composite_keys(
    schema: _SchemaT,
) -> tuple[_SchemaT, list[str]]:
    """Drop invalid composite child keys from the top level of a schema.

    Keys such as ``01:072034_06`` can never be valid — zone/circuit
    children belong under their parent controller entry.  Earlier
    versions could persist such keys (e.g. ``{"_skipped": true}`` from
    the review flow, ramses-rf/ramses_cc issue 1435), after which
    ramses_rf schema validation fails and the config entry cannot set
    up at all.  Dropping them lets the entry load; the zone itself can
    be re-learned or re-added through normal paths.

    :param schema: The schema dict to clean.
    :return: ``(cleaned_schema, dropped_keys)`` — a copy of the schema
        without the invalid keys, and the list of keys that were
        dropped (empty if none).
    """
    dropped = [
        k
        for k in schema
        if isinstance(k, str) and _COMPOSITE_CHILD_KEY_RE.match(k)
    ]
    if not dropped:
        return schema, []
    cleaned = {k: v for k, v in schema.items() if k not in dropped}
    return cleaned, sorted(dropped)


# Heat-side prefixes (CH/DHW domain) — devices with these prefixes are NOT
# treated as VCS at root level (they don't need remotes/sensors).  Any
# non-heat device at root level without remotes/sensors is moved to
# orphans_hvac.  See schema_architecture.md, "Device ID prefixes for HVAC".
_HEAT_PREFIXES: Final[frozenset[str]] = frozenset(
    ("01:", "04:", "07:", "08:", "10:", "13:", "22:", "34:")
)

# TCS-level orphan prefixes — ramses_rf's PARENT_RULES only allows
# BdrSwitch (13:), OtbGateway (10:) and UfhController (02:) as actuators
# under an Evohome parent.
_TCS_ORPHAN_PREFIXES: Final[frozenset[str]] = frozenset(("02:", "10:", "13:"))

# ramses_cc-only schema extension keys (stripped before ramses_rf sees them).
_SCHEMA_EXTENSION_KEYS: Final[frozenset[str]] = frozenset(
    {SZ_DEVICE_COMMENTS, SZ_OWNER, SZ_REMOVED_CHILDREN}
)

# send_command service action
DEFAULT_NUM_REPEATS: Final[int] = 3  # override ramses_rf DEFAULT_NUM_REPEATS

# Configuration schema for Integration/domain
SCAN_INTERVAL_DEFAULT = td(seconds=60)
SCAN_INTERVAL_MINIMUM = td(seconds=3)

# Schema regex matches
_SCH_DEVICE_ID = cv.matches_regex(r"^[0-9]{2}:[0-9]{6}$")
# remove_device also accepts child (zone/circuit) IDs as shown in the HA
# device registry: 01:072034_06 (zone), 01:072034_HW (DHW zone) or a UFH
# circuit such as 02:123456_00 (issue 1230).
_SCH_DEVICE_OR_ZONE_ID = cv.matches_regex(
    r"(?i)^[0-9]{2}:[0-9]{6}(_[0-9A-Z]{2})?$"
)
_SCH_CMD_CODE = cv.matches_regex(r"^[0-9A-F]{4}$")
_SCH_DOM_INDEX = cv.matches_regex(r"^[0-9A-F]{2}$")
_SCH_PARAM_ID = vol.All(cv.string, cv.matches_regex(r"^[0-9A-F]{2}$"))
_SCH_COMMAND = cv.matches_regex(COMMAND_REGEX.pattern)

SCH_ADVANCED_FEATURES = vol.Schema(
    {
        vol.Optional(CONF_SEND_PACKET, default=False): cv.boolean,
        vol.Optional(CONF_MESSAGE_EVENTS, default=None): vol.Any(
            None, cv.is_regex
        ),
        vol.Optional(CONF_DEV_MODE): cv.boolean,
        vol.Optional(CONF_UNKNOWN_CODES): cv.boolean,
        vol.Optional(CONF_PASSIVE_SCAN, default=True): cv.boolean,
        vol.Optional(CONF_ENFORCE_SERVICE_ADMIN, default=True): cv.boolean,
        vol.Optional(CONF_AUTO_NOTIFY, default=True): cv.boolean,
        vol.Optional(CONF_LOST_THRESHOLD, default=7): vol.All(
            cv.positive_int, vol.Range(min=1, max=90)
        ),
        vol.Optional(CONF_LAST_MSG_SENSORS, default=False): cv.boolean,
    }
)

# Define the traits for FAN devices
FAN_TRAITS = {
    vol.Optional(SZ_BOUND_TO): vol.Any(None, _SCH_DEVICE_ID),
    vol.Optional(CONF_COMMANDS): dict,
}

SCH_GLOBAL_TRAITS_DICT, SCH_TRAITS = sch_global_traits_dict_factory(
    hvac_traits=FAN_TRAITS
)

SCH_GATEWAY_CONFIG = SCH_GATEWAY_CONFIG.extend(
    SCH_ENGINE_DICT,
    extra=vol.PREVENT_EXTRA,
)

SCH_PACKET_LOG = sch_packet_log_dict_factory(default_backups=7)

SCH_DOMAIN_CONFIG = (
    vol.Schema(
        {
            vol.Optional(CONF_RAMSES_RF, default={}): SCH_GATEWAY_CONFIG,
            vol.Optional(
                CONF_SCAN_INTERVAL, default=SCAN_INTERVAL_DEFAULT
            ): vol.All(cv.time_period, vol.Range(min=SCAN_INTERVAL_MINIMUM)),
            vol.Optional(
                CONF_ADVANCED_FEATURES, default={}
            ): SCH_ADVANCED_FEATURES,
        },
        extra=vol.PREVENT_EXTRA,  # system/orphan schemas for ramses_rf
    )
    .extend(SCH_GLOBAL_SCHEMAS_DICT)
    .extend(SCH_GLOBAL_TRAITS_DICT)
    .extend(sch_packet_log_dict_factory(default_backups=7))
    .extend(SCH_RESTORE_CACHE_DICT)
    .extend(sch_serial_port_dict_factory())
)

SCH_MINIMUM_TCS = vol.Schema(
    {
        vol.Optional(SZ_SYSTEM): vol.Schema(
            {vol.Required(SZ_APPLIANCE_CONTROL): vol.Match(r"^10:[0-9]{6}$")}
        ),
        vol.Optional(SZ_ZONES, default={}): vol.Schema(
            {
                vol.Required(str): vol.Schema(
                    {vol.Required(SZ_SENSOR): vol.Match(r"^01:[0-9]{6}$")}
                )
            }
        ),
    },
    extra=vol.PREVENT_EXTRA,
)


def normalise_config(config: _SchemaT) -> tuple[str, _SchemaT, _SchemaT]:
    """Return a port/client_config/coordinator_config for the library.

    Extracts and separates the configuration into three parts: serial port,
    configuration for the ramses_rf library (client), and configuration
    for the HA coordinator (including polling intervals and remote commands).

    :param config: The raw configuration dictionary from Home Assistant.
    :return: A tuple containing:
        - The serial port name (str).
        - The client/library configuration dictionary (_SchemaT).
        - The coordinator configuration dictionary (_SchemaT).
    """
    config = deepcopy(config)

    config[SZ_CONFIG] = config.pop(CONF_RAMSES_RF)

    port_name, port_config = extract_serial_port(config.pop(SZ_SERIAL_PORT))

    # known_list is no longer in the config entry.  Remote commands
    # live in the schema as _commands.  Extract them from there.
    schema = config.get(CONF_SCHEMA, {}) or {}
    remote_commands: dict[str, Any] = {}
    if isinstance(schema, dict):
        for dev_id, entry in schema.items():
            if isinstance(entry, dict) and entry.get(SZ_TR_COMMANDS):
                remote_commands[dev_id] = entry[SZ_TR_COMMANDS]

    coordinator_keys = (
        CONF_SCAN_INTERVAL,
        CONF_ADVANCED_FEATURES,
        SZ_RESTORE_CACHE,
    )
    return (
        port_name,
        {k: v for k, v in config.items() if k not in coordinator_keys}
        | {SZ_PORT_CONFIG: port_config},
        {k: v for k, v in config.items() if k in coordinator_keys}
        | {"remotes": remote_commands},
    )


def strip_and_orchestrate(schema: dict[str, Any]) -> dict[str, Any]:
    """Shared stage-1 + stage-3 schema stripping.

    This is the single canonical implementation used by both
    ``strip_traits_for_validation()`` (for config_flow validation) and
    ``RamsesCoordinator.strip_schema_extensions()`` (for feeding the
    Gateway).  It ensures the validation-passing schema matches what the
    gateway actually receives.

    Stage 1 (strip ``_`` keys) is delegated to ramses_rf's
    ``strip_traits`` — no duplicate logic.  Stage 2 (mapping
    ``_bound``→``bound``, etc.) is done separately in
    ``derive_known_list_from_schema`` via ``strip_and_map_traits``.

    Stage 3 (orchestration, this function):
    - Skip root-level ``_`` prefixed keys (root ``_owner``, etc.)
    - Skip ``_SCHEMA_EXTENSION_KEYS`` (``device_comments``, ``owner``)
      and ``None`` values (ramses_rf's validator rejects ``null``)
    - Drop HGI (``18:``) entries — they are gateways, not devices
    - Filter ``_disabled``/``_skipped``/foreign-owner devices from
      orphan lists
    - Move non-heat root-level devices without remotes/sensors to
      ``orphans_hvac`` (ramses_rf treats them as VCS otherwise)
    - Drop trait-only entries (had ``_`` keys, now empty after stripping)
    - Drop empty device entries (add to orphans so ramses_rf creates them)
    - Skip foreign-owner devices (they go to ``block_list``, not schema)
    - Add un-disabled trait-only devices to orphans
    - Safety net: move invalid devices from TCS-level ``orphans`` to
      root-level ``orphans_heat``/``orphans_hvac``

    The ``placed_in_lists`` check prevents duplicates: if a device is
    already in a parent's ``remotes``/``sensors``/``actuators`` list,
    its root entry is dropped (not moved to orphans).
    """
    # First pass: collect _disabled/_skipped/foreign device IDs so we can
    # remove them from orphan lists, and collect un-disabled trait-only
    # devices so we can add them to orphans (so ramses_rf creates them).
    ctl_id = schema.get(SZ_MAIN_TCS)
    root_owner = schema.get(SZ_OWNER)
    disabled_ids: set[str] = set()
    skipped_ids: set[str] = set()
    foreign_ids: set[str] = set()
    undisabled_ids: set[str] = set()
    for k, v in schema.items():
        if (
            isinstance(v, dict)
            and _DEVICE_ID_RE.match(str(k))
            and str(k) != ctl_id
        ):
            if v.get(SZ_TR_DISABLED) is True:
                disabled_ids.add(str(k))
            elif v.get(SZ_TR_SKIPPED) is True:
                skipped_ids.add(str(k))
            elif (
                v.get(SZ_TR_DISABLED) is False or v.get(SZ_TR_SKIPPED) is False
            ):
                # Explicitly un-disabled or un-skipped — needs to be in
                # orphans so ramses_rf creates it
                undisabled_ids.add(str(k))
            # Check ownership: foreign devices go to block_list, not orphans
            if (
                root_owner
                and isinstance(v.get(SZ_TR_OWNER), str)
                and v[SZ_TR_OWNER] != root_owner
            ):
                foreign_ids.add(str(k))

    # Collect device IDs that already appear in remotes/sensors/actuators
    # lists inside other device entries.  A root entry for such a device
    # should NOT be moved to orphans — it's already placed in its parent's
    # list, and moving it would create a duplicate.
    placed_in_lists: set[str] = set()
    for _k, _v in schema.items():
        if not isinstance(_v, dict):
            continue
        for _list_key in ("remotes", "sensors", "actuators"):
            if _list_key in _v and isinstance(_v[_list_key], list):
                placed_in_lists.update(_v[_list_key])

    result: dict[str, Any] = {}
    for k, v in schema.items():
        # Skip all root-level _ prefixed keys (root _owner, _bound, _class,
        # _faked, etc.) — these are ramses_cc-only traits that ramses_rf's
        # schema validator would reject.
        if isinstance(k, str) and k.startswith("_"):
            continue
        if k in _SCHEMA_EXTENSION_KEYS or v is None:
            continue
        # Drop HGI (18:) entries — they are gateways, not heating devices.
        # ramses_rf doesn't need them in the schema (the HGI is the gateway
        # itself, not a controlled device).  Keeping them here would cause
        # ramses_rf to try loading them as TCS/VCS entries.
        if isinstance(k, str) and is_hgi_id(k):
            continue
        # Remove _disabled, _skipped, & foreign-owner devices from orphan lists
        if k in (SZ_ORPHANS_HEAT, SZ_ORPHANS_HVAC) and isinstance(v, list):
            v = [
                d
                for d in v
                if d not in disabled_ids
                and d not in skipped_ids
                and d not in foreign_ids
            ]
        # Track if the original had _ keys before stripping
        had_traits = isinstance(v, dict) and any(
            str(k2).startswith("_") for k2 in v
        )
        # Stage 1: delegate to ramses_rf's strip_traits
        # (recursive — strips all _ keys, no mapping)
        # Mapping (_bound→bound, etc.) is done separately in
        # derive_known_list_from_schema via strip_and_map_traits.
        if isinstance(v, dict):
            v = _strip_traits_rf(v)
        # Non-heat device at root level without remotes/sensors — move
        # to orphans_hvac instead of keeping as an invalid VCS entry.
        # ramses_rf's SCH_GLOBAL_SCHEMAS treats root-level non-CTL
        # devices as VCS, requiring remotes or sensors.  We don't know
        # enough about the device yet (prefix is ambiguous: 29:/37:/32:
        # can be FAN/REM/CO2/HUM), so orphans_hvac is the safe place.
        # Skip disabled/skipped/foreign devices (they'll be dropped below).
        # EXCEPTION: if the device is already in a remotes/sensors/actuators
        # list inside another entry, don't move it to orphans — that would
        # create a duplicate.  Just drop the root entry instead.
        # TODO: proper HVAC prefix classification — see
        # schema_architecture.md, "Device ID prefixes for HVAC".
        if (
            isinstance(v, dict)
            and _DEVICE_ID_RE.match(str(k))
            and str(k)[:3] not in _HEAT_PREFIXES
            and str(k) not in disabled_ids
            and str(k) not in skipped_ids
            and str(k) not in foreign_ids
            and "remotes" not in v
            and "sensors" not in v
        ):
            if str(k) in placed_in_lists:
                # Already placed in a parent's list — drop root entry,
                # don't move to orphans (would duplicate)
                continue
            undisabled_ids.add(str(k))
            continue
        # Drop trait-only entries (had _ keys, now empty after stripping)
        if (
            had_traits
            and isinstance(v, dict)
            and _DEVICE_ID_RE.match(str(k))
            and not v
        ):
            # Un-disabled trait-only entry: add to orphans instead
            # (ramses_rf would reject the empty dict)
            # Skip disabled/skipped/foreign devices — they should not
            # appear in any orphan list.
            if (
                str(k) not in disabled_ids
                and str(k) not in skipped_ids
                and str(k) not in foreign_ids
            ):
                undisabled_ids.add(str(k))
            continue
        # Drop empty device entries (no traits, no topology) —
        # ramses_rf rejects empty dicts for device IDs.  Add to orphans
        # instead so the device is still created.
        if (
            not had_traits
            and isinstance(v, dict)
            and _DEVICE_ID_RE.match(str(k))
            and str(k) != ctl_id
            and not v
            and str(k) not in disabled_ids
            and str(k) not in skipped_ids
        ):
            undisabled_ids.add(str(k))
            continue
        # Skip foreign-owner devices — they go to block_list, not the schema
        if str(k) in foreign_ids:
            continue
        result[k] = v

    # Add un-disabled trait-only devices to orphans so ramses_rf creates them.
    # When a user changes _disabled from true to false, the device entry
    # becomes trait-only (no topology keys).  Without this, the device would
    # be dropped entirely and ramses_rf would not create it.
    if undisabled_ids:
        heat_orphans = set(result.get(SZ_ORPHANS_HEAT, []))
        hvac_orphans = set(result.get(SZ_ORPHANS_HVAC, []))
        for dev_id in undisabled_ids:
            # Skip HGI gateways — they are not heating or HVAC devices
            # and should not be in any orphan list.
            if is_hgi_id(dev_id):
                continue
            if dev_id[:3] not in _HEAT_PREFIXES:
                hvac_orphans.add(dev_id)
                heat_orphans.discard(dev_id)  # avoid heat+hvac duplicates
            else:
                heat_orphans.add(dev_id)
        if heat_orphans:
            result[SZ_ORPHANS_HEAT] = sorted(heat_orphans)
        if hvac_orphans:
            result[SZ_ORPHANS_HVAC] = sorted(hvac_orphans)

    # Safety net: move invalid devices out of TCS-level ``orphans`` lists.
    # ramses_rf's PARENT_RULES only allows BdrSwitch (13:), OtbGateway
    # (10:) and UfhController (02:) as actuators under an Evohome parent,
    # so any TRV (04:), THM (22:), RND (34:) or other heat device placed
    # in a TCS ``orphans`` list raises SchemaInconsistentError at setup
    # time (see issue 813).  This handles schemas that were saved with
    # the old (buggy) discovery logic before the fix in discovery.py.
    moved_heat: set[str] = set()
    moved_hvac: set[str] = set()
    for tcs_key, tcs_val in list(result.items()):
        if not isinstance(tcs_val, dict) or tcs_key == SZ_MAIN_TCS:
            continue
        tcs_orphans = tcs_val.get(SZ_ORPHANS)
        if not isinstance(tcs_orphans, list) or not tcs_orphans:
            continue
        keep: list[str] = []
        for dev_id in tcs_orphans:
            if dev_id[:3] in _TCS_ORPHAN_PREFIXES:
                keep.append(dev_id)
            elif dev_id[:3] in _HEAT_PREFIXES:
                moved_heat.add(dev_id)
            else:
                moved_hvac.add(dev_id)
        if keep:
            tcs_val[SZ_ORPHANS] = keep
        else:
            tcs_val.pop(SZ_ORPHANS, None)
    if moved_heat or moved_hvac:
        heat_set = set(result.get(SZ_ORPHANS_HEAT, [])) | moved_heat
        hvac_set = set(result.get(SZ_ORPHANS_HVAC, [])) | moved_hvac
        result[SZ_ORPHANS_HEAT] = sorted(heat_set)
        result[SZ_ORPHANS_HVAC] = sorted(hvac_set)

    # Preserve _name in zone entries (ramses-rf/ramses_cc#919: zone names
    # lost after 24h when the MessageStore prunes 0004 packets).  The
    # schema's _name is the only persistent source — strip_traits removes
    # it, so re-add it from the original schema for ramses_rf's
    # Zone._update_schema to read before shrink() strips it.
    for tcs_id, tcs_entry in result.items():
        if not isinstance(tcs_entry, dict) or not isinstance(
            tcs_entry.get("zones"), dict
        ):
            continue
        orig_tcs = schema.get(tcs_id, {})
        if not isinstance(orig_tcs, dict) or not isinstance(
            orig_tcs.get("zones"), dict
        ):
            continue
        for z_index, z_entry in tcs_entry["zones"].items():
            if not isinstance(z_entry, dict):
                continue
            orig_z = orig_tcs["zones"].get(z_index, {})
            if isinstance(orig_z, dict) and orig_z.get(SZ_TR_NAME):
                z_entry[SZ_TR_NAME] = orig_z[SZ_TR_NAME]

    return result


def strip_traits_for_validation(schema: _SchemaT) -> _SchemaT:
    """Strip ``_`` prefixed keys and trait-only entries for schema validation.

    Thin wrapper around ``strip_and_orchestrate()`` — the shared
    stage-1 + stage-3 stripping logic used by both validation (config_flow)
    and gateway feeding (coordinator).  This ensures the validation-passing
    schema matches what the gateway actually receives.

    ramses_rf's ``SCH_GLOBAL_SCHEMAS`` validator rejects ``_`` prefixed keys
    (user-authored traits like ``_disabled``, ``_name``, ``_alias``) and
    trait-only top-level entries (e.g. ``{"04:111111": {"_disabled": True}}``).

    :param schema: The full schema dict (with traits).
    :return: A cleaned schema dict without ``_`` keys, safe for validation.
    """
    return strip_and_orchestrate(schema)


# Heat-side prefixes (CH/DHW domain)
_HEAT_PREFIXES_SET = frozenset(
    (
        "01:",
        "02:",
        "04:",
        "07:",
        "08:",
        "10:",
        "12:",
        "13:",
        "17:",
        "22:",
        "23:",
        "30:",
        "34:",
    )
)
# HVAC-side prefixes (ventilation domain)
_HVAC_PREFIXES_SET = frozenset((HGI_PREFIX, "29:", "32:", "37:", "63:"))


def order_schema(schema: _SchemaT) -> _SchemaT:
    """Return a schema dict with keys ordered for human readability.

    Order:
    1. Root traits (_owner, _comment, etc.)
    2. main_tcs
    3. device_comments
    4. orphans_heat (needs work — visible at top)
    5. orphans_hvac (needs work — visible at top)
    6. Heat devices (01:, 04:, 07:, etc.) sorted by _owner then device ID
    7. HVAC devices (18:, 29:, 32:, 37:, etc.) sorted by _owner then device ID
    8. Any remaining keys (sorted)

    Devices without an _owner sort first (empty string sorts before any
    real owner name), so unclaimed devices bubble to the top of each group.

    :param schema: The schema dict to order.
    :return: A new dict with keys in the specified order.
    """
    if type(schema) is not dict:
        return schema

    root_traits: list[tuple[str, Any]] = []
    main_tcs: list[tuple[str, Any]] = []
    comments: list[tuple[str, Any]] = []
    heat_devices: list[tuple[str, Any]] = []
    hvac_devices: list[tuple[str, Any]] = []
    orphans_heat: list[tuple[str, Any]] = []
    orphans_hvac: list[tuple[str, Any]] = []
    other: list[tuple[str, Any]] = []

    for key, value in schema.items():
        skey = str(key)
        if skey.startswith("_"):
            root_traits.append((key, value))
        elif skey == SZ_MAIN_TCS:
            main_tcs.append((key, value))
        elif skey == SZ_DEVICE_COMMENTS:
            comments.append((key, value))
        elif skey == SZ_ORPHANS_HEAT:
            orphans_heat.append((key, value))
        elif skey == SZ_ORPHANS_HVAC:
            orphans_hvac.append((key, value))
        elif skey[:3] in _HEAT_PREFIXES_SET:
            heat_devices.append((key, value))
        elif skey[:3] in _HVAC_PREFIXES_SET:
            hvac_devices.append((key, value))
        else:
            other.append((key, value))

    # Sort device entries by _owner first, then device ID.
    # Devices without _owner (or with non-dict value) sort first.
    def _sort_key(kv: tuple[str, Any]) -> tuple[str, str]:
        owner = ""
        if isinstance(kv[1], dict):
            owner = str(kv[1].get(SZ_TR_OWNER, ""))
        return (owner, str(kv[0]))

    heat_devices.sort(key=_sort_key)
    hvac_devices.sort(key=_sort_key)
    other.sort(key=lambda kv: str(kv[0]))

    ordered: _SchemaT = {}
    for k, v in root_traits:
        ordered[k] = v
    for k, v in main_tcs:
        ordered[k] = v
    for k, v in comments:
        ordered[k] = v
    for k, v in orphans_heat:
        ordered[k] = v
    for k, v in orphans_hvac:
        ordered[k] = v
    for k, v in heat_devices:
        ordered[k] = v
    for k, v in hvac_devices:
        ordered[k] = v
    for k, v in other:
        ordered[k] = v

    return ordered


def _drop_cache_only_empty_zones(
    merged_schema: _SchemaT, config_schema: _SchemaT
) -> _SchemaT:
    """Drop cache-only zones with no device or name evidence."""
    result = dict(merged_schema)
    for entry_id, entry in merged_schema.items():
        if not isinstance(entry, dict):
            continue
        zones = entry.get(SZ_ZONES)
        if not isinstance(zones, dict) or not zones:
            continue

        config_entry = config_schema.get(entry_id)
        config_zones = (
            config_entry.get(SZ_ZONES)
            if isinstance(config_entry, dict)
            else None
        )
        config_zone_ids = (
            {str(zone_index) for zone_index in config_zones}
            if isinstance(config_zones, dict)
            else set()
        )

        kept_zones = dict(zones)
        dropped: list[str] = []
        for zone_index, zone in zones.items():
            if str(zone_index) in config_zone_ids or not isinstance(
                zone, dict
            ):
                continue
            has_evidence = bool(
                zone.get(SZ_TR_NAME)
                or zone.get(SZ_SENSOR)
                or any(zone.get(SZ_ACTUATORS) or [])
            )
            if not has_evidence:
                del kept_zones[zone_index]
                dropped.append(str(zone_index))

        if not dropped:
            continue
        new_entry = dict(entry)
        if kept_zones:
            new_entry[SZ_ZONES] = kept_zones
        else:
            new_entry.pop(SZ_ZONES, None)
        result[entry_id] = new_entry
        _LOGGER.info(
            "merge_schemas: dropping empty cache-only zone(s) %s from %s",
            ", ".join(sorted(dropped)),
            entry_id,
        )
    return result


def merge_schemas(
    config_schema: _SchemaT,
    cached_schema: _SchemaT,
    *,
    schema_is_ssot: bool = False,
) -> _SchemaT | None:
    """Return the config schema deep merged into the cached schema.

    The **config schema is authoritative** for which devices exist — but
    only when *schema_is_ssot* is True (passive scan mode).  In pre-0.60
    mode (no passive scan), the cache is the source of truth for topology
    because the config may not have a ``CONF_SCHEMA`` key at all (old YAML
    format stores device keys at the top level of options).

    When *schema_is_ssot* is True:
    - The cache is only used to restore learned topology for devices that
      ARE in the config schema.
    - Devices that the user removed from the config schema must NOT come
      back from the cache — they will be re-discovered by the passive scan.

    :param config_schema: The schema defined in the integration configuration.
    :param cached_schema: The schema restored from the client state cache.
    :param schema_is_ssot: When True, config schema is authoritative for
        device existence.  When False (pre-0.60), cache is kept as-is.
    :return: A merged schema dictionary if successful, or None if the cached
        schema is incompatible or less complete than the config.
    """
    # Runtime guard: callers may pass non-dict despite the type hint
    if type(config_schema) is not dict or type(cached_schema) is not dict:
        _LOGGER.warning("merge_schemas: non-dict input, skipping merge")
        return None

    # Explicit child-removal tombstones are authoritative in both directions:
    # drop them from the config schema (defensive consistency) and from the
    # cached schema before any merge logic can resurrect them after restart.
    for child_id in sorted(removed_child_ids(config_schema)):
        config_schema = remove_device_from_schema(config_schema, child_id)
        cached_schema = remove_device_from_schema(cached_schema, child_id)

    # Build a set of device IDs that the config schema says should exist.
    # This is the authoritative list — the cache cannot add devices that
    # the user removed.
    import re

    device_id_re = re.compile(r"^[0-9]{2}:[0-9]{6}$")
    config_device_ids: set[str] = set()
    for key in config_schema:
        if device_id_re.match(str(key)):
            config_device_ids.add(str(key))
    # Also include devices in orphan lists — they're in the config too
    for list_key in _LIST_KEYS:
        if list_key in config_schema and isinstance(
            config_schema[list_key], list
        ):
            config_device_ids.update(config_schema[list_key])
    # Also include devices in remotes/sensors/actuators lists inside device
    # entries — these are part of the config schema too and must not be
    # filtered out by SSOT checks.
    for key, value in config_schema.items():
        if device_id_re.match(str(key)) and isinstance(value, dict):
            for list_key in _ZONE_LIST_KEYS:
                if list_key in value and isinstance(value[list_key], list):
                    config_device_ids.update(value[list_key])

    if is_subset(shrink(config_schema), shrink(cached_schema)):
        # Additional check: ensure cached schema doesn't have devices in
        # remotes/orphans that are not in the config schema
        cached_device_ids = set()
        for key in cached_schema:
            if device_id_re.match(str(key)):
                cached_device_ids.add(str(key))
            if isinstance(cached_schema[key], dict):
                for list_key in _ZONE_LIST_KEYS:
                    if list_key in cached_schema[key] and isinstance(
                        cached_schema[key][list_key], list
                    ):
                        cached_device_ids.update(cached_schema[key][list_key])
        for list_key in _LIST_KEYS:
            if list_key in cached_schema and isinstance(
                cached_schema[list_key], list
            ):
                cached_device_ids.update(cached_schema[list_key])

        # Also check: config schema may have device root entries (e.g. FAN
        # with only _ traits and empty remotes) that shrink removes, making
        # is_subset think config is a subset of cached.  If config has device
        # IDs that cached doesn't, we must merge (not use cached directly).
        config_only_devices = config_device_ids - cached_device_ids

        if (
            cached_device_ids.issubset(config_device_ids)
            and not config_only_devices
        ):
            _LOGGER.info("Using the cached schema (merged with config traits)")
            # Deep merge config into cached so user-authored traits (e.g.
            # _class, _alias) in the config schema take precedence over
            # stale values in the cached schema.  Without this, changing
            # _class in the config flow would be silently ignored when the
            # cached schema has the same device set (issue R24).
            result = deep_merge(config_schema, cached_schema)
        elif config_only_devices:
            _LOGGER.info(
                "Config schema has devices not in cached schema (%s), merging",
                sorted(config_only_devices),
            )
            result = deep_merge(config_schema, cached_schema)
        else:
            _LOGGER.info(
                "Cached schema has extra devices in remotes/orphans, merging"
            )
            result = deep_merge(config_schema, cached_schema)
    else:
        merged_schema: _SchemaT = deep_merge(config_schema, cached_schema)

        if is_subset(shrink(config_schema), shrink(merged_schema)):
            _LOGGER.info("Using a merged schema")
            result = merged_schema
        else:
            _LOGGER.info(
                "Cached schema is a subset of config schema. Skipping cached."
            )
            return None

    # Filter: remove device-ID keys from the result that are NOT in the
    # config schema.  The config schema is authoritative — the cache
    # cannot resurrect devices the user removed.  Only applies in SSOT
    # mode (passive scan).  In pre-0.60 mode, the cache is kept as-is.
    if not schema_is_ssot:
        return cast(_SchemaT | None, result)

    # Empty zones restored only from the cache are not topology evidence:
    # ramses_rf may have created them from null/default replies to probes
    # for unconfigured zone slots (ramses-rf/ramses_cc issue 1546).  Zones
    # declared in the config schema are always preserved, even when empty.
    result = _drop_cache_only_empty_zones(result, config_schema)

    if not config_device_ids:
        # Config has no devices at all — check if the result has any
        # device IDs to drop.  Device IDs can be top-level keys OR
        # entries inside orphan lists (orphans_heat, orphans_hvac, orphans).
        has_devices = any(device_id_re.match(str(k)) for k in result)
        if not has_devices:
            for list_key in _LIST_KEYS:
                if list_key in result and isinstance(result[list_key], list):
                    if any(
                        device_id_re.match(str(d)) for d in result[list_key]
                    ):
                        has_devices = True
                        break
        if not has_devices:
            return cast(_SchemaT | None, result)
        # Config is fully wiped of devices — drop all cached device keys
        # and orphan lists, keep only non-device keys (known_list, etc.)
        _LOGGER.info(
            "merge_schemas: config has no devices, dropping all cached "
            "device entries (user wiped schema)"
        )
        return {
            k: v
            for k, v in result.items()
            if not device_id_re.match(str(k)) and k not in _LIST_KEYS
        }

    filtered: _SchemaT = {}
    for key, value in result.items():
        if device_id_re.match(str(key)) and str(key) not in config_device_ids:
            _LOGGER.info(
                "merge_schemas: dropping %s from cached schema "
                "(not in config schema, user removed it)",
                key,
            )
            continue
        # Clear _skipped flag for devices that are in the config schema
        # (user re-added them after being skipped)
        if device_id_re.match(str(key)) and isinstance(value, dict):
            filtered_value = dict(value)
            filtered_value.pop(SZ_TR_SKIPPED, None)
            # Also filter remotes/sensors lists inside device entries
            for list_key in _ZONE_LIST_KEYS:
                if list_key in filtered_value and isinstance(
                    filtered_value[list_key], list
                ):
                    filtered_value[list_key] = [
                        d
                        for d in filtered_value[list_key]
                        if d in config_device_ids
                    ]
                    if not filtered_value[list_key]:
                        del filtered_value[list_key]
            filtered[key] = filtered_value
        else:
            filtered[key] = value

    # Also filter orphan lists: only keep devices that are in the config
    for list_key in _LIST_KEYS:
        if list_key in filtered and isinstance(filtered[list_key], list):
            filtered[list_key] = [
                d for d in filtered[list_key] if d in config_device_ids
            ]
            if not filtered[list_key]:
                del filtered[list_key]

    return filtered


# Schema keys that hold device IDs in list form
_LIST_KEYS = frozenset({SZ_ORPHANS_HEAT, SZ_ORPHANS_HVAC, "orphans"})
# Schema keys that hold a single device ID as a scalar
_SCALAR_KEYS = frozenset(
    {SZ_SENSOR, SZ_APPLIANCE_CONTROL, "hotwater_valve", "heating_valve"}
)
# Schema keys that hold lists of device IDs inside zone/TCS entries
_ZONE_LIST_KEYS = frozenset({"actuators", "remotes", "sensors"})


def device_in_schema(schema: _SchemaT, device_id: str) -> bool:
    """Return whether a device or child id exists anywhere in the schema.

    Child ids (``01:072034_06`` zones, ``_HW`` DHW zones, UFH circuits
    such as ``02:123456_00``) never appear literally in the schema — they
    map to a zone index under the parent TCS, ``stored_hotwater`` for
    ``_HW``, or a circuit under ``underfloor_heating`` (issue 1230).

    :param schema: The schema dict to search.
    :param device_id: The device or child ID to look up.
    :return: True if the id exists in the schema.
    """
    if "_" not in device_id:
        return device_id in str(schema)

    parent_id, _, child_idx = device_id.rpartition("_")

    tcs_entry = schema.get(parent_id)
    if isinstance(tcs_entry, dict):
        if child_idx == "HW" and SZ_DHW_SYSTEM in tcs_entry:
            return True
        zones = tcs_entry.get(SZ_ZONES)
        if isinstance(zones, dict) and child_idx in zones:
            return True

    # UFH circuit: the parent UFC is nested under a TCS entry
    for tcs_entry in schema.values():
        if not isinstance(tcs_entry, dict):
            continue
        ufh = tcs_entry.get(SZ_UFH_SYSTEM)
        if not isinstance(ufh, dict):
            continue
        ufc_entry = ufh.get(parent_id)
        if not isinstance(ufc_entry, dict):
            continue
        circuits = ufc_entry.get(SZ_CIRCUITS)
        if isinstance(circuits, dict) and child_idx in circuits:
            return True
    return False


def _remove_child_from_schema(schema: _SchemaT, child_id: str) -> None:
    """Remove a child (zone/circuit) entry for a ``parent_id_index`` id."""
    parent_id, _, child_idx = child_id.rpartition("_")

    tcs_entry = schema.get(parent_id)
    if isinstance(tcs_entry, dict):
        # "HW" is the DHW zone; other indexes are heating zones
        if child_idx == "HW" and SZ_DHW_SYSTEM in tcs_entry:
            tcs_entry.pop(SZ_DHW_SYSTEM, None)
            return
        zones = tcs_entry.get(SZ_ZONES)
        if isinstance(zones, dict) and child_idx in zones:
            zones.pop(child_idx, None)
            if not zones:
                del tcs_entry[SZ_ZONES]
            return

    # UFH circuit: the parent UFC is nested under a TCS entry
    for tcs_entry in schema.values():
        if not isinstance(tcs_entry, dict):
            continue
        ufh = tcs_entry.get(SZ_UFH_SYSTEM)
        if not isinstance(ufh, dict):
            continue
        ufc_entry = ufh.get(parent_id)
        if not isinstance(ufc_entry, dict):
            continue
        circuits = ufc_entry.get(SZ_CIRCUITS)
        if not isinstance(circuits, dict) or child_idx not in circuits:
            continue
        del circuits[child_idx]
        if not circuits:
            del ufc_entry[SZ_CIRCUITS]
        if not ufc_entry:
            del ufh[parent_id]
        if not ufh:
            del tcs_entry[SZ_UFH_SYSTEM]
        return


def remove_device_from_schema(schema: _SchemaT, device_id: str) -> _SchemaT:
    """Remove a device_id from anywhere in the schema.

    Searches all locations where a device_id can appear:
    - Top-level orphan lists (orphans_heat, orphans_hvac, orphans)
    - Zone sensor/actuators inside a TCS entry
    - DHW sensor/valves inside a TCS entry
    - appliance_control inside a TCS system
    - remotes/sensors inside an HVAC entry
    - child (zone/circuit) entries for ``parent_id_index`` ids

    Does NOT remove the device's own top-level key (e.g. ``"32:153289": {}``)
    — the caller will merge a new fragment that updates it.

    :param schema: The schema dict to clean.
    :param device_id: The device ID to remove.
    :return: A new schema dict with the device removed from its old location.
    """
    new_schema = deepcopy(schema)

    # 1. Remove from top-level orphan lists
    for key in _LIST_KEYS:
        if key in new_schema and isinstance(new_schema[key], list):
            new_schema[key] = [d for d in new_schema[key] if d != device_id]
            if not new_schema[key]:
                del new_schema[key]

    # 2. Search TCS/HVAC entries for the device
    for tcs_id, tcs_entry in list(new_schema.items()):
        if not isinstance(tcs_entry, dict) or tcs_id in _LIST_KEYS:
            continue
        if tcs_id in (SZ_MAIN_TCS, SZ_DEVICE_COMMENTS):
            continue

        # 2a. Check system.appliance_control
        sys_entry = tcs_entry.get(SZ_SYSTEM, {})
        if isinstance(sys_entry, dict):
            for scalar_key in _SCALAR_KEYS:
                if (
                    scalar_key in sys_entry
                    and sys_entry[scalar_key] == device_id
                ):
                    sys_entry[scalar_key] = None

        # 2b. Check orphans list inside TCS
        if SZ_ORPHANS in tcs_entry and isinstance(tcs_entry[SZ_ORPHANS], list):
            tcs_entry[SZ_ORPHANS] = [
                d for d in tcs_entry[SZ_ORPHANS] if d != device_id
            ]
            if not tcs_entry[SZ_ORPHANS]:
                del tcs_entry[SZ_ORPHANS]

        # 2c. Check zones for sensor and actuators
        zones = tcs_entry.get(SZ_ZONES, {})
        if isinstance(zones, dict):
            for _zone_index, zone in list(zones.items()):
                if not isinstance(zone, dict):
                    continue
                # sensor is a scalar
                if zone.get(SZ_SENSOR) == device_id:
                    zone[SZ_SENSOR] = None
                # actuators is a list
                if "actuators" in zone and isinstance(zone["actuators"], list):
                    zone["actuators"] = [
                        d for d in zone["actuators"] if d != device_id
                    ]
                    if not zone["actuators"]:
                        del zone["actuators"]

        # 2d. Check DHW system for sensor and valves
        dhw = tcs_entry.get(SZ_DHW_SYSTEM, {})
        if isinstance(dhw, dict):
            for scalar_key in (SZ_SENSOR, "hotwater_valve", "heating_valve"):
                if scalar_key in dhw and dhw[scalar_key] == device_id:
                    dhw[scalar_key] = None

        # 2e. Check HVAC remotes/sensors lists
        for list_key in _ZONE_LIST_KEYS:
            if list_key in tcs_entry and isinstance(tcs_entry[list_key], list):
                tcs_entry[list_key] = [
                    d for d in tcs_entry[list_key] if d != device_id
                ]
                if not tcs_entry[list_key]:
                    del tcs_entry[list_key]

        # 2f. Clear _bound/_unbound traits referencing the removed device.
        # A stale FAN._bound would re-register the REM in the FAN's
        # _bound_devices (2411 impersonation table) on every reload
        # (issue 1283).
        bound_val = tcs_entry.get(SZ_TR_BOUND)
        if isinstance(bound_val, str) and bound_val == device_id:
            del tcs_entry[SZ_TR_BOUND]
        elif isinstance(bound_val, list) and device_id in bound_val:
            tcs_entry[SZ_TR_BOUND] = [b for b in bound_val if b != device_id]
            if not tcs_entry[SZ_TR_BOUND]:
                del tcs_entry[SZ_TR_BOUND]
        unbound_val = tcs_entry.get(SZ_TR_UNBOUND)
        if isinstance(unbound_val, list) and device_id in unbound_val:
            tcs_entry[SZ_TR_UNBOUND] = [
                d for d in unbound_val if d != device_id
            ]
            if not tcs_entry[SZ_TR_UNBOUND]:
                del tcs_entry[SZ_TR_UNBOUND]

    # 2g. Child ids (``01:072034_06`` zones, ``_HW`` DHW zones, UFH
    # circuits) are parent_id_index composites — never stored in the
    # slots above; remove the child entry under its parent (issue 1230).
    if "_" in device_id:
        _remove_child_from_schema(new_schema, device_id)

    # 3. Remove from device_comments (top-level dict: device_id → comment)
    if SZ_DEVICE_COMMENTS in new_schema and isinstance(
        new_schema[SZ_DEVICE_COMMENTS], dict
    ):
        new_schema[SZ_DEVICE_COMMENTS].pop(device_id, None)
        if not new_schema[SZ_DEVICE_COMMENTS]:
            del new_schema[SZ_DEVICE_COMMENTS]

    return new_schema


def unbind_device_from_schema(
    schema: _SchemaT,
    device_id: str,
    fan_id: str | None = None,
) -> tuple[_SchemaT, list[str]] | None:
    """Detach a device from FAN entries, keeping its root entry.

    Detaches a REM/DIS (or HVAC sensor) from FAN schema entries
    (issue 1283).

    Unlike remove_device_from_schema (full removal), this is a local,
    non-destructive detach:

    - removes ``device_id`` from the matching FAN entries' ``remotes``
      and/or ``sensors`` lists,
    - clears ``_bound`` declarations between the pair (both directions:
      ``FAN._bound → REM`` and ``REM._bound → FAN``),
    - records an ``_unbound`` tombstone on the device entry listing the
      FAN ids it was detached from, so sync_learned_topology does not
      re-place it while the FAN still reports the binding on-air,
    - lists the device under ``orphans_heat``/``orphans_hvac`` (by
      prefix) so it surfaces via the discovery/review flow as unplaced.

    :param schema: the config schema (``CONF_SCHEMA`` options dict)
    :param device_id: the device to detach (e.g. ``37:018226``)
    :param fan_id: detach only from this FAN; when None, detach from all
        FAN entries that list the device
    :return: ``(new_schema, detached_fan_ids)`` or None when the device
        is not bound to any matching FAN
    """
    new_schema = deepcopy(schema)
    detached: list[str] = []

    for entry_id, entry in new_schema.items():
        if not isinstance(entry_id, str) or not isinstance(entry, dict):
            continue
        if fan_id and entry_id != fan_id:
            continue
        touched = False
        for list_key in (SZ_REMOTES, SZ_SENSORS):
            lst = entry.get(list_key)
            if isinstance(lst, list) and device_id in lst:
                lst.remove(device_id)  # entry is a deepcopy — safe to mutate
                if not lst:
                    del entry[list_key]
                touched = True
        bound_val = entry.get(SZ_TR_BOUND)
        if isinstance(bound_val, str) and bound_val == device_id:
            del entry[SZ_TR_BOUND]
            touched = True
        elif isinstance(bound_val, list) and device_id in bound_val:
            entry[SZ_TR_BOUND] = [b for b in bound_val if b != device_id]
            if not entry[SZ_TR_BOUND]:
                del entry[SZ_TR_BOUND]
            touched = True
        if touched:
            detached.append(entry_id)

    if not detached:
        return None

    # Device-side tombstone + clear its own _bound → FAN declaration
    dev_entry = new_schema.setdefault(device_id, {})
    if isinstance(dev_entry, dict):
        own_bound = dev_entry.get(SZ_TR_BOUND)
        if isinstance(own_bound, str) and own_bound in detached:
            del dev_entry[SZ_TR_BOUND]
        elif isinstance(own_bound, list):
            kept = [b for b in own_bound if b not in detached]
            if kept != own_bound:
                if kept:
                    dev_entry[SZ_TR_BOUND] = kept
                else:
                    del dev_entry[SZ_TR_BOUND]
        unbound = dev_entry.get(SZ_TR_UNBOUND)
        if not isinstance(unbound, list):
            unbound = []
        dev_entry[SZ_TR_UNBOUND] = sorted(
            {*(d for d in unbound if isinstance(d, str)), *detached}
        )

        # Surface as an orphan for the review flow (issue 1257), unless
        # the user explicitly disabled/skipped the device.
        if not dev_entry.get(SZ_TR_DISABLED) and not dev_entry.get(
            SZ_TR_SKIPPED
        ):
            orphan_key = (
                SZ_ORPHANS_HEAT
                if device_id[:3] in _HEAT_PREFIXES
                else SZ_ORPHANS_HVAC
            )
            orphans = new_schema.get(orphan_key)
            if not isinstance(orphans, list):
                orphans = []
            if device_id not in orphans:
                new_schema[orphan_key] = sorted(
                    {*(d for d in orphans if isinstance(d, str)), device_id}
                )

    return new_schema, detached


def _bound_refs(entry: Any) -> set[str]:
    """Return the device ids an entry's ``_bound`` trait points to.

    ``_bound`` is a str or a list[str] depending on the entry type
    (FAN._bound may hold several REMs).
    """
    val = entry.get(SZ_TR_BOUND) if isinstance(entry, dict) else None
    if isinstance(val, str):
        return {val} if val else set()
    if isinstance(val, list):
        return {v for v in val if isinstance(v, str) and v}
    return set()


# Prefixes of schema parents that children claim via _bound/bound traits
# (REM → FAN, actuator/REM → CTL).  Children never claim other children.
_PARENT_PREFIXES: Final[frozenset[str]] = frozenset(
    ("01:", "02:", "23:", "32:")
)


def eligible_devices(schema: _SchemaT) -> set[str]:
    """Return the device ids that may have entities created (issue 1257, 2.3).

    A device is eligible when the user accepted it — its schema entry's
    ``_owner`` equals the root ``_owner`` — or it is part of an accepted
    system: a member of an eligible parent's member lists (zone
    sensor/actuators, DHW sensor/valves, ``appliance_control``,
    ``underfloor_heating`` controllers, TCS-level ``orphans``, HVAC
    ``remotes``/``sensors``/``actuators``, ``_bound``/``bound`` links) or a
    child naming an eligible parent via ``_bound``/``bound``.  Acceptance
    propagates parent → child only; an accepted child never pulls in its
    parent.

    HGIs present in the schema are infrastructure and always eligible;
    ids in the user-authored top-level orphan lists are eligible too
    (discovery candidates get their own dict entries without ``_owner``,
    they are never added to these lists).  ``_disabled`` devices and
    foreign devices (``_owner`` ≠ root) are never eligible, and disabled
    parents do not propagate eligibility to children.

    :param schema: The config-entry schema (with ``_``-traits intact).
    :return: The set of device ids eligible for entity creation.
    """
    root_owner = schema.get(SZ_OWNER, "me")

    def _blocked(device_id: str) -> bool:
        entry = schema.get(device_id)
        if not isinstance(entry, dict):
            return False
        owner = entry.get(SZ_TR_OWNER)
        return bool(entry.get(SZ_TR_DISABLED)) or (
            isinstance(owner, str) and owner != root_owner
        )

    def _member_ids(entry: dict[str, Any]) -> set[str]:
        """Child ids named inside a parent entry."""
        ids: set[str] = set()
        system = entry.get(SZ_SYSTEM)
        if isinstance(system, dict):
            for key in _SCALAR_KEYS:
                value = system.get(key)
                if isinstance(value, str):
                    ids.add(value)
        dhw = entry.get(SZ_DHW_SYSTEM)
        if isinstance(dhw, dict):
            for key in _SCALAR_KEYS:
                value = dhw.get(key)
                if isinstance(value, str):
                    ids.add(value)
        zones = entry.get(SZ_ZONES)
        if isinstance(zones, dict):
            for zone in zones.values():
                if not isinstance(zone, dict):
                    continue
                sensor = zone.get(SZ_SENSOR)
                if isinstance(sensor, str):
                    ids.add(sensor)
                ids.update(
                    a
                    for a in zone.get("actuators") or []
                    if isinstance(a, str)
                )
        ufh = entry.get(SZ_UFH_SYSTEM)
        if isinstance(ufh, dict):
            ids.update(k for k in ufh if _DEVICE_ID_RE.match(str(k)))
        for key in (*_ZONE_LIST_KEYS, SZ_ORPHANS):
            ids.update(i for i in entry.get(key) or [] if isinstance(i, str))
        for key in (SZ_TR_BOUND, SZ_BOUND_TO):
            bound = entry.get(key)
            for value in bound if isinstance(bound, list) else [bound]:
                if (
                    isinstance(value, str)
                    and value[:3] not in _PARENT_PREFIXES
                ):
                    # Only child-typed values count as members; a
                    # parent-typed value is a child→parent claim and is
                    # handled by _claims_parent below.
                    ids.add(value)
        return ids

    def _claims_parent(entry: dict[str, Any]) -> bool:
        """Whether the entry names an eligible parent via a bound trait."""
        for key in (SZ_TR_BOUND, SZ_BOUND_TO):
            bound = entry.get(key)
            values = bound if isinstance(bound, list) else [bound]
            for value in values:
                if (
                    isinstance(value, str)
                    and value[:3] in _PARENT_PREFIXES
                    and value in eligible
                ):
                    return True
        return False

    eligible: set[str] = set()
    for dev_id, entry in schema.items():
        if not (
            isinstance(dev_id, str)
            and _DEVICE_ID_RE.match(dev_id)
            and isinstance(entry, dict)
        ):
            continue
        if _blocked(dev_id):
            continue
        if entry.get(SZ_TR_OWNER) == root_owner or dev_id.startswith(
            HGI_PREFIX
        ):
            eligible.add(dev_id)

    # User-authored top-level orphan lists — accepted by definition.
    for list_key in _LIST_KEYS:
        for dev_id in schema.get(list_key) or []:
            if isinstance(dev_id, str) and not _blocked(dev_id):
                eligible.add(dev_id)

    # Expand parent → child until fixpoint (covers chained links).
    changed = True
    while changed:
        changed = False
        for dev_id in list(eligible):
            entry = schema.get(dev_id)
            if not isinstance(entry, dict):
                continue
            for child_id in _member_ids(entry):
                if child_id not in eligible and not _blocked(child_id):
                    eligible.add(child_id)
                    changed = True
        for dev_id, entry in schema.items():
            if (
                dev_id in eligible
                or not isinstance(entry, dict)
                or _blocked(dev_id)
            ):
                continue
            if _claims_parent(entry):
                eligible.add(dev_id)
                changed = True

    return eligible


def _parse_zone_from_comment(comment: str) -> str | None:
    """Parse zone index from a device comment.

    Comments have format like: "bound to 01:216136. zone 07. codes: ..."
    Returns the zone index (e.g., "07") or None if not found.
    """
    if not comment or not isinstance(comment, str):
        return None
    match = re.search(r"zone\s+([0-9A-Fa-f]+)", comment)
    return match.group(1) if match else None


def _parse_bound_tcs_from_comment(comment: str) -> str | None:
    """Parse TCS ID from a device comment.

    Comments have format like: "bound to 01:216136. zone 07. codes: ..."
    Returns the TCS ID (e.g., "01:216136") or None if not found.
    """
    if not comment or not isinstance(comment, str):
        return None
    match = re.search(r"bound to\s+([0-9A-Fa-f]+:[0-9A-Fa-f]+)", comment)
    return match.group(1) if match else None


def _parse_belongs_to_fan_from_comment(comment: str) -> str | None:
    """Parse FAN ID from a device comment's 'belongs to' phrase.

    Comments have format like: "Likely REM. belongs to 32:150000. codes: ..."
    This is the traffic-inferred HVAC parent (FAN sending directed I/RP to
    the device).  Distinct from 'bound to' which is the heat-domain TCS
    binding, and from the '_bound' schema trait which is the hardware
    handshake (1FC9 pairing).

    Returns the FAN ID (e.g., "32:150000") or None if not found.
    """
    if not comment or not isinstance(comment, str):
        return None
    match = re.search(r"belongs to\s+([0-9A-Fa-f]+:[0-9A-Fa-f]+)", comment)
    return match.group(1) if match else None


def _parse_likely_type_from_comment(comment: str) -> str | None:
    """Parse the likely_type from a device comment's 'Likely X' phrase.

    Comments have format like: "Likely REM. belongs to 32:150000. ..."
    Returns the type (e.g., "REM", "CO2") or None if not found.
    """
    if not comment or not isinstance(comment, str):
        return None
    match = re.search(r"Likely (\w+)", comment)
    return match.group(1) if match else None


def _is_hvac_sensor_class(schema_entry: object) -> bool:
    """Check if a device's schema entry marks it as an HVAC sensor (CO2/HUM).

    Used to filter CO2/HUM devices out of remotes[] — they belong in
    sensors[].  The schema's _class is user-declared and authoritative.
    """
    if not isinstance(schema_entry, dict):
        return False
    dev_class = str(schema_entry.get("_class", "")).upper()
    return dev_class in ("CO2", "HUM", "CO2_SENSOR", "HUMIDITY")


# Valid sensor/actuator prefixes (match ramses_rf DEVICE_ID_REGEX.SEN)
# 18: (HGI) and 13: (BDR) are NOT valid zone sensors
_VALID_ZONE_SENSOR_RE = re.compile(r"^(01|03|04|12|22|34):[0-9A-Fa-f]{6}$")
# Actuators can be any device ID
_VALID_ZONE_ACTUATOR_RE = re.compile(r"^[0-9]{2}:[0-9]{6}$")
# Valid zone indices (must match ramses_rf's SCH_ZON_INDEX: 00-0B, max 12 zones)
_VALID_ZONE_INDEX_RE = re.compile(r"^0[0-9AB]$")


def migrate_known_list_traits(
    schema: dict[str, Any], known_list: dict[str, Any]
) -> dict[str, Any]:
    """Merge pre-0.60 known_list traits into schema entries.

    Iterates through the pre-0.60 known_list entries and transfers trait
    attributes (_class, _faked, _bound, _scheme, _alias) into the
    corresponding schema entry dictionaries.

    :param schema: Target schema dictionary to update.
    :type schema: dict[str, Any]
    :param known_list: Source pre-0.60 known_list dictionary.
    :type known_list: dict[str, Any]
    :returns: Enriched schema dictionary containing merged traits.
    :rtype: dict[str, Any]
    """
    new_schema = dict(schema) if isinstance(schema, dict) else {}

    trait_map = {
        "class": "_class",
        "faked": "_faked",
        "bound": "_bound",
        "scheme": "_scheme",
        "alias": "_alias",
        "heartbeat_timeout": "_heartbeat_timeout",
        "polling_interval": "_polling_interval",
        "is_battery": "_is_battery",
        "locked": "_locked",
    }
    for dev_id, kl_entry in known_list.items():
        if not isinstance(kl_entry, dict) or not kl_entry:
            if dev_id not in new_schema:
                new_schema[dev_id] = {}
            continue
        entry_obj = new_schema.get(dev_id)
        if not isinstance(entry_obj, dict):
            entry_obj = {}
            new_schema[dev_id] = entry_obj
        for kl_key, schema_key in trait_map.items():
            if kl_key in kl_entry and schema_key not in entry_obj:
                entry_obj[schema_key] = kl_entry[kl_key]

    return new_schema


def _is_device_placed_elsewhere_in_learned(
    learned_schema: _SchemaT | None,
    device_id: str,
    tcs_id: str,
    valve_key: str,
) -> bool:
    """Check if device is placed in structural location in learned schema.

    Returns True if *device_id* is placed in any structural location in
    learned schema **other than** the ``valve_key`` slot of ``tcs_id``.
    Structural locations are: zones (sensor/actuators), DHW sensor/valves,
    and ``system.appliance_control``.  Orphan lists are NOT structural —
    a device in ``orphans_heat`` is not "placed".

    Used by step 1c of ``sync_learned_topology`` to distinguish re-parenting
    (device moved from ``hotwater_valve`` to ``appliance_control`` or a zone)
    from the not-yet-discovered case (device absent from the learned schema
    or only in orphans).  Without this check, a user's manual valve
    placement is nulled out whenever the learned schema has ``valve=None``,
    even when ramses_rf simply hasn't captured a ``000C`` binding yet.
    Issue 931.

    :param learned_schema: The learned topology from ``gateway.schema()``.
    :param device_id: The device ID to search for.
    :param tcs_id: The TCS ID whose ``valve_key`` slot to exclude.
    :param valve_key: The valve slot (``hotwater_valve`` or
        ``heating_valve``) to exclude.
    :return: True if the device is placed elsewhere in a structural
        location, False otherwise.
    """
    if not isinstance(learned_schema, dict) or not device_id:
        return False

    for l_tcs_id, l_entry in learned_schema.items():
        if not isinstance(l_entry, dict):
            continue
        if l_tcs_id in (SZ_ORPHANS_HEAT, SZ_ORPHANS_HVAC, SZ_MAIN_TCS):
            continue

        # system.appliance_control
        sys_entry = l_entry.get(SZ_SYSTEM, {})
        if isinstance(sys_entry, dict):
            ac = sys_entry.get(SZ_APPLIANCE_CONTROL)
            if ac == device_id:
                return True

        # zones (sensor / actuators)
        for zone in l_entry.get(SZ_ZONES, {}).values():
            if not isinstance(zone, dict):
                continue
            if zone.get(SZ_SENSOR) == device_id:
                return True
            for act in zone.get(SZ_ACTUATORS, []):
                if act == device_id:
                    return True

        # DHW sensor / valves (exclude the current valve_key slot)
        l_dhw = l_entry.get(SZ_DHW_SYSTEM, {})
        if isinstance(l_dhw, dict):
            if l_dhw.get(SZ_SENSOR) == device_id:
                return True
            for vk in ("hotwater_valve", "heating_valve"):
                if l_tcs_id == tcs_id and vk == valve_key:
                    continue  # this is the slot we're checking
                if l_dhw.get(vk) == device_id:
                    return True

    return False


def sync_learned_topology(
    config_schema: _SchemaT,
    learned_schema: _SchemaT,
    scan_codes: dict[str, list[str]] | None = None,
    scan_domain_ids: dict[str, tuple[str | None, bool]] | None = None,
    removed_devices: set[str] | None = None,
    active_hgi_id: str | None = None,
) -> _SchemaT | None:
    """Sync learned topology from ramses_rf back into the config schema.

    Compares the learned schema (from ``gateway.schema()``) with the config
    entry schema.  If the learned schema has richer topology (devices in
    zones that config has in orphans, new zones, appliance_control), returns
    an enriched config schema.

    Also parses device comments for zone binding information, which is
    important for passive scan mode where ramses_rf doesn't actively
    discover topology.

    Preserves user-authored keys (``_name``, ``_alias``, ``_class``,
    ``_enabled``) and the ``device_comments`` list.

    :param config_schema: The current config entry schema (user intent).
    :param learned_schema: The learned topology from ``gateway.schema()``.
    :param scan_codes: Mapping of device_id → codes_seen from the scan
        engine.  Used for fallback heuristic inference.
    :param scan_domain_ids: Mapping of device_id → ``(domain_id,
        is_authoritative)`` from the scan engine.  ``domain_id`` is
        ``FC``/``FA``/``F9``; ``is_authoritative`` is True when sourced
        from a ``000C`` binding.  Used for authoritative BDR role
        assignment.  Issue 931.
    :param removed_devices: Device IDs the user explicitly removed or
        discarded (``remove_device``, ``discard_discovered_device``, or
        discovery metadata with DISCARDED/REMOVED status).  These must NOT
        be re-added by sync (the learned schema may still reference them
        because ramses_rf has no remove API).
    :param active_hgi_id: Optional device ID of the active local HGI.
    :return: An enriched schema dict if changes were made, or None if the
        config schema already matches or is richer than the learned topology.
    """
    if type(config_schema) is not dict:
        return None

    new_schema = deepcopy(config_schema)
    changed = False

    # Keys that are config-only and must be preserved as-is
    config_only_keys = {SZ_DEVICE_COMMENTS, SZ_MAIN_TCS}

    # 0a-pre. Clean invalid sensor values (e.g. 18: HGI not a zone sensor)
    # ramses_rf's validator rejects non-SEN prefixes as zone sensors.
    # Set to None (not delete) so the zone structure is preserved.
    for tcs_id, tcs_entry in new_schema.items():
        if not isinstance(tcs_entry, dict) or tcs_id in config_only_keys:
            continue
        if tcs_id in (SZ_ORPHANS_HEAT, SZ_ORPHANS_HVAC):
            continue
        zones = tcs_entry.get(SZ_ZONES)
        if not isinstance(zones, dict):
            continue
        for _zone_index, zone in list(zones.items()):
            if not isinstance(zone, dict):
                continue
            sensor = zone.get(SZ_SENSOR)
            if isinstance(sensor, str) and not _VALID_ZONE_SENSOR_RE.match(
                sensor
            ):
                zone[SZ_SENSOR] = None
                changed = True
            elif sensor is not None and not isinstance(sensor, str):
                zone[SZ_SENSOR] = None
                changed = True
            # Also clean actuators list of non-device entries
            if "actuators" in zone:
                cleaned = [
                    a
                    for a in zone["actuators"]
                    if _VALID_ZONE_ACTUATOR_RE.match(a)
                ]
                if cleaned != zone["actuators"]:
                    zone["actuators"] = cleaned
                    if not zone["actuators"]:
                        del zone["actuators"]
                    changed = True

    # 0a-post. Clean up HGI (18:) entries — they are gateways, not TCSes.
    # Remove any heating-specific keys (zones, system, stored_hotwater,
    # underfloor_heating, orphans) that were incorrectly added by earlier
    # versions of sync_learned_topology.  HGI entries should only contain
    # user-authored traits (_skipped, _class, _comment, etc.).
    _HGI_HEATING_KEYS = frozenset(
        {SZ_ZONES, SZ_SYSTEM, SZ_DHW_SYSTEM, SZ_UFH_SYSTEM, SZ_ORPHANS}
    )
    for dev_id, dev_entry in new_schema.items():
        if not isinstance(dev_entry, dict) or not is_hgi_id(str(dev_id)):
            continue
        if dev_id in config_only_keys:
            continue
        for key in _HGI_HEATING_KEYS:
            if key in dev_entry:
                dev_entry.pop(key, None)
                changed = True
        # Remove _skipped from HGI entries — it would cause the scan engine
        # to re-discover the HGI every cycle (the known_list excludes
        # _skipped devices).  HGIs should be in the known_list so the scan
        # engine knows them and doesn't re-discover them.
        if dev_entry.get(SZ_TR_SKIPPED) is True:
            dev_entry.pop(SZ_TR_SKIPPED, None)
            changed = True

    # 0a-post-bis. Remove 18: (HGI) devices from orphan lists — they are
    # gateways, not heating or HVAC devices, and should not be in any
    # orphan list.
    for orphan_key in (SZ_ORPHANS_HEAT, SZ_ORPHANS_HVAC):
        orphan_list = new_schema.get(orphan_key)
        if isinstance(orphan_list, list):
            cleaned = [d for d in orphan_list if not is_hgi_id(d)]
            if cleaned != orphan_list:
                if cleaned:
                    new_schema[orphan_key] = cleaned
                else:
                    new_schema.pop(orphan_key, None)
                changed = True

    # 0a-post-ter. Clear _skipped for devices that have an active role
    # in the schema (zones, DHW, appliance_control, orphans).  A device
    # that is placed somewhere meaningful should not be marked as skipped
    # — _skipped means "user deferred decision" but the device clearly
    # has a role.  This also fixes devices that were skipped in a prior
    # review_discovered session and later got placed by sync_learned_topology.
    active_device_ids: set[str] = set()
    for orphan_key in (SZ_ORPHANS_HEAT, SZ_ORPHANS_HVAC, "orphans"):
        if isinstance(new_schema.get(orphan_key), list):
            active_device_ids.update(new_schema[orphan_key])
    for key, value in new_schema.items():
        if not isinstance(value, dict) or not str(key).startswith(
            (
                "01:",
                "02:",
                "04:",
                "07:",
                "10:",
                "12:",
                "13:",
                "17:",
                "22:",
                "23:",
                "30:",
                "32:",
                "34:",
                "37:",
            )
        ):
            continue
        # TCS entry — collect zone/DHW/appliance_control devices
        if isinstance(value.get(SZ_ZONES), dict):
            for zone in value[SZ_ZONES].values():
                if isinstance(zone, dict):
                    if zone.get(SZ_SENSOR):
                        active_device_ids.add(zone[SZ_SENSOR])
                    if isinstance(zone.get(SZ_ACTUATORS), list):
                        active_device_ids.update(zone[SZ_ACTUATORS])
        if isinstance(value.get(SZ_DHW_SYSTEM), dict):
            dhw = value[SZ_DHW_SYSTEM]
            for dhw_key in (SZ_SENSOR, "hotwater_valve", "heating_valve"):
                if dhw.get(dhw_key):
                    active_device_ids.add(dhw[dhw_key])
        if isinstance(value.get(SZ_SYSTEM), dict):
            ac = value[SZ_SYSTEM].get(SZ_APPLIANCE_CONTROL)
            if ac:
                active_device_ids.add(ac)
        # VCS entry — collect remotes/sensors under a non-skipped FAN (issue 1416)
        if value.get(SZ_TR_SKIPPED) is not True:
            for vcs_key in (SZ_REMOTES, SZ_SENSORS):
                if isinstance(value.get(vcs_key), list):
                    active_device_ids.update(value[vcs_key])
    for dev_id in active_device_ids:
        entry = new_schema.get(dev_id)
        if isinstance(entry, dict) and entry.get(SZ_TR_SKIPPED) is True:
            entry.pop(SZ_TR_SKIPPED, None)
            changed = True

    # 0a-post-quart. Backfill root entries for devices in remotes/sensors/
    # actuators lists that don't have their own root entry.  Before the
    # generate_schema_entry fix, list-based devices (REM/CO2 in remotes[],
    # TRV in zones[], etc.) were accepted without a root entry — so _owner
    # and other traits could never be set on them.  This backfill creates
    # a root entry with the root _owner so SSOT works for these devices.
    # Also backfills _owner on existing entries that are missing it (e.g.
    # auto-discovered devices added with _class but no _owner).
    #
    # HGI discovery candidates (18: with _class: HGI, no _owner) are
    # explicitly excluded — backfilling _owner would silently promote
    # them to accepted pool members (issue 1119).  The user must accept
    # them via the config flow, which sets _owner and triggers a reload.
    root_owner = new_schema.get(SZ_OWNER)

    # Issue 1238: foreign and explicitly removed/discarded devices must
    # never be (re-)placed by the learned topology or by device comments.
    # The scan engine and ramses_rf track all RF traffic, including a
    # neighbour's system, so both can surface devices that do not belong
    # to this installation.  Computed before the backfills below — a
    # device the user removed but which still has a dangling reference
    # in a list (e.g. a REM in a FAN's remotes[]) must not be silently
    # resurrected with a fresh root entry (issue 1257).
    _removed: set[str] = removed_devices or set()
    # Merge persisted removal tombstones for schema children — composite
    # ids like ``<tcs>_<zone_idx>`` the user deleted via remove_device.
    # Stored in the config schema itself so they survive restarts and are
    # available before any post-reload sync runs (issue 1345).
    _removed |= removed_child_ids(config_schema)
    # Deferred (_skipped) devices not already placed in an active role
    # must not be auto-placed either (issues 1136, 1353).
    for dev_id, dev_entry in new_schema.items():
        if (
            isinstance(dev_id, str)
            and _DEVICE_ID_RE.match(dev_id)
            and isinstance(dev_entry, dict)
            and dev_entry.get(SZ_TR_SKIPPED) is True
        ):
            _removed.add(dev_id)
    foreign_ids: set[str] = set()
    if root_owner:
        for dev_id, dev_entry in new_schema.items():
            if (
                isinstance(dev_entry, dict)
                and isinstance(dev_entry.get(SZ_TR_OWNER), str)
                and dev_entry[SZ_TR_OWNER] != root_owner
            ):
                foreign_ids.add(dev_id)

    # Issue 1283: devices detached via unbind_device carry an _unbound
    # tombstone listing the FAN ids they must not be re-placed under.
    # The FAN still reports the binding on-air until an explicit on-air
    # unbind (or hardware gesture), so the learned schema and "belongs
    # to" comments keep claiming it — the tombstone suppresses that.
    unbound_map: dict[str, set[str]] = {}
    for dev_id, dev_entry in new_schema.items():
        if not isinstance(dev_id, str) or not isinstance(dev_entry, dict):
            continue
        unbound = dev_entry.get(SZ_TR_UNBOUND)
        if not isinstance(unbound, list):
            continue
        fan_set = {
            f for f in unbound if isinstance(f, str) and _DEVICE_ID_RE.match(f)
        }
        if fan_set:
            unbound_map[dev_id] = fan_set

    # A _bound trait that redeclares a tombstoned pair (manual schema
    # edit, add_faked_rem) wins — the user re-bound the device.
    for dev_id, fan_set in list(unbound_map.items()):
        dev_entry = new_schema.get(dev_id)
        redeclared = (
            _bound_refs(dev_entry) & fan_set
            if isinstance(dev_entry, dict)
            else set()
        )
        for fid in list(fan_set):
            fan_entry = new_schema.get(fid)
            if isinstance(fan_entry, dict) and dev_id in _bound_refs(
                fan_entry
            ):
                redeclared.add(fid)
        if redeclared:
            remaining = sorted(fan_set - redeclared)
            if isinstance(dev_entry, dict):
                if remaining:
                    dev_entry[SZ_TR_UNBOUND] = remaining
                else:
                    dev_entry.pop(SZ_TR_UNBOUND, None)
                changed = True
            if remaining:
                unbound_map[dev_id] = set(remaining)
            else:
                unbound_map.pop(dev_id, None)
            _LOGGER.info(
                "sync_learned_topology: cleared _unbound for %s "
                "(re-bound to %s)",
                dev_id,
                sorted(redeclared),
            )

    backfill_count = 0
    for dev_id in active_device_ids:
        if dev_id in _removed or dev_id in foreign_ids:
            continue
        if dev_id not in new_schema:
            new_schema[dev_id] = {}
            if root_owner:
                new_schema[dev_id][SZ_TR_OWNER] = root_owner
            changed = True
            backfill_count += 1
            _LOGGER.info(
                "sync_learned_topology: backfilled root entry for %s",
                dev_id,
            )
        elif (
            root_owner
            and isinstance(new_schema[dev_id], dict)
            and SZ_TR_OWNER not in new_schema[dev_id]
        ):
            # Existing entry without _owner — inherit root owner.
            # This happens for auto-discovered devices that were
            # added with _class but no _owner.
            #
            # HGI discovery candidates (18: with _class: HGI) are
            # skipped here — see the comment block above.
            if new_schema[dev_id].get(SZ_TR_SKIPPED):
                # Explicitly deferred in review — leave ownerless so the
                # device stays in the review queue (issue 1474).
                continue
            if (
                is_hgi_id(dev_id)
                and isinstance(new_schema[dev_id], dict)
                and (
                    new_schema[dev_id].get("_class", "").upper() == DevType.HGI
                    or new_schema[dev_id].get("_removed_from_pool")
                )
            ):
                _LOGGER.debug(
                    "sync_learned_topology: skipping _owner "
                    "backfill for HGI discovery candidate %s",
                    dev_id,
                )
                continue
            new_schema[dev_id][SZ_TR_OWNER] = root_owner
            changed = True
            backfill_count += 1
            _LOGGER.info(
                "sync_learned_topology: backfilled _owner for %s",
                dev_id,
            )
    # Also backfill _owner on non-HGI device entries already in the
    # config schema — the TCS controller is a system object (never in
    # client.devices / active_device_ids), and pre-0.60 schemas written
    # before owner tracking have ownerless entries throughout.  Without
    # the stamp, eligible_devices() would gate them out of entity
    # creation (issue 1257).  HGI discovery candidates stay ownerless
    # until the user accepts them via review (issue 1119).
    if root_owner:
        for dev_id, dev_entry in new_schema.items():
            if not (
                isinstance(dev_id, str)
                and _DEVICE_ID_RE.match(dev_id)
                and isinstance(dev_entry, dict)
                and SZ_TR_OWNER not in dev_entry
            ):
                continue
            if dev_id in _removed:
                # Explicitly removed device — leave ownerless so
                # eligible_devices() keeps gating it out (issue 1257).
                continue
            if dev_entry.get(SZ_TR_SKIPPED):
                # Explicitly deferred in review — same rule as for
                # removed devices: a deliberate user state must survive
                # the backfill (issue 1474).
                continue
            if is_hgi_id(dev_id) and (
                dev_entry.get("_class", "").upper() == DevType.HGI
                or dev_entry.get("_removed_from_pool")
            ):
                continue
            dev_entry[SZ_TR_OWNER] = root_owner
            changed = True
            backfill_count += 1
            _LOGGER.info(
                "sync_learned_topology: backfilled _owner for %s "
                "(existing schema entry)",
                dev_id,
            )
    # Also check remotes/sensors lists (not in active_device_ids above)
    for key, value in list(new_schema.items()):
        if not isinstance(value, dict) or not str(key).startswith(
            (
                "01:",
                "02:",
                "04:",
                "07:",
                "10:",
                "12:",
                "13:",
                "17:",
                "22:",
                "23:",
                "30:",
                "32:",
                "34:",
                "37:",
            )
        ):
            continue
        for list_key in _ZONE_LIST_KEYS:
            if list_key in value and isinstance(value[list_key], list):
                for dev_id in value[list_key]:
                    if dev_id in _removed or dev_id in foreign_ids:
                        continue
                    if dev_id not in new_schema:
                        new_schema[dev_id] = {}
                        if root_owner:
                            new_schema[dev_id][SZ_TR_OWNER] = root_owner
                        changed = True
                        backfill_count += 1
                        _LOGGER.info(
                            "sync_learned_topology: backfilled root entry "
                            "for %s (from %s/%s)",
                            dev_id,
                            key,
                            list_key,
                        )
    if backfill_count:
        _LOGGER.info(
            "SSOT backfill: created root entries for %d device(s) that "
            "existed only in lists. Owner set to '%s'.",
            backfill_count,
            root_owner or "(none)",
        )

    # Issue 1353: in an owner-tracked schema, refresh_device_comments
    # writes comments for every scan-engine device (including unaccepted
    # NEW neighbour devices).  Comment-based placement (steps 0b/0c/1g)
    # must only place devices that already exist somewhere in the
    # config schema (root entry, active role, or orphan list).
    configured_device_ids: set[str] = {
        k
        for k, v in new_schema.items()
        if isinstance(k, str)
        and _DEVICE_ID_RE.match(k)
        and isinstance(v, dict)
    }
    configured_device_ids |= active_device_ids
    for orphan_key in (SZ_ORPHANS_HEAT, SZ_ORPHANS_HVAC):
        orphan_list = new_schema.get(orphan_key)
        if isinstance(orphan_list, list):
            configured_device_ids.update(
                d for d in orphan_list if isinstance(d, str)
            )
    for val in new_schema.values():
        if isinstance(val, dict):
            tcs_orphans = val.get(SZ_ORPHANS)
            if isinstance(tcs_orphans, list):
                configured_device_ids.update(
                    d for d in tcs_orphans if isinstance(d, str)
                )

    # Learned TCS entries that must not be synced into the config schema
    # (issue 1238).  Besides foreign-owned or explicitly removed entries,
    # an entirely new heat controller (01:/23:) is gated once the config
    # schema already declares a controller-domain device: a second learned
    # controller is almost always a neighbour's system picked up from RF
    # traffic, and merging it would create phantom climate zones.  A
    # genuine second controller is declared via the config schema or the
    # discovery review flow instead.
    configured_tcs_ids: set[str] = {
        k
        for k, v in config_schema.items()
        if isinstance(k, str)
        and k[:3] in ("01:", "23:")
        and isinstance(v, dict)
    }
    cfg_main_tcs = config_schema.get(SZ_MAIN_TCS)
    if isinstance(cfg_main_tcs, str):
        configured_tcs_ids.add(cfg_main_tcs)
    skipped_learned_tcs: set[str] = set()
    if learned_schema and type(learned_schema) is dict:
        for tcs_id, learned_entry in learned_schema.items():
            if not isinstance(learned_entry, dict):
                continue
            if tcs_id in foreign_ids or tcs_id in _removed:
                skipped_learned_tcs.add(tcs_id)
            elif (
                configured_tcs_ids
                and isinstance(tcs_id, str)
                and tcs_id[:3] in ("01:", "23:")
                and tcs_id not in configured_tcs_ids
            ):
                skipped_learned_tcs.add(tcs_id)
                _LOGGER.info(
                    "sync_learned_topology: not creating new TCS %s — "
                    "not declared in config schema (foreign controller?)",
                    tcs_id,
                )

    # 0. Build GLOBAL placement maps across all TCS entries.
    # These are used in step 1e/1f to detect cross-TCS moves: a device
    # that learned schema places in CTL-B's zone 03 must be removed from
    # CTL-A's config zones too, not just CTL-B's.
    #   learned_device_zones: device_id -> (tcs_id, zone_index) (learned)
    #   comment_device_zones: device_id -> (tcs_id, zone_index) (comments)
    #   learned_dhw_devices:  device_id -> tcs_id
    #   learned_appliance_control: set of device_ids placed as
    #     appliance_control in any TCS (issue 931: DHW→appliance_control
    #     re-parenting must clear the old DHW valve slot).
    learned_device_zones: dict[str, tuple[str, str]] = {}
    comment_device_zones: dict[str, tuple[str, str]] = {}
    learned_dhw_devices: dict[str, str] = {}
    learned_appliance_control: set[str] = set()

    # 0a. Extract zone info from learned schema (ramses_rf's active discovery)
    if learned_schema and type(learned_schema) is dict:
        for tcs_id, learned_entry in learned_schema.items():
            if (
                not isinstance(learned_entry, dict)
                or tcs_id in config_only_keys
            ):
                continue
            if tcs_id in (SZ_ORPHANS_HEAT, SZ_ORPHANS_HVAC):
                continue
            # Foreign-owned, removed, or undeclared controllers (issue
            # 1238) — their learned topology must not drive placement.
            if tcs_id in skipped_learned_tcs:
                continue
            learned_zones_map = learned_entry.get(SZ_ZONES, {})
            if isinstance(learned_zones_map, dict):
                for lz_index, lz in learned_zones_map.items():
                    if not isinstance(lz, dict):
                        continue
                    sensor = lz.get(SZ_SENSOR)
                    if isinstance(sensor, str) and sensor not in foreign_ids:
                        learned_device_zones[sensor] = (tcs_id, lz_index)
                    for act in lz.get("actuators", []):
                        if isinstance(act, str) and act not in foreign_ids:
                            learned_device_zones[act] = (tcs_id, lz_index)
            learned_dhw_entry = learned_entry.get(SZ_DHW_SYSTEM, {})
            if isinstance(learned_dhw_entry, dict):
                dhw_sensor = learned_dhw_entry.get(SZ_SENSOR)
                if (
                    isinstance(dhw_sensor, str)
                    and dhw_sensor not in foreign_ids
                ):
                    learned_dhw_devices[dhw_sensor] = tcs_id
                for valve_key in ("hotwater_valve", "heating_valve"):
                    valve = learned_dhw_entry.get(valve_key)
                    if isinstance(valve, str) and valve not in foreign_ids:
                        learned_dhw_devices[valve] = tcs_id
            # Track appliance_control placements (issue 931: a BDR
            # re-parented from hotwater_valve to appliance_control must
            # have its old DHW valve slot cleared in step 1f).
            learned_sys = learned_entry.get(SZ_SYSTEM, {})
            if isinstance(learned_sys, dict):
                ac = learned_sys.get(SZ_APPLIANCE_CONTROL)
                if isinstance(ac, str) and ac not in foreign_ids:
                    learned_appliance_control.add(ac)

    # 0b. Extract zone info from device comments (passive scan/discovery)
    # This is important for passive scan mode where ramses_rf doesn't actively
    # discover topology, but discovery manager infers bindings from traffic.
    # When a TRV broadcasts zone codes (30C9, 3150), scan engine captures
    # zone_index but may not have bound_to (since dst is --:------ for
    # broadcasts). In that case, infer CTL from main_tcs or only TCS key.
    main_tcs_id = config_schema.get(SZ_MAIN_TCS)
    # Count CTL controllers (01: or 23: with a zones dict) to detect
    # multi-TCS setups.  Issue 1027: in a dual-CTL setup, the main_tcs
    # fallback must not be used for comment-based zone placement — it
    # would assign the second CTL's TRVs to the first CTL, creating
    # phantom zones on the wrong controller.
    ctl_keys_with_zones: list[str] = [
        k
        for k in config_schema
        if isinstance(k, str)
        and k[:3] in ("01:", "23:")
        and isinstance(config_schema.get(k), dict)
        and isinstance(config_schema[k].get(SZ_ZONES), dict)
    ]
    is_multi_tcs = len(ctl_keys_with_zones) > 1
    # Fallback: find the CTL key (01: or 23: prefix) if main_tcs is not set.
    # When multiple 01: keys exist (CTL + sensors), prefer the one with
    # a "zones" dict — zone sensors don't have zones, only the CTL does.
    if not main_tcs_id:
        ctl_keys = [
            k
            for k in config_schema
            if isinstance(k, str)
            and k[:3] in ("01:", "23:")
            and isinstance(config_schema.get(k), dict)
        ]
        if len(ctl_keys) == 1:
            main_tcs_id = ctl_keys[0]
        elif len(ctl_keys) > 1:
            # Multiple CTL keys — prefer the one with a zones dict
            for k in ctl_keys:
                entry = config_schema.get(k)
                if isinstance(entry, dict) and isinstance(
                    entry.get(SZ_ZONES), dict
                ):
                    main_tcs_id = k
                    break

    device_comments = config_schema.get(SZ_DEVICE_COMMENTS, {})
    if isinstance(device_comments, dict):
        for device_id, comment in device_comments.items():
            if not isinstance(comment, str):
                continue
            # Skip non-zone devices (e.g. 18: HGI)
            if not _VALID_ZONE_SENSOR_RE.match(device_id):
                continue
            # Skip CTL (01:) — it is the controller, not a zone member.
            # Its comment may contain "zone NN" (the CTL's own binding zone),
            # but creating a zone from it would add an empty phantom zone.
            if device_id.startswith("01:"):
                continue
            # Skip foreign, removed, or unaccepted devices (issues 905,
            # 1353): refresh_device_comments populates device_comments
            # for all RF traffic seen by the scan engine, including
            # neighbour devices the user has never accepted.  When
            # root_owner is set, only devices already present in the
            # config schema (root entry, active role, or orphan list)
            # may be placed from comments.
            if (
                device_id in foreign_ids
                or device_id in _removed
                or (root_owner and device_id not in configured_device_ids)
            ):
                continue
            # Build comment_device_zones for ALL devices with zone info in
            # comments, even if they're also in learned_device_zones.  This
            # allows comments (from the scan engine, which tracks zone bindings
            # from live traffic) to override stale learned zones (e.g. when
            # the cached schema was corrupted or 000C packets haven't arrived
            # yet).  Step 1g will move devices from their learned zone to
            # their comment zone if they differ.
            comment_tcs_id = _parse_bound_tcs_from_comment(comment)
            zone_index = _parse_zone_from_comment(comment)
            # Skip if bound_to is an HGI (18:) — the HGI is the gateway,
            # not a TCS.  Comments like "bound to 18:072981" on a CTL
            # mean the CTL is paired with that gateway, not that the HGI
            # is a temperature control system with zones.
            if comment_tcs_id and is_hgi_id(comment_tcs_id):
                continue
            # Skip invalid zone indices (ramses_rf only allows 00-0B)
            if zone_index and not _VALID_ZONE_INDEX_RE.match(zone_index):
                continue
            # If no bound_to in comment but zone_index is present, infer CTL.
            # Issue 1027: in a multi-TCS setup, never infer from main_tcs —
            # a TRV broadcasting zone 04 on CTL-B would be wrongly placed on
            # CTL-A (main_tcs), creating phantom zones on the wrong
            # controller.  Instead, try the learned schema first, and only
            # fall back to main_tcs in single-CTL setups.
            if not comment_tcs_id and zone_index:
                if device_id in learned_device_zones:
                    comment_tcs_id = learned_device_zones[device_id][0]
                elif main_tcs_id and not is_multi_tcs:
                    comment_tcs_id = main_tcs_id
            if comment_tcs_id and zone_index:
                comment_device_zones[device_id] = (comment_tcs_id, zone_index)

    # 0c. Extract HVAC parent (FAN) from device comments.
    # The scan engine sets bound_to when a FAN (32:) sends a directed I/RP
    # to a 37:/29: device (operational traffic, not hardware binding).
    # refresh_device_comments writes "belongs to 32:XXXXXX" in the comment.
    # This step builds a map: device_id -> fan_id, used in step 1h to
    # place the device under the FAN's remotes[]/sensors[] list.
    # Distinct from "_bound" (hardware handshake, 1FC9 pairing) — that's
    # the user-declared binding for 2411 routing, handled by step 1i.
    comment_hvac_parent: dict[str, str] = {}
    comment_hvac_type: dict[str, str] = {}
    if isinstance(device_comments, dict):
        for device_id, comment in device_comments.items():
            if not isinstance(comment, str):
                continue
            # Only HVAC device prefixes (37:, 29:) can belong to a FAN
            if not str(device_id).startswith(("37:", "29:")):
                continue
            fan_id = _parse_belongs_to_fan_from_comment(comment)
            if not fan_id or not fan_id.startswith("32:"):
                continue
            if (
                device_id in _removed
                or device_id in foreign_ids
                or (root_owner and device_id not in configured_device_ids)
            ):
                continue
            comment_hvac_parent[device_id] = fan_id
            likely_type = _parse_likely_type_from_comment(comment)
            if likely_type:
                comment_hvac_type[device_id] = likely_type

    # Record sensor devices explicitly assigned to a zone in config_schema
    # so comment-driven placement in step 1g does not move or duplicate them.
    user_assigned_sensors: set[str] = set()
    for entry_value in config_schema.values():
        if isinstance(entry_value, dict) and isinstance(
            entry_value.get(SZ_ZONES), dict
        ):
            for zone_data in entry_value[SZ_ZONES].values():
                if isinstance(zone_data, dict) and (
                    sensor_device_id := zone_data.get(SZ_SENSOR)
                ):
                    user_assigned_sensors.add(str(sensor_device_id))

    # 1. Sync TCS entries (zones, appliance_control, DHW, orphans)
    if learned_schema and isinstance(learned_schema, dict):
        for tcs_id, learned_entry in learned_schema.items():
            if (
                not isinstance(learned_entry, dict)
                or tcs_id in config_only_keys
            ):
                continue
            if tcs_id in (SZ_ORPHANS_HEAT, SZ_ORPHANS_HVAC):
                continue

            # Skip TCS entries that were explicitly removed by the user
            # (remove_device), are foreign-owned, or are undeclared
            # controllers — sync_learned_topology must not (re-)add them
            # from the learned schema (issues 905, 1238).
            if tcs_id in skipped_learned_tcs:
                continue

            # Sync remotes/sensors for FAN/VCS entries (HVAC topology).
            # FANs can also have zones (e.g. Itho VMZ-15V13 zone valves),
            # so we don't skip the rest of the TCS sync — we just sync
            # remotes/sensors here and let the zone/appliance_control/DHW
            # sync below handle them conditionally (each step checks for
            # the presence of the relevant key in the learned entry).
            is_vcs = SZ_REMOTES in learned_entry or SZ_SENSORS in learned_entry
            if is_vcs:
                _LOGGER.info(
                    "sync_learned_topology: VCS sync for %s, learned=%s",
                    tcs_id,
                    learned_entry,
                )
                config_entry = new_schema.get(tcs_id, {})
                if not isinstance(config_entry, dict):
                    config_entry = {}
                    new_schema[tcs_id] = config_entry
                for vcs_key in (SZ_REMOTES, SZ_SENSORS):
                    learned_list = learned_entry.get(vcs_key)
                    if isinstance(learned_list, list) and learned_list:
                        # Skip removed/foreign devices and devices the
                        # user unbound from this FAN (the FAN still
                        # reports them bound on-air — issue 1238/1283).
                        learned_list = [
                            dev_id
                            for dev_id in learned_list
                            if dev_id not in _removed
                            and dev_id not in foreign_ids
                            and tcs_id not in unbound_map.get(dev_id, ())
                        ]
                        # Filter: CO2/HUM devices (by schema _class) belong
                        # in sensors[], not remotes[].  The learned schema
                        # from ramses_rf may misclassify them as remotes.
                        if vcs_key == SZ_REMOTES:
                            filtered = [
                                dev_id
                                for dev_id in learned_list
                                if not _is_hvac_sensor_class(
                                    new_schema.get(dev_id)
                                )
                            ]
                            learned_list = filtered
                        if not learned_list:
                            continue
                        existing = config_entry.get(vcs_key)
                        if existing != learned_list:
                            config_entry[vcs_key] = learned_list
                            changed = True

            config_entry = new_schema.get(tcs_id, {})
            if not isinstance(config_entry, dict):
                config_entry = {}

            # Track original config zone keys — used by step 1b-post2 to
            # distinguish user-created zones (keep even if empty) from
            # phantom zones added by learned/comment sync (remove if empty).
            orig_config_zone_keys: set[str] = set()
            orig_config_zones = config_entry.get(SZ_ZONES)
            if isinstance(orig_config_zones, dict):
                orig_config_zone_keys = set(orig_config_zones.keys())

            # 1a. Sync appliance_control
            learned_sys = learned_entry.get(SZ_SYSTEM, {})
            if isinstance(learned_sys, dict):
                learned_app = learned_sys.get(SZ_APPLIANCE_CONTROL)
                if learned_app:
                    config_sys = config_entry.setdefault(SZ_SYSTEM, {})
                    if (
                        config_sys.get(SZ_APPLIANCE_CONTROL) != learned_app
                        and learned_app not in _removed
                    ):
                        config_sys[SZ_APPLIANCE_CONTROL] = learned_app
                        changed = True

            # 1b. Sync zones — this is the key enrichment
            # Skip FAN/VCS entries (they have remotes/sensors, not zones)
            learned_zones = learned_entry.get(SZ_ZONES)
            if isinstance(learned_zones, dict) and learned_zones:
                config_zones = config_entry.get(SZ_ZONES)
                if not isinstance(config_zones, dict):
                    config_zones = {}
                    config_entry[SZ_ZONES] = config_zones
                for zone_index, learned_zone in learned_zones.items():
                    if not isinstance(learned_zone, dict):
                        continue
                    # Skip zones explicitly removed by the user via
                    # remove_device (child id ``<tcs>_<idx>``, issue 1230)
                    if f"{tcs_id}_{zone_index}" in _removed:
                        continue
                    config_zone = config_zones.setdefault(zone_index, {})
                    # Sync sensor (only if config doesn't already have one
                    # AND the sensor was not explicitly removed or marked
                    # foreign — issue 1238)
                    learned_sensor = learned_zone.get(SZ_SENSOR)
                    if (
                        learned_sensor
                        and not config_zone.get(SZ_SENSOR)
                        and learned_sensor not in _removed
                        and learned_sensor not in foreign_ids
                    ):
                        config_zone[SZ_SENSOR] = learned_sensor
                        changed = True
                    # Sync actuators (union, don't overwrite) — but skip
                    # actuators that were explicitly removed by the user
                    # or marked foreign (issue 1238)
                    learned_actuators = learned_zone.get(SZ_ACTUATORS, [])
                    if learned_actuators:
                        existing_actuators = set(
                            config_zone.get(SZ_ACTUATORS, [])
                        )
                        new_actuators = [
                            actuator_id
                            for actuator_id in learned_actuators
                            if actuator_id not in existing_actuators
                            and actuator_id not in _removed
                            and actuator_id not in foreign_ids
                        ]
                        if new_actuators:
                            config_zone[SZ_ACTUATORS] = sorted(
                                existing_actuators | set(new_actuators)
                            )
                            changed = True
                    # Sync class if learned has it and config doesn't
                    learned_class = learned_zone.get(SZ_CLASS)
                    if learned_class and SZ_CLASS not in config_zone:
                        config_zone[SZ_CLASS] = learned_class
                        changed = True
                    # Sync _name from learned schema (e.g. from 0004 zone_name
                    # packets) if config doesn't already have one
                    learned_name = learned_zone.get(SZ_TR_NAME)
                    if learned_name and not config_zone.get(SZ_TR_NAME):
                        config_zone[SZ_TR_NAME] = learned_name
                        changed = True

            # 1b-post. Sanitize zone assignments — ramses_rf's active discovery
            # sometimes places sensor-type devices (01:, 22:, 34:) in the
            # actuators list instead of as the zone sensor.  This causes
            # RULES EXCEPTIONS in ramses_rf's legacy_trace.  Fix: if a device
            # in actuators is a sensor-type prefix and the zone has no sensor,
            # move it to sensor.
            #
            # Also: ramses_rf sometimes places a TRV (04:) as the zone sensor
            # while a dedicated room thermostat (THM 22: or RND 34:) is stuck
            # in the actuators list.  While TRVs are valid zone sensors per
            # PARENT_RULES, a dedicated thermostat is always preferable.  When
            # both are present, swap: move the TRV to actuators and promote
            # the thermostat to sensor (see issue 813).
            config_zones = config_entry.get(SZ_ZONES)
            if isinstance(config_zones, dict):
                for _zone_index, zone in config_zones.items():
                    if not isinstance(zone, dict):
                        continue
                    # A representative TRV is both the zone sensor and an
                    # actuator.  If a dedicated thermostat is also present,
                    # prefer it as sensor while keeping every TRV in actuators.
                    sensor = zone.get(SZ_SENSOR)
                    actuators = zone.get("actuators")
                    if isinstance(sensor, str) and sensor.startswith("04:"):
                        if not isinstance(actuators, list):
                            zone["actuators"] = [sensor]
                            changed = True
                            _LOGGER.debug(
                                "sync_learned_topology: added representative "
                                "TRV %s to actuators",
                                sensor,
                            )
                        else:
                            thermostat = next(
                                (
                                    a
                                    for a in actuators
                                    if isinstance(a, str)
                                    and a[:3] in ("01:", "22:", "34:")
                                ),
                                None,
                            )
                            if sensor not in actuators:
                                actuators.append(sensor)
                                actuators.sort()
                                changed = True
                            if thermostat:
                                actuators.remove(thermostat)
                                zone[SZ_SENSOR] = thermostat
                                changed = True
                                _LOGGER.debug(
                                    "sync_learned_topology: replaced TRV %s "
                                    "as sensor with dedicated thermostat %s",
                                    sensor,
                                    thermostat,
                                )
                    # Move sensor-type devices from actuators to sensor
                    actuators = zone.get("actuators")
                    if not isinstance(actuators, list):
                        continue
                    sensor = zone.get(SZ_SENSOR)
                    if sensor:
                        # Zone already has a sensor — remove any remaining
                        # sensor-type devices from the actuators list.
                        # They can't be actuators (ramses_rf rejects THM as
                        # actuator: "must be ('BdrSwitch', 'TrvActuator',
                        # 'UfhCircuit')"), and leaving them causes SUPPRESSED
                        # warnings on every reload (issue 1182).
                        _sensor_dev_prefixes = ("01:", "22:", "34:")
                        removed = [
                            a
                            for a in actuators
                            if isinstance(a, str)
                            and a[:3] in _sensor_dev_prefixes
                        ]
                        if removed:
                            actuators[:] = [
                                a
                                for a in actuators
                                if not (
                                    isinstance(a, str)
                                    and a[:3] in _sensor_dev_prefixes
                                )
                            ]
                            changed = True
                            for a in removed:
                                _LOGGER.debug(
                                    "sync_learned_topology: removed %s "
                                    "from actuators (sensor-type device, "
                                    "zone already has sensor %s) — "
                                    "issue 1182",
                                    a,
                                    sensor,
                                )
                            if not actuators:
                                zone.pop("actuators", None)
                        continue  # zone already has a sensor
                    # Find first sensor-type device in actuators
                    for act in list(actuators):
                        if isinstance(act, str) and act[:3] in (
                            "01:",
                            "22:",
                            "34:",
                        ):
                            zone[SZ_SENSOR] = act
                            actuators.remove(act)
                            changed = True
                            _LOGGER.debug(
                                "sync_learned_topology: moved %s from "
                                "actuators to sensor (sanitization)",
                                act,
                            )
                            break
                    if not actuators:
                        zone.pop("actuators", None)

            # 1b-post2. Remove empty phantom zones — zones that were NOT in
            # the original config schema (added by learned/comment sync) and
            # have no sensor, no actuators, and no devices in the learned
            # schema.  These can appear when a CTL comment with "zone NN" was
            # previously processed (creating a phantom zone), and ramses_rf
            # then loaded the cached schema and propagated the empty zone.
            # User-created zones (in original config) are preserved even if
            # temporarily empty — the user may have created them intentionally.
            # Zones carrying a _name are also kept: the name only arrives
            # via a controller 0004 broadcast (authoritative evidence the
            # zone exists — e.g. a zone recreated under a new index before
            # any devices are bound to it, issue 1345).
            config_zones = config_entry.get(SZ_ZONES)
            if isinstance(config_zones, dict):
                learned_zones_for_tcs = learned_entry.get(SZ_ZONES, {})
                for z_index in list(config_zones.keys()):
                    if z_index in orig_config_zone_keys:
                        continue  # user-created zone — keep even if empty
                    cz = config_zones[z_index]
                    if not isinstance(cz, dict):
                        continue
                    if cz.get(SZ_TR_NAME):
                        continue  # controller-named zone — real, not phantom
                    has_sensor = bool(cz.get(SZ_SENSOR))
                    has_actuators = bool(cz.get("actuators"))
                    # Check if learned schema has devices for this zone —
                    # foreign/removed devices don't count (issue 1238)
                    learned_z = learned_zones_for_tcs.get(z_index, {})
                    learned_has_devices = bool(
                        isinstance(learned_z, dict)
                        and (
                            (
                                isinstance(learned_z.get(SZ_SENSOR), str)
                                and learned_z[SZ_SENSOR] not in foreign_ids
                                and learned_z[SZ_SENSOR] not in _removed
                            )
                            or any(
                                isinstance(a, str)
                                and a not in foreign_ids
                                and a not in _removed
                                for a in learned_z.get("actuators", [])
                            )
                        )
                    )
                    if (
                        not has_sensor
                        and not has_actuators
                        and not learned_has_devices
                    ):
                        del config_zones[z_index]
                        changed = True
                        _LOGGER.debug(
                            "sync_learned_topology: removed empty phantom "
                            "zone %s from %s (not in original config, no "
                            "sensor, no actuators, no learned devices)",
                            z_index,
                            tcs_id,
                        )

            # 1c. Sync DHW system — only if the learned entry has DHW.
            # FAN/VCS entries don't have DHW, so skip them to avoid
            # creating an empty dhw_system: {} that would fail SCH_VCS
            # validation (SCH_VCS_DATA has extra=PREVENT_EXTRA).
            learned_dhw = learned_entry.get(SZ_DHW_SYSTEM)
            if (
                isinstance(learned_dhw, dict)
                and learned_dhw
                # Skip if the DHW zone was explicitly removed by the
                # user via remove_device (``<tcs>_HW``, issue 1230)
                and f"{tcs_id}_HW" not in _removed
            ):
                config_dhw = config_entry.setdefault(SZ_DHW_SYSTEM, {})
                learned_dhw_sensor = learned_dhw.get(SZ_SENSOR)
                # Only sync DHW sensor if it was not explicitly removed
                if (
                    learned_dhw_sensor
                    and not config_dhw.get(SZ_SENSOR)
                    and learned_dhw_sensor not in _removed
                ):
                    config_dhw[SZ_SENSOR] = learned_dhw_sensor
                    changed = True
                # Sync valve assignments (hotwater_valve, heating_valve).
                # When the learned schema has valve=None (e.g. after
                # re-parenting a BDR from hotwater_valve to
                # appliance_control), remove the valve from the config
                # too — but only if the device has been actively placed
                # elsewhere in the learned schema.  If the device is
                # simply not yet discovered (absent from the learned
                # schema or only in orphans), preserve the user's manual
                # placement.  Issue 931.
                for valve_key in ("hotwater_valve", "heating_valve"):
                    learned_valve = learned_dhw.get(valve_key)
                    if learned_valve:
                        # Only sync valve if it was not explicitly removed
                        if (
                            config_dhw.get(valve_key) != learned_valve
                            and learned_valve not in _removed
                        ):
                            config_dhw[valve_key] = learned_valve
                            changed = True
                    elif valve_key in config_dhw and config_dhw[valve_key]:
                        placed_device = config_dhw[valve_key]
                        if _is_device_placed_elsewhere_in_learned(
                            learned_schema,
                            placed_device,
                            tcs_id,
                            valve_key,
                        ):
                            config_dhw[valve_key] = None
                            changed = True

            # 1d. Sync TCS-level orphans (only remove devices now in zones)
            learned_tcs_orphans = set(learned_entry.get(SZ_ORPHANS, []))
            config_tcs_orphans = set(config_entry.get(SZ_ORPHANS, []))
            if learned_tcs_orphans != config_tcs_orphans:
                # Only remove from config orphans if they're in a zone now
                all_zone_devices: set[str] = set()
                for zone in config_entry.get(SZ_ZONES, {}).values():
                    if isinstance(zone, dict):
                        if zone.get(SZ_SENSOR):
                            all_zone_devices.add(zone[SZ_SENSOR])
                        all_zone_devices.update(zone.get("actuators", []))
                to_remove = config_tcs_orphans & all_zone_devices
                if to_remove:
                    remaining = sorted(config_tcs_orphans - to_remove)
                    if remaining:
                        config_entry[SZ_ORPHANS] = remaining
                    else:
                        config_entry.pop(SZ_ORPHANS, None)
                    changed = True

            # 1e. Zone→zone and zone→DHW reassignment — clean old locations.
            # Uses the GLOBAL placement maps built in step 0 so that cross-TCS
            # moves are detected: a device that learned schema places in
            # CTL-B's zone 03 is removed from CTL-A's config zones too.
            if (learned_device_zones or learned_dhw_devices) and isinstance(
                config_entry.get(SZ_ZONES), dict
            ):
                for cz_index, cz in list(config_entry[SZ_ZONES].items()):
                    if not isinstance(cz, dict):
                        continue
                    # Clear sensor if it moved to a different zone or to DHW
                    sensor_id = cz.get(SZ_SENSOR)
                    if sensor_id and sensor_id in learned_device_zones:
                        new_tcs, new_zone = learned_device_zones[sensor_id]
                        if new_tcs != tcs_id or new_zone != cz_index:
                            cz[SZ_SENSOR] = None
                            changed = True
                    elif sensor_id and sensor_id in learned_dhw_devices:
                        cz[SZ_SENSOR] = None
                        changed = True
                    # Remove actuators that moved to different zones
                    if "actuators" in cz:
                        new_actuators = [
                            a
                            for a in cz["actuators"]
                            if a not in learned_device_zones
                            or learned_device_zones[a] == (tcs_id, cz_index)
                        ]
                        if new_actuators != cz["actuators"]:
                            cz["actuators"] = new_actuators
                            if not cz["actuators"]:
                                del cz["actuators"]
                            changed = True

            # 1f. DHW→zone/appliance_control reassignment — clear DHW
            # sensor/valves if the learned schema now has the device in a
            # zone (any TCS), as appliance_control, or in a different TCS's
            # DHW.  Issue 931: a BDR re-parented from hotwater_valve to
            # appliance_control must have its old DHW valve slot cleared.
            if (
                learned_device_zones
                or learned_appliance_control
                or learned_dhw_devices
            ) and isinstance(config_entry.get(SZ_DHW_SYSTEM), dict):
                config_dhw = config_entry[SZ_DHW_SYSTEM]
                # Clear DHW sensor if learned placed it in a zone or different TCS
                dhw_sensor = config_dhw.get(SZ_SENSOR)
                if dhw_sensor and (
                    dhw_sensor in learned_device_zones
                    or (
                        dhw_sensor in learned_dhw_devices
                        and learned_dhw_devices[dhw_sensor] != tcs_id
                    )
                ):
                    config_dhw[SZ_SENSOR] = None
                    changed = True
                # Clear DHW valves if learned placed them in a zone,
                # as appliance_control, or in a different TCS
                for valve_key in ("hotwater_valve", "heating_valve"):
                    valve = config_dhw.get(valve_key)
                    if valve and (
                        valve in learned_device_zones
                        or valve in learned_appliance_control
                        or (
                            valve in learned_dhw_devices
                            and learned_dhw_devices[valve] != tcs_id
                        )
                    ):
                        config_dhw[valve_key] = None
                        changed = True

            new_schema[tcs_id] = config_entry

    # 1g. Create zone entries from device comment zone info (passive scan)
    # Important for passive scan where ramses_rf doesn't actively discover
    # topology, but discovery manager inferred zone bindings from traffic.
    # Only uses comment_device_zones (step 0b), not learned_device_zones
    # (step 0a) — those are already handled by step 1b.
    #
    # IMPORTANT: Before adding a device to its comment zone, remove it from
    # any other zone, of any TCS. Otherwise a device that moved zones ends
    # up duplicated in both zones, causing "can't change parent" error.
    if comment_device_zones:
        for device_id, (tcs_id, zone_index) in comment_device_zones.items():
            # Skip DHW sensors (07:) — they belong in stored_hotwater.sensor,
            # not in a heating zone.  The "zone 00" in their comment is the
            # DHW domain, not a heating zone index.
            if device_id.startswith("07:"):
                continue
            # Skip devices explicitly removed by the user via remove_device
            # (issue 905: sync must not re-add removed devices from comments)
            if device_id in _removed:
                continue
            # Skip sensor devices explicitly assigned to a zone in config_schema.
            # User sensor configuration takes precedence over comment-inferred
            # zones to prevent stale comments from moving or duplicating sensors.
            if device_id in user_assigned_sensors:
                continue
            # Skip zones explicitly removed by the user via remove_device
            # (child id ``<tcs>_<idx>``, issue 1230)
            if f"{tcs_id}_{zone_index}" in _removed:
                continue
            # Skip if TCS doesn't exist in config
            if tcs_id not in new_schema:
                continue
            tcs_entry = new_schema[tcs_id]
            if not isinstance(tcs_entry, dict):
                tcs_entry = {}
                new_schema[tcs_id] = tcs_entry

            # Create zone if it doesn't exist
            if SZ_ZONES not in tcs_entry:
                tcs_entry[SZ_ZONES] = {}
            zones = tcs_entry[SZ_ZONES]
            if not isinstance(zones, dict):
                zones = {}
                tcs_entry[SZ_ZONES] = zones

            if zone_index not in zones:
                zones[zone_index] = {}
            zone = zones[zone_index]
            if not isinstance(zone, dict):
                zone = {}
                zones[zone_index] = zone

            # Add device to zone as sensor or actuator
            # Only sensor-type prefixes (01:, 12:, 22:, 34:) can be zone
            # sensors.  TRVs (04:) and other actuator types are always
            # added as actuators, even if the zone has no sensor yet.
            is_sensor_type = device_id[:3] in ("01:", "12:", "22:", "34:")

            # Skip if device is already the sensor of this zone
            if zone.get(SZ_SENSOR) == device_id:
                continue
            if is_sensor_type and zone.get(SZ_SENSOR):
                # The comment's zone already has a sensor, and a
                # sensor-type device can never be a zone actuator —
                # ramses_rf rejects it ("must be ('BdrSwitch',
                # 'TrvActuator', 'UfhCircuit')", issue 1182).  Skip the
                # placement entirely: putting it in actuators just
                # re-creates the SUPPRESSED warnings the 1b-post
                # cleanup removed, and evicting it from its real zone
                # first would leave it unplaced.
                continue

            # Remove device from any other zone, of any TCS, before placing it
            all_zones = [
                other_zone
                for other_tcs in new_schema.values()
                if isinstance(other_tcs, dict)
                and isinstance(other_tcs.get(SZ_ZONES), dict)
                for other_zone in other_tcs[SZ_ZONES].values()
            ]
            for other_zone in all_zones:
                if other_zone is zone or not isinstance(other_zone, dict):
                    continue
                # Remove from actuators
                other_acts = other_zone.get("actuators")
                if isinstance(other_acts, list) and device_id in other_acts:
                    other_acts.remove(device_id)
                    if not other_acts:
                        del other_zone["actuators"]
                    changed = True
                # Clear sensor if it's the device we're moving
                if other_zone.get(SZ_SENSOR) == device_id:
                    other_zone[SZ_SENSOR] = None
                    changed = True

            if is_sensor_type:
                zone[SZ_SENSOR] = device_id
                changed = True
            else:
                # Zone already has a sensor, or device is an actuator type
                if "actuators" not in zone:
                    zone["actuators"] = []
                if device_id not in zone["actuators"]:
                    zone["actuators"].append(device_id)
                    zone["actuators"] = sorted(zone["actuators"])
                    changed = True

    # 1g-post. Place DHW sensors (07:) from device_comments into
    # stored_hotwater.sensor when concrete binding exists.  The scan
    # engine classifies 07: devices as DHW and includes zone info in the
    # comment, but that "zone" is the DHW domain — the device should be
    # stored_hotwater.sensor, not in a heating zone.
    #
    # Multi-TCS and Neighbour Isolation:
    # 1. Skip if the device is already placed in stored_hotwater.sensor
    #    under ANY TCS entry.
    # 2. Require a concrete controller ID in the comment ("bound to 01:...").
    #    NEVER fall back to main_tcs_id.
    # 3. Unassociated or foreign 07: sensors remain in orphans_heat.
    placed_dhw_sensors: set[str] = set()
    for entry in new_schema.values():
        if isinstance(entry, dict) and isinstance(
            entry.get(SZ_DHW_SYSTEM), dict
        ):
            placed_sensor = entry[SZ_DHW_SYSTEM].get(SZ_SENSOR)
            if isinstance(placed_sensor, str):
                placed_dhw_sensors.add(placed_sensor)

    if isinstance(device_comments, dict):
        for device_id, comment in device_comments.items():
            if not isinstance(comment, str) or not device_id.startswith("07:"):
                continue
            if (
                device_id in placed_dhw_sensors
                or device_id in _removed
                or device_id in foreign_ids
                or (root_owner and device_id not in configured_device_ids)
            ):
                continue
            # Find the concrete TCS to place this DHW sensor under
            dhw_tcs_id = _parse_bound_tcs_from_comment(comment)
            if (
                not dhw_tcs_id
                or not dhw_tcs_id.startswith(("01:", "23:"))
                or dhw_tcs_id not in new_schema
            ):
                # No concrete controller binding — keep in orphans_heat
                continue
            tcs_entry = new_schema[dhw_tcs_id]
            if not isinstance(tcs_entry, dict):
                continue
            # Skip if the DHW zone was explicitly removed by the user
            # via remove_device (``<tcs>_HW``, issue 1230)
            if f"{dhw_tcs_id}_HW" in _removed:
                continue
            dhw = tcs_entry.setdefault(SZ_DHW_SYSTEM, {})
            if not dhw.get(SZ_SENSOR):
                dhw[SZ_SENSOR] = device_id
                placed_dhw_sensors.add(device_id)
                changed = True
                # Remove from orphans_heat if present
                orphans = new_schema.get(SZ_ORPHANS_HEAT)
                if isinstance(orphans, list) and device_id in orphans:
                    orphans.remove(device_id)
                    if not orphans:
                        new_schema.pop(SZ_ORPHANS_HEAT, None)
                    changed = True

    # 1h. Place HVAC devices under their FAN based on "belongs to" comments.
    # The scan engine infers bound_to when a FAN (32:) sends a directed I/RP
    # to a 37:/29: device (operational traffic).  refresh_device_comments
    # writes "belongs to 32:XXXXXX" in the comment (distinct from "bound to"
    # which is the heat-domain TCS binding, and from "_bound" which is the
    # hardware handshake for 2411 routing).
    # This step adds the device to the FAN's remotes[] or sensors[] list:
    #   - CO2/HUM → sensors[]
    #   - REM/DIS/other → remotes[]
    # The classification uses the comment's "Likely X" phrase, falling back
    # to the schema's _class trait.
    for device_id, fan_id in comment_hvac_parent.items():
        # Skip FANs the device was explicitly unbound from — the comment
        # still claims "belongs to" until on-air unbinding (issue 1283)
        if fan_id in unbound_map.get(device_id, ()):
            continue
        fan_entry = new_schema.get(fan_id)
        if not isinstance(fan_entry, dict):
            continue
        # Determine list: sensors[] for CO2/HUM, remotes[] for everything else
        likely_type = comment_hvac_type.get(device_id, "")
        schema_entry = new_schema.get(device_id, {})
        schema_class = (
            schema_entry.get("_class")
            if isinstance(schema_entry, dict)
            else None
        )
        # The schema's _class is user-declared and authoritative — it takes
        # precedence over the comment's "Likely X" guess (the scan engine may
        # guess "REM" for a CO2 sensor if it sends similar codes).
        schema_class_str = str(schema_class).upper() if schema_class else ""
        likely_type_str = str(likely_type).upper() if likely_type else ""
        dev_type_upper = schema_class_str or likely_type_str or ""
        is_sensor = dev_type_upper in ("CO2", "HUM", "CO2_SENSOR", "HUMIDITY")
        list_key = SZ_SENSORS if is_sensor else SZ_REMOTES
        target_list = fan_entry.get(list_key)
        if not isinstance(target_list, list):
            target_list = []
            fan_entry[list_key] = target_list
        if device_id not in target_list:
            target_list.append(device_id)
            target_list.sort()
            changed = True
            _LOGGER.info(
                "sync_learned_topology: placed %s (%s) under FAN %s %s[] "
                "from 'belongs to' comment",
                device_id,
                dev_type_upper or "unknown",
                fan_id,
                list_key,
            )
        # Remove from the opposite list if misclassified previously
        other_key = SZ_REMOTES if is_sensor else SZ_SENSORS
        other_list = fan_entry.get(other_key)
        if isinstance(other_list, list) and device_id in other_list:
            other_list.remove(device_id)
            changed = True
            _LOGGER.info(
                "sync_learned_topology: removed %s (%s) from FAN %s %s[] "
                "(reclassified to %s[])",
                device_id,
                dev_type_upper or "unknown",
                fan_id,
                other_key,
                list_key,
            )

    # 1i. Ensure REMs listed in FAN's _bound are also in remotes[].
    # A FAN can have one or more bound REMs (stored as _bound on the FAN
    # entry, copied from the known_list's bound trait).  ramses_rf needs
    # the REM in the FAN's remotes[] list to create the device topology.
    # This step adds any _bound REM that's missing from remotes[].
    # Note: _bound on the FAN means "this REM is bound to this FAN" — it
    # is the canonical place for the binding (a FAN can have multiple
    # bound REMs).  The REM may also have its own _bound trait (pointing
    # back to the FAN) from add_faked_rem, but that is secondary.
    for fan_id, fan_entry in list(new_schema.items()):
        if not isinstance(fan_entry, dict) or not isinstance(fan_id, str):
            continue
        if not fan_id.startswith("32:"):
            continue  # only FAN devices
        bound_rem = fan_entry.get("_bound")
        if not isinstance(bound_rem, str) or not bound_rem.startswith("37:"):
            continue  # _bound should be a REM device ID
        if bound_rem in _removed or bound_rem in foreign_ids:
            continue
        # Add REM to FAN's remotes[] list if not already present
        remotes = fan_entry.get(SZ_REMOTES)
        if not isinstance(remotes, list):
            remotes = []
            fan_entry[SZ_REMOTES] = remotes
        if bound_rem not in remotes:
            remotes.append(bound_rem)
            remotes.sort()
            changed = True

    # 2. Sync top-level orphans_heat — remove devices now in zones or DHW
    config_heat_orphans = set(new_schema.get(SZ_ORPHANS_HEAT, []))
    # Always run this step when there are config orphans, even if they match
    # learned orphans.  Devices may have been placed in zones via device
    # comments (comment_device_zones) even when ramses_rf's learned schema
    # still has them in orphans_heat (e.g. THM/RND zone binding from 000A
    # packets — see issue 813: thermostats appeared in both orphans_heat
    # AND the correct zone until HA restart).
    if config_heat_orphans:
        # Find devices that are in config orphans but in a zone or DHW in
        # learned schema, in new_schema (already updated by steps 1b/1c),
        # or in device comments.
        all_learned_zone_devices: set[str] = set()
        # Scan learned schema
        for learned_entry in (learned_schema or {}).values():
            if not isinstance(learned_entry, dict):
                continue
            for zone in learned_entry.get(SZ_ZONES, {}).values():
                if isinstance(zone, dict):
                    sensor = zone.get(SZ_SENSOR)
                    if isinstance(sensor, str):
                        all_learned_zone_devices.add(sensor)
                    for a in zone.get("actuators", []):
                        if isinstance(a, str):
                            all_learned_zone_devices.add(a)
            # Also check DHW sensor and valves
            learned_dhw = learned_entry.get(SZ_DHW_SYSTEM, {})
            if isinstance(learned_dhw, dict):
                dhw_sensor = learned_dhw.get(SZ_SENSOR)
                if isinstance(dhw_sensor, str):
                    all_learned_zone_devices.add(dhw_sensor)
                for valve_key in ("hotwater_valve", "heating_valve"):
                    valve = learned_dhw.get(valve_key)
                    if isinstance(valve, str):
                        all_learned_zone_devices.add(valve)

        # Scan new_schema (already updated by steps 1b/1c) — this catches
        # devices placed in zones by comment-based sync even when the
        # learned schema still has them in orphans_heat.
        for ns_entry in new_schema.values():
            if not isinstance(ns_entry, dict):
                continue
            for zone in ns_entry.get(SZ_ZONES, {}).values():
                if isinstance(zone, dict):
                    sensor = zone.get(SZ_SENSOR)
                    if isinstance(sensor, str):
                        all_learned_zone_devices.add(sensor)
                    for a in zone.get("actuators", []):
                        if isinstance(a, str):
                            all_learned_zone_devices.add(a)
            ns_dhw = ns_entry.get(SZ_DHW_SYSTEM, {})
            if isinstance(ns_dhw, dict):
                dhw_sensor = ns_dhw.get(SZ_SENSOR)
                if isinstance(dhw_sensor, str):
                    all_learned_zone_devices.add(dhw_sensor)
                for valve_key in ("hotwater_valve", "heating_valve"):
                    valve = ns_dhw.get(valve_key)
                    if isinstance(valve, str):
                        all_learned_zone_devices.add(valve)

        # Also check devices in zones from device comments
        all_learned_zone_devices.update(comment_device_zones.keys())

        to_remove = config_heat_orphans & all_learned_zone_devices
        to_remove |= config_heat_orphans & _removed
        # Also remove HGI gateways (18:) — they are not heating devices
        to_remove |= {
            d
            for d in config_heat_orphans
            if isinstance(d, str) and is_hgi_id(d)
        }
        if to_remove:
            remaining = sorted(
                d
                for d in (config_heat_orphans - to_remove)
                if isinstance(d, str)
            )
            if remaining:
                new_schema[SZ_ORPHANS_HEAT] = remaining
            else:
                new_schema.pop(SZ_ORPHANS_HEAT, None)
            changed = True

    # 2b. Place BDRs (13:) and OTBs (10:) from orphans_heat using
    # authoritative domain_id from the scan engine's 000C binding table.
    # The 000C binding is the authoritative source for domain assignment:
    #   - domain FA → hotwater_valve (DHW relay, HTG slot 00)
    #   - domain F9 → heating_valve (heating relay, HTG slot 01)
    #   - domain FC → appliance_control (boiler relay / OTB, APP slot)
    # Only authoritative domain_id (from 000C, is_authoritative=True) is
    # used for auto-placement.  Non-authoritative hints (3B00/3EF0) are
    # NOT used here — they are ambiguous (both appliance_control and
    # hotwater_valve relays send 3EF0).  See issue 931.
    # The old heuristic keyed on "1100" in scan_codes, but 1100 is boiler
    # parameters broadcast by the appliance_control, not a DHW-valve-
    # specific signal — it caused false assignments in multi-BDR systems.
    if scan_domain_ids and isinstance(scan_domain_ids, dict):
        heat_orphans = set(new_schema.get(SZ_ORPHANS_HEAT, []))
        # Build sets of orphaned BDRs/OTBs by authoritative domain_id
        fa_bdrs: set[str] = set()  # hotwater_valve candidates
        f9_bdrs: set[str] = set()  # heating_valve candidates
        fc_relays: set[str] = set()  # appliance_control candidates
        for dev_id in heat_orphans:
            if not isinstance(dev_id, str):
                continue
            # Foreign/removed devices are never auto-placed (issue 1238)
            if dev_id in foreign_ids or dev_id in _removed:
                continue
            if not dev_id.startswith(("13:", "10:")):
                continue
            domain_id, is_auth = scan_domain_ids.get(dev_id, (None, False))
            if not is_auth or not domain_id:
                continue
            if domain_id == "FA" and dev_id.startswith("13:"):
                fa_bdrs.add(dev_id)
            elif domain_id == "F9" and dev_id.startswith("13:"):
                f9_bdrs.add(dev_id)
            elif domain_id == "FC":
                fc_relays.add(dev_id)

        if fa_bdrs or f9_bdrs or fc_relays:
            # Find the main TCS entry
            main_tcs = new_schema.get(SZ_MAIN_TCS)
            target_tcs_id: str | None = (
                main_tcs
                if isinstance(main_tcs, str)
                and isinstance(new_schema.get(main_tcs), dict)
                else next(
                    (
                        k
                        for k, v in new_schema.items()
                        if isinstance(k, str)
                        and k.startswith("01:")
                        and isinstance(v, dict)
                        and isinstance(v.get(SZ_SYSTEM), dict)
                    ),
                    None,
                )
            )
            if target_tcs_id:
                tcs_entry = new_schema[target_tcs_id]
                # Place DHW valves (FA → hotwater_valve, F9 → heating_valve)
                # — unless the DHW zone was explicitly removed by the
                # user via remove_device (``<tcs>_HW``, issue 1230)
                if (fa_bdrs or f9_bdrs) and (
                    f"{target_tcs_id}_HW" not in _removed
                ):
                    dhw = tcs_entry.setdefault(SZ_DHW_SYSTEM, {})
                    for dev_id in sorted(fa_bdrs):
                        if not dhw.get("hotwater_valve"):
                            dhw["hotwater_valve"] = dev_id
                            heat_orphans.discard(dev_id)
                            changed = True
                            _LOGGER.info(
                                "sync_learned_topology: placed %s as "
                                "hotwater_valve (domain FA from 000C, "
                                "was orphan)",
                                dev_id,
                            )
                    for dev_id in sorted(f9_bdrs):
                        if not dhw.get("heating_valve"):
                            dhw["heating_valve"] = dev_id
                            heat_orphans.discard(dev_id)
                            changed = True
                            _LOGGER.info(
                                "sync_learned_topology: placed %s as "
                                "heating_valve (domain F9 from 000C, "
                                "was orphan)",
                                dev_id,
                            )
                # Place appliance_control (FC → system.appliance_control)
                if fc_relays:
                    config_sys = tcs_entry.setdefault(SZ_SYSTEM, {})
                    existing_app = config_sys.get(SZ_APPLIANCE_CONTROL)
                    for dev_id in sorted(fc_relays):
                        if existing_app and existing_app != dev_id:
                            _LOGGER.debug(
                                "sync_learned_topology: %s has domain FC "
                                "but appliance_control already set to %s",
                                dev_id,
                                existing_app,
                            )
                            continue
                        if existing_app != dev_id:
                            config_sys[SZ_APPLIANCE_CONTROL] = dev_id
                            existing_app = dev_id
                            heat_orphans.discard(dev_id)
                            changed = True
                            _LOGGER.info(
                                "sync_learned_topology: placed %s as "
                                "appliance_control (domain FC from 000C, "
                                "was orphan)",
                                dev_id,
                            )
                if heat_orphans != set(new_schema.get(SZ_ORPHANS_HEAT, [])):
                    if heat_orphans:
                        new_schema[SZ_ORPHANS_HEAT] = sorted(heat_orphans)
                    else:
                        new_schema.pop(SZ_ORPHANS_HEAT, None)

    # 2c. Infer appliance_control from scan codes — 10: devices that send
    # 3220 (boiler parameters) or 3EF0 (actuator cycle) are OpenTherm
    # Bridges / boiler controllers, not zone actuators.  In passive scan
    # mode, the HGI doesn't query 000C with zone_type FC (appliance_control),
    # so the only way to identify the appliance_control is from these codes.
    # This moves such devices from orphans_heat to system.appliance_control.
    if scan_codes:
        heat_orphans = set(new_schema.get(SZ_ORPHANS_HEAT, []))
        otb_codes = {"3220", "3EF0", "1FD4"}
        otb_in_orphans = {
            dev_id
            for dev_id in heat_orphans
            if isinstance(dev_id, str)
            and dev_id.startswith("10:")
            and dev_id not in foreign_ids
            and dev_id not in _removed
            and otb_codes & set(scan_codes.get(dev_id, []))
        }
        if otb_in_orphans:
            main_tcs = new_schema.get(SZ_MAIN_TCS)
            target_tcs_id = (
                main_tcs
                if isinstance(main_tcs, str)
                and isinstance(new_schema.get(main_tcs), dict)
                else next(
                    (
                        k
                        for k, v in new_schema.items()
                        if isinstance(k, str)
                        and k.startswith("01:")
                        and isinstance(v, dict)
                    ),
                    None,
                )
            )
            if target_tcs_id:
                tcs_entry = new_schema[target_tcs_id]
                config_sys = tcs_entry.setdefault(SZ_SYSTEM, {})
                existing_app = config_sys.get(SZ_APPLIANCE_CONTROL)
                for dev_id in sorted(otb_in_orphans):
                    if existing_app and existing_app != dev_id:
                        _LOGGER.debug(
                            "sync_learned_topology: %s sends OTB codes but "
                            "appliance_control already set to %s",
                            dev_id,
                            existing_app,
                        )
                        continue
                    if existing_app != dev_id:
                        config_sys[SZ_APPLIANCE_CONTROL] = dev_id
                        existing_app = dev_id
                        heat_orphans.discard(dev_id)
                        changed = True
                        _LOGGER.info(
                            "sync_learned_topology: inferred %s as "
                            "appliance_control (sends OTB codes, was orphan)",
                            dev_id,
                        )
                if heat_orphans:
                    new_schema[SZ_ORPHANS_HEAT] = sorted(heat_orphans)
                else:
                    new_schema.pop(SZ_ORPHANS_HEAT, None)

    # 2d. Place orphaned sensor-type devices (22:, 34:) as zone sensors.
    # In passive scan mode, thermostats (22:) and room sensors (34:) may
    # only broadcast 30C9 (setpoint) which has no zone index.  If a zone
    # has actuators (TRVs) but no sensor, and there's an orphaned sensor-
    # type device, place it as that zone's sensor.  This is a heuristic:
    # it only fires when the number of orphaned sensor-type devices equals
    # the number of zones missing a sensor, so each orphan maps to exactly
    # one zone.  When counts don't match, we leave them as orphans rather
    # than guessing wrong.
    if scan_codes:
        heat_orphans = set(new_schema.get(SZ_ORPHANS_HEAT, []))
        sensor_prefixes = ("22:", "34:")
        orphan_sensors = sorted(
            d
            for d in heat_orphans
            if isinstance(d, str)
            and d[:3] in sensor_prefixes
            and d not in foreign_ids
            and d not in _removed
        )
        if orphan_sensors:
            # Find zones with actuators but no sensor across all TCS entries
            for tcs_id, tcs_entry in list(new_schema.items()):
                if not isinstance(tcs_entry, dict) or not tcs_id.startswith(
                    "01:"
                ):
                    continue
                zones = tcs_entry.get(SZ_ZONES)
                if not isinstance(zones, dict):
                    continue
                zones_needing_sensor: list[str] = []
                for zone_index, zone in zones.items():
                    if not isinstance(zone, dict):
                        continue
                    if not zone.get(SZ_SENSOR) and zone.get("actuators"):
                        zones_needing_sensor.append(zone_index)
                # Only place when counts match exactly — one orphan per zone
                if (
                    len(zones_needing_sensor) == len(orphan_sensors)
                    and orphan_sensors
                ):
                    for zone_index, dev_id in zip(
                        zones_needing_sensor, orphan_sensors, strict=False
                    ):
                        zones[zone_index][SZ_SENSOR] = dev_id
                        heat_orphans.discard(dev_id)
                        changed = True
                        _LOGGER.info(
                            "sync_learned_topology: placed orphaned %s as "
                            "sensor for zone %s (heuristic: zone has "
                            "actuators but no sensor)",
                            dev_id,
                            zone_index,
                        )
                    if heat_orphans:
                        new_schema[SZ_ORPHANS_HEAT] = sorted(heat_orphans)
                    else:
                        new_schema.pop(SZ_ORPHANS_HEAT, None)

    # 2e. Infer zone class from actuator types.  In passive scan mode,
    # ramses_rf's learned schema returns class=None for all zones because
    # zone-class eavesdropping is disabled (commented out in
    # best_zon_class).  Without a class, ramses_cc creates generic
    # heating zones instead of radiator_valve zones, so climate entities
    # show default names and lack the expected behaviour.  Infer
    # radiator_valve when a zone has TRV (04:) actuators and no explicit
    # class — TRVs are radiator valves by definition.  Issue 947.
    for tcs_id, tcs_entry in new_schema.items():
        if not isinstance(tcs_entry, dict) or tcs_id in config_only_keys:
            continue
        if tcs_id in (SZ_ORPHANS_HEAT, SZ_ORPHANS_HVAC):
            continue
        zones = tcs_entry.get(SZ_ZONES)
        if not isinstance(zones, dict):
            continue
        for zone in zones.values():
            if not isinstance(zone, dict):
                continue
            if zone.get(SZ_CLASS):
                continue  # user or learned already set a class
            actuators = zone.get(SZ_ACTUATORS)
            if not isinstance(actuators, list) or not actuators:
                continue
            # Only infer when ALL actuators are TRVs (04: prefix).  Mixed
            # actuator types (e.g. TRV + UFC) need an explicit class.
            if all(
                isinstance(a, str) and a.startswith("04:") for a in actuators
            ):
                zone[SZ_CLASS] = "radiator_valve"
                changed = True
                _LOGGER.info(
                    "sync_learned_topology: inferred radiator_valve "
                    "class for zone (TRV actuators, no explicit class)",
                )

    # 2f. Fallback placement for non-authoritative FC BDRs.  When a BDR
    # (13:) broadcasts 3EF0 (TPI loop), the scan engine assigns a
    # non-authoritative FC domain hint.  Step 2b only uses authoritative
    # domain_ids (from 000C bindings), so the BDR stays in orphans_heat.
    # However, when the appliance_control slot is already occupied by
    # another device (e.g. an OTB) and the hotwater_valve slot is empty,
    # the BDR is most likely the DHW valve relay — both relays broadcast
    # 3EF0, and a BDR with no zone assignment is the DHW valve, not a
    # zone actuator.  Issue 947 (also 931).
    if scan_domain_ids and isinstance(scan_domain_ids, dict):
        heat_orphans = set(new_schema.get(SZ_ORPHANS_HEAT, []))
        # Find the main TCS for placement
        main_tcs = new_schema.get(SZ_MAIN_TCS)
        target_tcs_id_2f: str | None = (
            main_tcs
            if isinstance(main_tcs, str)
            and isinstance(new_schema.get(main_tcs), dict)
            else next(
                (
                    k
                    for k, v in new_schema.items()
                    if isinstance(k, str)
                    and k.startswith("01:")
                    and isinstance(v, dict)
                ),
                None,
            )
        )
        if target_tcs_id_2f:
            tcs_entry_2f = new_schema[target_tcs_id_2f]
            # Check if appliance_control is already occupied
            sys_entry_2f = tcs_entry_2f.get(SZ_SYSTEM, {})
            existing_app = (
                sys_entry_2f.get(SZ_APPLIANCE_CONTROL)
                if isinstance(sys_entry_2f, dict)
                else None
            )
            # Check if hotwater_valve is empty
            dhw_entry_2f = tcs_entry_2f.get(SZ_DHW_SYSTEM, {})
            existing_hwv = (
                dhw_entry_2f.get("hotwater_valve")
                if isinstance(dhw_entry_2f, dict)
                else None
            )
            if existing_app and not existing_hwv:
                # Find non-authoritative FC BDRs in orphans
                fallback_bdrs = sorted(
                    dev_id
                    for dev_id in heat_orphans
                    if isinstance(dev_id, str)
                    and dev_id.startswith("13:")
                    and dev_id != existing_app
                    and dev_id not in foreign_ids
                    and dev_id not in _removed
                    and scan_domain_ids.get(dev_id, (None, False))
                    == ("FC", False)
                )
                if fallback_bdrs and (
                    f"{target_tcs_id_2f}_HW" not in _removed
                ):
                    dhw = tcs_entry_2f.setdefault(SZ_DHW_SYSTEM, {})
                    dev_id = fallback_bdrs[0]
                    dhw["hotwater_valve"] = dev_id
                    heat_orphans.discard(dev_id)
                    changed = True
                    _LOGGER.info(
                        "sync_learned_topology: placed %s as "
                        "hotwater_valve (non-auth FC hint, "
                        "appliance_control occupied by %s, issue 947)",
                        dev_id,
                        existing_app,
                    )
                    if heat_orphans:
                        new_schema[SZ_ORPHANS_HEAT] = sorted(heat_orphans)
                    else:
                        new_schema.pop(SZ_ORPHANS_HEAT, None)

    # 3. Sync top-level orphans_hvac — remove devices now in HVAC entries
    config_hvac_orphans = set(new_schema.get(SZ_ORPHANS_HVAC, []))
    learned_hvac_orphans = set((learned_schema or {}).get(SZ_ORPHANS_HVAC, []))
    # Run if orphans differ OR if we placed devices from comments (step 1h)
    # — even when config and learned orphans match, step 1h may have moved
    # a device from orphans to a FAN's remotes[]/sensors[].
    if config_hvac_orphans and (
        config_hvac_orphans != learned_hvac_orphans or comment_hvac_parent
    ):
        # Find devices in config orphans that are in an HVAC entry in learned
        all_hvac_entry_devices: set[str] = set()
        for key, val in (learned_schema or {}).items():
            if not isinstance(val, dict):
                continue
            if key in config_only_keys or key in (
                SZ_ORPHANS_HEAT,
                SZ_ORPHANS_HVAC,
            ):
                continue
            # HVAC entries have remotes/sensors lists
            for list_key in _ZONE_LIST_KEYS:
                if list_key in val and isinstance(val[list_key], list):
                    all_hvac_entry_devices.update(
                        d
                        for d in val[list_key]
                        if key not in unbound_map.get(d, ())
                    )
        # Also check the config schema (step 1h may have added remotes
        # from device comments that aren't in the learned schema yet)
        for key, val in new_schema.items():
            if not isinstance(val, dict):
                continue
            if key in config_only_keys or key in (
                SZ_ORPHANS_HEAT,
                SZ_ORPHANS_HVAC,
            ):
                continue
            for list_key in _ZONE_LIST_KEYS:
                if list_key in val and isinstance(val[list_key], list):
                    all_hvac_entry_devices.update(
                        d
                        for d in val[list_key]
                        if key not in unbound_map.get(d, ())
                    )
        to_remove = config_hvac_orphans & all_hvac_entry_devices
        to_remove |= config_hvac_orphans & _removed
        # Also remove HGI gateways (18:) — they are not HVAC devices
        to_remove |= {
            d
            for d in config_hvac_orphans
            if isinstance(d, str) and is_hgi_id(d)
        }
        if to_remove:
            remaining = sorted(config_hvac_orphans - to_remove)
            if remaining:
                new_schema[SZ_ORPHANS_HVAC] = remaining
            else:
                new_schema.pop(SZ_ORPHANS_HVAC, None)
            changed = True

    # 4. Create schema entries for HGI (18:) devices from device_comments & active_hgi_id.
    # The scan engine tracks HGIs (classified as HGI type), and
    # refresh_device_comments creates comments for them.  But ramses_rf's
    # learned schema doesn't include HGIs (they're gateways, not TCSes).
    # Without this step, HGIs would only exist in device_comments and the
    # known_list — never in the schema.  By creating a schema entry with
    # _class: "HGI", we track them in the schema so the known_list can
    # eventually be removed.  The entry must NOT have _skipped, otherwise
    # derive_known_list_from_schema would exclude it from the known_list
    # and the scan engine would re-discover the HGI every cycle.
    # If the device matches the active local HGI and root_owner is set,
    # populate _owner: root_owner.
    # strip_schema_extensions drops these entries before passing to
    # ramses_rf (which doesn't support HGI at root level).
    hgi_ids: set[str] = set()
    if (
        active_hgi_id
        and isinstance(active_hgi_id, str)
        and is_hgi_id(active_hgi_id)
        and active_hgi_id != DEFAULT_HGI_ID
    ):
        hgi_ids.add(active_hgi_id)
    device_comments = new_schema.get(SZ_DEVICE_COMMENTS, {})
    if isinstance(device_comments, dict):
        for dev_id in device_comments:
            if (
                isinstance(dev_id, str)
                and is_hgi_id(dev_id)
                and dev_id != DEFAULT_HGI_ID
                and dev_id not in foreign_ids
                and dev_id not in _removed
            ):
                hgi_ids.add(dev_id)
    for dev_id in sorted(hgi_ids):
        if dev_id not in new_schema:
            new_schema[dev_id] = {SZ_TR_CLASS: DevType.HGI}
            # Do NOT auto-set _owner for the active HGI.  All HGIs
            # (including the primary) go through "Review Discovered
            # Devices" as discovery candidates (no _owner).  The
            # user sets _owner and _preferred_type via the review
            # flow.  The HGI is still in the known_list (devices
            # without _owner are not foreign), so commands work.
            changed = True
        elif isinstance(new_schema[dev_id], dict):
            if SZ_TR_CLASS not in new_schema[dev_id]:
                new_schema[dev_id][SZ_TR_CLASS] = DevType.HGI
                changed = True
            # Do NOT auto-enrich with _owner — leave as discovery
            # candidate for user review.

    # 5. Update device comments with zone info from the learned schema.
    # The scan engine's zone_index comes from 30C9 broadcast packets, which
    # often default to zone 00.  The learned schema (from ramses_rf's active
    # discovery via 0004/0005 config packets) has the authoritative zone
    # assignments.  Replace the zone info in comments to match the learned
    # schema so comments reflect the real topology, not broadcast defaults.
    if learned_device_zones and isinstance(
        new_schema.get(SZ_DEVICE_COMMENTS), dict
    ):
        comments = new_schema[SZ_DEVICE_COMMENTS]
        for dev_id, (_tcs_id, zone_index) in learned_device_zones.items():
            comment = comments.get(dev_id)
            if not isinstance(comment, str):
                continue
            # Skip zones explicitly removed by the user via
            # remove_device (child id ``<tcs>_<idx>``, issue 1230)
            if f"{_tcs_id}_{zone_index}" in _removed:
                continue
            # Parse current zone from comment
            current_zone = _parse_zone_from_comment(comment)
            if current_zone == zone_index:
                continue  # already correct
            # Replace zone info in the comment
            if current_zone is not None:
                new_comment = comment.replace(
                    f"zone {current_zone}", f"zone {zone_index}"
                )
            elif "zone " not in comment:
                # Add zone info after "bound to ..." or after the type
                if ". " in comment:
                    # Insert before the next segment after bound_to
                    new_comment = re.sub(
                        r"(bound to [0-9A-Fa-f]+:[0-9A-Fa-f]+\. )",
                        rf"\1zone {zone_index}. ",
                        comment,
                        count=1,
                    )
                    if new_comment == comment:
                        # No bound_to found — insert after first sentence
                        new_comment = re.sub(
                            r"(\. )",
                            rf"\1zone {zone_index}. ",
                            comment,
                            count=1,
                        )
                else:
                    new_comment = f"{comment} zone {zone_index}."
            else:
                new_comment = comment  # shouldn't happen
            if new_comment != comment:
                comments[dev_id] = new_comment
                changed = True

    if not changed:
        return None

    _LOGGER.info("Synced learned topology to config schema")
    return order_schema(new_schema)


SCH_NO_SVC_PARAMS = vol.Schema({}, extra=vol.PREVENT_EXTRA)
SCH_NO_ENTITY_SVC_PARAMS = make_entity_service_schema(
    {},
    extra=vol.PREVENT_EXTRA,
)


# services for ramses_cc integration

_SCH_BINDING = vol.Schema(
    {vol.Required(_SCH_CMD_CODE): vol.Any(None, _SCH_DOM_INDEX)}
)
_SCH_INDEXED_BINDING = vol.Schema(
    {
        vol.Required("index"): _SCH_DOM_INDEX,
        vol.Required("code"): _SCH_CMD_CODE,
    },
    extra=vol.PREVENT_EXTRA,
)

SCH_BIND_DEVICE = vol.Schema(
    {
        vol.Required("device_id"): _SCH_DEVICE_ID,
        vol.Required("offer"): vol.Any(
            vol.All(_SCH_BINDING, vol.Length(min=1)),
            vol.All([_SCH_INDEXED_BINDING], vol.Length(min=1)),
        ),
        vol.Optional("confirm", default={}): vol.Any(
            {}, vol.All(_SCH_BINDING, vol.Length(min=1))
        ),
        vol.Optional("device_info", default=None): vol.Any(None, _SCH_COMMAND),
    },
    extra=vol.PREVENT_EXTRA,
)

SCH_SEND_PACKET = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): _SCH_DEVICE_ID,
        vol.Optional("from_id"): _SCH_DEVICE_ID,
        vol.Required("verb"): vol.In((" I", "I", "RQ", "RP", " W", "W")),
        vol.Required("code"): cv.matches_regex(r"^[0-9A-F]{4}$"),
        vol.Required("payload"): cv.matches_regex(
            r"^([0-9A-F][0-9A-F]){1,48}$"
        ),
    }
)

SVC_BIND_DEVICE: Final = "bind_device"
SVC_FORCE_UPDATE: Final = "force_update"
SVC_SEND_PACKET: Final = "send_packet"
SVC_SYNC_TOPOLOGY: Final = "sync_topology"
SVC_PROBE_HVAC_BINDING: Final = "probe_hvac_binding"

SCH_PROBE_HVAC_BINDING = vol.Schema(
    {
        vol.Optional("device_id"): _SCH_DEVICE_ID,
        vol.Optional("fan_id"): _SCH_DEVICE_ID,
    },
    extra=vol.PREVENT_EXTRA,
)

SCH_DISCOVER_KNOWN_DEVICES = vol.Schema(
    {
        vol.Optional("device_id"): _SCH_DEVICE_ID,
    },
    extra=vol.PREVENT_EXTRA,
)

# Discovery scan service schemas

SCH_GET_DISCOVERED_DEVICES = vol.Schema(
    {
        vol.Optional("status"): vol.In(
            ("new", "accepted", "discarded", "removed", "lost")
        ),
        vol.Optional("enabled"): cv.boolean,
    },
    extra=vol.PREVENT_EXTRA,
)

SCH_ACCEPT_DISCOVERED_DEVICE = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): _SCH_DEVICE_ID,
        vol.Optional("owner"): vol.All(str, vol.Length(max=50)),
        vol.Optional("schema_entry"): dict,
    },
    extra=vol.PREVENT_EXTRA,
)

SCH_DISCARD_DISCOVERED_DEVICE = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): _SCH_DEVICE_ID,
    },
    extra=vol.PREVENT_EXTRA,
)

SCH_REMOVE_DISCOVERED_DEVICE = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): _SCH_DEVICE_ID,
    },
    extra=vol.PREVENT_EXTRA,
)

SCH_ENABLE_DISCOVERED_DEVICE = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): _SCH_DEVICE_ID,
    },
    extra=vol.PREVENT_EXTRA,
)

SCH_DISABLE_DISCOVERED_DEVICE = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): _SCH_DEVICE_ID,
    },
    extra=vol.PREVENT_EXTRA,
)

SCH_ADD_FAKED_REM = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): _SCH_DEVICE_ID,
        vol.Required("bound_to"): _SCH_DEVICE_ID,
        vol.Optional("alias"): vol.All(str, vol.Length(max=50)),
    },
    extra=vol.PREVENT_EXTRA,
)

SCH_REMOVE_DEVICE = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): _SCH_DEVICE_OR_ZONE_ID,
    },
    extra=vol.PREVENT_EXTRA,
)

SCH_UNBIND_DEVICE = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): _SCH_DEVICE_ID,
        vol.Optional("fan_id"): _SCH_DEVICE_ID,
        # Destructive for RF binding state: require an explicit ack (issue
        # 1283 — "this would need an extra confirm step").
        vol.Required("confirm"): cv.boolean,
        vol.Optional("on_air", default=False): cv.boolean,
    },
    extra=vol.PREVENT_EXTRA,
)


# services for sensor platform

MIN_CO2_LEVEL: Final[int] = 300
MAX_CO2_LEVEL: Final[int] = 9999

SVC_PUT_CO2_LEVEL: Final = "put_co2_level"
SCH_PUT_CO2_LEVEL = make_entity_service_schema(
    {
        vol.Required(ATTR_CO2_LEVEL): vol.All(
            cv.positive_int,
            vol.Range(min=MIN_CO2_LEVEL, max=MAX_CO2_LEVEL),
        ),
    },
    extra=vol.PREVENT_EXTRA,
)

SVC_PUT_VENTILATION_DEMAND: Final = "put_ventilation_demand"
SCH_PUT_VENTILATION_DEMAND = make_entity_service_schema(
    {
        vol.Required(ATTR_VENTILATION_DEMAND): vol.All(
            vol.Coerce(float),
            vol.Range(min=0, max=100),
        ),
    },
    extra=vol.PREVENT_EXTRA,
)

MIN_DHW_TEMP: Final[float] = 0
MAX_DHW_TEMP: Final[float] = 99

SVC_PUT_DHW_TEMP: Final = "put_dhw_temp"
SCH_PUT_DHW_TEMP = make_entity_service_schema(
    {
        vol.Required(ATTR_TEMPERATURE): vol.All(
            vol.Coerce(float),
            vol.Range(min=MIN_DHW_TEMP, max=MAX_DHW_TEMP),
        ),
    },
    extra=vol.PREVENT_EXTRA,
)

MIN_INDOOR_HUMIDITY: Final[float] = 0
MAX_INDOOR_HUMIDITY: Final[float] = 100

SVC_PUT_INDOOR_HUMIDITY: Final = "put_indoor_humidity"
SCH_PUT_INDOOR_HUMIDITY = make_entity_service_schema(
    {
        vol.Required(ATTR_INDOOR_HUMIDITY): vol.All(
            cv.positive_float,
            vol.Range(min=MIN_INDOOR_HUMIDITY, max=MAX_INDOOR_HUMIDITY),
        ),
    },
    extra=vol.PREVENT_EXTRA,
)

MIN_ROOM_TEMP: Final[float] = -20
MAX_ROOM_TEMP: Final[float] = 60

SVC_PUT_ROOM_TEMP: Final = "put_room_temp"
SCH_PUT_ROOM_TEMP = make_entity_service_schema(
    {
        vol.Required(ATTR_TEMPERATURE): vol.All(
            vol.Coerce(float),
            vol.Range(min=MIN_ROOM_TEMP, max=MAX_ROOM_TEMP),
        ),
    },
    extra=vol.PREVENT_EXTRA,
)

SVCS_RAMSES_SENSOR = {
    SVC_PUT_CO2_LEVEL: SCH_PUT_CO2_LEVEL,
    SVC_PUT_VENTILATION_DEMAND: SCH_PUT_VENTILATION_DEMAND,
    SVC_PUT_DHW_TEMP: SCH_PUT_DHW_TEMP,
    SVC_PUT_INDOOR_HUMIDITY: SCH_PUT_INDOOR_HUMIDITY,
    SVC_PUT_ROOM_TEMP: SCH_PUT_ROOM_TEMP,
}

SVCS_ENTITY_DEVICE_CLASSES: Final[dict[str, tuple[str, ...]]] = {
    SVC_PUT_CO2_LEVEL: (SensorDeviceClass.CO2,),
    SVC_PUT_DHW_TEMP: (SensorDeviceClass.TEMPERATURE,),
    SVC_PUT_INDOOR_HUMIDITY: (SensorDeviceClass.HUMIDITY,),
    SVC_PUT_ROOM_TEMP: (SensorDeviceClass.TEMPERATURE,),
}

# services for climate platform

SCH_DURATION = vol.All(  # of time (<=24h)
    cv.time_period,
    vol.Range(min=td(hours=1), max=td(hours=24)),
)
SCH_PERIOD = vol.All(  # of days (0-99)
    cv.time_period, vol.Range(min=td(days=0), max=td(days=99))
)

SVC_SET_SYSTEM_MODE: Final = "set_system_mode"
SCH_SET_SYSTEM_MODE = make_entity_service_schema(
    # nested schemas not allowed after HA 2025.9, check in climate.py
    {
        vol.Required(ATTR_MODE): vol.In(SystemMode),
        vol.Optional(ATTR_DURATION): vol.Any(SCH_DURATION, None),
        # canBeTemporary: true, timingMode: Duration
        vol.Optional(ATTR_PERIOD): vol.Any(SCH_PERIOD, None),
        # Period: None indefinitely; 0 end of today, 1 end tomorrow
    }
)

SCH_SET_SYSTEM_MODE_EXTRA = vol.Schema(  # Entity Service schema
    vol.Any(
        {  # A also: Off, Heat, Cool (for pre-evohome)
            vol.Required(ATTR_MODE): vol.In(
                [SystemMode.AUTO, SystemMode.HEAT_OFF, SystemMode.RESET]
            )
        },
        {  # B
            vol.Required(ATTR_MODE): vol.In([SystemMode.ECO_BOOST]),
            vol.Optional(ATTR_DURATION): vol.Any(SCH_DURATION, None),
        },  # duration: : None is indefinitely; 0 is invalid
        {  # C canBeTemporary: true, timingMode: Period
            vol.Required(ATTR_MODE): vol.In(
                [
                    SystemMode.AWAY,
                    SystemMode.CUSTOM,
                    SystemMode.DAY_OFF,
                    SystemMode.DAY_OFF_ECO,
                ]
            ),
            vol.Optional(ATTR_PERIOD): vol.Any(SCH_PERIOD, None),
        },  # Period: None indefinitely; 0 end of today, 1 end tomorrow
    ),
    #     msg="Invalid ramses_cc Zone Mode entry in Entity Service call",
    # ),
    extra=vol.PREVENT_EXTRA,
)

DEFAULT_MIN_TEMP: Final[float] = 5
MIN_MIN_TEMP: Final[float] = 5
MAX_MIN_TEMP: Final[float] = 21

DEFAULT_MAX_TEMP: Final[float] = 35
MIN_MAX_TEMP: Final[float] = 21
MAX_MAX_TEMP: Final[float] = 35

SVC_SET_ZONE_CONFIG: Final = "set_zone_config"
SCH_SET_ZONE_CONFIG = make_entity_service_schema(
    {
        vol.Optional(ATTR_MAX_TEMP, default=DEFAULT_MAX_TEMP): vol.All(
            cv.positive_float, vol.Range(min=MIN_MAX_TEMP, max=MAX_MAX_TEMP)
        ),
        vol.Optional(ATTR_MIN_TEMP, default=DEFAULT_MIN_TEMP): vol.All(
            cv.positive_float, vol.Range(min=MIN_MIN_TEMP, max=MAX_MIN_TEMP)
        ),
        vol.Optional(ATTR_LOCAL_OVERRIDE, default=True): cv.boolean,
        vol.Optional(ATTR_OPENWINDOW, default=True): cv.boolean,
        vol.Optional(ATTR_MULTIROOM, default=True): cv.boolean,
    }
)

SVC_SET_ZONE_MODE: Final = "set_zone_mode"
SCH_SET_ZONE_MODE = make_entity_service_schema(
    # nested schemas not allowed after HA 2025.9, check in climate.py
    {
        vol.Required(ATTR_MODE): vol.In(
            [
                ZoneMode.SCHEDULE,
                ZoneMode.PERMANENT,
                ZoneMode.ADVANCED,
                ZoneMode.TEMPORARY,
            ]
        ),
        vol.Optional(ATTR_SETPOINT): vol.All(
            cv.positive_float, vol.Range(min=5, max=35)
        ),
        vol.Optional(ATTR_UNTIL): cv.datetime,
        vol.Optional(ATTR_DURATION): vol.All(
            cv.time_period,
            vol.Range(min=td(minutes=5), max=td(days=1)),
        ),
    }
)

SCH_SET_ZONE_MODE_EXTRA = (
    vol.Schema(  # original Entity Service action validation schema
        vol.Any(
            {  # A
                vol.Required(ATTR_MODE): vol.In([ZoneMode.SCHEDULE]),
                # only mode with no setpoint
            },
            {  # B
                vol.Required(ATTR_MODE): vol.In(
                    [ZoneMode.PERMANENT, ZoneMode.ADVANCED]
                ),
                vol.Required(ATTR_SETPOINT): vol.All(
                    cv.positive_float, vol.Range(min=5, max=35)
                ),
            },
            {  # C
                vol.Required(ATTR_MODE): vol.In([ZoneMode.TEMPORARY]),
                vol.Required(ATTR_SETPOINT): vol.All(
                    cv.positive_float, vol.Range(min=5, max=35)
                ),
                vol.Required(ATTR_DURATION, default=td(hours=1)): vol.All(
                    cv.time_period,
                    vol.Range(min=td(minutes=5), max=td(days=1)),
                ),
            },
            {  # D
                vol.Required(ATTR_MODE): vol.In([ZoneMode.TEMPORARY]),
                vol.Required(ATTR_SETPOINT): vol.All(
                    cv.positive_float, vol.Range(min=5, max=35)
                ),
                vol.Required(ATTR_UNTIL): cv.datetime,
            },
        ),
        #     msg="Invalid ramses_cc Zone Mode entry in Entity Service call",
        # ),
        extra=vol.PREVENT_EXTRA,
    )
)

SVC_GET_ZONE_SCHEDULE: Final = "get_zone_schedule"
SCH_GET_ZONE_SCHEDULE = make_entity_service_schema(
    {
        vol.Optional(ATTR_FORCE_IO, default=False): cv.boolean,
    }
)

SVC_SET_ZONE_SCHEDULE: Final = "set_zone_schedule"
SCH_SET_ZONE_SCHEDULE = make_entity_service_schema(
    {
        vol.Required(ATTR_SCHEDULE): vol.Any(cv.string, dict, list),
    }
)

DEFAULT_NUM_ENTRIES: Final[float] = 8
MIN_NUM_ENTRIES: Final[float] = 1
MAX_NUM_ENTRIES: Final[float] = 64

SVC_GET_SYSTEM_FAULTS: Final = "get_system_faults"
SCH_GET_SYSTEM_FAULTS = make_entity_service_schema(
    {
        vol.Required(ATTR_NUM_ENTRIES, default=DEFAULT_NUM_ENTRIES): vol.All(
            cv.positive_int,
            vol.Range(min=MIN_NUM_ENTRIES, max=MAX_NUM_ENTRIES),
        ),
    }
)

# Service schema for fan parameters via ramses_rf
SVC_GET_FAN_PARAM: Final = "get_fan_param"
SVC_SET_FAN_PARAM: Final = "set_fan_param"
SVC_UPDATE_FAN_PARAMS: Final = "update_fan_params"

_TARGET_FIELDS = {
    vol.Optional("fan_device"): vol.Any(None, "", cv.string),
    vol.Optional("fan_id"): vol.Any(None, "", _SCH_DEVICE_ID),
    vol.Optional("entity_id"): cv.entity_ids,
    vol.Optional("device_id"): cv.ensure_list_csv,
    vol.Optional("area_id"): cv.ensure_list_csv,
    vol.Optional("device"): vol.Any(None, cv.ensure_list_csv),
}

SCH_GET_FAN_PARAM_DOMAIN = vol.Schema(
    {
        **_TARGET_FIELDS,
        vol.Required("param_id"): _SCH_PARAM_ID,
        vol.Optional("from_id"): _SCH_DEVICE_ID,
    },
    extra=vol.PREVENT_EXTRA,
)
SCH_SET_FAN_PARAM_DOMAIN = vol.Schema(
    {
        **_TARGET_FIELDS,
        vol.Required("param_id"): _SCH_PARAM_ID,
        vol.Required("value"): cv.string,
        vol.Optional("from_id"): _SCH_DEVICE_ID,
    },
    extra=vol.PREVENT_EXTRA,
)
SCH_UPDATE_FAN_PARAMS_DOMAIN = vol.Schema(
    {
        **_TARGET_FIELDS,
        vol.Optional("from_id"): _SCH_DEVICE_ID,
    },
    extra=vol.PREVENT_EXTRA,
)

SVC_SET_POLLING_INTERVAL: Final = "set_polling_interval"
SCH_SET_POLLING_INTERVAL = vol.Schema(
    {
        vol.Optional("device"): vol.Any(None, cv.ensure_list_csv),
        vol.Optional("device_id"): vol.Any(None, cv.string),
        vol.Optional(ATTR_POLLING_INTERVAL): vol.Any(None, vol.Coerce(float)),
    },
    extra=vol.PREVENT_EXTRA,
)


# services without their own schema
SVC_FAKE_ZONE_TEMP: Final = "fake_zone_temp"
SVC_RESET_SYSTEM_MODE: Final = "reset_system_mode"
SVC_RESET_ZONE_CONFIG: Final = "reset_zone_config"
SVC_RESET_ZONE_MODE: Final = "reset_zone_mode"

SVCS_RAMSES_CLIMATE = {
    SVC_FAKE_ZONE_TEMP: SCH_PUT_ROOM_TEMP,  # alias for SVC_PUT_ROOM_TEMP
    SVC_SET_SYSTEM_MODE: SCH_SET_SYSTEM_MODE,
    SVC_SET_ZONE_CONFIG: SCH_SET_ZONE_CONFIG,
    SVC_SET_ZONE_MODE: SCH_SET_ZONE_MODE,
    SVC_RESET_SYSTEM_MODE: SCH_NO_ENTITY_SVC_PARAMS,
    SVC_RESET_ZONE_CONFIG: SCH_NO_ENTITY_SVC_PARAMS,
    SVC_RESET_ZONE_MODE: SCH_NO_ENTITY_SVC_PARAMS,
    SVC_GET_ZONE_SCHEDULE: SCH_GET_ZONE_SCHEDULE,
    SVC_SET_ZONE_SCHEDULE: SCH_SET_ZONE_SCHEDULE,
    SVC_GET_SYSTEM_FAULTS: SCH_GET_SYSTEM_FAULTS,
}

# services for water_heater platform

SVC_SET_DHW_MODE: Final = "set_dhw_mode"
SCH_SET_DHW_MODE = make_entity_service_schema(
    # nested schemas not allowed after HA 2025.9, check in climate.py
    {
        vol.Required(ATTR_MODE): vol.In(
            [
                ZoneMode.SCHEDULE,
                ZoneMode.PERMANENT,
                ZoneMode.ADVANCED,
                ZoneMode.TEMPORARY,
            ]
        ),
        vol.Optional(ATTR_ACTIVE): cv.boolean,
        vol.Optional(ATTR_UNTIL): cv.datetime,
        vol.Optional(ATTR_DURATION): vol.All(
            cv.time_period,
            vol.Range(min=td(minutes=5), max=td(days=1)),
        ),
    }
)

SCH_SET_DHW_MODE_EXTRA = (
    vol.Schema(  # original Entity Service action validation schema
        vol.Any(
            {  # A
                vol.Required(ATTR_MODE): vol.In([ZoneMode.SCHEDULE]),
                # only mode with no active
            },
            {
                vol.Required(ATTR_MODE): vol.In(
                    [ZoneMode.PERMANENT, ZoneMode.ADVANCED]
                ),
                vol.Required(ATTR_ACTIVE): cv.boolean,
            },
            {  # B a.k.a DHW boost
                vol.Required(ATTR_MODE): vol.In([ZoneMode.TEMPORARY]),
                vol.Required(ATTR_ACTIVE): True,  # TODO: vol.Any(truthy)
                vol.Required(ATTR_DURATION, default=td(hours=1)): vol.All(
                    cv.time_period,
                    vol.Range(min=td(minutes=5), max=td(days=1)),
                ),
            },
            {  # C
                vol.Required(ATTR_MODE): vol.In([ZoneMode.TEMPORARY]),
                vol.Required(ATTR_ACTIVE): cv.boolean,
                vol.Required(ATTR_DURATION): vol.All(
                    cv.time_period,
                    vol.Range(min=td(minutes=5), max=td(days=1)),
                ),
            },
            {  # D
                vol.Required(ATTR_MODE): vol.In([ZoneMode.TEMPORARY]),
                vol.Required(ATTR_ACTIVE): cv.boolean,
                vol.Required(ATTR_UNTIL): cv.datetime,
            },
        ),
        #     msg="Invalid ramses_cc Zone Mode entry in Entity Service call",
        # ),
        extra=vol.PREVENT_EXTRA,
    )
)

DEFAULT_DHW_SETPOINT: Final[float] = 50  # degrees celsius, float
MIN_DHW_SETPOINT: Final[float] = 30
MAX_DHW_SETPOINT: Final[float] = 85

DEFAULT_OVERRUN: Final[int] = 5  # minutes, int
MIN_OVERRUN: Final[int] = 0
MAX_OVERRUN: Final[int] = 10

DEFAULT_DIFFERENTIAL: Final[float] = 10  # degrees celsius, float
MIN_DIFFERENTIAL: Final[float] = 1
MAX_DIFFERENTIAL: Final[float] = 10

SVC_SET_DHW_PARAMS: Final = "set_dhw_params"
SCH_SET_DHW_PARAMS = make_entity_service_schema(
    {
        vol.Optional(ATTR_SETPOINT, default=DEFAULT_DHW_SETPOINT): vol.All(
            cv.positive_float,
            vol.Range(min=MIN_DHW_SETPOINT, max=MAX_DHW_SETPOINT),
        ),
        vol.Optional(ATTR_OVERRUN, default=DEFAULT_OVERRUN): vol.All(
            cv.positive_int, vol.Range(min=MIN_OVERRUN, max=MAX_OVERRUN)
        ),
        vol.Optional(ATTR_DIFFERENTIAL, default=DEFAULT_DIFFERENTIAL): vol.All(
            cv.positive_float,
            vol.Range(min=MIN_DIFFERENTIAL, max=MAX_DIFFERENTIAL),
        ),
    }
)

SVC_GET_DHW_SCHEDULE: Final = "get_dhw_schedule"
SCH_GET_DHW_SCHEDULE = make_entity_service_schema(
    {
        vol.Optional(ATTR_FORCE_IO, default=False): cv.boolean,
    }
)

SVC_SET_DHW_SCHEDULE: Final = "set_dhw_schedule"
SCH_SET_DHW_SCHEDULE = make_entity_service_schema(
    {
        vol.Required(ATTR_SCHEDULE): vol.Any(cv.string, dict, list),
    }
)

SVC_FAKE_DHW_TEMP: Final = "fake_dhw_temp"
SVC_RESET_DHW_MODE: Final = "reset_dhw_mode"
SVC_RESET_DHW_PARAMS: Final = "reset_dhw_params"
SVC_SET_DHW_BOOST: Final = "set_dhw_boost"

SVCS_RAMSES_WATER_HEATER = {
    SVC_FAKE_DHW_TEMP: SCH_PUT_DHW_TEMP,  # a convenience for SVC_PUT_DHW_TEMP
    SVC_RESET_DHW_MODE: SCH_NO_ENTITY_SVC_PARAMS,
    SVC_RESET_DHW_PARAMS: SCH_NO_ENTITY_SVC_PARAMS,
    SVC_SET_DHW_BOOST: SCH_NO_ENTITY_SVC_PARAMS,
    SVC_SET_DHW_MODE: SCH_SET_DHW_MODE,
    SVC_SET_DHW_PARAMS: SCH_SET_DHW_PARAMS,
    SVC_GET_DHW_SCHEDULE: SCH_GET_DHW_SCHEDULE,
    SVC_SET_DHW_SCHEDULE: SCH_SET_DHW_SCHEDULE,
}

# services for remote platform

DEFAULT_TIMEOUT: Final[int] = 60
MIN_TIMEOUT: Final[int] = 30
MAX_TIMEOUT: Final[int] = 300

SVC_LEARN_COMMAND: Final = "learn_command"
SCH_LEARN_COMMAND = make_entity_service_schema(
    {
        vol.Required(ATTR_COMMAND): cv.string,
        vol.Required(ATTR_TIMEOUT, default=DEFAULT_TIMEOUT): vol.All(
            cv.positive_int, vol.Range(min=MIN_TIMEOUT, max=MAX_TIMEOUT)
        ),
    },
)

# hvac services

# add_command (inject a packet without RF learning loop)
SVC_ADD_COMMAND: Final = "add_command"
SCH_ADD_COMMAND = make_entity_service_schema(
    {
        vol.Required(ATTR_COMMAND): cv.string,
        vol.Required("packet_string"): cv.string,
    }
)

SVC_SEND_COMMAND: Final = "send_command"
SCH_SEND_COMMAND = make_entity_service_schema(
    {
        vol.Required(ATTR_COMMAND): cv.string,
        vol.Required(ATTR_NUM_REPEATS, default=3): vol.All(
            cv.positive_int,
            vol.Range(min=MIN_NUM_REPEATS, max=MAX_NUM_REPEATS),
        ),
        vol.Required(ATTR_DELAY_SECS, default=DEFAULT_GAP_DURATION): vol.All(
            cv.positive_float,
            vol.Range(min=MIN_GAP_DURATION, max=MAX_GAP_DURATION),
        ),
    },
)

SVC_DELETE_COMMAND: Final = "delete_command"
SCH_DELETE_COMMAND = make_entity_service_schema(
    {
        vol.Required(ATTR_COMMAND): cv.string,
    },
)

# services without their own schema
SVC_RESET_FILTER: Final = "reset_filter_counter"

SVCS_RAMSES_REMOTE = {
    SVC_DELETE_COMMAND: SCH_DELETE_COMMAND,
    SVC_ADD_COMMAND: SCH_ADD_COMMAND,
    SVC_LEARN_COMMAND: SCH_LEARN_COMMAND,
    SVC_SEND_COMMAND: SCH_SEND_COMMAND,
    SVC_RESET_FILTER: SCH_NO_ENTITY_SVC_PARAMS,
}

# Service schemas for number platform
SVCS_RAMSES_NUMBER: dict[str, Any] = {
    # set_fan_param is registered as a coordinator/domain service
}
