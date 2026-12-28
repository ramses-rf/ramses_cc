"""Support for Honeywell's RAMSES-II RF protocol, as used by CH/DHW & HVAC.

Requires a Honeywell HGI80 (or compatible) gateway.
"""

from __future__ import annotations

import copy
import logging
from types import ModuleType
from typing import Any

# from collections.abc import Callable
#
# from homeassistant.components.event import EventEntity
import probatio as prob
from homeassistant import config_entries
from homeassistant.components.climate.const import (
    DOMAIN as CLIMATE_ENTITY_DOMAIN,
)
from homeassistant.components.number import DOMAIN as NUMBER_ENTITY_DOMAIN
from homeassistant.components.remote import DOMAIN as REMOTE_ENTITY_DOMAIN
from homeassistant.components.sensor import DOMAIN as SENSOR_ENTITY_DOMAIN
from homeassistant.components.water_heater.const import (
    DOMAIN as WATERHEATER_ENTITY_DOMAIN,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    service,
)
from homeassistant.helpers.service import verify_domain_control
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from ramses_rf.const import DevType
from ramses_tx.address import is_hgi_id
from ramses_tx.transport.helpers import redact_url

from .const import (
    CONF_ADVANCED_FEATURES,
    CONF_FRESH_START,
    CONF_MQTT_HGI_ID,
    CONF_MQTT_TOPIC,
    CONF_MQTT_USE_HA,
    CONF_PASSIVE_SCAN,
    CONF_SCHEMA,
    CONF_SEND_PACKET,
    DEFAULT_HGI_ID,
    DOMAIN,
    STORAGE_KEY,
    STORAGE_VERSION,
    SVC_ACCEPT_DISCOVERED_DEVICE,
    SVC_ADD_FAKED_REM,
    SVC_DISABLE_DISCOVERED_DEVICE,
    SVC_DISCARD_DISCOVERED_DEVICE,
    SVC_DISCOVER_KNOWN_DEVICES,
    SVC_ENABLE_DISCOVERED_DEVICE,
    SVC_GET_DISCOVERED_DEVICES,
    SVC_REMOVE_DEVICE,
    SVC_REMOVE_DISCOVERED_DEVICE,
    SVC_UNBIND_DEVICE,
    SZ_OWNER,
    SZ_PORT_NAME,
    SZ_SERIAL_PORT,
    SZ_TR_OWNER,
)
from .coordinator import RamsesCoordinator
from .schemas import (
    SCH_ACCEPT_DISCOVERED_DEVICE,
    SCH_ADD_FAKED_REM,
    SCH_BIND_DEVICE,
    SCH_DISABLE_DISCOVERED_DEVICE,
    SCH_DISCARD_DISCOVERED_DEVICE,
    SCH_DISCOVER_KNOWN_DEVICES,
    SCH_DOMAIN_CONFIG,
    SCH_ENABLE_DISCOVERED_DEVICE,
    SCH_GET_DISCOVERED_DEVICES,
    SCH_GET_FAN_PARAM_DOMAIN,
    SCH_NO_SVC_PARAMS,
    SCH_PROBE_HVAC_BINDING,
    SCH_REMOVE_DEVICE,
    SCH_REMOVE_DISCOVERED_DEVICE,
    SCH_SEND_PACKET,
    SCH_SET_FAN_PARAM_DOMAIN,
    SCH_SET_POLLING_INTERVAL,
    SCH_UNBIND_DEVICE,
    SCH_UPDATE_FAN_PARAMS_DOMAIN,
    SVC_BIND_DEVICE,
    SVC_FORCE_UPDATE,
    SVC_GET_FAN_PARAM,
    SVC_PROBE_HVAC_BINDING,
    SVC_SEND_PACKET,
    SVC_SET_FAN_PARAM,
    SVC_SET_POLLING_INTERVAL,
    SVC_SYNC_TOPOLOGY,
    SVC_UPDATE_FAN_PARAMS,
    SVCS_ENTITY_DEVICE_CLASSES,
    SVCS_RAMSES_CLIMATE,
    SVCS_RAMSES_NUMBER,
    SVCS_RAMSES_REMOTE,
    SVCS_RAMSES_SENSOR,
    SVCS_RAMSES_WATER_HEATER,
    device_in_schema,
    migrate_known_list_traits,
)
from .service_auth import (
    ADMIN_ONLY_ENTITY_SERVICES,
    admin_guarded_entity_service,
    register_domain_service,
)
from .typing import RamsesConfigEntry

_LOGGER = logging.getLogger(__name__)

_RAMSES_TX_EXC: ModuleType | None = None


def _get_ramses_tx_exceptions() -> ModuleType:
    """Import ramses_tx.exceptions lazily to avoid circular import issues."""
    global _RAMSES_TX_EXC
    if _RAMSES_TX_EXC is None:
        from ramses_tx import exceptions as exc_module

        _RAMSES_TX_EXC = exc_module
    return _RAMSES_TX_EXC


CONFIG_SCHEMA = prob.All(
    cv.deprecated(DOMAIN, raise_if_present=False),
    prob.Schema({DOMAIN: SCH_DOMAIN_CONFIG}, extra=prob.ALLOW_EXTRA),
)

PLATFORMS = [Platform.EVENT]


async def _async_cleanup_yaml_known_list(
    hass: HomeAssistant, domain_config: dict[str, Any]
) -> None:
    """Warn about pre-0.60 ramses_cc configuration in configuration.yaml.

    The entire ``ramses_cc:`` YAML configuration has been migrated to the
    config flow (Settings > Devices & Services > Ramses RF).  The YAML
    block is no longer used and will be dropped in a future release.

    This does NOT modify configuration.yaml (to preserve user comments and
    formatting).  Instead it:

    1. Backs up any known_list/block_list to ``ramses_cc_backups/`` as a
       YAML file (so no data is lost)
    2. Creates a persistent notification telling the user to remove the
       entire ``ramses_cc:`` block manually

    The notification fires for *any* ``ramses_cc:`` block, not just when
    pre-0.60 keys (known_list/block_list/enforce_known_list) are present
    (issues 1140, 1149).
    """
    known_list = domain_config.get("known_list")
    block_list = domain_config.get("block_list")

    # 1. Back up known_list and/or block_list to ramses_cc_backups/
    backup_data: dict[str, Any] = {}
    if known_list and isinstance(known_list, dict):
        backup_data["known_list"] = known_list
    if block_list and isinstance(block_list, dict):
        backup_data["block_list"] = block_list

    backup_path: str | None = None
    if backup_data:
        import json
        import os
        import time

        import yaml  # type: ignore[import-untyped, unused-ignore]

        def _write_backup() -> str:
            backup_dir = hass.config.path("ramses_cc_backups")
            os.makedirs(backup_dir, exist_ok=True)
            timestamp_str = time.strftime("%Y%m%d_%H%M%S", time.localtime())
            path = os.path.join(
                backup_dir,
                f"backup_{timestamp_str}_yaml_known_list.yaml",
            )
            # Convert HA-internal dict types (NodeDictClass, etc.) to
            # plain dicts so the YAML dump is clean and portable.
            clean_data = json.loads(json.dumps(backup_data))
            with open(path, "w", encoding="utf-8") as f:
                f.write(
                    f"# ramses_cc known_list/block_list backup"
                    f" (from configuration.yaml)\n"
                    f"# timestamp: {timestamp_str}\n"
                    f"# These were migrated to the config flow schema\n"
                    f"# in Phase 4.  You can copy/paste values from here\n"
                    f"# into the schema editor if needed.\n\n"
                )
                yaml.dump(
                    clean_data,
                    f,
                    default_flow_style=False,
                    sort_keys=True,
                    allow_unicode=True,
                )
            return path

        backup_path = await hass.async_add_executor_job(_write_backup)
        _LOGGER.info(
            "Backed up known_list/block_list from configuration.yaml to %s",
            backup_path,
        )

    # 2. Persistent notification telling the user to clean up
    from .notifications import async_notify

    lines = [
        "The `ramses_cc` configuration has been migrated to the config",
        "flow (Settings > Devices & Services > Ramses RF).  Please remove",
        "the entire `ramses_cc:` block from `configuration.yaml` — it is",
        "no longer used and will generate this warning on every restart.",
    ]
    if known_list or block_list:
        lines.append("")
        lines.append("The following legacy keys were backed up:")
        if known_list:
            lines.append("- `known_list` (backed up to `ramses_cc_backups/`)")
        if block_list:
            lines.append(
                "- `block_list` (now derived from schema `_owner`/`_skipped`)"
            )
    if backup_path:
        lines += [
            "",
            f"A backup was saved to: `{backup_path}`",
        ]

    async_notify(
        hass,
        "yaml_known_list_cleanup",
        title="Remove ramses_cc block from configuration.yaml",
        message="\n".join(lines),
    )
    _LOGGER.warning(
        "Legacy ramses_cc configuration found in configuration.yaml. "
        "The entire ramses_cc: block should be removed — configuration "
        "is now managed via the config flow. A persistent notification "
        "has been created."
    )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Ramses integration."""
    # If required, do a one-off import of entry from config yaml
    if DOMAIN in config and not hass.config_entries.async_entries(DOMAIN):
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": config_entries.SOURCE_IMPORT},
                data=config[DOMAIN],
            )
        )

    # cleanup: warn about pre-0.60 known_list in configuration.yaml.
    # The known_list was migrated to the config entry schema (v2→v3
    # migration for existing entries, or async_step_import for first-time
    # YAML setups).  After that, the YAML known_list is redundant.
    # This backs it up and creates a persistent notification telling the
    # user to remove it manually (issue 1055).  configuration.yaml is NOT
    # modified, to preserve user comments and formatting.
    if DOMAIN in config and isinstance(config[DOMAIN], dict):
        await _async_cleanup_yaml_known_list(hass, config[DOMAIN])

    # register all platform services during async_setup, since 2025.10, see
    # https://developers.home-assistant.io/blog/2025/09/25/entity-services-api-changes
    for entity_domain, services in (
        (CLIMATE_ENTITY_DOMAIN, SVCS_RAMSES_CLIMATE),
        (REMOTE_ENTITY_DOMAIN, SVCS_RAMSES_REMOTE),
        (SENSOR_ENTITY_DOMAIN, SVCS_RAMSES_SENSOR),
        (WATERHEATER_ENTITY_DOMAIN, SVCS_RAMSES_WATER_HEATER),
        (NUMBER_ENTITY_DOMAIN, SVCS_RAMSES_NUMBER),
    ):
        for key, schema in services.items():
            _LOGGER.debug(
                "Registering %s entity service %s with schema %s",
                entity_domain,
                key,
                schema,
            )
            supports_resp = (
                SupportsResponse.OPTIONAL
                if "schedule" in key
                else SupportsResponse.NONE
            )
            service.async_register_platform_entity_service(
                hass,
                DOMAIN,
                key,
                entity_device_classes=SVCS_ENTITY_DEVICE_CLASSES.get(key),
                entity_domain=entity_domain,
                schema=schema,
                func=(
                    admin_guarded_entity_service(key)
                    if key in ADMIN_ONLY_ENTITY_SERVICES
                    else f"async_{key}"
                ),
                supports_response=supports_resp,
            )

    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: RamsesConfigEntry
) -> None:
    """Create a ramses_rf (RAMSES_II)-based system."""
    _LOGGER.debug("Setting up entry %s...", entry.entry_id)

    tx_exc = _get_ramses_tx_exceptions()

    # Check if this entry is already set up
    if getattr(entry, "runtime_data", None) is not None:
        _LOGGER.debug("Entry %s is already set up", entry.entry_id)
        return

    healed_options = _healed_serial_port_options(
        {**entry.options},
        mqtt_entries_present=bool(hass.config_entries.async_entries("mqtt")),
    )
    if healed_options is not None:
        hass.config_entries.async_update_entry(entry, options=healed_options)
        _LOGGER.warning(
            "Healed missing serial_port for entry %s by defaulting to "
            "mqtt_ha. Please verify transport settings in the options flow.",
            entry.entry_id,
        )

    # idempotent cleanup: strip stale known_list / enforce_known_list
    # from options if an older profile_loader wrote them after migration.
    # The schema is the sole source of truth — known_list is derived from it.
    _cleanup_stale_known_list(hass, entry)

    # Fresh-start flag: when set (by clear_cache or an external tool like
    # the device simulator), wipe .storage so the integration starts from
    # a clean slate.  This must happen before the coordinator is created
    # so the wipe can't be interrupted by a reload.
    if entry.options.get(CONF_FRESH_START):
        _LOGGER.info("Fresh start requested, clearing .storage cache")

        # Use Store.async_remove() which both invalidates the in-memory
        # cache (the StorageManager keeps a cross-instance cache) AND
        # deletes the .storage file.  Simply deleting the file is not
        # enough because a new Store instance would still read cached
        # data from the manager.
        store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        await store.async_remove()
        _LOGGER.info("Fresh start: cleared .storage cache")
        # Remove the flag from the config entry options so it doesn't
        # trigger again on the next normal reload.
        new_options = dict(entry.options)
        new_options.pop(CONF_FRESH_START, None)
        hass.config_entries.async_update_entry(entry, options=new_options)

    coordinator = RamsesCoordinator(hass, entry)

    try:
        await coordinator.async_setup()
    except tx_exc.TransportSourceInvalid as err:  # not TransportSerialError
        _LOGGER.error(
            "Unrecoverable problem with the serial port: %s",
            redact_url(str(err)),
        )
        raise ConfigEntryError(
            f"Unrecoverable serial port error: {redact_url(str(err))}"
        ) from err
    except (tx_exc.TransportError, TimeoutError, ConfigEntryNotReady) as err:
        _LOGGER.warning(
            "Failed to set up entry %s (will retry): %s",
            entry.entry_id,
            redact_url(str(err)),
        )
        raise ConfigEntryNotReady(
            f"There is a problem with the serial port: {redact_url(str(err))}"
        ) from err

    entry.runtime_data = coordinator

    # Start the coordinator after successful setup
    try:
        await coordinator.async_start()
    except BaseException:
        entry.runtime_data = None
        raise

    _LOGGER.debug("Registering domain services and events")
    async_register_domain_services(hass, entry, coordinator)  # for Services
    await hass.config_entries.async_forward_entry_setups(
        entry, PLATFORMS
    )  # for Events
    _LOGGER.debug("Finished registering domain services and events")

    # Credits outstanding at this point are leaks by construction: writes
    # made before the listener existed queued no listener task, so nothing
    # will ever consume them — and the first legitimate external change
    # would swallow its reload on the stale credit (issue 1513).  Resetting
    # here cannot reintroduce issue 1279: no listener task can be pending,
    # because no listener existed to queue one.
    coordinator.suppress_reload = 0
    entry.async_on_unload(entry.add_update_listener(async_update_listener))

    _LOGGER.debug("Successfully set up entry %s", entry.entry_id)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate pre-0.60 configuration options to the current version 3.

    v1→v2: Clean up packet_log and ramses_rf dicts (remove deprecated keys).
    v2→v3: — merge known_list traits into schema, drop known_list
           and enforce_known_list from options (schema is now the sole source).

    :param hass: The Home Assistant instance.
    :param entry: The ConfigEntry to migrate.
    :return: True if the migration succeeded.
    """
    _LOGGER.debug(
        "Migrating ramses_cc config entry from version %s", entry.version
    )

    if entry.version == 1:
        # Create a deep copy of the immutable MappingProxyType to mutate it
        new_options = {**entry.options}

        # 1. Clean up packet_log dictionary
        if isinstance(new_options.get("packet_log"), dict):
            packet_log = {**new_options["packet_log"]}
            # Remove deprecated key mentioned in issue #592
            packet_log.pop("file_name", None)
            # Translate pre-0.60 rotate_backups to modern key
            if "rotate_backups" in packet_log:
                packet_log["packet_log_retention_days"] = packet_log.pop(
                    "rotate_backups"
                )

            new_options["packet_log"] = packet_log

        # 2. Clean up ramses_rf dictionary (pre-0.60 database storage flags)
        if isinstance(new_options.get("ramses_rf"), dict):
            ramses_rf = {**new_options["ramses_rf"]}
            # Remove deprecated database keys
            for deprecated_key in [
                "use_database",
                "database_file",
                "file_name",
            ]:
                ramses_rf.pop(deprecated_key, None)
            new_options["ramses_rf"] = ramses_rf

        # Update the entry with the cleaned options and bump version
        hass.config_entries.async_update_entry(
            entry, options=new_options, version=2
        )
        _LOGGER.info(
            "Successfully migrated ramses_cc config entry %s to version 2",
            entry.entry_id,
        )

    if entry.version == 2:
        # Safety net: snapshot v2 options before the irreversible v2->v3
        # migration.  HA only migrates forward, so a user who downgrades
        # ramses_cc back to v2 code cannot auto-migrate a v3 entry back.
        # This backup allows manual recovery — see the docstring above.
        backup_store = Store(hass, 1, f"{DOMAIN}_migration_v2_backup")
        await backup_store.async_save(
            {
                "entry_id": entry.entry_id,
                "version": 2,
                "options": copy.deepcopy(dict(entry.options)),
            }
        )
        _LOGGER.info(
            "Phase 4 migration: saved v2 options backup to "
            ".storage/%s_migration_v2_backup",
            DOMAIN,
        )

        new_options = {**entry.options}

        # merge known_list traits into schema, then drop known_list.
        # The known_list was the pre-0.60 trait store (alias, class, faked,
        # bound, scheme).  The schema now carries these as _ prefixed keys
        # (_alias, _class, _faked, _bound, _scheme).
        #
        # Two cases:
        # 1. Device already has a schema entry → merge traits into it.
        # 2. Device is in known_list but NOT in schema → create a schema
        #    entry with the traits so the device isn't lost (enforce_known_list
        #    is always-on now, so devices must be in the schema-derived
        #    known_list to be allowed through).
        known_list = new_options.pop("known_list", None)
        if known_list and isinstance(known_list, dict):
            schema = new_options.get("schema", {})
            if isinstance(schema, dict):
                new_options["schema"] = migrate_known_list_traits(
                    schema, known_list
                )
                _LOGGER.info(
                    "Phase 4 migration: merged known_list traits into schema "
                    "for config entry %s",
                    entry.entry_id,
                )

        # Remove enforce_known_list from ramses_rf sub-dict — it is now
        # always-on (hardcoded in coordinator._create_client).
        if isinstance(new_options.get("ramses_rf"), dict):
            ramses_rf = {**new_options["ramses_rf"]}
            ramses_rf.pop("enforce_known_list", None)
            new_options["ramses_rf"] = ramses_rf

        # Remove deprecated disabled_devices key (replaced by _disabled trait)
        new_options.pop("disabled_devices", None)

        # Enable passive scan by default for upgrading users.
        # Pre-0.57 (v2) users had enforce_known_list=False in many cases,
        # so devices that were not in the known_list were still allowed
        # through.  The v3 migration makes enforce_known_list always-on,
        # which would filter out those devices.  Enabling passive scan
        # lets the user re-discover them via the discovery flow and add
        # them to the schema.  The user can disable it later from the
        # advanced features options once they've reviewed everything.
        advanced = dict(new_options.get(CONF_ADVANCED_FEATURES, {}))
        if not advanced.get(CONF_PASSIVE_SCAN):
            advanced[CONF_PASSIVE_SCAN] = True
            new_options[CONF_ADVANCED_FEATURES] = advanced
            _LOGGER.info(
                "Phase 4 migration: enabled passive scan for config "
                "entry %s (enforce_known_list is now always-on, "
                "passive scan helps re-discover devices that were "
                "previously allowed through without being in the "
                "known_list)",
                entry.entry_id,
            )

        hass.config_entries.async_update_entry(
            entry, options=new_options, version=3
        )
        _LOGGER.info(
            "Successfully migrated ramses_cc config entry %s to "
            "version 3 (Phase 4)",
            entry.entry_id,
        )

    return True


def _cleanup_stale_known_list(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Strip stale known_list / enforce_known_list from options if present.

    the schema is the sole source of truth.  An older profile_loader
    may have written known_list/enforce_known_list to options after the v2→v3
    migration ran.  This idempotent cleanup merges any known_list traits into
    the schema and removes both keys.
    """
    if "known_list" not in entry.options and not (
        isinstance(entry.options.get("ramses_rf"), dict)
        and "enforce_known_list" in entry.options["ramses_rf"]
    ):
        return

    new_options = {**entry.options}
    changed = False

    if "known_list" in new_options:
        known_list = new_options.pop("known_list")
        if known_list and isinstance(known_list, dict):
            schema = new_options.get("schema", {})
            if isinstance(schema, dict):
                new_options["schema"] = migrate_known_list_traits(
                    schema, known_list
                )
        changed = True

    ramses_rf = new_options.get("ramses_rf", {})
    if isinstance(ramses_rf, dict) and "enforce_known_list" in ramses_rf:
        ramses_rf = dict(ramses_rf)
        ramses_rf.pop("enforce_known_list", None)
        new_options["ramses_rf"] = ramses_rf
        changed = True

    if changed:
        hass.config_entries.async_update_entry(entry, options=new_options)
        _LOGGER.info(
            "Cleaned up stale known_list/enforce_known_list from "
            "config entry %s",
            entry.entry_id,
        )


def _healed_serial_port_options(
    options: dict[str, Any], *, mqtt_entries_present: bool
) -> dict[str, Any] | None:
    """Return healed options if serial_port is missing and MQTT is implied."""
    serial_port = options.get(SZ_SERIAL_PORT)
    serial_port_missing = not isinstance(
        serial_port, dict
    ) or not serial_port.get(SZ_PORT_NAME)

    mqtt_hints_present = bool(options.get(CONF_MQTT_USE_HA)) or any(
        key in options for key in (CONF_MQTT_HGI_ID, CONF_MQTT_TOPIC)
    )

    if not serial_port_missing or not (
        mqtt_hints_present or mqtt_entries_present
    ):
        return None

    # Don't heal if there are no accepted HGIs in the schema — the
    # user explicitly cleared the pool (issue 1171).  Healing would
    # undo the clear and re-default to mqtt_ha.
    schema = options.get(CONF_SCHEMA)
    if isinstance(schema, dict):
        root_owner = schema.get(SZ_OWNER)
        has_accepted_hgi = any(
            is_hgi_id(dev_id)
            and isinstance(entry, dict)
            and entry.get("_class", "").upper() == DevType.HGI
            and entry.get(SZ_TR_OWNER) == root_owner
            and not entry.get("_removed_from_pool")
            and dev_id != DEFAULT_HGI_ID
            for dev_id, entry in schema.items()
        )
        if not has_accepted_hgi:
            return None

    new_options = {**options}
    new_options[SZ_SERIAL_PORT] = {SZ_PORT_NAME: "mqtt_ha"}
    new_options.setdefault(CONF_MQTT_USE_HA, True)
    return new_options


async def async_update_listener(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Handle options update."""
    # Check if the coordinator has suppressed the reload (e.g. during
    # accept_discovered_device, where the running coordinator already has
    # the updated options and a reload would be disruptive).
    #
    # suppress_reload counts pending suppressed updates: writers
    # increment it only when async_update_entry actually changed the
    # options (and thus queued a listener task), and each listener run
    # decrements it once.  A count, not a timestamp — so neither a slow
    # listener nor an early flag reset can leak a spurious reload
    # (issue 1279).
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is not None and coordinator.suppress_reload:
        coordinator.suppress_reload -= 1
        _LOGGER.debug(
            "Config entry %s updated, but reload suppressed (accept flow)",
            entry.entry_id,
        )
        return

    _LOGGER.debug(
        "Config entry %s updated, reloading integration...", entry.entry_id
    )

    # Just reload the entry, which will handle unloading and setting up again
    # instead of fire and forget with async_create_task
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(
    hass: HomeAssistant, entry: RamsesConfigEntry
) -> None:
    """Unload a config entry."""
    coordinator: RamsesCoordinator = entry.runtime_data
    if not await coordinator.async_unload_platforms():
        return

    # Only remove domain-level services registered in
    # async_register_domain_services. Entity platform services (registered
    # once in async_setup) must NOT be removed here because async_setup is
    # not called again on reload, which would cause "Action
    # ramses_cc.<service> not found" errors after every reload.
    _domain_services = {
        SVC_BIND_DEVICE,
        SVC_FORCE_UPDATE,
        SVC_SEND_PACKET,
        SVC_PROBE_HVAC_BINDING,
        SVC_SET_FAN_PARAM,
        SVC_GET_FAN_PARAM,
        SVC_UPDATE_FAN_PARAMS,
        SVC_DISCOVER_KNOWN_DEVICES,
        SVC_SYNC_TOPOLOGY,
        # Discovery scan services — registered conditionally (passive scan
        # enabled), must be removed on unload so they don't linger with a
        # stale coordinator reference if scan is disabled before reload
        SVC_GET_DISCOVERED_DEVICES,
        SVC_ACCEPT_DISCOVERED_DEVICE,
        SVC_DISCARD_DISCOVERED_DEVICE,
        SVC_REMOVE_DISCOVERED_DEVICE,
        SVC_ENABLE_DISCOVERED_DEVICE,
        SVC_DISABLE_DISCOVERED_DEVICE,
        SVC_ADD_FAKED_REM,
        SVC_REMOVE_DEVICE,
        SVC_UNBIND_DEVICE,
    }
    for svc in _domain_services:
        if hass.services.has_service(DOMAIN, svc):
            hass.services.async_remove(DOMAIN, svc)

    await hass.config_entries.async_unload_platforms(
        entry, PLATFORMS
    )  # for Events


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    config_entry: RamsesConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """Support HA's *Delete device* action for registry-only orphans.

    Devices can be left in the device registry after they were dropped
    from the schema — e.g. leftovers of a passive device scan once the
    bad entries have been cleaned up (issue 1246).  The
    ``ramses_cc.remove_device`` service cannot remove those because it
    requires the id to be present in the schema; this hook enables the
    standard delete flow instead.

    Returns ``False`` for the HGI gateway the integration relies on
    (the active HGI and selected pool members, PR 1249 discussion)
    and for devices still referenced by the schema — those must be
    removed via the ``ramses_cc.remove_device`` service so the schema
    is cleaned too.

    :param hass: The Home Assistant instance.
    :param config_entry: The config entry the device belongs to.
    :param device_entry: The device-registry entry being deleted.
    :return: True if the device may be removed from the registry.
    """
    coordinator: RamsesCoordinator | None = getattr(
        config_entry, "runtime_data", None
    )
    if coordinator is None:
        return False

    ramses_ids = {
        str(dev_id).upper()
        for domain, dev_id in device_entry.identifiers
        if domain == DOMAIN
    }
    if not ramses_ids:
        return False

    schema = coordinator.options.get(CONF_SCHEMA, {})
    if not isinstance(schema, dict):
        schema = {}

    for dev_id in ramses_ids:
        if coordinator.service_handler.hgi_removal_refusal(dev_id, schema):
            return False
        if device_in_schema(schema, dev_id):
            # Still referenced by the schema — the remove_device service
            # must be used so the schema is cleaned as well.
            return False

    for dev_id in ramses_ids:
        await coordinator.service_handler.async_remove_ramses_device(dev_id)
        # Cascade: zone children (``<id>_NN``), ``_HW`` and UFH circuits
        # can only exist under this device — remove their registry
        # entries too.  HA removes the parent's entry itself (issue
        # 1257).
        coordinator.service_handler.remove_registry_entry_and_children(
            dev_id, include_self=False
        )
    return True


@callback
def async_register_domain_services(
    hass: HomeAssistant, entry: ConfigEntry, _coordinator: RamsesCoordinator
) -> None:
    """Set up and register handlers for the domain-wide services."""

    @verify_domain_control(DOMAIN)
    async def async_bind_device(call: ServiceCall) -> None:
        await _coordinator.async_bind_device(call)

    @verify_domain_control(DOMAIN)
    async def async_force_update(call: ServiceCall) -> None:
        await _coordinator.async_force_update(call)

    @verify_domain_control(DOMAIN)
    async def async_sync_topology(call: ServiceCall) -> None:
        await _coordinator.async_sync_topology(call)

    @verify_domain_control(DOMAIN)
    async def async_send_packet(call: ServiceCall) -> None:
        await _coordinator.async_send_packet(call)

    @verify_domain_control(DOMAIN)
    async def async_probe_hvac_binding(call: ServiceCall) -> None:
        await _coordinator.async_probe_hvac_binding(call)

    @verify_domain_control(DOMAIN)
    async def async_discover_known_devices(call: ServiceCall) -> None:
        await _coordinator.async_discover_known_devices(call)

    @verify_domain_control(DOMAIN)
    async def async_get_discovered_devices(call: ServiceCall) -> None:
        await _coordinator.async_get_discovered_devices(call)

    @verify_domain_control(DOMAIN)
    async def async_accept_discovered_device(call: ServiceCall) -> None:
        await _coordinator.async_accept_discovered_device(call)

    @verify_domain_control(DOMAIN)
    async def async_discard_discovered_device(call: ServiceCall) -> None:
        await _coordinator.async_discard_discovered_device(call)

    @verify_domain_control(DOMAIN)
    async def async_remove_discovered_device(call: ServiceCall) -> None:
        await _coordinator.async_remove_discovered_device(call)

    @verify_domain_control(DOMAIN)
    async def async_enable_discovered_device(call: ServiceCall) -> None:
        await _coordinator.async_enable_discovered_device(call)

    @verify_domain_control(DOMAIN)
    async def async_disable_discovered_device(call: ServiceCall) -> None:
        await _coordinator.async_disable_discovered_device(call)

    @verify_domain_control(DOMAIN)
    async def async_add_faked_rem(call: ServiceCall) -> None:
        await _coordinator.async_add_faked_rem(call)

    @verify_domain_control(DOMAIN)
    async def async_remove_device(call: ServiceCall) -> None:
        await _coordinator.async_remove_device(call)

    @verify_domain_control(DOMAIN)
    async def async_unbind_device(call: ServiceCall) -> None:
        await _coordinator.async_unbind_device(call)

    @verify_domain_control(DOMAIN)
    async def async_set_fan_param(call: ServiceCall) -> None:
        await _coordinator.async_set_fan_param(call)

    @verify_domain_control(DOMAIN)
    async def async_get_fan_param(call: ServiceCall) -> None:
        await _coordinator.async_get_fan_param(call)

    @verify_domain_control(DOMAIN)
    async def async_update_fan_params(call: ServiceCall) -> None:
        await _coordinator.async_run_fan_param_sequence(call)

    @verify_domain_control(DOMAIN)
    async def async_set_polling_interval(call: ServiceCall) -> None:
        await _coordinator.async_set_polling_interval(call)

    # register the handlers
    register_domain_service(
        hass, SVC_BIND_DEVICE, async_bind_device, schema=SCH_BIND_DEVICE
    )

    register_domain_service(
        hass, SVC_FORCE_UPDATE, async_force_update, schema=SCH_NO_SVC_PARAMS
    )

    register_domain_service(
        hass,
        SVC_SYNC_TOPOLOGY,
        async_sync_topology,
        schema=SCH_NO_SVC_PARAMS,
    )

    register_domain_service(
        hass,
        SVC_DISCOVER_KNOWN_DEVICES,
        async_discover_known_devices,
        schema=SCH_DISCOVER_KNOWN_DEVICES,
    )

    # Passive device scan services (only if scan is enabled)
    if entry.options.get(CONF_ADVANCED_FEATURES, {}).get(
        CONF_PASSIVE_SCAN, True
    ):
        register_domain_service(
            hass,
            SVC_GET_DISCOVERED_DEVICES,
            async_get_discovered_devices,
            schema=SCH_GET_DISCOVERED_DEVICES,
        )
        register_domain_service(
            hass,
            SVC_ACCEPT_DISCOVERED_DEVICE,
            async_accept_discovered_device,
            schema=SCH_ACCEPT_DISCOVERED_DEVICE,
        )
        register_domain_service(
            hass,
            SVC_DISCARD_DISCOVERED_DEVICE,
            async_discard_discovered_device,
            schema=SCH_DISCARD_DISCOVERED_DEVICE,
        )
        register_domain_service(
            hass,
            SVC_REMOVE_DISCOVERED_DEVICE,
            async_remove_discovered_device,
            schema=SCH_REMOVE_DISCOVERED_DEVICE,
        )
        register_domain_service(
            hass,
            SVC_ENABLE_DISCOVERED_DEVICE,
            async_enable_discovered_device,
            schema=SCH_ENABLE_DISCOVERED_DEVICE,
        )
        register_domain_service(
            hass,
            SVC_DISABLE_DISCOVERED_DEVICE,
            async_disable_discovered_device,
            schema=SCH_DISABLE_DISCOVERED_DEVICE,
        )
        register_domain_service(
            hass,
            SVC_ADD_FAKED_REM,
            async_add_faked_rem,
            schema=SCH_ADD_FAKED_REM,
        )

    # remove_device is always available — users may want to remove devices
    # that were added manually or via a previous passive scan.
    register_domain_service(
        hass,
        SVC_REMOVE_DEVICE,
        async_remove_device,
        schema=SCH_REMOVE_DEVICE,
    )
    # unbind_device too — detaching a REM/DIS from a FAN is a local
    # schema operation, independent of passive scan (issue 1283).
    register_domain_service(
        hass,
        SVC_UNBIND_DEVICE,
        async_unbind_device,
        schema=SCH_UNBIND_DEVICE,
    )

    register_domain_service(
        hass,
        SVC_SET_FAN_PARAM,
        async_set_fan_param,
        schema=SCH_SET_FAN_PARAM_DOMAIN,
    )
    register_domain_service(
        hass,
        SVC_GET_FAN_PARAM,
        async_get_fan_param,
        schema=SCH_GET_FAN_PARAM_DOMAIN,
    )
    register_domain_service(
        hass,
        SVC_UPDATE_FAN_PARAMS,
        async_update_fan_params,
        schema=SCH_UPDATE_FAN_PARAMS_DOMAIN,
    )
    register_domain_service(
        hass,
        SVC_SET_POLLING_INTERVAL,
        async_set_polling_interval,
        schema=SCH_SET_POLLING_INTERVAL,
    )

    # Advanced features
    if entry.options.get(CONF_ADVANCED_FEATURES, {}).get(CONF_SEND_PACKET):
        register_domain_service(
            hass, SVC_SEND_PACKET, async_send_packet, schema=SCH_SEND_PACKET
        )
        # 6f: active HVAC topology probing — always available when
        # send_packet is enabled (uses the same transport layer)
        register_domain_service(
            hass,
            SVC_PROBE_HVAC_BINDING,
            async_probe_hvac_binding,
            schema=SCH_PROBE_HVAC_BINDING,
        )
