"""Tests to achieve 100% coverage for schemas.py."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.ramses_cc.const import (
    CONF_ADVANCED_FEATURES,
    CONF_PASSIVE_SCAN,
    CONF_RAMSES_RF,
    CONF_SCHEMA,
    SZ_DEVICE_COMMENTS,
    SZ_OWNER,
    SZ_REMOVED_CHILDREN,
    SZ_TR_BOUND,
    SZ_TR_COMMANDS,
    SZ_TR_DISABLED,
    SZ_TR_NAME,
    SZ_TR_OWNER,
    SZ_TR_UNBOUND,
)
from custom_components.ramses_cc.schemas import (
    SCH_ADVANCED_FEATURES,
    _is_device_placed_elsewhere_in_learned,
    device_in_schema,
    eligible_devices,
    merge_schemas,
    normalise_config,
    order_schema,
    remove_device_from_schema,
    strip_and_orchestrate,
    strip_traits_for_validation,
    sync_learned_topology,
    unbind_device_from_schema,
)
from ramses_rf.config import SZ_CLASS
from ramses_rf.const import (
    SZ_ACTUATORS,
    SZ_CIRCUITS,
    SZ_SENSOR,
    SZ_ZONES,
)
from ramses_rf.schemas import (
    SZ_APPLIANCE_CONTROL,
    SZ_DHW_SYSTEM,
    SZ_MAIN_TCS,
    SZ_ORPHANS,
    SZ_ORPHANS_HEAT,
    SZ_ORPHANS_HVAC,
    SZ_REMOTES,
    SZ_SENSORS,
    SZ_SYSTEM,
    SZ_UFH_SYSTEM,
)
from ramses_tx.schemas import SZ_PORT_NAME, SZ_SERIAL_PORT


def test_normalise_config() -> None:
    """Test the normalization of configuration data (Lines 157-170)."""
    config: dict[str, Any] = {
        CONF_RAMSES_RF: {"disable_discovery": True},
        SZ_SERIAL_PORT: {SZ_PORT_NAME: "/dev/ttyUSB0"},
        CONF_SCHEMA: {
            "18:111111": {SZ_TR_COMMANDS: {"boost": "packet_data"}},
            "01:123456": {SZ_CLASS: "TRV"},
        },
        "restore_cache": True,
        CONF_ADVANCED_FEATURES: {"dev_mode": True},
    }

    port, client_config, coordinator_config = normalise_config(config)

    assert port == "/dev/ttyUSB0"
    assert client_config["config"] == {"disable_discovery": True}
    assert coordinator_config["remotes"]["18:111111"] == {
        "boost": "packet_data"
    }


def test_merge_schemas_logic(caplog: pytest.LogCaptureFixture) -> None:
    """Test schema merging branches (Lines 186-193)."""
    caplog.set_level(logging.INFO)

    # Case 1: Config is subset of cached (Line 183)
    config_sub: dict[str, Any] = {
        "known_list": {"18:111111": {SZ_CLASS: "HGI"}}
    }
    cached_sup: dict[str, Any] = {
        "known_list": {
            "18:111111": {SZ_CLASS: "HGI"},
            "01:123456": {SZ_CLASS: "TRV"},
        }
    }
    assert merge_schemas(config_sub, cached_sup) == cached_sup
    assert "Using the cached schema" in caplog.text
    caplog.clear()

    # Case 2: Merged schema is superset of config (Line 189)
    config_new: dict[str, Any] = {
        "known_list": {"01:123456": {SZ_CLASS: "TRV"}}
    }
    cached_old: dict[str, Any] = {
        "known_list": {"18:111111": {SZ_CLASS: "HGI"}}
    }
    merged = merge_schemas(config_new, cached_old)
    assert merged is not None
    assert "Using a merged schema" in caplog.text

    # Case 3: Trigger 'Cached schema is a subset' path (Line 193)
    with patch(
        "custom_components.ramses_cc.schemas.is_subset",
        side_effect=[False, False],
    ):
        assert merge_schemas({"a": 1}, {"b": 2}) is None
        assert "Cached schema is a subset of config schema" in caplog.text


def test_merge_schemas_drops_removed_devices() -> None:
    """Devices removed from config schema must not come back from cache.

    Only applies in SSOT mode (passive scan).  In legacy mode, the cache
    is kept as-is.
    """
    config: dict[str, Any] = {
        "01:123456": {},
        "orphans_heat": ["04:111111"],
    }
    cached: dict[str, Any] = {
        "01:123456": {},
        "04:111111": {},  # in cache but removed from config
        "37:154519": {},  # in cache but never in config
        "orphans_heat": ["04:111111"],
        "orphans_hvac": ["37:154519"],
    }
    result = merge_schemas(config, cached, schema_is_ssot=True)
    assert result is not None
    # 01:123456 is in config → kept
    assert "01:123456" in result
    # 04:111111 is in config (orphans_heat) → kept
    assert "04:111111" in result.get("orphans_heat", [])
    # 37:154519 is NOT in config → dropped (not resurrected from cache)
    assert "37:154519" not in result
    assert "37:154519" not in result.get("orphans_hvac", [])


def test_merge_schemas_drops_tombstoned_zone_child() -> None:
    """A removed zone child must not be restored from the cached schema."""
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:162033",
        SZ_REMOVED_CHILDREN: ["01:162033_01"],
        "01:162033": {
            SZ_ZONES: {"02": {SZ_ACTUATORS: ["04:000002"]}},
        },
        "04:000002": {SZ_TR_OWNER: "me"},
    }
    cached: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:162033",
        "01:162033": {
            SZ_ZONES: {
                "01": {
                    SZ_SENSOR: "04:000001",
                    SZ_ACTUATORS: ["04:000001"],
                },
                "02": {SZ_ACTUATORS: ["04:000002"]},
            },
        },
        "04:000001": {SZ_TR_OWNER: "me"},
        "04:000002": {SZ_TR_OWNER: "me"},
    }

    result = merge_schemas(config, cached, schema_is_ssot=True)

    assert result is not None
    zones = result["01:162033"][SZ_ZONES]
    assert "01" not in zones
    assert "02" in zones


def test_merge_schemas_drops_empty_cache_only_zones() -> None:
    """Null cache-only zone slots must not be restored after restart."""
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:161591",
        "01:161591": {
            SZ_ZONES: {
                "00": {
                    SZ_SENSOR: "04:000000",
                    SZ_ACTUATORS: ["04:000000"],
                },
                # Explicitly user-created empty zones are preserved.
                "01": {},
            }
        },
        "04:000000": {SZ_TR_OWNER: "me"},
        "04:000008": {SZ_TR_OWNER: "me"},
    }
    cached: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:161591",
        "01:161591": {
            SZ_ZONES: {
                "00": {
                    SZ_SENSOR: "04:000000",
                    SZ_ACTUATORS: ["04:000000"],
                },
                "01": {},
                "07": {
                    SZ_TR_NAME: None,
                    SZ_CLASS: None,
                    SZ_SENSOR: None,
                    SZ_ACTUATORS: [],
                },
                "08": {
                    SZ_TR_NAME: None,
                    SZ_CLASS: None,
                    SZ_SENSOR: "04:000008",
                    SZ_ACTUATORS: [],
                },
                "09": {
                    SZ_TR_NAME: "Real zone",
                    SZ_CLASS: None,
                    SZ_SENSOR: None,
                    SZ_ACTUATORS: [],
                },
                "10": {
                    SZ_TR_NAME: None,
                    SZ_CLASS: "radiator_zone",
                    SZ_SENSOR: None,
                    SZ_ACTUATORS: [],
                },
            }
        },
        "04:000000": {SZ_TR_OWNER: "me"},
        "04:000008": {SZ_TR_OWNER: "me"},
    }

    result = merge_schemas(config, cached, schema_is_ssot=True)

    assert result is not None
    zones = result["01:161591"][SZ_ZONES]
    assert "00" in zones
    assert "01" in zones
    assert "07" not in zones
    assert "08" in zones
    assert "09" in zones
    assert "10" not in zones


def test_merge_schemas_fully_wiped() -> None:
    """When config schema is fully wiped, cache devices are all dropped.

    Only applies in SSOT mode (passive scan).
    """
    config: dict[str, Any] = {}
    cached: dict[str, Any] = {
        "37:154519": {},
        "63:262142": {"_skipped": True},
        "orphans_hvac": ["29:176861", "32:153289"],
    }
    result = merge_schemas(config, cached, schema_is_ssot=True)
    # No devices in config → all cached devices dropped
    assert result is not None
    assert "37:154519" not in result
    assert "63:262142" not in result
    assert "orphans_hvac" not in result


def test_merge_schemas_keeps_non_device_keys() -> None:
    """Non-device keys (known_list) are preserved even with no devices."""
    config: dict[str, Any] = {"known_list": {"18:111111": {SZ_CLASS: "HGI"}}}
    cached: dict[str, Any] = {
        "known_list": {
            "18:111111": {SZ_CLASS: "HGI"},
            "01:123456": {SZ_CLASS: "TRV"},
        }
    }
    result = merge_schemas(config, cached)
    assert result is not None
    assert "known_list" in result


def test_merge_schemas_filters_remotes_list() -> None:
    """Devices in remotes list but not in config schema should be filtered out."""
    config: dict[str, Any] = {
        "32:153289": {},
    }
    cached: dict[str, Any] = {
        "32:153289": {"remotes": ["37:168270", "37:126776"]},
    }
    result = merge_schemas(config, cached, schema_is_ssot=True)
    assert result is not None
    # 32:153289 is in config → kept
    assert "32:153289" in result
    # 37:168270 and 37:126776 are NOT in config → removed from remotes
    assert result["32:153289"].get("remotes", []) == []


def test_merge_schemas_preserves_remotes_in_config() -> None:
    """Devices in remotes list that ARE in config schema should be kept."""
    config: dict[str, Any] = {
        "32:153289": {"remotes": ["37:168270", "37:126776"]},
    }
    cached: dict[str, Any] = {
        "32:153289": {"remotes": ["37:168270", "37:126776", "37:999999"]},
    }
    result = merge_schemas(config, cached, schema_is_ssot=True)
    assert result is not None
    # 37:168270 and 37:126776 are in config remotes → kept
    # 37:999999 is NOT in config → filtered out
    remotes = result["32:153289"].get("remotes", [])
    assert "37:168270" in remotes
    assert "37:126776" in remotes
    assert "37:999999" not in remotes


def test_merge_schemas_filters_orphans_hvac() -> None:
    """Devices in orphans_hvac but not in config schema should be filtered out."""
    config: dict[str, Any] = {
        "32:153289": {},
    }
    cached: dict[str, Any] = {
        "32:153289": {},
        "orphans_hvac": ["37:168270", "37:126776"],
    }
    result = merge_schemas(config, cached, schema_is_ssot=True)
    assert result is not None
    # 32:153289 is in config → kept
    assert "32:153289" in result
    # orphans_hvac should be empty since devices are not in config
    assert result.get("orphans_hvac", []) == []


def test_merge_schemas_keeps_orphans_if_in_config() -> None:
    """Devices in orphans_hvac that ARE in config schema should be kept."""
    config: dict[str, Any] = {
        "32:153289": {},
        "orphans_hvac": ["37:126776"],
    }
    cached: dict[str, Any] = {
        "32:153289": {},
        "orphans_hvac": ["37:168270", "37:126776"],
    }
    result = merge_schemas(config, cached, schema_is_ssot=True)
    assert result is not None
    # 37:126776 is in config → kept in orphans_hvac
    assert "37:126776" in result.get("orphans_hvac", [])
    # 37:168270 is NOT in config → removed from orphans_hvac
    assert "37:168270" not in result.get("orphans_hvac", [])


def test_merge_schemas_preserves_fan_with_only_traits() -> None:
    """A FAN entry with only _ traits (no remotes/sensors) should not be
    dropped by merge_schemas.

    shrink() removes _ prefixed keys and falsey values, so a FAN entry
    like {"_class": "FAN", "remotes": []} becomes {} and is removed.
    is_subset then thinks config is a subset of cached (which doesn't
    have the FAN), and returns cached — dropping the FAN.

    The fix: check device IDs directly.  If config has device IDs that
    cached doesn't, merge instead of using cached directly.
    """
    config: dict[str, Any] = {
        "main_tcs": "01:145038",
        "01:145038": {"zones": {"01": {"sensor": "04:056053"}}},
        "32:153289": {"_class": "FAN", "remotes": []},
    }
    cached: dict[str, Any] = {
        "main_tcs": "01:145038",
        "01:145038": {
            "zones": {
                "01": {"sensor": "04:056053", "actuators": ["04:200002"]}
            }
        },
        "orphans_heat": [],
        "orphans_hvac": [],
    }
    result = merge_schemas(config, cached)
    assert result is not None
    # FAN should be preserved in the merged result
    assert "32:153289" in result


# ── Tests for remove_device_from_schema ───────────────────────────────


def test_remove_device_from_orphans_heat() -> None:
    """Remove a device from top-level orphans_heat list."""
    schema: dict[str, Any] = {
        SZ_ORPHANS_HEAT: ["04:111111", "04:222222", "04:333333"],
    }
    result = remove_device_from_schema(schema, "04:222222")
    assert result[SZ_ORPHANS_HEAT] == ["04:111111", "04:333333"]


def test_remove_device_from_orphans_heat_empty_list() -> None:
    """Removing the last device from orphans_heat deletes the key."""
    schema: dict[str, Any] = {SZ_ORPHANS_HEAT: ["04:111111"]}
    result = remove_device_from_schema(schema, "04:111111")
    assert SZ_ORPHANS_HEAT not in result


def test_remove_device_from_orphans_hvac() -> None:
    """Remove a device from top-level orphans_hvac list."""
    schema: dict[str, Any] = {SZ_ORPHANS_HVAC: ["32:111111", "32:222222"]}
    result = remove_device_from_schema(schema, "32:111111")
    assert result[SZ_ORPHANS_HVAC] == ["32:222222"]


def test_remove_device_from_zone_sensor() -> None:
    """Remove a device that is a zone sensor (set to None, zone stays)."""
    schema: dict[str, Any] = {
        "01:123456": {
            SZ_ZONES: {
                "02": {SZ_SENSOR: "04:111111", "actuators": ["13:222222"]},
            }
        }
    }
    result = remove_device_from_schema(schema, "04:111111")
    assert result["01:123456"][SZ_ZONES]["02"][SZ_SENSOR] is None
    # Zone and actuators stay
    assert result["01:123456"][SZ_ZONES]["02"]["actuators"] == ["13:222222"]


def test_remove_device_from_zone_actuators() -> None:
    """Remove a device from a zone's actuators list."""
    schema: dict[str, Any] = {
        "01:123456": {
            SZ_ZONES: {
                "02": {
                    SZ_SENSOR: "04:111111",
                    "actuators": ["13:222222", "13:333333"],
                },
            }
        }
    }
    result = remove_device_from_schema(schema, "13:222222")
    assert result["01:123456"][SZ_ZONES]["02"]["actuators"] == ["13:333333"]


def test_remove_device_from_zone_actuators_empty() -> None:
    """Removing the last actuator deletes the key."""
    schema: dict[str, Any] = {
        "01:123456": {
            SZ_ZONES: {
                "02": {SZ_SENSOR: "04:111111", "actuators": ["13:222222"]},
            }
        }
    }
    result = remove_device_from_schema(schema, "13:222222")
    assert "actuators" not in result["01:123456"][SZ_ZONES]["02"]


def test_remove_device_from_appliance_control() -> None:
    """Remove a device that is appliance_control (set to None)."""
    schema: dict[str, Any] = {
        "01:123456": {
            SZ_SYSTEM: {SZ_APPLIANCE_CONTROL: "10:111111"},
        }
    }
    result = remove_device_from_schema(schema, "10:111111")
    assert result["01:123456"][SZ_SYSTEM][SZ_APPLIANCE_CONTROL] is None


def test_remove_device_from_tcs_orphans() -> None:
    """Remove a device from TCS-level orphans list."""
    schema: dict[str, Any] = {
        "01:123456": {
            SZ_ORPHANS: ["04:111111", "04:222222"],
        }
    }
    result = remove_device_from_schema(schema, "04:111111")
    assert result["01:123456"][SZ_ORPHANS] == ["04:222222"]


def test_remove_device_from_dhw_sensor() -> None:
    """Remove a device that is a DHW sensor."""
    schema: dict[str, Any] = {
        "01:123456": {
            SZ_DHW_SYSTEM: {SZ_SENSOR: "07:111111"},
        }
    }
    result = remove_device_from_schema(schema, "07:111111")
    assert result["01:123456"][SZ_DHW_SYSTEM][SZ_SENSOR] is None


def test_remove_device_from_hvac_remotes() -> None:
    """Remove a device from an HVAC entry's remotes list."""
    schema: dict[str, Any] = {
        "32:111111": {"remotes": ["29:222222", "29:333333"]},
    }
    result = remove_device_from_schema(schema, "29:222222")
    assert result["32:111111"]["remotes"] == ["29:333333"]


def test_remove_device_not_in_schema() -> None:
    """Removing a device that isn't in the schema returns a copy unchanged."""
    schema: dict[str, Any] = {
        "01:123456": {SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}}}
    }
    result = remove_device_from_schema(schema, "99:999999")
    assert result == schema
    # Ensure it's a copy, not the same object
    assert result is not schema


def test_remove_device_preserves_own_top_level_key() -> None:
    """The device's own top-level key (e.g. '32:153289': {}) is NOT removed."""
    schema: dict[str, Any] = {
        "32:111111": {"remotes": ["29:222222"]},
        SZ_ORPHANS_HVAC: ["32:111111"],
    }
    result = remove_device_from_schema(schema, "32:111111")
    # Removed from orphans_hvac
    assert "32:111111" not in result.get(SZ_ORPHANS_HVAC, [])
    # But its own top-level key stays (the fragment will update it)
    assert "32:111111" in result


def test_remove_device_cleans_device_comments() -> None:
    """Removing a device also removes its entry from device_comments."""
    schema: dict[str, Any] = {
        SZ_ORPHANS_HVAC: ["37:111111"],
        SZ_DEVICE_COMMENTS: {
            "37:111111": "Likely CO2. codes: 22F1.",
            "37:222222": "Likely REM. bound to 32:150000.",
        },
    }
    result = remove_device_from_schema(schema, "37:111111")
    # Removed from orphans_hvac
    assert "37:111111" not in result.get(SZ_ORPHANS_HVAC, [])
    # Removed from device_comments
    assert SZ_DEVICE_COMMENTS in result
    assert "37:111111" not in result[SZ_DEVICE_COMMENTS]
    # Other comments preserved
    assert "37:222222" in result[SZ_DEVICE_COMMENTS]


def test_remove_device_cleans_empty_device_comments() -> None:
    """If device_comments becomes empty after removal, the key is deleted."""
    schema: dict[str, Any] = {
        SZ_ORPHANS_HVAC: ["37:111111"],
        SZ_DEVICE_COMMENTS: {"37:111111": "Likely CO2."},
    }
    result = remove_device_from_schema(schema, "37:111111")
    assert SZ_DEVICE_COMMENTS not in result


def test_remove_device_clears_fan_bound_trait() -> None:
    """Removing a REM clears the FAN's _bound reference (issue 1283).

    A stale ``_bound`` on the FAN would re-register the removed REM in
    the FAN's ``_bound_devices`` (2411 impersonation table) on reload.
    """
    schema: dict[str, Any] = {
        "32:111111": {SZ_TR_BOUND: "37:222222", SZ_REMOTES: ["37:222222"]},
        "37:222222": {},
    }
    result = remove_device_from_schema(schema, "37:222222")
    assert SZ_TR_BOUND not in result["32:111111"]


def test_remove_device_clears_fan_bound_list() -> None:
    """Multi-REM FANs keep other entries when one _bound REM is removed."""
    schema: dict[str, Any] = {
        "32:111111": {SZ_TR_BOUND: ["37:222222", "37:333333"]},
    }
    result = remove_device_from_schema(schema, "37:222222")
    assert result["32:111111"][SZ_TR_BOUND] == ["37:333333"]


def test_remove_device_clears_unbound_tombstone() -> None:
    """Removing a FAN clears _unbound references to it on REM entries."""
    schema: dict[str, Any] = {
        "32:111111": {},
        "37:222222": {SZ_TR_UNBOUND: ["32:111111"]},
    }
    result = remove_device_from_schema(schema, "32:111111")
    assert SZ_TR_UNBOUND not in result["37:222222"]


def test_remove_device_clears_bound_list() -> None:
    """Removing a device clears it from a FAN's list-form _bound."""
    schema: dict[str, Any] = {
        "32:111111": {SZ_TR_BOUND: ["37:222222", "37:333333"]},
        "32:444444": {SZ_TR_BOUND: ["37:222222"]},
        "37:222222": {},
    }
    result = remove_device_from_schema(schema, "37:222222")
    # FAN1 keeps the other bound device; FAN2's sole entry is deleted
    assert result["32:111111"][SZ_TR_BOUND] == ["37:333333"]
    assert SZ_TR_BOUND not in result["32:444444"]


# ── Tests for unbind_device_from_schema ───────────────────────────────


def test_unbind_device_from_schema_removes_rem() -> None:
    """Unbind strips the REM from remotes + _bound and tombstones it."""
    schema: dict[str, Any] = {
        "32:111111": {
            SZ_TR_BOUND: "37:222222",
            SZ_REMOTES: ["37:222222", "37:333333"],
        },
        "37:222222": {"_class": "REM"},
        "37:333333": {},
    }
    result = unbind_device_from_schema(schema, "37:222222")
    assert result is not None
    new_schema, detached = result
    assert detached == ["32:111111"]
    fan = new_schema["32:111111"]
    assert SZ_TR_BOUND not in fan
    assert fan[SZ_REMOTES] == ["37:333333"]
    # REM keeps its root entry, gains the _unbound tombstone + orphan
    assert new_schema["37:222222"][SZ_TR_UNBOUND] == ["32:111111"]
    assert "37:222222" in new_schema[SZ_ORPHANS_HVAC]
    # input schema untouched
    assert schema["32:111111"][SZ_TR_BOUND] == "37:222222"
    assert "37:222222" in schema["32:111111"][SZ_REMOTES]


def test_unbind_device_from_schema_sensors_list() -> None:
    """A device listed under the FAN's sensors[] is detached too."""
    schema: dict[str, Any] = {
        "32:111111": {SZ_SENSORS: ["29:222222"]},
        "29:222222": {"_class": "CO2"},
    }
    result = unbind_device_from_schema(schema, "29:222222")
    assert result is not None
    new_schema, detached = result
    assert detached == ["32:111111"]
    assert SZ_SENSORS not in new_schema["32:111111"]
    assert new_schema["29:222222"][SZ_TR_UNBOUND] == ["32:111111"]


def test_unbind_device_from_schema_specific_fan() -> None:
    """fan_id limits the detach to that FAN; others are untouched."""
    schema: dict[str, Any] = {
        "32:111111": {SZ_REMOTES: ["37:222222"]},
        "32:444444": {SZ_REMOTES: ["37:222222"]},
        "37:222222": {},
    }
    result = unbind_device_from_schema(schema, "37:222222", "32:111111")
    assert result is not None
    new_schema, detached = result
    assert detached == ["32:111111"]
    assert SZ_REMOTES not in new_schema["32:111111"]
    assert new_schema["32:444444"][SZ_REMOTES] == ["37:222222"]
    assert new_schema["37:222222"][SZ_TR_UNBOUND] == ["32:111111"]


def test_unbind_device_from_schema_all_fans() -> None:
    """Without fan_id the device is detached from every FAN listing it."""
    schema: dict[str, Any] = {
        "32:111111": {SZ_REMOTES: ["37:222222"]},
        "32:444444": {SZ_REMOTES: ["37:222222"]},
        "37:222222": {},
    }
    result = unbind_device_from_schema(schema, "37:222222")
    assert result is not None
    new_schema, detached = result
    assert sorted(detached) == ["32:111111", "32:444444"]
    assert SZ_REMOTES not in new_schema["32:111111"]
    assert SZ_REMOTES not in new_schema["32:444444"]
    assert new_schema["37:222222"][SZ_TR_UNBOUND] == [
        "32:111111",
        "32:444444",
    ]


def test_unbind_device_from_schema_not_bound() -> None:
    """Returns None when no FAN lists the device."""
    schema: dict[str, Any] = {
        "32:111111": {SZ_REMOTES: ["37:333333"]},
        "37:222222": {},
    }
    assert unbind_device_from_schema(schema, "37:222222") is None


def test_unbind_device_from_schema_clears_rem_bound() -> None:
    """The REM's own ``_bound → FAN`` is cleared for the detached FAN."""
    schema: dict[str, Any] = {
        "32:111111": {SZ_REMOTES: ["37:222222"]},
        "37:222222": {SZ_TR_BOUND: "32:111111"},
    }
    result = unbind_device_from_schema(schema, "37:222222")
    assert result is not None
    new_schema, _ = result
    assert SZ_TR_BOUND not in new_schema["37:222222"]
    assert new_schema["37:222222"][SZ_TR_UNBOUND] == ["32:111111"]


def test_unbind_device_from_schema_skipped_not_orphaned() -> None:
    """A _skipped device is detached but not added to the orphans list."""
    schema: dict[str, Any] = {
        "32:111111": {SZ_REMOTES: ["37:222222"]},
        "37:222222": {"_skipped": True},
    }
    result = unbind_device_from_schema(schema, "37:222222")
    assert result is not None
    new_schema, _ = result
    assert "37:222222" not in new_schema.get(SZ_ORPHANS_HVAC, [])


def test_unbind_device_from_schema_list_bound() -> None:
    """List-form _bound on FANs and on the device itself is filtered."""
    schema: dict[str, Any] = {
        "main_tcs": "01:123456",  # non-dict entry — skipped
        "32:111111": {
            SZ_TR_BOUND: ["37:222222", "37:333333"],
            SZ_REMOTES: ["37:222222"],
        },
        "32:444444": {
            SZ_TR_BOUND: ["37:222222"],
            SZ_REMOTES: ["37:222222"],
        },
        "37:222222": {SZ_TR_BOUND: ["32:111111", "32:444444"]},
        "37:333333": {},
    }
    result = unbind_device_from_schema(schema, "37:222222")
    assert result is not None
    new_schema, detached = result
    assert sorted(detached) == ["32:111111", "32:444444"]
    # FAN1 keeps the other bound device; FAN2's sole _bound is deleted
    assert new_schema["32:111111"][SZ_TR_BOUND] == ["37:333333"]
    assert SZ_TR_BOUND not in new_schema["32:444444"]
    # Both detached FANs removed from the REM's own list-form _bound
    assert SZ_TR_BOUND not in new_schema["37:222222"]
    assert new_schema["37:222222"][SZ_TR_UNBOUND] == [
        "32:111111",
        "32:444444",
    ]


def test_unbind_device_from_schema_partial_rem_bound() -> None:
    """fan_id limits REM-side _bound list cleanup to the detached FAN."""
    schema: dict[str, Any] = {
        "32:111111": {SZ_REMOTES: ["37:222222"]},
        "32:444444": {SZ_REMOTES: ["37:222222"]},
        "37:222222": {SZ_TR_BOUND: ["32:111111", "32:444444"]},
    }
    result = unbind_device_from_schema(schema, "37:222222", "32:111111")
    assert result is not None
    new_schema, detached = result
    assert detached == ["32:111111"]
    # The still-bound FAN stays in the REM's _bound list
    assert new_schema["37:222222"][SZ_TR_BOUND] == ["32:444444"]
    assert new_schema["37:222222"][SZ_TR_UNBOUND] == ["32:111111"]


# ── Tests for sync_learned_topology ───────────────────────────────────


def test_sync_learned_topology_no_changes() -> None:
    """Returns None when config already matches learned topology."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {"02": {SZ_SENSOR: "22:111111"}},
        },
        "22:111111": {},  # root entry exists — no backfill needed
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {"02": {SZ_SENSOR: "22:111111"}},
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    assert sync_learned_topology(config, learned) is None


def test_sync_learned_topology_adds_zone_sensor() -> None:
    """Moves a device from orphans_heat to a zone when learned has it."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {},
        SZ_ORPHANS_HEAT: ["22:111111"],
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {"02": {SZ_SENSOR: "22:111111", "actuators": []}},
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:123456"][SZ_ZONES]["02"][SZ_SENSOR] == "22:111111"
    # Device removed from orphans_heat
    assert "22:111111" not in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_learned_topology_adds_actuators() -> None:
    """Adds actuators to a zone that config doesn't have."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}},
        },
        SZ_ORPHANS_HEAT: ["13:222222"],
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "02": {SZ_SENSOR: "04:111111", "actuators": ["13:222222"]},
            },
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert "13:222222" in result["01:123456"][SZ_ZONES]["02"]["actuators"]
    assert "13:222222" not in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_learned_topology_preserves_user_sensor() -> None:
    """Does not overwrite a sensor the user already set."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {"02": {SZ_SENSOR: "22:999999"}},
        },
        "22:999999": {},  # root entry exists — no backfill needed
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {"02": {SZ_SENSOR: "22:111111", "actuators": []}},
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    # No changes — user's sensor stays, learned sensor is different
    assert result is None


def test_sync_learned_topology_adds_appliance_control() -> None:
    """Adds appliance_control when learned has it and config doesn't."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {},
        "10:111111": {},  # root entry exists — no backfill needed
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_SYSTEM: {SZ_APPLIANCE_CONTROL: "10:111111"},
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:123456"][SZ_SYSTEM][SZ_APPLIANCE_CONTROL] == "10:111111"


def test_sync_learned_topology_preserves_device_comments() -> None:
    """device_comments list is preserved."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {},
        "device_comments": {"04:666666": "test comment"},
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}},
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["device_comments"] == {"04:666666": "test comment"}


def test_sync_learned_topology_empty_learned() -> None:
    """Returns None when learned schema is empty."""
    config: dict[str, Any] = {"main_tcs": "01:123456"}
    assert sync_learned_topology(config, {}) is None
    assert sync_learned_topology(config, None) is None  # type: ignore[arg-type]


def test_sync_learned_topology_backfills_owner_on_existing_entries() -> None:
    """Stamps root _owner on non-HGI schema entries missing it.

    The TCS controller is a system object — never in active_device_ids —
    so the active-device backfill alone leaves it ownerless, which would
    make eligible_devices() gate out the whole Evohome (issue 1257).
    HGI discovery candidates must stay ownerless (issue 1119).
    """
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        "main_tcs": "01:123456",
        "01:123456": {"_class": "CTL"},  # legacy entry: no _owner
        "22:111111": {"_class": "SEN"},  # legacy entry: no _owner
        "18:111111": {"_class": "HGI"},  # discovery candidate — no stamp
        "18:222222": {
            "_class": "HGI",
            "_removed_from_pool": True,
        },  # removed pool HGI — no stamp
        "32:333333": {
            "_owner": "neighbour",
            "_class": "FAN",
        },  # foreign — untouched
    }
    result = sync_learned_topology(config, {})
    assert result is not None
    assert result["01:123456"][SZ_TR_OWNER] == "me"
    assert result["22:111111"][SZ_TR_OWNER] == "me"
    assert SZ_TR_OWNER not in result["18:111111"]
    assert SZ_TR_OWNER not in result["18:222222"]
    assert result["32:333333"][SZ_TR_OWNER] == "neighbour"


def test_sync_learned_topology_no_root_entry_for_removed_devices() -> None:
    """Removed devices in lists must not be resurrected as root entries.

    A device the user removed (remove_device service, schema-editor
    delete, or discovery REMOVED/DISCARDED) can still be referenced in a
    FAN's remotes list or a zone's actuators — the learned schema keeps
    citing it until restart.  The SSOT list backfill must skip it,
    otherwise the removal is silently undone on the next save cycle
    (issue 1257, dangling-ref cleanup).
    """
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        "32:153289": {"_owner": "me", SZ_REMOTES: ["37:168270"]},
        "01:123456": {
            SZ_ZONES: {"02": {"actuators": ["04:099999"]}},
        },
    }
    result = sync_learned_topology(
        config, {}, removed_devices={"37:168270", "04:099999"}
    )
    # Both are referenced by lists but were explicitly removed — no root
    # entries, no _owner stamps.
    if result is not None:
        assert "37:168270" not in result
        assert "04:099999" not in result


def test_sync_learned_topology_no_owner_stamp_on_removed_devices() -> None:
    """A removed device with a leftover root entry stays ownerless.

    If a removed device's root entry is still present (partial manual
    delete), stamping _owner on it would make it entity-eligible again.
    """
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        "37:168270": {"_class": "REM"},  # no _owner, but marked removed
    }
    result = sync_learned_topology(config, {}, removed_devices={"37:168270"})
    if result is not None:
        assert SZ_TR_OWNER not in result.get("37:168270", {})


def test_sync_learned_topology_hvac_orphans() -> None:
    """Removes HVAC devices from orphans_hvac when they're in an HVAC entry."""
    config: dict[str, Any] = {
        SZ_ORPHANS_HVAC: ["29:111111", "29:222222"],
        "32:333333": {"remotes": []},
    }
    learned: dict[str, Any] = {
        SZ_ORPHANS_HVAC: ["29:222222"],
        "32:333333": {"remotes": ["29:111111"]},
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert "29:111111" not in result.get(SZ_ORPHANS_HVAC, [])
    assert "29:222222" in result[SZ_ORPHANS_HVAC]


def test_sync_learned_topology_fixes_misplaced_bound_on_fan() -> None:
    """Ensures REMs in FAN's _bound are also in remotes[] list.

    A FAN can have one or more bound REMs (stored as _bound on the FAN).
    ramses_rf needs the REM in the FAN's remotes[] list to create the
    device topology.  This test verifies that a _bound REM missing from
    remotes[] is added.
    """
    config: dict[str, Any] = {
        "32:153289": {
            "_owner": "me",
            "_class": "FAN",
            "_bound": "37:168270",  # bound REM — should be in remotes[]
            "remotes": ["37:169161"],
        },
        "37:168270": {
            "_owner": "me",
            "_class": "REM",
            "_faked": True,
        },
        "37:169161": {"_owner": "me", "_class": "DIS"},
    }
    learned: dict[str, Any] = {
        SZ_ORPHANS_HVAC: ["32:153289", "37:168270"],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # _bound should stay on the FAN (canonical place for binding)
    assert result["32:153289"].get("_bound") == "37:168270"
    # REM should be added to the FAN's remotes list
    assert "37:168270" in result["32:153289"]["remotes"]
    # Existing remote should still be there
    assert "37:169161" in result["32:153289"]["remotes"]


def test_sync_learned_topology_unbound_not_replaced() -> None:
    """An _unbound REM is not re-placed under the FAN (issue 1283).

    The FAN still reports the device bound on-air until a hardware
    unbind, so the learned schema keeps listing it — the tombstone must
    suppress the re-placement.
    """
    config: dict[str, Any] = {
        "32:111111": {},
        "37:222222": {SZ_TR_UNBOUND: ["32:111111"]},
        "37:333333": {},
        SZ_ORPHANS_HVAC: ["37:222222"],
    }
    learned: dict[str, Any] = {
        "32:111111": {SZ_REMOTES: ["37:222222", "37:333333"]},
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # The tombstoned REM stays out of remotes[]; other devices sync
    assert "37:222222" not in result["32:111111"][SZ_REMOTES]
    assert "37:333333" in result["32:111111"][SZ_REMOTES]
    # …and is not stripped from orphans_hvac by a stale learned listing
    assert "37:222222" in result[SZ_ORPHANS_HVAC]


def test_sync_learned_topology_unbound_comment_not_replaced() -> None:
    """A "belongs to" comment must not re-place an _unbound device."""
    config: dict[str, Any] = {
        "32:111111": {},
        "37:222222": {SZ_TR_UNBOUND: ["32:111111"]},
        SZ_DEVICE_COMMENTS: {
            "37:222222": "Likely REM. belongs to 32:111111. codes: 22F1."
        },
    }
    result = sync_learned_topology(config, {})
    if result is not None:
        fan_entry = result["32:111111"]
        assert "37:222222" not in fan_entry.get(SZ_REMOTES, [])
        assert "37:222222" not in fan_entry.get(SZ_SENSORS, [])


def test_sync_learned_topology_bound_clears_unbound_tombstone() -> None:
    """A _bound redeclaration wins over the _unbound tombstone."""
    config: dict[str, Any] = {
        "32:111111": {SZ_TR_BOUND: "37:222222", SZ_REMOTES: ["37:222222"]},
        "37:222222": {SZ_TR_UNBOUND: ["32:111111"]},
    }
    result = sync_learned_topology(config, {})
    assert result is not None
    # Contradicting _bound declaration cleared the tombstone pair
    assert SZ_TR_UNBOUND not in result["37:222222"]


def test_sync_learned_topology_unbound_rem_bound_clears() -> None:
    """REM-side _bound → FAN also clears the tombstone pair."""
    config: dict[str, Any] = {
        "32:111111": {SZ_REMOTES: ["37:222222"]},
        "37:222222": {
            SZ_TR_BOUND: "32:111111",
            SZ_TR_UNBOUND: ["32:111111"],
        },
    }
    result = sync_learned_topology(config, {})
    assert result is not None
    assert SZ_TR_UNBOUND not in result["37:222222"]


def test_sync_learned_topology_unbound_partial_redeclare() -> None:
    """A partial _bound redeclaration shrinks the tombstone, not pops it.

    Re-binding to FAN1 while still tombstoned against FAN2 leaves FAN2
    in _unbound — and a list-form _bound on the FAN must count as a
    redeclaration too.
    """
    config: dict[str, Any] = {
        "32:111111": {SZ_TR_BOUND: ["37:222222"]},
        "32:444444": {},
        "37:222222": {SZ_TR_UNBOUND: ["32:111111", "32:444444"]},
    }
    result = sync_learned_topology(config, {})
    assert result is not None
    # Only the redeclared pair is purged — FAN2 stays tombstoned
    assert result["37:222222"][SZ_TR_UNBOUND] == ["32:444444"]


def test_sync_learned_topology_adds_zone_class() -> None:
    """Adds zone class from learned when config doesn't have it."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}},
        },
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "02": {SZ_SENSOR: "04:111111", SZ_CLASS: "electric_heating"},
            },
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:123456"][SZ_ZONES]["02"][SZ_CLASS] == "electric_heating"


def test_sync_learned_topology_preserves_existing_zone_class() -> None:
    """Does not overwrite zone class the user already set."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "02": {SZ_SENSOR: "22:111111", SZ_CLASS: "underfloor_heating"}
            },
        },
        "22:111111": {},  # root entry exists — no backfill needed
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "02": {SZ_SENSOR: "22:111111", SZ_CLASS: "electric_heating"},
            },
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is None  # No changes — user's class stays


def test_sync_learned_topology_adds_zone_name() -> None:
    """Adds _name from learned schema (e.g. from 0004 zone_name packets)."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {"03": {SZ_SENSOR: "22:111111"}},
        },
        "22:111111": {},  # root entry exists — no backfill needed
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "03": {SZ_SENSOR: "22:111111", SZ_TR_NAME: "Bedroom"},
            },
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:123456"][SZ_ZONES]["03"][SZ_TR_NAME] == "Bedroom"


def test_sync_learned_topology_preserves_existing_zone_name() -> None:
    """Does not overwrite _name the user already set."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {"03": {SZ_SENSOR: "22:111111", SZ_TR_NAME: "My Name"}},
        },
        "22:111111": {},  # root entry exists — no backfill needed
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "03": {SZ_SENSOR: "22:111111", SZ_TR_NAME: "Learned Name"},
            },
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is None  # No changes — user's name stays


def test_sync_learned_topology_dhw_sensor() -> None:
    """Adds DHW sensor from learned when config doesn't have one."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {},
        SZ_ORPHANS_HEAT: ["07:111111"],
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_DHW_SYSTEM: {SZ_SENSOR: "07:111111"},
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:123456"][SZ_DHW_SYSTEM][SZ_SENSOR] == "07:111111"


def test_sync_learned_topology_tcs_orphans_cleanup() -> None:
    """Removes devices from TCS-level orphans when they're in zones."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ORPHANS: ["04:111111"],
            SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}},
        },
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}},
            SZ_ORPHANS: [],
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert "04:111111" not in result["01:123456"].get(SZ_ORPHANS, [])


def test_sync_learned_topology_tcs_orphans_partial_cleanup() -> None:
    """Only removes devices that are in zones, keeps other orphans."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ORPHANS: ["04:111111", "04:222222"],
            SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}},
        },
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}},
            SZ_ORPHANS: ["04:222222"],
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:123456"][SZ_ORPHANS] == ["04:222222"]


def test_sync_learned_topology_hvac_orphans_empty_result() -> None:
    """Removes all HVAC orphans when they're all in HVAC entries."""
    config: dict[str, Any] = {
        SZ_ORPHANS_HVAC: ["29:111111"],
        "32:333333": {"remotes": []},
    }
    learned: dict[str, Any] = {
        SZ_ORPHANS_HVAC: [],
        "32:333333": {"remotes": ["29:111111"]},
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert SZ_ORPHANS_HVAC not in result


def test_sync_learned_topology_heat_orphans_empty_result() -> None:
    """Removes all heat orphans when they're all in zones."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {},
        SZ_ORPHANS_HEAT: ["04:111111"],
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}},
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert SZ_ORPHANS_HEAT not in result


def test_sync_learned_topology_non_dict_tcs_entry() -> None:
    """Handles a non-dict TCS entry in config gracefully."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": "not a dict",
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_SYSTEM: {SZ_APPLIANCE_CONTROL: "10:111111"},
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:123456"][SZ_SYSTEM][SZ_APPLIANCE_CONTROL] == "10:111111"


def test_sync_learned_topology_non_dict_zone() -> None:
    """Handles a non-dict zone in learned schema gracefully."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {},
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {"02": "not a dict"},
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    # No changes — the non-dict zone was skipped
    assert result is None


def test_remove_device_from_dhw_valve() -> None:
    """Remove a device that is a DHW hotwater_valve."""
    schema: dict[str, Any] = {
        "01:123456": {
            SZ_DHW_SYSTEM: {"hotwater_valve": "13:111111"},
        }
    }
    result = remove_device_from_schema(schema, "13:111111")
    assert result["01:123456"][SZ_DHW_SYSTEM]["hotwater_valve"] is None


def test_remove_device_from_hvac_sensors() -> None:
    """Remove a device from an HVAC entry's sensors list."""
    schema: dict[str, Any] = {
        "32:111111": {"sensors": ["37:222222", "37:333333"]},
    }
    result = remove_device_from_schema(schema, "37:222222")
    assert result["32:111111"]["sensors"] == ["37:333333"]


def test_remove_device_from_hvac_sensors_empty() -> None:
    """Removing the last sensor deletes the key."""
    schema: dict[str, Any] = {
        "32:111111": {"sensors": ["37:222222"]},
    }
    result = remove_device_from_schema(schema, "37:222222")
    assert "sensors" not in result["32:111111"]


def test_remove_device_from_orphans_key() -> None:
    """Remove a device from the bare 'orphans' key."""
    schema: dict[str, Any] = {"orphans": ["04:111111", "04:222222"]}
    result = remove_device_from_schema(schema, "04:111111")
    assert result["orphans"] == ["04:222222"]


def test_remove_device_from_heating_valve() -> None:
    """Remove a device that is a heating_valve."""
    schema: dict[str, Any] = {
        "01:123456": {
            SZ_DHW_SYSTEM: {"heating_valve": "13:111111"},
        }
    }
    result = remove_device_from_schema(schema, "13:111111")
    assert result["01:123456"][SZ_DHW_SYSTEM]["heating_valve"] is None


def test_remove_device_tcs_orphans_becomes_empty() -> None:
    """TCS orphans list is deleted when the last device is removed."""
    schema: dict[str, Any] = {
        "01:123456": {SZ_ORPHANS: ["04:111111"]},
    }
    result = remove_device_from_schema(schema, "04:111111")
    assert SZ_ORPHANS not in result["01:123456"]


def test_remove_device_non_dict_zone() -> None:
    """Non-dict zone entry is skipped gracefully."""
    schema: dict[str, Any] = {
        "01:123456": {SZ_ZONES: {"02": "not a dict"}},
    }
    result = remove_device_from_schema(schema, "04:111111")
    # No crash, zone stays as-is
    assert result["01:123456"][SZ_ZONES]["02"] == "not a dict"


def test_sync_learned_topology_heat_orphans_partial() -> None:
    """Only removes heat orphans that are in zones, keeps others."""
    config: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {},
        SZ_ORPHANS_HEAT: ["04:111111", "04:222222"],
    }
    learned: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}},
        },
        SZ_ORPHANS_HEAT: ["04:222222"],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result[SZ_ORPHANS_HEAT] == ["04:222222"]


def test_sync_learned_topology_orphan_and_zone_same_pass() -> None:
    """Device in both orphans_heat and a zone must be removed from orphans.

    When a THM/RND is placed in a zone via device comments (000A zone
    binding) but ramses_rf's learned schema still has it in orphans_heat,
    the device appears in both places.  sync_learned_topology must remove
    it from orphans_heat in the same pass (issue 813: thermostats showed
    in both orphans_heat AND the correct zone until HA restart).
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {},
        SZ_ORPHANS_HEAT: ["22:012299", "34:058721"],
        SZ_DEVICE_COMMENTS: {
            "22:012299": "Likely THM. bound to 01:216136. zone 01. codes: 000A, 30C9.",
            "34:058721": "Likely RND. bound to 01:216136. zone 03. codes: 000A, 30C9.",
        },
    }
    # Learned schema STILL has both in orphans_heat (ramses_rf hasn't
    # placed them in zones yet — the 000C RP hasn't arrived)
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {SZ_ZONES: {}},
        SZ_ORPHANS_HEAT: ["22:012299", "34:058721"],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # Both should be in zones (from comments), NOT in orphans_heat
    zones = result["01:216136"][SZ_ZONES]
    assert zones["01"][SZ_SENSOR] == "22:012299"
    assert zones["03"][SZ_SENSOR] == "34:058721"
    # orphans_heat should be gone (both devices now in zones)
    assert SZ_ORPHANS_HEAT not in result or result[SZ_ORPHANS_HEAT] == []


def test_sync_learned_topology_hvac_non_dict_entry() -> None:
    """Non-dict HVAC entry in learned is skipped gracefully."""
    config: dict[str, Any] = {
        SZ_ORPHANS_HVAC: ["29:111111"],
        "29:111111": {},  # root entry exists — no backfill needed
    }
    learned: dict[str, Any] = {
        SZ_ORPHANS_HVAC: [],
        "32:333333": "not a dict",
    }
    result = sync_learned_topology(config, learned)
    # No HVAC entry devices found, so no changes
    assert result is None


# ── Tests for strip_traits_for_validation ─────────────────────────────


def test_strip_traits_removes_underscore_keys() -> None:
    """_ prefixed keys are stripped from all levels."""
    schema: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {
            "_disabled": True,
            "_name": "My Controller",
            SZ_ZONES: {"02": {SZ_SENSOR: "04:111111", "_name": "Living Room"}},
        },
    }
    result = strip_traits_for_validation(schema)
    assert "_disabled" not in result["01:123456"]
    assert "_name" not in result["01:123456"]
    # _name preserved in zones (ramses-rf/ramses_cc#919)
    assert result["01:123456"][SZ_ZONES]["02"]["_name"] == "Living Room"
    assert result["01:123456"][SZ_ZONES]["02"][SZ_SENSOR] == "04:111111"


def test_strip_traits_removes_trait_only_entries() -> None:
    """Top-level device-ID keys with only _ keys are removed."""
    schema: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}}},
        "04:222222": {"_disabled": True},
    }
    result = strip_traits_for_validation(schema)
    assert "04:222222" not in result
    assert "01:123456" in result


def test_strip_traits_keeps_empty_tcs_entries() -> None:
    """Empty TCS entries (no _ keys) are kept."""
    schema: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {},
    }
    result = strip_traits_for_validation(schema)
    assert result["01:123456"] == {}


def test_strip_traits_moves_hvac_devices_to_orphans() -> None:
    """HVAC devices at root without remotes/sensors are moved to orphans_hvac."""
    schema: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {},
        "29:160000": {},  # FAN (battery-powered variant)
        "30:160001": {},  # FAN/PIV
        "37:160003": {},  # REM/CO2/HUM at root
    }
    result = strip_traits_for_validation(schema)
    # Devices should not be at root level
    assert "29:160000" not in result
    assert "30:160001" not in result
    assert "37:160003" not in result
    # They should be in orphans_hvac
    assert "29:160000" in result.get("orphans_hvac", [])
    assert "30:160001" in result.get("orphans_hvac", [])
    assert "37:160003" in result.get("orphans_hvac", [])


def test_strip_traits_moves_hvac_trait_only_to_orphans() -> None:
    """HVAC device with only _ traits is moved to orphans_hvac, not dropped."""
    schema: dict[str, Any] = {
        "32:160002": {"_alias": "Kitchen HRU"},
    }
    result = strip_traits_for_validation(schema)
    assert "32:160002" not in result  # not at root
    assert "32:160002" in result.get("orphans_hvac", [])


def test_strip_traits_preserves_hvac_remotes() -> None:
    """HVAC devices with existing remotes/sensors stay at root."""
    schema: dict[str, Any] = {
        "29:160000": {"remotes": ["37:000001"]},
        "32:160001": {"sensors": ["1F:000002"]},
    }
    result = strip_traits_for_validation(schema)
    assert result["29:160000"] == {"remotes": ["37:000001"]}
    assert result["32:160001"] == {"sensors": ["1F:000002"]}


def test_strip_traits_no_remotes_for_heat_prefixes() -> None:
    """Heat-side prefixes (04:, 07:, etc.) are not moved to orphans_hvac."""
    schema: dict[str, Any] = {
        "main_tcs": "01:123456",
        "01:123456": {},
        "04:111111": {
            "_disabled": True
        },  # TRV — trait-only, should be dropped
    }
    result = strip_traits_for_validation(schema)
    assert "04:111111" not in result  # dropped
    assert "04:111111" not in result.get(
        "orphans_hvac", []
    )  # not in hvac orphans


def test_strip_traits_keeps_non_underscore_keys() -> None:
    """Non-underscore keys are preserved."""
    schema: dict[str, Any] = {
        "orphans_heat": ["04:111111"],
        "orphans_hvac": ["32:222222"],
    }
    result = strip_traits_for_validation(schema)
    assert result == schema


def test_strip_traits_handles_non_dict_values() -> None:
    """Non-dict values (lists, strings) are passed through."""
    schema: dict[str, Any] = {
        "main_tcs": "01:123456",
        "orphans_heat": ["04:111111", "04:222222"],
    }
    result = strip_traits_for_validation(schema)
    assert result["orphans_heat"] == ["04:111111", "04:222222"]
    assert result["main_tcs"] == "01:123456"


# ---------------------------------------------------------------------------
# Zone reassignment tests (zone→zone, zone→DHW, DHW→zone)
# ---------------------------------------------------------------------------


def test_sync_zone_to_zone_sensor_move() -> None:
    """Device moves from zone 01 to zone 02 — old zone sensor cleared."""
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {SZ_SENSOR: "22:056053"},
                "02": {},
            },
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "02": {SZ_SENSOR: "22:056053"},
            },
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:216136"][SZ_ZONES]["01"][SZ_SENSOR] is None
    assert result["01:216136"][SZ_ZONES]["02"][SZ_SENSOR] == "22:056053"


def test_sync_zone_to_zone_actuator_move() -> None:
    """Actuator moves from zone 01 to zone 02 — removed from old, kept in new."""
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {"actuators": ["04:034720", "04:056053"]},
                "02": {},
            },
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "02": {"actuators": ["04:056053"]},
            },
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert "04:056053" not in result["01:216136"][SZ_ZONES]["01"]["actuators"]
    assert "04:034720" in result["01:216136"][SZ_ZONES]["01"]["actuators"]
    assert "04:056053" in result["01:216136"][SZ_ZONES]["02"]["actuators"]


def test_sync_zone_to_dhw_sensor_move() -> None:
    """Device moves from zone to DHW — old zone sensor cleared, DHW gets it."""
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {SZ_SENSOR: "07:050121"}},
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_DHW_SYSTEM: {SZ_SENSOR: "07:050121"},
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:216136"][SZ_ZONES]["01"][SZ_SENSOR] is None
    assert result["01:216136"][SZ_DHW_SYSTEM][SZ_SENSOR] == "07:050121"


def test_sync_dhw_to_zone_sensor_move() -> None:
    """Device moves from DHW to zone — DHW sensor cleared, zone gets it."""
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {}},
            SZ_DHW_SYSTEM: {SZ_SENSOR: "07:050121"},
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {SZ_SENSOR: "07:050121"}},
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:216136"][SZ_ZONES]["01"][SZ_SENSOR] == "07:050121"
    assert result["01:216136"][SZ_DHW_SYSTEM][SZ_SENSOR] is None


def test_sync_zone_to_zone_no_move_returns_none() -> None:
    """Device stays in same zone — no changes, returns None."""
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {SZ_SENSOR: "22:056053"}},
        },
        "22:056053": {},  # root entry exists — no backfill needed
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {SZ_SENSOR: "22:056053"}},
        },
    }
    assert sync_learned_topology(config, learned) is None


def test_sync_cross_tcs_zone_sensor_move() -> None:
    """Sensor moves from CTL-A zone 01 to CTL-B zone 02 — stale entry
    in CTL-A must be cleared (cross-TCS move)."""
    config: dict[str, Any] = {
        "01:111111": {
            SZ_ZONES: {"01": {SZ_SENSOR: "22:056053"}},
        },
        "01:222222": {
            SZ_ZONES: {"02": {}},
        },
    }
    learned: dict[str, Any] = {
        "01:111111": {
            SZ_ZONES: {"01": {}},
        },
        "01:222222": {
            SZ_ZONES: {"02": {SZ_SENSOR: "22:056053"}},
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # Stale entry in CTL-A cleared
    assert result["01:111111"][SZ_ZONES]["01"][SZ_SENSOR] is None
    # New placement in CTL-B present
    assert result["01:222222"][SZ_ZONES]["02"][SZ_SENSOR] == "22:056053"


def test_sync_cross_tcs_zone_actuator_move() -> None:
    """Actuator moves from CTL-A zone 01 to CTL-B zone 03 — removed
    from CTL-A, kept in CTL-B."""
    config: dict[str, Any] = {
        "01:111111": {
            SZ_ZONES: {"01": {"actuators": ["04:034720", "04:056053"]}},
        },
        "01:222222": {
            SZ_ZONES: {"03": {}},
        },
    }
    learned: dict[str, Any] = {
        "01:111111": {
            SZ_ZONES: {"01": {"actuators": ["04:034720"]}},
        },
        "01:222222": {
            SZ_ZONES: {"03": {"actuators": ["04:056053"]}},
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert "04:056053" not in result["01:111111"][SZ_ZONES]["01"]["actuators"]
    assert "04:034720" in result["01:111111"][SZ_ZONES]["01"]["actuators"]
    assert "04:056053" in result["01:222222"][SZ_ZONES]["03"]["actuators"]


@pytest.mark.parametrize("already_double", [False, True])
def test_sync_comment_moves_actuator_to_other_tcs(
    already_double: bool,
) -> None:
    """A device heard on CTL-B leaves the zone of CTL-A.

    Both zones have the same index.  ramses_rf still has the device in
    CTL-A: it cannot change the parent of a device while running.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:111111",
        "01:111111": {
            SZ_ZONES: {
                "00": {"actuators": ["04:034720", "04:056053"]},
                "01": {"actuators": ["04:034721"]},
            },
        },
        "01:222222": {
            SZ_ZONES: {
                "00": {"actuators": ["04:056053"] if already_double else []},
            },
        },
        SZ_DEVICE_COMMENTS: {
            "04:056053": "Likely TRV. bound to 01:222222. zone 00.",
        },
    }
    learned: dict[str, Any] = {
        "01:111111": {
            SZ_ZONES: {"00": {"actuators": ["04:034720", "04:056053"]}},
        },
        "01:222222": {SZ_ZONES: {"00": {}}},
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    actuators = {
        (tcs_id, zone_index): zone.get("actuators")
        for tcs_id in ("01:111111", "01:222222")
        for zone_index, zone in result[tcs_id][SZ_ZONES].items()
    }
    assert actuators == {
        ("01:111111", "00"): ["04:034720"],
        ("01:111111", "01"): ["04:034721"],
        ("01:222222", "00"): ["04:056053"],
    }


def test_sync_cross_tcs_zone_to_dhw_move() -> None:
    """Sensor moves from CTL-A zone to CTL-B DHW — stale zone entry
    in CTL-A cleared."""
    config: dict[str, Any] = {
        "01:111111": {
            SZ_ZONES: {"01": {SZ_SENSOR: "07:050121"}},
        },
        "01:222222": {},
    }
    learned: dict[str, Any] = {
        "01:111111": {
            SZ_ZONES: {"01": {}},
        },
        "01:222222": {
            SZ_DHW_SYSTEM: {SZ_SENSOR: "07:050121"},
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:111111"][SZ_ZONES]["01"][SZ_SENSOR] is None
    assert result["01:222222"][SZ_DHW_SYSTEM][SZ_SENSOR] == "07:050121"


def test_sync_cross_tcs_dhw_to_zone_move() -> None:
    """Sensor moves from CTL-A DHW to CTL-B zone — CTL-A DHW cleared."""
    config: dict[str, Any] = {
        "01:111111": {
            SZ_DHW_SYSTEM: {SZ_SENSOR: "07:050121"},
        },
        "01:222222": {
            SZ_ZONES: {"01": {}},
        },
    }
    learned: dict[str, Any] = {
        "01:111111": {},
        "01:222222": {
            SZ_ZONES: {"01": {SZ_SENSOR: "07:050121"}},
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:111111"][SZ_DHW_SYSTEM][SZ_SENSOR] is None
    assert result["01:222222"][SZ_ZONES]["01"][SZ_SENSOR] == "07:050121"


def test_sync_zone_move_preserves_user_authored_keys() -> None:
    """User-authored keys (_name, _class) in old zone are preserved on move."""
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {SZ_SENSOR: "22:056053", "_name": "Living Room"},
                "02": {},
            },
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "02": {SZ_SENSOR: "22:056053"},
            },
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # Old zone keeps user _name, sensor cleared
    assert result["01:216136"][SZ_ZONES]["01"][SZ_SENSOR] is None
    assert result["01:216136"][SZ_ZONES]["01"]["_name"] == "Living Room"
    # New zone has the sensor
    assert result["01:216136"][SZ_ZONES]["02"][SZ_SENSOR] == "22:056053"


def test_sync_zone_move_actuator_empty_list_removed() -> None:
    """When all actuators move away, the empty actuators list is removed."""
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {"actuators": ["04:056053"]},
                "02": {},
            },
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "02": {"actuators": ["04:056053"]},
            },
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # Old zone: actuators list removed entirely (was the only entry)
    assert "actuators" not in result["01:216136"][SZ_ZONES]["01"]
    assert result["01:216136"][SZ_ZONES]["02"]["actuators"] == ["04:056053"]


def test_sync_zone_move_multiple_devices() -> None:
    """Multiple devices move zones simultaneously — all cleaned up."""
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {SZ_SENSOR: "22:056053", "actuators": ["13:120241"]},
                "02": {},
            },
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "02": {SZ_SENSOR: "22:056053", "actuators": ["13:120241"]},
            },
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:216136"][SZ_ZONES]["01"][SZ_SENSOR] is None
    assert "actuators" not in result["01:216136"][SZ_ZONES]["01"]
    assert result["01:216136"][SZ_ZONES]["02"][SZ_SENSOR] == "22:056053"
    assert "13:120241" in result["01:216136"][SZ_ZONES]["02"]["actuators"]


def test_sync_dhw_to_zone_valve_move() -> None:
    """DHW valve moves to a zone — DHW valve cleared, zone actuator added."""
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {}},
            SZ_DHW_SYSTEM: {"hotwater_valve": "13:120242"},
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {"actuators": ["13:120242"]}},
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:216136"][SZ_DHW_SYSTEM]["hotwater_valve"] is None
    assert "13:120242" in result["01:216136"][SZ_ZONES]["01"]["actuators"]


def test_sync_manual_valve_placement_preserved_when_not_discovered() -> None:
    """Manual hotwater_valve placement preserved when not yet discovered.

    The learned schema has no DHW valve (ramses_rf hasn't captured a
    000C binding yet), but the user manually placed a BDR as
    hotwater_valve.  The sync must NOT null out the manual placement —
    the device is not placed elsewhere in the learned schema, so it's
    "not yet discovered", not "re-parented".  Issue 931.
    """
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {}},
            SZ_DHW_SYSTEM: {"hotwater_valve": "13:042605"},
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {}},
            # No DHW system in learned — device not yet discovered
        },
    }
    result = sync_learned_topology(config, learned)
    # Manual placement preserved (device not placed elsewhere)
    if result is not None:
        assert (
            result["01:216136"][SZ_DHW_SYSTEM]["hotwater_valve"] == "13:042605"
        )


def test_sync_manual_valve_placement_nulled_when_reparented() -> None:
    """Manual hotwater_valve placement nulled when device re-parented.

    The learned schema has the device placed as appliance_control (it
    was re-parented from hotwater_valve to appliance_control).  The sync
    must null out the old hotwater_valve placement.  Issue 931.
    """
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {}},
            SZ_DHW_SYSTEM: {"hotwater_valve": "13:042605"},
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {}},
            SZ_SYSTEM: {SZ_APPLIANCE_CONTROL: "13:042605"},
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # Re-parented: hotwater_valve nulled, appliance_control set
    assert result["01:216136"][SZ_DHW_SYSTEM]["hotwater_valve"] is None
    assert result["01:216136"][SZ_SYSTEM][SZ_APPLIANCE_CONTROL] == "13:042605"


def test_sync_infer_dhw_valve_from_scan_domain_ids() -> None:
    """13: in orphans_heat with authoritative domain FA → hotwater_valve."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["13:042605", "04:111111"],
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["13:042605", "04:111111"],
    }
    scan_domain_ids: dict[str, tuple[str | None, bool]] = {
        "13:042605": ("FA", True),  # authoritative 000C → hotwater_valve
        "04:111111": (None, False),
    }
    result = sync_learned_topology(
        config, learned, scan_domain_ids=scan_domain_ids
    )
    assert result is not None
    # 13:042605 moved from orphans_heat to stored_hotwater.hotwater_valve
    assert result["01:216136"][SZ_DHW_SYSTEM]["hotwater_valve"] == "13:042605"
    assert "13:042605" not in result.get(SZ_ORPHANS_HEAT, [])
    # 04:111111 stays in orphans_heat (no domain_id)
    assert "04:111111" in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_infer_dhw_valve_both_slots() -> None:
    """Two 13: devices with FA/F9 → hotwater_valve + heating_valve."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["13:042605", "13:042606"],
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["13:042605", "13:042606"],
    }
    scan_domain_ids: dict[str, tuple[str | None, bool]] = {
        "13:042605": ("FA", True),
        "13:042606": ("F9", True),
    }
    result = sync_learned_topology(
        config, learned, scan_domain_ids=scan_domain_ids
    )
    assert result is not None
    dhw = result["01:216136"][SZ_DHW_SYSTEM]
    assert dhw["hotwater_valve"] == "13:042605"
    assert dhw["heating_valve"] == "13:042606"
    assert SZ_ORPHANS_HEAT not in result or result.get(SZ_ORPHANS_HEAT) == []


def test_sync_infer_dhw_valve_no_scan_codes() -> None:
    """Without scan_domain_ids, 13: in orphans_heat stays as orphan."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["13:042605"],
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["13:042605"],
    }
    # No scan_domain_ids → no inference
    result = sync_learned_topology(config, learned)
    # orphans_heat unchanged (learned matches config)
    assert result is None or "13:042605" in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_infer_dhw_valve_existing_hotwater_preserved() -> None:
    """If hotwater_valve already set, 13: with F9 goes to heating_valve."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
            SZ_DHW_SYSTEM: {"hotwater_valve": "13:999999"},
        },
        SZ_ORPHANS_HEAT: ["13:042605"],
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
            SZ_DHW_SYSTEM: {"hotwater_valve": "13:999999"},
        },
        SZ_ORPHANS_HEAT: ["13:042605"],
    }
    scan_domain_ids: dict[str, tuple[str | None, bool]] = {
        "13:042605": ("F9", True),
    }
    result = sync_learned_topology(
        config, learned, scan_domain_ids=scan_domain_ids
    )
    assert result is not None
    dhw = result["01:216136"][SZ_DHW_SYSTEM]
    assert dhw["hotwater_valve"] == "13:999999"  # preserved
    assert dhw["heating_valve"] == "13:042605"  # inferred
    assert "13:042605" not in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_infer_dhw_valve_non_authoritative_not_placed() -> None:
    """Non-authoritative domain hint (3EF0) does NOT auto-place.  Issue 931."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["13:042605"],
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["13:042605"],
    }
    # FC from 3EF0 hint (not authoritative) — must NOT auto-place
    scan_domain_ids: dict[str, tuple[str | None, bool]] = {
        "13:042605": ("FC", False),
    }
    result = sync_learned_topology(
        config, learned, scan_domain_ids=scan_domain_ids
    )
    # Should stay as orphan — non-authoritative hint is ambiguous
    assert result is None or "13:042605" in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_infer_appliance_control_from_domain_fc() -> None:
    """13: BDR with authoritative domain FC → appliance_control.  Issue 931."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["13:042605"],
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["13:042605"],
    }
    scan_domain_ids: dict[str, tuple[str | None, bool]] = {
        "13:042605": ("FC", True),
    }
    result = sync_learned_topology(
        config, learned, scan_domain_ids=scan_domain_ids
    )
    assert result is not None
    assert result["01:216136"][SZ_SYSTEM][SZ_APPLIANCE_CONTROL] == "13:042605"
    assert "13:042605" not in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_infer_appliance_control_from_scan_codes() -> None:
    """10: device sending 3220/3EF0 in orphans_heat → appliance_control."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["10:064873"],
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["10:064873"],
    }
    scan_codes: dict[str, list[str]] = {
        "10:064873": ["3220", "3EF0", "1FD4"],
    }
    result = sync_learned_topology(config, learned, scan_codes=scan_codes)
    assert result is not None
    assert result["01:216136"][SZ_SYSTEM][SZ_APPLIANCE_CONTROL] == "10:064873"
    assert "10:064873" not in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_infer_appliance_control_no_scan_codes() -> None:
    """Without scan_codes, 10: in orphans_heat stays as orphan."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["10:064873"],
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["10:064873"],
    }
    result = sync_learned_topology(config, learned)
    assert result is None or "10:064873" in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_infer_appliance_control_existing_preserved() -> None:
    """If appliance_control already set, 10: with OTB codes stays orphan."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {SZ_APPLIANCE_CONTROL: "10:999999"},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["10:064873"],
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_SYSTEM: {SZ_APPLIANCE_CONTROL: "10:999999"},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["10:064873"],
    }
    scan_codes: dict[str, list[str]] = {
        "10:064873": ["3220"],
    }
    result = sync_learned_topology(config, learned, scan_codes=scan_codes)
    # No changes made (appliance_control already set) → result may be None
    if result is not None:
        # Existing appliance_control preserved
        assert (
            result["01:216136"][SZ_SYSTEM][SZ_APPLIANCE_CONTROL] == "10:999999"
        )
        # 10:064873 stays in orphans (appliance_control already taken)
        assert "10:064873" in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_place_orphan_sensors_matching_count() -> None:
    """Orphaned 22:/34: devices placed as zone sensors when count matches.

    One orphan sensor, one zone with actuators but no sensor → place it.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {
                "01": {"actuators": ["04:111111"]},  # no sensor
                "02": {"sensor": "01:222222", "actuators": ["04:333333"]},
            },
        },
        SZ_ORPHANS_HEAT: ["22:012299"],
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {
                "01": {"actuators": ["04:111111"]},
                "02": {"sensor": "01:222222", "actuators": ["04:333333"]},
            },
        },
        SZ_ORPHANS_HEAT: ["22:012299"],
    }
    scan_codes: dict[str, list[str]] = {
        "22:012299": ["30C9"],
    }
    result = sync_learned_topology(config, learned, scan_codes=scan_codes)
    assert result is not None
    assert result["01:216136"][SZ_ZONES]["01"][SZ_SENSOR] == "22:012299"
    assert "22:012299" not in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_place_orphan_sensors_count_mismatch() -> None:
    """When orphan sensor count != zones-needing-sensor count, don't guess."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {
                "01": {"actuators": ["04:111111"]},  # no sensor
                "02": {"actuators": ["04:222222"]},  # no sensor
            },
        },
        SZ_ORPHANS_HEAT: ["22:012299"],  # only 1 orphan, 2 zones need sensor
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {
                "01": {"actuators": ["04:111111"]},
                "02": {"actuators": ["04:222222"]},
            },
        },
        SZ_ORPHANS_HEAT: ["22:012299"],
    }
    scan_codes: dict[str, list[str]] = {
        "22:012299": ["30C9"],
    }
    result = sync_learned_topology(config, learned, scan_codes=scan_codes)
    # Counts don't match → don't guess, leave as orphan
    assert result is None or "22:012299" in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_place_orphan_sensors_two_match() -> None:
    """Two orphan sensors, two zones needing sensors → both placed."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {
                "01": {"actuators": ["04:111111"]},  # no sensor
                "02": {"actuators": ["04:222222"]},  # no sensor
            },
        },
        SZ_ORPHANS_HEAT: ["22:012299", "34:058721"],
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {
                "01": {"actuators": ["04:111111"]},
                "02": {"actuators": ["04:222222"]},
            },
        },
        SZ_ORPHANS_HEAT: ["22:012299", "34:058721"],
    }
    scan_codes: dict[str, list[str]] = {
        "22:012299": ["30C9"],
        "34:058721": ["30C9", "3120"],
    }
    result = sync_learned_topology(config, learned, scan_codes=scan_codes)
    assert result is not None
    # Both placed as sensors (sorted: 22: → zone 01, 34: → zone 02)
    assert result["01:216136"][SZ_ZONES]["01"][SZ_SENSOR] == "22:012299"
    assert result["01:216136"][SZ_ZONES]["02"][SZ_SENSOR] == "34:058721"
    assert not result.get(SZ_ORPHANS_HEAT)


def test_sync_clears_skipped_for_active_devices() -> None:
    """Devices with active zone/DHW roles should have _skipped cleared."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {
                "01": {"sensor": "01:111111", "actuators": ["04:222222"]},
            },
            SZ_DHW_SYSTEM: {"hotwater_valve": "13:333333"},
        },
        "01:111111": {"_skipped": True},
        "04:222222": {"_skipped": True},
        "13:333333": {"_skipped": True},
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {
                "01": {"sensor": "01:111111", "actuators": ["04:222222"]},
            },
            SZ_DHW_SYSTEM: {"hotwater_valve": "13:333333"},
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # All three devices have active roles — _skipped should be cleared
    assert result["01:111111"].get("_skipped") is None
    assert result["04:222222"].get("_skipped") is None
    assert result["13:333333"].get("_skipped") is None


def test_sync_clears_skipped_for_fan_remotes_and_sensors() -> None:
    """Devices placed in a FAN's remotes/sensors lists have _skipped cleared (issue 1416)."""
    config: dict[str, Any] = {
        "32:231719": {
            "_class": "FAN",
            "_scheme": "orcon",
            "remotes": ["29:151989"],
            "sensors": ["37:111111"],
        },
        "29:151989": {"_skipped": True},
        "37:111111": {"_skipped": True},
    }
    learned: dict[str, Any] = {
        "32:231719": {
            "remotes": ["29:151989"],
            "sensors": ["37:111111"],
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["29:151989"].get("_skipped") is None
    assert result["37:111111"].get("_skipped") is None


def test_sync_preserves_skipped_for_orphan_only_devices() -> None:
    """Devices that are only in orphans with no zone role keep _skipped."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["04:111111"],
        "04:111111": {"_skipped": True},
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["04:111111"],
    }
    result = sync_learned_topology(config, learned)
    # 04:111111 is in orphans_heat — that's an active role, so _skipped
    # should be cleared (it's tracked, not deferred)
    assert result is not None
    assert result["04:111111"].get("_skipped") is None


# ---------------------------------------------------------------------------
# C.2: User schema edits survive sync/merge cycle
# ---------------------------------------------------------------------------


def test_sync_preserves_user_alias_in_zone() -> None:
    """User _alias in a zone is preserved when sync adds actuators."""
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {SZ_SENSOR: "34:092243", "_alias": "Living Room"},
            },
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {"actuators": ["04:056053"]},
            },
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:216136"][SZ_ZONES]["01"]["_alias"] == "Living Room"
    assert "04:056053" in result["01:216136"][SZ_ZONES]["01"]["actuators"]


def test_sync_preserves_user_enabled_false() -> None:
    """User _enabled: false on a zone is preserved across sync."""
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {SZ_SENSOR: "34:092243", "_enabled": False},
            },
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {"actuators": ["04:056053"]},
            },
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:216136"][SZ_ZONES]["01"]["_enabled"] is False


def test_sync_preserves_user_skipped_true() -> None:
    """User _skipped: true on a zone is preserved across sync."""
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {SZ_SENSOR: "34:092243", "_skipped": True},
            },
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {"actuators": ["04:056053"]},
            },
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert result["01:216136"][SZ_ZONES]["01"]["_skipped"] is True


def test_sync_preserves_user_main_tcs() -> None:
    """User-edited main_tcs is not overwritten by sync."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {SZ_ZONES: {"01": {SZ_SENSOR: "34:092243"}}},
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:999999",
        "01:216136": {
            SZ_ZONES: {"01": {"actuators": ["04:056053"]}},
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # Config main_tcs is preserved — sync does not overwrite it
    assert result[SZ_MAIN_TCS] == "01:216136"


def test_sync_preserves_manually_added_device() -> None:
    """Device manually added to a zone (not in learned) is preserved."""
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {SZ_SENSOR: "34:092243", "actuators": ["04:056053"]},
            },
        },
    }
    # Learned schema doesn't mention 04:056053 at all
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {SZ_SENSOR: "34:092243"},
            },
        },
    }
    result = sync_learned_topology(config, learned)
    # 04:056053 should still be in actuators (sync only removes from
    # orphans when device is in a learned zone, not from zones)
    if result is not None:
        assert "04:056053" in result["01:216136"][SZ_ZONES]["01"]["actuators"]
    else:
        # If result is None, config is unchanged — manually added device preserved
        assert "04:056053" in config["01:216136"][SZ_ZONES]["01"]["actuators"]


def test_sync_does_not_re_add_removed_device() -> None:
    """Device removed from config schema is not re-added from learned orphans."""
    config: dict[str, Any] = {
        "01:216136": {SZ_ZONES: {}},
    }
    # Learned has 04:056053 in orphans, but config doesn't
    learned: dict[str, Any] = {
        "01:216136": {SZ_ORPHANS: ["04:056053"]},
    }
    result = sync_learned_topology(config, learned)
    # sync should not add orphans to config — it only removes from
    # config orphans when device is in a zone
    if result is not None:
        assert "04:056053" not in result["01:216136"].get(SZ_ORPHANS, [])


def test_sync_preserves_device_comments_with_zone_sync() -> None:
    """device_comments preserved even when zones are being synced."""
    config: dict[str, Any] = {
        SZ_DEVICE_COMMENTS: [{"device_id": "34:092243", "comment": "Kitchen"}],
        "01:216136": {
            SZ_ZONES: {"01": {SZ_SENSOR: "34:092243"}},
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {"actuators": ["04:056053"]}},
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert SZ_DEVICE_COMMENTS in result
    assert result[SZ_DEVICE_COMMENTS] == [
        {"device_id": "34:092243", "comment": "Kitchen"}
    ]


def test_strip_traits_with_disabled_string() -> None:
    """strip_traits_for_validation handles _disabled as string, not just bool."""
    schema: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {SZ_SENSOR: "34:092243", "_disabled": "yes"}},
        },
    }
    result = strip_traits_for_validation(schema)
    # _disabled key should be stripped regardless of value type
    assert "_disabled" not in result["01:216136"][SZ_ZONES]["01"]
    assert result["01:216136"][SZ_ZONES]["01"][SZ_SENSOR] == "34:092243"


def test_strip_traits_removes_custom_underscore_key() -> None:
    """Custom _ prefixed key (not a known trait) is stripped for validation."""
    schema: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {SZ_SENSOR: "34:092243", "_custom_key": "value"}},
        },
    }
    result = strip_traits_for_validation(schema)
    assert "_custom_key" not in result["01:216136"][SZ_ZONES]["01"]


# ---------------------------------------------------------------------------
# C.3: Corruption / malformed schema graceful degradation
# ---------------------------------------------------------------------------


def test_sync_duplicate_device_in_two_zones() -> None:
    """Duplicate device in two zones — sync keeps learned, removes stale."""
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {SZ_SENSOR: "34:092243"},
                "02": {SZ_SENSOR: "34:092243"},  # duplicate!
            },
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {SZ_SENSOR: "34:092243"},
            },
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # Zone 01 keeps the sensor (learned agrees)
    assert result["01:216136"][SZ_ZONES]["01"][SZ_SENSOR] == "34:092243"
    # Zone 02 sensor cleared (learned doesn't have it there)
    assert result["01:216136"][SZ_ZONES]["02"][SZ_SENSOR] is None


def test_sync_orphan_list_non_string_entries() -> None:
    """Orphan list with non-string entries — no crash, strings preserved."""
    config: dict[str, Any] = {
        SZ_ORPHANS_HEAT: ["04:056053", 123, None, "13:042605"],
        "01:216136": {SZ_ZONES: {}},
    }
    learned: dict[str, Any] = {
        "01:216136": {SZ_ZONES: {"01": {SZ_SENSOR: "04:056053"}}},
    }
    # Should not crash — non-string entries are in the set, but the
    # intersection logic uses set operations which handle mixed types
    result = sync_learned_topology(config, learned)
    assert result is not None
    # 04:056053 should be removed from orphans (it's in a zone now)
    assert "04:056053" not in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_zones_as_list_not_dict() -> None:
    """Schema with zones as a list instead of dict — no crash."""
    config: dict[str, Any] = {
        "01:216136": {
            "zones": [{"sensor": "04:056053"}],  # list, not dict
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {SZ_SENSOR: "34:092243"}},
        },
    }
    # Should not crash — config zones is a list, so setdefault won't
    # crash because sync checks isinstance(learned_zones, dict) first
    sync_learned_topology(config, learned)
    # Either returns a result (enriched) or None — either way, no crash


def test_sync_sensor_as_dict_not_string() -> None:
    """Schema with sensor as a dict instead of string — no crash."""
    config: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {
                "01": {SZ_SENSOR: {"nested": "garbage"}},  # dict, not str
            },
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {
            SZ_ZONES: {"01": {"actuators": ["04:056053"]}},
        },
    }
    # Should not crash — sensor is a dict (truthy), but sync doesn't
    # validate the type, it just checks truthiness
    result = sync_learned_topology(config, learned)
    # No crash is the key assertion
    assert result is not None or result is None  # either is fine


def test_remove_device_remotes_as_string_not_list() -> None:
    """remotes as a string instead of list — no crash."""
    schema: dict[str, Any] = {
        "32:153289": {"remotes": "37:111111"},  # string, not list
    }
    # Should not crash — remove_device_from_schema iterates the list,
    # but if it's a string it iterates characters. The key assertion
    # is that it doesn't raise.
    result = remove_device_from_schema(schema, "37:111111")
    assert "32:153289" in result  # entry preserved


def test_empty_schema_all_functions() -> None:
    """Empty schema {} — all functions return empty/None, no crash."""
    empty: dict[str, Any] = {}
    assert sync_learned_topology(empty, {}) is None
    assert remove_device_from_schema(empty, "04:056053") == {}
    assert strip_traits_for_validation(empty) == {}


def test_none_schema_all_functions() -> None:
    """None schema — treated as empty/None, no crash."""
    assert sync_learned_topology(None, {}) is None  # type: ignore[arg-type]
    assert merge_schemas(None, {}) is None  # type: ignore[arg-type]
    assert merge_schemas({}, None) is None  # type: ignore[arg-type]


def test_merge_schemas_corrupt_cache_non_dict() -> None:
    """merge_schemas with corrupt cache (non-dict) — returns None or config."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {SZ_ZONES: {}},
    }
    # Corrupt cache: a string instead of dict
    corrupt_cache = "not a dict"  # type: ignore[assignment]
    result = merge_schemas(config, corrupt_cache)  # type: ignore[arg-type]
    # Should return None (cache is not a valid schema) or config
    assert result is None or result == config


# ── Tests for zone binding from broadcast traffic (passive scan) ──────


def test_sync_learned_topology_comment_zone_only_infers_ctl() -> None:
    """A TRV comment with zone_index but no bound_to infers CTL from main_tcs.

    This is the passive scan case: TRVs broadcast zone-binding codes
    (30C9, 3150) with dst=--:------, so the scan engine captures zone_index
    but not bound_to.  sync_learned_topology should infer the CTL from
    main_tcs.  TRVs (04:) are placed as actuators, not sensors.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {},
        SZ_DEVICE_COMMENTS: {
            "04:111111": "Likely TRV. zone 02. codes: 30C9, 3150. RSSI 82.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {}},
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert "02" in result["01:123456"][SZ_ZONES]
    assert "04:111111" in result["01:123456"][SZ_ZONES]["02"]["actuators"]


def test_sync_learned_topology_comment_zone_only_infers_single_ctl() -> None:
    """Without main_tcs, a single CTL key is used as fallback."""
    config: dict[str, Any] = {
        "01:123456": {},
        SZ_DEVICE_COMMENTS: {
            "04:111111": "Likely TRV. zone 03. codes: 30C9.",
        },
    }
    learned: dict[str, Any] = {
        "01:123456": {SZ_ZONES: {}},
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert "03" in result["01:123456"][SZ_ZONES]
    assert "04:111111" in result["01:123456"][SZ_ZONES]["03"]["actuators"]


def test_sync_learned_topology_multi_tcs_zone_isolation() -> None:
    """Multi-TCS: TRV comment with zone but no bound_to must not infer CTL.

    Issue 1027: a dual-CTL setup where CTL-A has 4 zones and CTL-B has 7
    zones.  TRVs on CTL-B broadcasting zone codes (30C9) without a
    bound_to in the comment must NOT be placed on CTL-A via main_tcs
    fallback — that creates phantom zones 04/05/06 on CTL-A shadowing
    CTL-B's zones.
    """
    config: dict[str, Any] = {
        "01:161591": {
            SZ_ZONES: {
                "00": {"actuators": ["04:147093"]},
                "01": {"actuators": ["04:144637"]},
                "02": {"actuators": ["04:147099"]},
                "03": {"actuators": ["04:147095"]},
            },
        },
        "01:258891": {
            SZ_ZONES: {
                "00": {"actuators": ["04:012975", "04:012979"]},
                "01": {"actuators": ["04:107753", "04:147097"]},
                "02": {"actuators": ["04:012981"]},
                "03": {"actuators": ["04:078977"]},
                "04": {"actuators": ["04:078971"]},
                "05": {"actuators": ["04:078973"]},
                "06": {"actuators": ["04:012977"]},
            },
        },
        SZ_DEVICE_COMMENTS: {
            # CTL-B TRVs in zones 04/05/06 — no bound_to in comment
            "04:078971": "Likely TRV. zone 04. codes: 30C9, 3150.",
            "04:078973": "Likely TRV. zone 05. codes: 30C9, 3150.",
            "04:012977": "Likely TRV. zone 06. codes: 30C9, 3150.",
        },
    }
    learned: dict[str, Any] = {
        "01:161591": {
            SZ_ZONES: {
                "00": {"actuators": ["04:147093"]},
                "01": {"actuators": ["04:144637"]},
                "02": {"actuators": ["04:147099"]},
                "03": {"actuators": ["04:147095"]},
            },
        },
        "01:258891": {
            SZ_ZONES: {
                "00": {"actuators": ["04:012975", "04:012979"]},
                "01": {"actuators": ["04:107753", "04:147097"]},
                "02": {"actuators": ["04:012981"]},
                "03": {"actuators": ["04:078977"]},
                "04": {"actuators": ["04:078971"]},
                "05": {"actuators": ["04:078973"]},
                "06": {"actuators": ["04:012977"]},
            },
        },
    }
    result = sync_learned_topology(config, learned)
    target = result if result is not None else config
    # CTL-A must still have exactly 4 zones (00-03)
    assert set(target["01:161591"][SZ_ZONES].keys()) == {
        "00",
        "01",
        "02",
        "03",
    }
    # CTL-A must NOT have phantom zones 04, 05, 06
    assert "04" not in target["01:161591"][SZ_ZONES]
    assert "05" not in target["01:161591"][SZ_ZONES]
    assert "06" not in target["01:161591"][SZ_ZONES]


def test_sync_learned_topology_multi_tcs_zone_uses_learned_tcs() -> None:
    """Multi-TCS: comment without bound_to uses learned schema for TCS.

    When a TRV's comment has zone_index but no bound_to, and the learned
    schema places the TRV under a specific CTL, that CTL should be used
    rather than skipping the device entirely.
    """
    config: dict[str, Any] = {
        "01:161591": {SZ_ZONES: {"00": {"actuators": ["04:147093"]}}},
        "01:258891": {SZ_ZONES: {"00": {"actuators": ["04:012975"]}}},
        SZ_DEVICE_COMMENTS: {
            "04:078971": "Likely TRV. zone 04. codes: 30C9, 3150.",
        },
    }
    learned: dict[str, Any] = {
        "01:161591": {SZ_ZONES: {"00": {"actuators": ["04:147093"]}}},
        "01:258891": {
            SZ_ZONES: {
                "00": {"actuators": ["04:012975"]},
                "04": {"actuators": ["04:078971"]},
            },
        },
    }
    result = sync_learned_topology(config, learned)
    target = result if result is not None else config
    # 04:078971 must be in CTL-B's zone 04, not CTL-A
    assert "04:078971" in target["01:258891"][SZ_ZONES]["04"].get(
        "actuators", []
    )
    assert "04" not in target["01:161591"].get(SZ_ZONES, {})


def test_sync_learned_topology_comment_skips_invalid_zone_index() -> None:
    """Zone indices > 0B are rejected by ramses_rf schema (max 12 zones).

    Comments with zone 0C-0F or 10+ should be skipped, not added to the
    schema.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {},
        SZ_DEVICE_COMMENTS: {
            "04:111111": "Likely TRV. zone 02. codes: 30C9.",
            "04:222222": "Likely TRV. zone 0C. codes: 30C9.",
            "04:333333": "Likely TRV. zone 15. codes: 30C9.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {}},
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    zones = result["01:123456"][SZ_ZONES]
    # Zone 02 is valid — should be present
    assert "02" in zones
    assert "04:111111" in zones["02"].get("actuators", [])
    # Zones 0C and 15 are invalid — should NOT be present
    assert "0C" not in zones
    assert "15" not in zones


def test_sync_learned_topology_comment_skips_hgi_device() -> None:
    """18: (HGI) devices are never valid zone sensors — skip them."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {},
        SZ_DEVICE_COMMENTS: {
            "18:111111": "Likely HGI. bound to 01:123456. zone 07.",
            "04:222222": "Likely TRV. zone 03. codes: 30C9.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {}},
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    zones = result["01:123456"][SZ_ZONES]
    # 18: device should NOT be a zone sensor
    for zone in zones.values():
        assert zone.get(SZ_SENSOR) != "18:111111"
    # 04: device should be present as actuator
    assert "03" in zones
    assert "04:222222" in zones["03"].get("actuators", [])


def test_sync_learned_topology_comment_learned_takes_precedence() -> None:
    """Learned schema zones take precedence over comment-derived zones."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {},
        SZ_DEVICE_COMMENTS: {
            "04:111111": "Likely TRV. zone 02. codes: 30C9.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {"02": {SZ_SENSOR: "22:999999"}},
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # Learned sensor (22:999999) wins over comment (04:111111)
    assert result["01:123456"][SZ_ZONES]["02"][SZ_SENSOR] == "22:999999"


def test_sync_learned_topology_cleans_hgi_zones() -> None:
    """HGI (18:) entries must not have heating-specific keys (zones, system, etc.).

    Earlier versions of sync_learned_topology incorrectly parsed HGI comments
    like "bound to 01:123456. zone 07" and created zone entries under the HGI.
    This test ensures those stale keys are cleaned up.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}}},
        "18:072981": {
            "_skipped": True,
            SZ_ZONES: {"07": {SZ_SENSOR: "01:123456"}},
            SZ_SYSTEM: {"appliance_control": "10:222222"},
        },
        "18:191664": {"_skipped": True},
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}}},
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # 18: entries should still exist but have NO heating keys and NO _skipped
    assert "18:072981" in result
    assert SZ_ZONES not in result["18:072981"]
    assert SZ_SYSTEM not in result["18:072981"]
    assert SZ_DHW_SYSTEM not in result["18:072981"]
    # _skipped should be removed (would cause re-discovery every cycle)
    assert result["18:072981"].get("_skipped") is None
    # 18:191664 should also have _skipped removed
    assert result["18:191664"] == {}


def test_sync_learned_topology_comment_moves_device_between_zones() -> None:
    """A device whose comment says zone 00 but config has it in zone 04 must move.

    Previously, step 1g added the device to the comment-specified zone WITHOUT
    removing it from its existing config zone, causing the device to appear in
    both zones.  This caused "can't change parent" errors in ramses_rf because
    the TRV was bound to two zones simultaneously.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "00": {"actuators": ["04:111111", "04:222222"]},
                "04": {"actuators": ["04:333333", "04:444444"]},
            },
        },
        SZ_DEVICE_COMMENTS: {
            # Comments say 04:333333 is in zone 00 (moved from zone 04)
            "04:333333": "Likely TRV. zone 00. codes: 30C9.",
            # Comments say 04:111111 is in zone 04 (moved from zone 00)
            "04:111111": "Likely TRV. zone 04. codes: 30C9.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {}},
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    zones = result["01:123456"][SZ_ZONES]
    # 04:333333 should be in zone 00 (from comment), NOT in zone 04
    assert "04:333333" in zones["00"].get("actuators", [])
    assert "04:333333" not in zones["04"].get("actuators", [])
    # 04:111111 should be in zone 04 (from comment), NOT in zone 00
    assert "04:111111" in zones["04"].get("actuators", [])
    assert "04:111111" not in zones["00"].get("actuators", [])
    # Devices that didn't move should stay in their original zones
    assert "04:222222" in zones["00"].get("actuators", [])
    assert "04:444444" in zones["04"].get("actuators", [])


def test_sync_learned_topology_preserves_learned_trv_sensor() -> None:
    """A learned representative TRV remains both sensor and actuator."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {},
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "02": {
                    SZ_SENSOR: "04:111111",
                    "actuators": ["04:111111", "04:222222"],
                },
            },
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    zone = result["01:123456"][SZ_ZONES]["02"]
    assert zone[SZ_SENSOR] == "04:111111"
    assert "04:111111" in zone["actuators"]
    assert "04:222222" in zone["actuators"]
    result = sync_learned_topology(result, learned) or result
    assert result["01:123456"][SZ_ZONES]["02"][SZ_SENSOR] == "04:111111"


def test_sync_learned_topology_skips_ctl_comment_zone() -> None:
    """CTL (01:) comment with 'zone NN' must not create a phantom zone.

    The CTL's own comment may contain "zone 09" (its binding zone), but the
    CTL is the controller, not a zone member.  Creating a zone from this
    would add an empty phantom zone with no sensor or actuators.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {},
        SZ_DEVICE_COMMENTS: {
            "01:123456": "Likely CTL. bound to 18:001234. zone 09. codes: 0004.",
            "04:111111": "Likely TRV. zone 02. codes: 30C9.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {}},
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    zones = result["01:123456"][SZ_ZONES]
    # Zone 02 should exist (from the TRV comment)
    assert "02" in zones
    assert "04:111111" in zones["02"].get("actuators", [])
    # Zone 09 should NOT exist (from the CTL comment)
    assert "09" not in zones


def test_sync_learned_topology_removes_phantom_zone_from_learned() -> None:
    """Empty phantom zones from learned schema are removed if not in original config.

    ramses_rf may include an empty zone (class only, no sensor/actuators) in
    its learned schema — this happens when a corrupted cached schema was loaded.
    sync_learned_topology should remove such zones if they were NOT in the
    original config schema (user-created zones are preserved even if empty).
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            # Zone 02 is in original config — should be preserved even if empty
            SZ_ZONES: {"02": {}},
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                # Zone 02 is empty in learned too — but it's in original config
                "02": {SZ_CLASS: "radiator_valve"},
                # Zone 09 is a phantom — not in original config, empty in learned
                "09": {SZ_CLASS: "radiator_valve"},
                # Zone 03 has devices — should be kept
                "03": {SZ_CLASS: "radiator_valve", "actuators": ["04:111111"]},
            },
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    zones = result["01:123456"][SZ_ZONES]
    # Zone 02 was in original config — preserved even though empty
    assert "02" in zones
    # Zone 09 was NOT in original config and is empty — removed
    assert "09" not in zones
    # Zone 03 has devices — kept
    assert "03" in zones
    assert "04:111111" in zones["03"].get("actuators", [])


def test_sync_learned_topology_skips_hgi_bound_comment() -> None:
    """A CTL comment saying 'bound to 18:072981' must not create zones under the HGI.

    The HGI is the gateway, not a TCS.  Comments like "bound to 18:072981"
    on a CTL mean the CTL is paired with that gateway, not that the HGI
    is a temperature control system with zones.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {},
        "18:072981": {"_skipped": True},
        SZ_DEVICE_COMMENTS: {
            "01:123456": "Likely CTL. bound to 18:072981. zone 00. codes: 1260.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {}},
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    # Result is None (no changes) or a schema where 18: has no zones
    if result is not None:
        assert SZ_ZONES not in result.get("18:072981", {})
        hgi_entry = result.get("18:072981", {})
        if SZ_ZONES in hgi_entry:
            for zone in hgi_entry[SZ_ZONES].values():
                assert zone.get(SZ_SENSOR) != "01:123456"


def test_sync_learned_topology_removes_hgi_from_orphans() -> None:
    """HGI (18:) devices must not appear in orphans_heat or orphans_hvac."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}}},
        "18:072981": {"_skipped": True},
        SZ_ORPHANS_HEAT: ["07:050121", "18:072981", "10:064873"],
        SZ_ORPHANS_HVAC: ["32:111111", "18:072981"],
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}}},
        SZ_ORPHANS_HEAT: ["07:050121", "10:064873"],
        SZ_ORPHANS_HVAC: ["32:111111"],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    heat_orphans = result.get(SZ_ORPHANS_HEAT, [])
    hvac_orphans = result.get(SZ_ORPHANS_HVAC, [])
    assert "18:072981" not in heat_orphans
    assert "18:072981" not in hvac_orphans
    # Non-HGI orphans should be preserved
    assert "07:050121" in heat_orphans
    assert "10:064873" in heat_orphans


def test_sync_learned_topology_places_dhw_sensor_from_comment() -> None:
    """A 07: (DHW) device in comments should be placed as stored_hotwater.sensor.

    The scan engine classifies 07: devices as DHW and includes concrete
    bound_to info in the comment. sync_learned_topology should place
    the device as stored_hotwater.sensor under that specific TCS.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {SZ_ZONES: {"00": {"actuators": ["04:111111"]}}},
        SZ_ORPHANS_HEAT: ["07:050121"],
        SZ_DEVICE_COMMENTS: {
            "07:050121": (
                "Likely DHW. zone 00. bound to 01:216136. "
                "codes: 10A0, 1260. RSSI 82."
            ),
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {"00": {"actuators": ["04:111111"]}},
            SZ_DHW_SYSTEM: {},
        },
        SZ_ORPHANS_HEAT: ["07:050121"],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # 07:050121 should be stored_hotwater.sensor
    assert result["01:216136"][SZ_DHW_SYSTEM][SZ_SENSOR] == "07:050121"
    # 07:050121 should NOT be in orphans_heat
    assert "07:050121" not in result.get(SZ_ORPHANS_HEAT, [])
    # 07:050121 should NOT be in any heating zone
    for zone in result["01:216136"][SZ_ZONES].values():
        assert zone.get(SZ_SENSOR) != "07:050121"
        assert "07:050121" not in zone.get("actuators", [])


def test_sync_learned_topology_multi_tcs_dhw_isolation() -> None:
    """Multi-TCS setup must never create phantom DHW on heating-only system.

    Issue 971: 01:161591 has DHW, 01:258891 does not. An unbound 07:045491
    in device_comments must not be attached to 01:258891 via main_tcs fallback.
    """
    config: dict[str, Any] = {
        "01:161591": {
            SZ_DHW_SYSTEM: {
                "hotwater_valve": "13:101694",
                SZ_SENSOR: "07:045491",
            },
            SZ_ZONES: {"00": {"actuators": ["04:147093"]}},
        },
        "01:258891": {
            SZ_ZONES: {"00": {"actuators": ["04:012975"]}},
        },
        SZ_DEVICE_COMMENTS: {
            "07:045491": "Likely DHW. zone 00. codes: 10A0, 1260. RSSI 82.",
        },
    }
    learned: dict[str, Any] = {
        "01:161591": {
            SZ_DHW_SYSTEM: {
                "hotwater_valve": "13:101694",
                SZ_SENSOR: "07:045491",
            },
            SZ_ZONES: {"00": {"actuators": ["04:147093"]}},
        },
        "01:258891": {
            SZ_ZONES: {"00": {"actuators": ["04:012975"]}},
        },
    }
    result = sync_learned_topology(config, learned)
    # If no changes were needed, result is None or identical
    target = result if result is not None else config
    # 01:161591 has DHW
    assert target["01:161591"][SZ_DHW_SYSTEM][SZ_SENSOR] == "07:045491"
    # 01:258891 must NOT have stored_hotwater
    assert SZ_DHW_SYSTEM not in target["01:258891"]


def test_sync_learned_topology_foreign_dhw_sensor_stays_in_orphans() -> None:
    """An unassociated DHW sensor (e.g. from neighbour) stays in orphans_heat."""
    config: dict[str, Any] = {
        "01:216136": {SZ_ZONES: {"00": {"actuators": ["04:111111"]}}},
        SZ_ORPHANS_HEAT: ["07:999999"],
        SZ_DEVICE_COMMENTS: {
            "07:999999": "Likely DHW. zone 00. codes: 1260. RSSI 50.",
        },
    }
    learned: dict[str, Any] = {
        "01:216136": {SZ_ZONES: {"00": {"actuators": ["04:111111"]}}},
        SZ_ORPHANS_HEAT: ["07:999999"],
    }
    result = sync_learned_topology(config, learned)
    target = result if result is not None else config
    # 07:999999 must stay in orphans_heat
    assert "07:999999" in target.get(SZ_ORPHANS_HEAT, [])
    # 01:216136 must not have stored_hotwater created
    assert SZ_DHW_SYSTEM not in target["01:216136"]


def test_sync_learned_topology_dhw_cross_tcs_migration() -> None:
    """When a DHW sensor moves to a new TCS, old TCS slot is cleared."""
    config: dict[str, Any] = {
        "01:111111": {
            SZ_DHW_SYSTEM: {
                SZ_SENSOR: "07:045491",
            },
            SZ_ZONES: {"00": {"actuators": ["04:111111"]}},
        },
        "01:222222": {
            SZ_ZONES: {"00": {"actuators": ["04:222222"]}},
        },
    }
    learned: dict[str, Any] = {
        "01:111111": {
            SZ_ZONES: {"00": {"actuators": ["04:111111"]}},
        },
        "01:222222": {
            SZ_DHW_SYSTEM: {
                SZ_SENSOR: "07:045491",
            },
            SZ_ZONES: {"00": {"actuators": ["04:222222"]}},
        },
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # 01:111111 sensor cleared
    assert result["01:111111"][SZ_DHW_SYSTEM][SZ_SENSOR] is None
    # 01:222222 received sensor
    assert result["01:222222"][SZ_DHW_SYSTEM][SZ_SENSOR] == "07:045491"


def test_sync_learned_topology_trv_never_zone_sensor() -> None:
    """TRVs (04:) must never be placed as zone sensors from comments."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {"02": {}}},
        SZ_DEVICE_COMMENTS: {
            "04:111111": "Likely TRV. zone 02. codes: 30C9, 3150. RSSI 82.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {"02": {}}},
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    zone = result["01:123456"][SZ_ZONES]["02"]
    # TRV should be in actuators, NOT as sensor
    assert "04:111111" in zone.get("actuators", [])
    assert zone.get(SZ_SENSOR) != "04:111111"


def test_sync_learned_topology_creates_hgi_schema_entry() -> None:
    """HGI (18:) devices in device_comments should get a schema entry.

    The scan engine tracks HGIs and refresh_device_comments creates comments
    for them.  sync_learned_topology should create a minimal empty entry
    so HGIs are tracked in the schema (enabling eventual removal of the
    known_list).  The entry must NOT have _skipped, otherwise
    derive_known_list_from_schema would exclude it from the known_list
    and the scan engine would re-discover the HGI every cycle.
    strip_schema_extensions drops these before passing to ramses_rf.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}}},
        SZ_DEVICE_COMMENTS: {
            "01:123456": "Likely CTL. codes: 0016.",
            "18:130236": "Likely HGI. codes: 2210, 22E0. RSSI 0.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}}},
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # 18:130236 should now have a schema entry with _class: "HGI" (NOT _skipped)
    assert "18:130236" in result
    assert result["18:130236"] == {"_class": "HGI"}
    # Should not have _skipped (would cause re-discovery every cycle)
    assert result["18:130236"].get("_skipped") is None
    # Should not have any heating keys
    assert SZ_ZONES not in result["18:130236"]
    assert SZ_SYSTEM not in result["18:130236"]


def test_sync_learned_topology_hgi_with_active_and_owner() -> None:
    """Active HGI should be added as discovery candidate (no _owner).

    All HGIs (including the primary) go through "Review Discovered
    Devices" as discovery candidates.  The user sets _owner and
    _preferred_type via the review flow.  The HGI is still in the
    known_list (devices without _owner are not foreign), so commands
    work.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        SZ_OWNER: "house",
        "01:123456": {SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}}},
        SZ_DEVICE_COMMENTS: {
            "18:130236": "Likely HGI. codes: 2210, 22E0. RSSI 0.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {"02": {SZ_SENSOR: "04:111111"}}},
    }
    result = sync_learned_topology(config, learned, active_hgi_id="18:130236")
    assert result is not None
    # HGI is added as a discovery candidate (no _owner — pending review).
    assert result["18:130236"] == {"_class": "HGI"}


def test_sync_learned_topology_updates_comment_zone_from_learned() -> None:
    """Comments should reflect zone info from the learned schema, not the
    scan engine's broadcast-derived zone_index.

    The scan engine captures zone_index from 30C9 broadcast packets, which
    often default to zone 00.  The learned schema (from ramses_rf's active
    discovery via 0004/0005 config packets) has the authoritative zone
    assignments.  sync_learned_topology should update comments to match.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "04": {SZ_SENSOR: "04:056677", "actuators": ["04:056677"]},
            }
        },
        SZ_DEVICE_COMMENTS: {
            "04:056677": "Likely TRV. zone 00. codes: 30C9. RSSI 82.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "04": {SZ_SENSOR: "04:056677", "actuators": ["04:056677"]},
            }
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # Comment should be updated from "zone 00" to "zone 04"
    comment = result[SZ_DEVICE_COMMENTS]["04:056677"]
    assert "zone 04" in comment
    assert "zone 00" not in comment


def test_sync_learned_topology_adds_zone_to_comment_without_zone() -> None:
    """If a comment has no zone info but the learned schema places the device
    in a zone, the zone info should be added to the comment."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "04": {SZ_SENSOR: "04:056677", "actuators": ["04:056677"]},
            }
        },
        SZ_DEVICE_COMMENTS: {
            "04:056677": "Likely TRV. codes: 30C9. RSSI 82.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "04": {SZ_SENSOR: "04:056677", "actuators": ["04:056677"]},
            }
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    comment = result[SZ_DEVICE_COMMENTS]["04:056677"]
    assert "zone 04" in comment


def test_sync_learned_topology_adds_hvac_remote_from_comment() -> None:
    """A 37: REM with 'belongs to 32:...' in its comment should be added as a
    remote to the FAN's schema entry and removed from orphans_hvac.

    Note: 'belongs to' is the traffic-inferred HVAC parent (FAN sending
    directed I/RP to the device).  This is distinct from 'bound to'
    (heat-domain TCS binding) and from '_bound' (hardware handshake).
    """
    config: dict[str, Any] = {
        "32:153289": {SZ_REMOTES: ["37:169161"]},
        SZ_ORPHANS_HVAC: ["37:168270", "37:126776"],
        SZ_DEVICE_COMMENTS: {
            "37:169161": "Likely REM. belongs to 32:153289. codes: 1470.",
            "37:168270": "Likely REM. belongs to 32:153289. codes: 22F1.",
            "37:126776": "Likely CO2. codes: 1298.",
        },
    }
    learned: dict[str, Any] = {
        "32:153289": {SZ_REMOTES: ["37:169161"]},
        SZ_ORPHANS_HVAC: ["37:126776"],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # 37:168270 should be added to the FAN's remotes
    remotes = result["32:153289"][SZ_REMOTES]
    assert "37:168270" in remotes
    assert "37:169161" in remotes  # already there
    # 37:168270 should be removed from orphans_hvac
    orphans = result.get(SZ_ORPHANS_HVAC, [])
    assert "37:168270" not in orphans
    # 37:126776 (no belongs_to) should stay in orphans
    assert "37:126776" in orphans


def test_sync_learned_topology_adds_hvac_co2_sensor_from_comment() -> None:
    """A 37: CO2 with 'belongs to 32:...' should go to sensors[], not remotes[]."""
    config: dict[str, Any] = {
        "32:153289": {},
        SZ_ORPHANS_HVAC: ["37:126776"],
        SZ_DEVICE_COMMENTS: {
            "37:126776": "Likely CO2. belongs to 32:153289. codes: 1298.",
        },
    }
    learned: dict[str, Any] = {
        "32:153289": {},
        SZ_ORPHANS_HVAC: ["37:126776"],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    fan = result["32:153289"]
    # CO2 should be in sensors[], not remotes[]
    assert "37:126776" in fan.get(SZ_SENSORS, [])
    assert "37:126776" not in fan.get(SZ_REMOTES, [])
    # Should be removed from orphans_hvac
    assert "37:126776" not in result.get(SZ_ORPHANS_HVAC, [])


def test_sync_learned_topology_backfills_root_entry_for_list_device() -> None:
    """Devices in remotes[]/orphans[] without a root entry get one backfilled.

    Before the generate_schema_entry fix, list-based devices (REM/CO2 in
    remotes[], TRV in zones[], etc.) were accepted without a root entry —
    so _owner and other traits could never be set on them.  This backfill
    in sync_learned_topology creates root entries for pre-existing schemas.
    """
    config: dict[str, Any] = {
        "32:153289": {SZ_REMOTES: ["37:168270"]},
        SZ_ORPHANS_HVAC: ["37:126776"],
        SZ_OWNER: "me",
    }
    learned: dict[str, Any] = {
        "32:153289": {SZ_REMOTES: ["37:168270"]},
        SZ_ORPHANS_HVAC: ["37:126776"],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # Both devices should now have root entries
    assert "37:168270" in result
    assert isinstance(result["37:168270"], dict)
    assert "37:126776" in result
    assert isinstance(result["37:126776"], dict)
    # Root _owner should be inherited
    assert result["37:168270"].get("_owner") == "me"
    assert result["37:126776"].get("_owner") == "me"


def test_sync_learned_topology_no_backfill_when_root_exists() -> None:
    """No backfill when root entry already exists — no changes."""
    config: dict[str, Any] = {
        "32:153289": {"_owner": "me", SZ_REMOTES: ["37:168270"]},
        "37:168270": {"_owner": "me", "_class": "REM"},
        SZ_OWNER: "me",
    }
    learned: dict[str, Any] = {
        "32:153289": {SZ_REMOTES: ["37:168270"]},
    }
    result = sync_learned_topology(config, learned)
    # No changes — root entry already exists with traits
    assert result is None


def test_sync_learned_topology_backfills_owner_for_existing_entry() -> None:
    """Backfill _owner on existing entry that's missing it (issue 1119).

    HGIs discovered via MQTT may have _class but no _owner.
    sync_learned_topology should inherit the root _owner.
    """
    config: dict[str, Any] = {
        "01:123456": {"_class": "CTL"},  # no _owner, in orphans
        SZ_ORPHANS_HEAT: ["01:123456"],
        SZ_OWNER: "me",
    }
    learned: dict[str, Any] = {
        "01:123456": {"_class": "CTL"},
    }
    result = sync_learned_topology(config, learned)
    # Should return a new schema with _owner backfilled
    assert result is not None
    assert result["01:123456"][SZ_TR_OWNER] == "me"


def test_sync_learned_topology_no_backfill_owner_for_hgi_discovery_candidate() -> (
    None
):
    """18: HGI discovery candidates must NOT get _owner backfilled (issue 1119).

    An HGI discovered via the MQTT wildcard topic is inserted into the
    schema with _class: HGI but no _owner (a discovery candidate).
    sync_learned_topology must NOT backfill _owner onto it — that would
    silently promote it to an accepted pool member without explicit user
    action.  The user must accept it via the config flow.
    """
    config: dict[str, Any] = {
        "18:999999": {"_class": "HGI"},  # discovery candidate, no _owner
        "01:123456": {"_class": "CTL"},  # regular device, no _owner
        SZ_ORPHANS_HEAT: ["01:123456"],
        SZ_OWNER: "me",
    }
    learned: dict[str, Any] = {
        "01:123456": {"_class": "CTL"},
    }
    result = sync_learned_topology(config, learned)
    # 01: device should get _owner backfilled
    assert result is not None
    assert result["01:123456"][SZ_TR_OWNER] == "me"
    # 18: HGI discovery candidate should NOT get _owner backfilled
    assert SZ_TR_OWNER not in result.get("18:999999", {})


def test_sync_learned_topology_no_backfill_owner_for_skipped_device() -> None:
    """Explicitly skipped devices stay ownerless in topology sync (issue 1474).

    ``_skipped`` records a deferred review decision — a deliberate user
    state.  Stamping the root owner would silently accept the device and
    drop it from the review queue, exactly like the existing guard for
    explicitly removed devices.
    """
    config: dict[str, Any] = {
        "04:111111": {"_skipped": True},  # deferred, no _owner
        "01:123456": {"_class": "CTL"},  # ordinary legacy entry, no _owner
        SZ_ORPHANS_HEAT: ["01:123456"],
        SZ_OWNER: "me",
    }
    learned: dict[str, Any] = {
        "01:123456": {"_class": "CTL"},
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # Ordinary legacy entries still inherit the root owner
    assert result["01:123456"][SZ_TR_OWNER] == "me"
    # The skipped device stays ownerless and keeps its marker
    assert SZ_TR_OWNER not in result.get("04:111111", {})
    assert result["04:111111"].get("_skipped") is True


def test_sync_learned_topology_no_backfill_owner_for_skipped_active_device() -> (
    None
):
    """Skipped guard also applies in the active-device loop (issue 1474).

    A skipped device that is RF-active must not inherit the root owner
    via the existing-entry branch either.
    """
    config: dict[str, Any] = {
        "04:111111": {"_skipped": True},  # deferred, no _owner
        SZ_OWNER: "me",
    }
    learned: dict[str, Any] = {
        "04:111111": {"_class": "TRV"},  # active in the learned topology
    }
    result = sync_learned_topology(config, learned)
    if result is not None:
        assert SZ_TR_OWNER not in result.get("04:111111", {})


def test_sync_learned_topology_no_backfill_owner_when_no_root_owner() -> None:
    """No _owner backfill when schema has no root _owner."""
    config: dict[str, Any] = {
        "01:123456": {"_class": "CTL"},  # no _owner
        SZ_ORPHANS_HEAT: ["01:123456"],
        # no SZ_OWNER at root
    }
    learned: dict[str, Any] = {
        "01:123456": {"_class": "CTL"},
    }
    result = sync_learned_topology(config, learned)
    # Should not backfill _owner (no root owner to inherit)
    if result is not None:
        assert SZ_TR_OWNER not in result.get("01:123456", {})


def test_strip_traits_no_duplicate_for_remotes_device() -> None:
    """A device in remotes[] with a backfilled root entry must not also
    appear in orphans_hvac after strip_traits_for_validation.

    The backfill in sync_learned_topology creates root entries for devices
    that exist only in lists.  strip_traits_for_validation must NOT move
    those root entries to orphans_hvac — that would create a duplicate
    with the remotes[] placement.
    """
    schema: dict[str, Any] = {
        "32:153289": {SZ_REMOTES: ["37:168270"]},
        "37:168270": {},  # backfilled root entry (empty, no traits)
    }
    result = strip_traits_for_validation(schema)
    # Device should be in remotes, NOT in orphans_hvac
    assert "37:168270" in result["32:153289"][SZ_REMOTES]
    assert SZ_ORPHANS_HVAC not in result or "37:168270" not in result.get(
        SZ_ORPHANS_HVAC, []
    )
    # Root entry should be dropped (it was empty, device is in remotes)
    assert "37:168270" not in result


def test_strip_traits_no_duplicate_for_orphans_device() -> None:
    """A device in orphans_hvac with a backfilled root entry must not
    appear twice in orphans_hvac after strip_traits_for_validation."""
    schema: dict[str, Any] = {
        SZ_ORPHANS_HVAC: ["37:126776"],
        "37:126776": {},  # backfilled root entry (empty, no traits)
    }
    result = strip_traits_for_validation(schema)
    # Should appear exactly once in orphans_hvac
    assert result.get(SZ_ORPHANS_HVAC, []).count("37:126776") == 1
    # Root entry should be dropped (moved to orphans, set dedup handles it)
    assert "37:126776" not in result or not isinstance(
        result["37:126776"], dict
    )


def test_strip_traits_keeps_root_entry_with_traits_for_remotes_device() -> (
    None
):
    """A device in remotes[] with a root entry that HAS traits (e.g. _class)
    should have the root entry dropped but traits extracted elsewhere.

    The root entry's _ traits are processed by derive_known_list_from_schema
    before strip_traits_for_validation runs.  After stripping, the empty root
    entry is dropped (not moved to orphans) because the device is in remotes[].
    """
    schema: dict[str, Any] = {
        "32:153289": {SZ_REMOTES: ["37:168270"]},
        "37:168270": {"_owner": "me", "_class": "REM"},
    }
    result = strip_traits_for_validation(schema)
    # Device should be in remotes only, not orphans
    assert "37:168270" in result["32:153289"][SZ_REMOTES]
    assert SZ_ORPHANS_HVAC not in result or "37:168270" not in result.get(
        SZ_ORPHANS_HVAC, []
    )
    # Root entry dropped after trait stripping (no remotes/sensors left)
    assert "37:168270" not in result


def test_sync_learned_topology_sanitizes_sensor_in_actuators() -> None:
    """A sensor-type device (01:, 22:, 34:) in actuators should be moved to
    sensor if the zone has no sensor.

    ramses_rf's active discovery sometimes places THM/RND devices in the
    actuators list.  This causes RULES EXCEPTIONS in ramses_rf's
    legacy_trace because THM is not a valid actuator class.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "00": {
                    SZ_SENSOR: None,
                    "actuators": ["04:034720", "34:058721"],
                }
            }
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "00": {
                    SZ_SENSOR: None,
                    "actuators": ["04:034720", "34:058721"],
                    SZ_CLASS: "radiator_valve",
                }
            }
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    zone = result["01:216136"][SZ_ZONES]["00"]
    # 34:058721 should be moved from actuators to sensor
    assert zone[SZ_SENSOR] == "34:058721"
    assert "34:058721" not in zone.get("actuators", [])
    # 04:034720 should stay in actuators
    assert "04:034720" in zone["actuators"]


def test_sync_learned_topology_removes_thm_from_actuators_when_zone_has_sensor() -> (
    None
):
    """Sensor-type devices in actuators are removed when zone already has a sensor.

    ramses_rf's 000C binding packets can place THM/RND devices (22:, 34:) in
    a zone's actuators list.  When the zone already has a sensor, these
    devices cannot be actuators (ramses_rf rejects THM as actuator: "must
    be ('BdrSwitch', 'TrvActuator', 'UfhCircuit')"), and leaving them causes
    SUPPRESSED warnings on every reload (issue 1182).
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:068717",
        "01:068717": {
            SZ_ZONES: {
                "00": {
                    SZ_SENSOR: "22:072483",
                    "actuators": ["04:034720", "22:072769", "22:072770"],
                }
            }
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:068717",
        "01:068717": {
            SZ_ZONES: {
                "00": {
                    SZ_SENSOR: "22:072483",
                    "actuators": ["04:034720", "22:072769", "22:072770"],
                    SZ_CLASS: "radiator_valve",
                }
            }
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    zone = result["01:068717"][SZ_ZONES]["00"]
    # Sensor stays
    assert zone[SZ_SENSOR] == "22:072483"
    # THMs removed from actuators
    assert "22:072769" not in zone.get("actuators", [])
    assert "22:072770" not in zone.get("actuators", [])
    # TRV stays in actuators
    assert "04:034720" in zone["actuators"]


def test_sync_learned_topology_comment_zone_sensor_occupied() -> None:
    """A sensor-type device is never placed as an actuator (issue 1182).

    Standalone UFH thermostats (22:) self-address their setpoint packets,
    so the scan engine can stamp a bogus "zone 00" in device_comments.
    Step 1g then appended the THM to zone 00's actuators — which ramses_rf
    rejects — and evicted it from the UFH zone where it was the sensor,
    undoing a manual schema repair on every reload.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "00": {
                    SZ_SENSOR: "22:072483",
                    "actuators": ["04:088729"],
                },
                "03": {
                    SZ_SENSOR: "22:072769",
                    SZ_CLASS: "underfloor_heating",
                },
            },
        },
        SZ_DEVICE_COMMENTS: {
            "22:072483": "Likely THM. zone 00. codes: 0008, 2309.",
            "22:072769": "Likely THM. zone 00. codes: 0008, 2309.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {}},
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned) or config
    zones = result["01:123456"][SZ_ZONES]
    # Zone 00 is unchanged — the second THM is not added as an actuator
    assert zones["00"][SZ_SENSOR] == "22:072483"
    assert zones["00"].get("actuators") == ["04:088729"]
    # ... and the THM is not evicted from the UFH zone it senses
    assert zones["03"][SZ_SENSOR] == "22:072769"


def test_sync_learned_topology_comment_zone_sensor_free_slot() -> None:
    """A sensor-type device still fills an empty sensor slot (issue 1182)."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "00": {SZ_SENSOR: "22:072483"},
                "03": {SZ_CLASS: "underfloor_heating"},
            },
        },
        SZ_DEVICE_COMMENTS: {
            "22:072770": "Likely THM. zone 03. codes: 0008, 2309.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {}},
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned) or config
    zones = result["01:123456"][SZ_ZONES]
    assert zones["03"][SZ_SENSOR] == "22:072770"
    assert "actuators" not in zones["03"]


def test_sync_learned_topology_trv_sensor_rnd_actuator_swapped() -> None:
    """TRV as sensor + RND in actuators → TRV moved to actuators, RND to sensor.

    ramses_rf's active discovery sometimes places a TRV (04:) as the zone
    sensor and a RND (34:) in the actuators list.  The TRV is never a zone
    sensor — it must be moved to actuators so the RND can be promoted to
    sensor (issue 813).
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "03": {
                    SZ_SENSOR: "04:056679",
                    "actuators": ["04:219929", "34:058721"],
                }
            }
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "03": {
                    SZ_SENSOR: "04:056679",
                    "actuators": ["04:219929", "34:058721"],
                    SZ_CLASS: "radiator_valve",
                }
            }
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    zone = result["01:216136"][SZ_ZONES]["03"]
    # RND should be the sensor
    assert zone[SZ_SENSOR] == "34:058721"
    assert "34:058721" not in zone.get("actuators", [])
    # TRVs should all be in actuators
    assert sorted(zone["actuators"]) == ["04:056679", "04:219929"]


def test_sync_learned_topology_single_trv_keeps_both_roles() -> None:
    """A single representative TRV remains both sensor and actuator."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "06": {
                    SZ_SENSOR: "04:056675",
                }
            }
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "06": {
                    SZ_SENSOR: "04:056675",
                    SZ_CLASS: "radiator_valve",
                }
            }
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    zone = result["01:216136"][SZ_ZONES]["06"]
    assert zone[SZ_SENSOR] == "04:056675"
    assert "04:056675" in zone["actuators"]


def test_sync_learned_topology_preserves_user_trv_sensor_in_actuators() -> (
    None
):
    """A TRV the user set as zone sensor must not be nulled when it
    is also in the actuators list (ramses-rf/ramses_cc#887).

    TRVs with built-in temperature sensors are valid zone sensors.
    The issue-813 TRV-demotion heuristic must not override user
    intent when the sensor is also listed as an actuator.
    """
    # Arrange — user explicitly set 04: TRV as sensor AND actuator
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:161591",
        "01:161591": {
            SZ_ZONES: {
                "00": {
                    SZ_SENSOR: "04:147093",
                    "actuators": ["04:147093", "04:107745"],
                    SZ_CLASS: "radiator_valve",
                },
                "01": {
                    SZ_SENSOR: "04:144637",
                    "actuators": ["04:144637"],
                    SZ_CLASS: "radiator_valve",
                },
            },
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:161591",
        "01:161591": {
            SZ_ZONES: {
                "00": {
                    SZ_SENSOR: "04:147093",
                    "actuators": ["04:147093", "04:107745"],
                    SZ_CLASS: "radiator_valve",
                },
                "01": {
                    SZ_SENSOR: "04:144637",
                    "actuators": ["04:144637"],
                    SZ_CLASS: "radiator_valve",
                },
            },
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    # Act
    result = sync_learned_topology(config, learned)
    # Assert — sensors must be preserved, not nulled
    zones = (
        result["01:161591"][SZ_ZONES]
        if result is not None
        else config["01:161591"][SZ_ZONES]
    )
    assert zones["00"][SZ_SENSOR] == "04:147093"
    assert sorted(zones["00"]["actuators"]) == ["04:107745", "04:147093"]
    assert zones["01"][SZ_SENSOR] == "04:144637"
    assert zones["01"]["actuators"] == ["04:144637"]


# ── Tests for order_schema ───────────────────────────────────────────


def test_order_schema_basic_ordering() -> None:
    """Schema keys are ordered: root traits, main_tcs, comments, orphans, heat, hvac."""
    schema: dict[str, Any] = {
        SZ_ORPHANS_HVAC: ["37:111111"],
        "37:111111": {},
        "04:222222": {},
        SZ_DEVICE_COMMENTS: {"04:222222": "TRV"},
        SZ_MAIN_TCS: "01:123456",
        "_owner": "me",
        "01:123456": {},
        SZ_ORPHANS_HEAT: ["04:333333"],
        "32:444444": {SZ_REMOTES: []},
    }
    result = order_schema(schema)
    keys = list(result.keys())
    # _owner first
    assert keys[0] == "_owner"
    # main_tcs second
    assert keys[1] == SZ_MAIN_TCS
    # device_comments third
    assert keys[2] == SZ_DEVICE_COMMENTS
    # orphans right after comments (needs work at top)
    assert keys[3] == SZ_ORPHANS_HEAT
    assert keys[4] == SZ_ORPHANS_HVAC
    # heat devices (01:, 04:) sorted by owner then ID
    assert keys[5] == "01:123456"
    assert keys[6] == "04:222222"
    # hvac devices (32:, 37:) sorted by owner then ID
    assert keys[7] == "32:444444"
    assert keys[8] == "37:111111"


def test_order_schema_preserves_all_keys() -> None:
    """No keys are lost during ordering."""
    schema: dict[str, Any] = {
        "_owner": "me",
        "37:111111": {},
        "04:222222": {},
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {},
        SZ_ORPHANS_HVAC: ["37:111111"],
    }
    result = order_schema(schema)
    assert set(result.keys()) == set(schema.keys())


def test_order_schema_empty_schema() -> None:
    """Empty schema returns empty dict."""
    assert order_schema({}) == {}


def test_order_schema_non_dict_returns_as_is() -> None:
    """Non-dict input is returned unchanged."""
    assert order_schema("not a dict") == "not a dict"  # type: ignore[arg-type]


def test_order_schema_heat_devices_sorted_by_owner_then_id() -> None:
    """Heat devices are sorted by _owner first, then device ID."""
    schema: dict[str, Any] = {
        "07:111111": {"_owner": "me"},
        "01:222222": {"_owner": "not-me"},
        "04:333333": {"_owner": "me"},
        "10:444444": {},  # no _owner → sorts first (empty string)
    }
    result = order_schema(schema)
    keys = list(result.keys())
    # No-owner first, then "me" group, then "not-me" group
    assert keys == ["10:444444", "04:333333", "07:111111", "01:222222"]


def test_order_schema_hvac_devices_sorted_by_owner_then_id() -> None:
    """HVAC devices are sorted by _owner first, then device ID."""
    schema: dict[str, Any] = {
        "37:111111": {"_owner": "me"},
        "32:222222": {"_owner": "not-me"},
        "29:333333": {"_owner": "me"},
        "18:444444": {},  # no _owner → sorts first
    }
    result = order_schema(schema)
    keys = list(result.keys())
    # No-owner first, then "me" group, then "not-me" group
    assert keys == ["18:444444", "29:333333", "37:111111", "32:222222"]


def test_migrate_known_list_traits_empty_and_populated() -> None:
    """Test migrate_known_list_traits with empty and populated schema entries."""
    from custom_components.ramses_cc.schemas import migrate_known_list_traits

    schema: dict[str, Any] = {
        "04:111111": {"_class": "TRV"},
    }
    known_list: dict[str, Any] = {
        "04:111111": {"alias": "Living Room", "class": "BAD_OVERWRITE"},
        "04:222222": {"class": "TRV", "faked": True},
        "04:333333": {},
    }

    result = migrate_known_list_traits(schema, known_list)

    # Existing trait _class is NOT overwritten, but _alias is added
    assert result["04:111111"]["_class"] == "TRV"
    assert result["04:111111"]["_alias"] == "Living Room"

    # New device created with traits
    assert result["04:222222"]["_class"] == "TRV"
    assert result["04:222222"]["_faked"] is True

    # Empty known_list entry creates empty schema entry
    assert result["04:333333"] == {}


# ── Tests for issue 905: foreign/removed devices must not reappear ────


def test_sync_learned_topology_skips_foreign_device_comment() -> None:
    """A foreign device (_owner != root _owner) must not be re-added to zones
    from device_comments, even if the scan engine has zone info for it.

    Issue 905: a neighbour's TRV keeps reappearing in the user's schema
    because the scan engine tracks ALL RF traffic and sync_learned_topology
    was placing devices from comments without checking ownership.
    """
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "03": {"actuators": ["04:005573"]},
            }
        },
        "04:005573": {SZ_TR_OWNER: "me"},
        "04:222222": {SZ_TR_OWNER: "me"},
        # Foreign device — neighbour's TRV (root entry exists with foreign owner)
        "04:181617": {SZ_TR_OWNER: "not-me"},
        SZ_DEVICE_COMMENTS: {
            "04:005573": "Likely TRV. zone 03. codes: 30C9. RSSI 38.",
            "04:181617": "Likely TRV. zone 03. codes: 30C9. RSSI 91.",
            # Accepted device that WILL be placed from comments (to trigger a change)
            "04:222222": "Likely TRV. zone 05. codes: 30C9. RSSI 75.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {"03": {"actuators": ["04:005573"]}}},
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    # Our TRV is still in zone 03
    assert "04:005573" in result["01:123456"][SZ_ZONES]["03"]["actuators"]
    # New device 04:222222 was placed in zone 05 (passive scan discovery)
    assert "04:222222" in result["01:123456"][SZ_ZONES]["05"]["actuators"]
    # Foreign TRV must NOT be added to zone 03 (or any zone)
    zone_03 = result["01:123456"][SZ_ZONES].get("03", {})
    assert "04:181617" not in zone_03.get("actuators", [])
    assert zone_03.get(SZ_SENSOR) != "04:181617"
    # Check all zones — foreign device should not be in any
    for zone in result["01:123456"][SZ_ZONES].values():
        if isinstance(zone, dict):
            assert "04:181617" not in zone.get("actuators", [])
            assert zone.get(SZ_SENSOR) != "04:181617"


def test_sync_learned_topology_skips_removed_device_comment() -> None:
    """A device explicitly removed by the user must not be re-added from
    device_comments on the next sync cycle.

    Issue 905: removing a device from the schema editor didn't clean up
    its device_comment, so sync_learned_topology kept re-adding it from
    the comment's zone binding info.
    """
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "03": {"actuators": ["04:005573"]},
            }
        },
        "04:005573": {SZ_TR_OWNER: "me"},
        "04:990002": {SZ_TR_OWNER: "me"},
        # 04:181617 was removed from schema by user — no root entry
        SZ_DEVICE_COMMENTS: {
            "04:005573": "Likely TRV. zone 03. codes: 30C9. RSSI 38.",
            "04:181617": "Likely TRV. zone 03. codes: 30C9. RSSI 91.",
            # Accepted device that WILL be placed (to trigger a change)
            "04:990002": "Likely TRV. zone 05. codes: 30C9. RSSI 70.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {"03": {"actuators": ["04:005573"]}}},
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(
        config, learned, removed_devices={"04:181617"}
    )
    assert result is not None
    # Our TRV is still in zone 03
    assert "04:005573" in result["01:123456"][SZ_ZONES]["03"]["actuators"]
    # New device was placed (trigger change)
    assert "04:990002" in result["01:123456"][SZ_ZONES]["05"]["actuators"]
    # Removed TRV must NOT be re-added to any zone
    zone_03 = result["01:123456"][SZ_ZONES].get("03", {})
    assert "04:181617" not in zone_03.get("actuators", [])
    assert zone_03.get(SZ_SENSOR) != "04:181617"
    # And no root entry created for it
    assert "04:181617" not in result


def test_sync_learned_topology_skips_unknown_device_comment() -> None:
    """A device with a comment but no entry in an owner-tracked config schema
    must NOT be placed into zones before the user accepts it (issue 1353).

    refresh_device_comments writes comments for ALL RF traffic seen by the
    scan engine (including neighbour devices with DiscoveryStatus.NEW).
    Placing an unaccepted device from comments into zones creates ghost
    zones (e.g. Zone 07 from neighbour TRV 04:034047) and causes
    sync_with_schema to auto-accept the device without user review.
    """
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_TR_OWNER: "me"},
        "04:005573": {SZ_TR_OWNER: "me"},
        SZ_DEVICE_COMMENTS: {
            # 04:999999 has a comment but no schema entry — unaccepted NEW device
            "04:999999": "Likely TRV. zone 03. codes: 30C9. RSSI -95.",
            # 34:170140 has a comment for zone 00 — unaccepted neighbour RND
            "34:170140": "Likely RND. zone 00. codes: 2309, 30C9. RSSI -95.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {SZ_ZONES: {"00": {"actuators": ["04:005573"]}}},
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    target = result if result is not None else config
    zones = target["01:123456"].get(SZ_ZONES, {})
    # Unaccepted neighbour TRV must NOT create ghost zone 03
    assert "03" not in zones
    assert "04:999999" not in target
    # Unaccepted neighbour RND must NOT hijack zone 00's sensor
    assert zones.get("00", {}).get(SZ_SENSOR) is None
    assert "34:170140" not in target


def test_sync_learned_topology_removed_device_not_readded_from_learned() -> (
    None
):
    """A device that was explicitly removed must not be re-added from the
    learned schema's actuator list, even though ramses_rf still references
    it (no remove API).

    Issue 905: ramses_rf's learned schema still contains removed devices.
    The _removed set passed to sync_learned_topology prevents step 1b
    from unioning them back into the config schema's zones.
    """
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "03": {"actuators": ["04:005573"]},
            }
        },
        "04:005573": {SZ_TR_OWNER: "me"},
        # 04:181617 was removed — no root entry in config
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        # ramses_rf still has the removed device in zone 03,
        # plus a new device in zone 05 (to trigger a change)
        "01:123456": {
            SZ_ZONES: {
                "03": {"actuators": ["04:005573", "04:181617"]},
                "05": {"actuators": ["04:990003"]},
            }
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(
        config, learned, removed_devices={"04:181617"}
    )
    assert result is not None
    # Our TRV is still in zone 03
    assert "04:005573" in result["01:123456"][SZ_ZONES]["03"]["actuators"]
    # Removed TRV must NOT be re-added from learned schema
    zone_03 = result["01:123456"][SZ_ZONES]["03"]
    assert "04:181617" not in zone_03.get("actuators", [])


# ── Issue 1238: foreign devices / controllers must not corrupt the schema ──


def test_sync_learned_topology_skips_foreign_actuator() -> None:
    """A foreign-owned TRV must not be unioned into a zone (issue 1238).

    ramses_rf's learned schema tracks all RF traffic, including a
    neighbour's devices.  A device whose root entry has an ``_owner``
    different from the schema's root ``_owner`` is foreign and must not
    be synced into zones from the learned actuator list.
    """
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "02": {"actuators": ["04:005573"]},
            }
        },
        "04:005573": {SZ_TR_OWNER: "me"},
        # Neighbour's TRV — marked foreign by the user
        "04:029030": {SZ_TR_OWNER: "not-me"},
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "02": {"actuators": ["04:005573", "04:029030"]},
            }
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    target = result if result is not None else config
    zone_02 = target["01:123456"][SZ_ZONES]["02"]
    assert "04:029030" not in zone_02.get("actuators", [])
    # The foreign root entry is preserved — it marks the device
    assert target["04:029030"] == {SZ_TR_OWNER: "not-me"}


def test_sync_learned_topology_skips_foreign_zone_sensor() -> None:
    """A foreign-owned sensor-type device must not become a zone sensor."""
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "02": {"actuators": ["04:005573"]},
            }
        },
        "04:005573": {SZ_TR_OWNER: "me"},
        "22:029030": {SZ_TR_OWNER: "not-me"},
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "02": {
                    SZ_SENSOR: "22:029030",
                    "actuators": ["04:005573"],
                },
            }
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    target = result if result is not None else config
    zone_02 = target["01:123456"][SZ_ZONES]["02"]
    assert zone_02.get(SZ_SENSOR) is None


def test_sync_learned_topology_skips_foreign_learned_controller() -> None:
    """A learned TCS entry marked foreign must not be merged (issue 1238)."""
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:223036",
        "01:223036": {SZ_ZONES: {"00": {"actuators": ["04:111111"]}}},
        "04:111111": {SZ_TR_OWNER: "me"},
        # Neighbour's controller — marked foreign by the user
        "01:084276": {SZ_TR_OWNER: "not-me"},
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:223036",
        "01:223036": {SZ_ZONES: {"00": {"actuators": ["04:111111"]}}},
        "01:084276": {
            SZ_ZONES: {"00": {"actuators": ["04:029030"]}},
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    target = result if result is not None else config
    # The foreign root entry is preserved but gains no topology
    assert target["01:084276"] == {SZ_TR_OWNER: "not-me"}


def test_sync_learned_topology_skips_new_learned_controller() -> None:
    """A second controller in the learned schema must not be auto-added.

    Issue 1238: a neighbour's evohome controller shows up in the learned
    schema (ramses_rf sees its broadcast traffic).  When the config
    schema already declares a controller, a new 01:/23: TCS entry must
    not be silently merged — it would create phantom climate zones.  A
    genuine second controller is added via the config/discovery review
    flow instead.
    """
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:223036",
        "01:223036": {
            SZ_ZONES: {
                "00": {"actuators": ["04:111111"]},
            }
        },
        "04:111111": {SZ_TR_OWNER: "me"},
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:223036",
        "01:223036": {
            SZ_ZONES: {
                "00": {"actuators": ["04:111111"]},
            }
        },
        # Neighbour's controller — learned from RF traffic, never declared
        "01:084276": {
            SZ_ZONES: {"00": {"actuators": ["04:029030"]}},
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    target = result if result is not None else config
    assert "01:084276" not in target
    assert "04:029030" not in target
    # The user's own zone is untouched
    assert target["01:223036"][SZ_ZONES]["00"]["actuators"] == ["04:111111"]


def test_sync_learned_topology_new_controller_when_none_configured() -> None:
    """A learned TCS is still adopted when config declares no controller.

    The issue 1238 gate must not break initial discovery: with no
    controller in the config schema, a learned TCS is merged as before.
    """
    config: dict[str, Any] = {
        SZ_ORPHANS_HEAT: ["04:111111"],
    }
    learned: dict[str, Any] = {
        "01:123456": {
            SZ_ZONES: {"00": {"actuators": ["04:111111"]}},
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert "04:111111" in result["01:123456"][SZ_ZONES]["00"]["actuators"]


def test_sync_learned_topology_learned_main_tcs_bypasses_gate() -> None:
    """The controller declared as main_tcs is always allowed (issue 1238).

    When the config names a controller via ``main_tcs`` but its entry is
    missing, the learned schema may legitimately create it — the gate
    only blocks *undeclared* controllers.
    """
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:123456",
        SZ_ORPHANS_HEAT: ["04:111111"],
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {"00": {"actuators": ["04:111111"]}},
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    assert "04:111111" in result["01:123456"][SZ_ZONES]["00"]["actuators"]


# ── Issue 947: zone class inference + BDR hotwater_valve fallback ──


def test_sync_infers_radiator_valve_class_from_trv_actuators() -> None:
    """Zones with TRV (04:) actuators and no class get radiator_valve.

    In passive scan mode, ramses_rf's learned schema returns class=None
    for all zones (eavesdropping is disabled).  Without inference, the
    config schema never gets a zone class, so climate entities show
    default names.  Issue 947.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "01": {"actuators": ["04:034682"]},
                "02": {"actuators": ["04:034716", "04:034726"]},
            },
        },
        "04:034682": {SZ_TR_OWNER: "me"},
        "04:034716": {SZ_TR_OWNER: "me"},
        "04:034726": {SZ_TR_OWNER: "me"},
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "01": {
                    "_name": None,
                    SZ_CLASS: None,
                    SZ_SENSOR: None,
                    "actuators": ["04:034682"],
                },
                "02": {
                    "_name": None,
                    SZ_CLASS: None,
                    SZ_SENSOR: None,
                    "actuators": ["04:034716", "04:034726"],
                },
            },
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    assert result is not None
    zones = result["01:216136"][SZ_ZONES]
    assert zones["01"][SZ_CLASS] == "radiator_valve"
    assert zones["02"][SZ_CLASS] == "radiator_valve"


def test_sync_infers_radiator_valve_preserves_existing_class() -> None:
    """Does not overwrite zone class the user/learned already set."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "01": {SZ_CLASS: "electric_heat", "actuators": ["04:034682"]},
            },
        },
        "04:034682": {SZ_TR_OWNER: "me"},
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "01": {
                    SZ_CLASS: None,
                    "actuators": ["04:034682"],
                },
            },
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    # The existing class must be preserved (not overwritten)
    if result is not None:
        assert result["01:216136"][SZ_ZONES]["01"][SZ_CLASS] == "electric_heat"
    else:
        # No changes is also acceptable — class was already set
        pass


def test_sync_infers_radiator_valve_skips_mixed_actuators() -> None:
    """Zones with mixed actuator types (TRV + non-TRV) are not inferred."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "01": {"actuators": ["04:034682", "13:042605"]},
            },
        },
        "04:034682": {SZ_TR_OWNER: "me"},
        "13:042605": {SZ_TR_OWNER: "me"},
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_ZONES: {
                "01": {
                    SZ_CLASS: None,
                    "actuators": ["04:034682", "13:042605"],
                },
            },
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(config, learned)
    # Mixed actuators — class should NOT be inferred
    if result is not None:
        assert SZ_CLASS not in result["01:216136"][SZ_ZONES]["01"]


def test_sync_bdr_fallback_non_auth_fc_to_hotwater_valve() -> None:
    """Non-auth FC BDR with occupied appliance_control → hotwater_valve.

    When a BDR broadcasts 3EF0 (TPI loop), the scan engine assigns a
    non-authoritative FC hint.  Step 2b only uses authoritative domain
    IDs, so the BDR stays orphaned.  But when appliance_control is
    already occupied (e.g. by an OTB) and hotwater_valve is empty, the
    BDR is most likely the DHW valve relay.  Issue 947.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {SZ_APPLIANCE_CONTROL: "10:064873"},
            SZ_ZONES: {"01": {"actuators": ["04:034682"]}},
        },
        "04:034682": {SZ_TR_OWNER: "me"},
        "10:064873": {SZ_TR_OWNER: "me"},
        "13:042605": {SZ_TR_OWNER: "me"},
        SZ_ORPHANS_HEAT: ["13:042605"],
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {SZ_APPLIANCE_CONTROL: "10:064873"},
            SZ_ZONES: {"01": {"actuators": ["04:034682"]}},
            SZ_DHW_SYSTEM: {
                SZ_SENSOR: "07:050121",
                "hotwater_valve": None,
                "heating_valve": None,
            },
        },
        SZ_ORPHANS_HEAT: ["13:042605"],
        SZ_ORPHANS_HVAC: [],
    }
    scan_domain_ids: dict[str, tuple[str | None, bool]] = {
        "13:042605": ("FC", False),  # non-authoritative 3EF0 hint
        "10:064873": ("FC", False),  # OTB also has FC hint
    }
    result = sync_learned_topology(
        config, learned, scan_domain_ids=scan_domain_ids
    )
    assert result is not None
    # BDR placed as hotwater_valve (appliance_control occupied by OTB)
    dhw = result["01:216136"][SZ_DHW_SYSTEM]
    assert dhw["hotwater_valve"] == "13:042605"
    # BDR removed from orphans_heat
    assert "13:042605" not in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_bdr_fallback_no_app_occupied_stays_orphan() -> None:
    """Non-auth FC BDR with empty appliance_control stays orphan.

    The fallback only fires when appliance_control is already occupied
    by another device.  If the slot is empty, the BDR might actually be
    the appliance_control, so we don't place it as hotwater_valve.
    Issue 947.
    """
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        "13:042605": {SZ_TR_OWNER: "me"},
        SZ_ORPHANS_HEAT: ["13:042605"],
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["13:042605"],
        SZ_ORPHANS_HVAC: [],
    }
    scan_domain_ids: dict[str, tuple[str | None, bool]] = {
        "13:042605": ("FC", False),
    }
    result = sync_learned_topology(
        config, learned, scan_domain_ids=scan_domain_ids
    )
    # No appliance_control occupied → BDR stays as orphan
    assert result is None or "13:042605" in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_bdr_fallback_hotwater_already_set_stays_orphan() -> None:
    """Non-auth FC BDR with hotwater_valve already set stays orphan."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {SZ_APPLIANCE_CONTROL: "10:064873"},
            SZ_DHW_SYSTEM: {"hotwater_valve": "13:999999"},
            SZ_ZONES: {"01": {}},
        },
        "13:042605": {SZ_TR_OWNER: "me"},
        SZ_ORPHANS_HEAT: ["13:042605"],
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {SZ_APPLIANCE_CONTROL: "10:064873"},
            SZ_DHW_SYSTEM: {"hotwater_valve": "13:999999"},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["13:042605"],
        SZ_ORPHANS_HVAC: [],
    }
    scan_domain_ids: dict[str, tuple[str | None, bool]] = {
        "13:042605": ("FC", False),
    }
    result = sync_learned_topology(
        config, learned, scan_domain_ids=scan_domain_ids
    )
    # hotwater_valve already occupied → BDR stays as orphan
    if result is not None:
        assert (
            result["01:216136"][SZ_DHW_SYSTEM]["hotwater_valve"] == "13:999999"
        )
        assert "13:042605" in result.get(SZ_ORPHANS_HEAT, [])


def test_sync_bdr_fallback_authoritative_fc_still_appliance_control() -> None:
    """Authoritative FC BDR still goes to appliance_control, not fallback."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        "13:042605": {SZ_TR_OWNER: "me"},
        SZ_ORPHANS_HEAT: ["13:042605"],
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:216136",
        "01:216136": {
            SZ_SYSTEM: {},
            SZ_ZONES: {"01": {}},
        },
        SZ_ORPHANS_HEAT: ["13:042605"],
        SZ_ORPHANS_HVAC: [],
    }
    scan_domain_ids: dict[str, tuple[str | None, bool]] = {
        "13:042605": ("FC", True),  # authoritative 000C binding
    }
    result = sync_learned_topology(
        config, learned, scan_domain_ids=scan_domain_ids
    )
    assert result is not None
    # Authoritative FC → appliance_control (step 2b), not fallback
    assert result["01:216136"][SZ_SYSTEM][SZ_APPLIANCE_CONTROL] == "13:042605"
    assert "13:042605" not in result.get(SZ_ORPHANS_HEAT, [])


# ── Tests for SCH_ADVANCED_FEATURES defaults ──────────────────────────


def test_passive_scan_default_is_true() -> None:
    """SCH_ADVANCED_FEATURES must default passive_scan to True.

    PR 1017 changed the config-flow form default to True, but the
    validation schema (SCH_ADVANCED_FEATURES) was left at False.
    This caused a mismatch: the UI toggle showed ON, but the persisted
    value defaulted to False, so the coordinator never started the
    passive scan and "Review discovered devices" showed "Passive device
    scan is not enabled."
    """
    validated = SCH_ADVANCED_FEATURES({})
    assert validated[CONF_PASSIVE_SCAN] is True


def test_passive_scan_explicit_false_preserved() -> None:
    """An explicit False must be preserved (user can opt out)."""
    validated = SCH_ADVANCED_FEATURES({CONF_PASSIVE_SCAN: False})
    assert validated[CONF_PASSIVE_SCAN] is False


def test_device_placed_elsewhere_in_learned() -> None:
    """Test _device_placed_elsewhere_in_learned helper for various device locations."""
    learned = {
        "01:111111": {
            SZ_SYSTEM: {SZ_APPLIANCE_CONTROL: "13:111111"},
            SZ_ZONES: {
                "01": {SZ_SENSOR: "34:222222", SZ_ACTUATORS: ["04:333333"]},
            },
            SZ_DHW_SYSTEM: {
                SZ_SENSOR: "07:444444",
                "hotwater_valve": "13:555555",
                "heating_valve": "13:666666",
            },
        }
    }

    assert (
        _is_device_placed_elsewhere_in_learned(
            learned, "13:111111", "01:111111", "hotwater_valve"
        )
        is True
    )
    assert (
        _is_device_placed_elsewhere_in_learned(
            learned, "34:222222", "01:111111", "hotwater_valve"
        )
        is True
    )
    assert (
        _is_device_placed_elsewhere_in_learned(
            learned, "04:333333", "01:111111", "hotwater_valve"
        )
        is True
    )
    assert (
        _is_device_placed_elsewhere_in_learned(
            learned, "07:444444", "01:111111", "hotwater_valve"
        )
        is True
    )
    assert (
        _is_device_placed_elsewhere_in_learned(
            learned, "13:555555", "01:111111", "heating_valve"
        )
        is True
    )
    # Current slot being checked is excluded
    assert (
        _is_device_placed_elsewhere_in_learned(
            learned, "13:555555", "01:111111", "hotwater_valve"
        )
        is False
    )
    assert (
        _is_device_placed_elsewhere_in_learned(
            learned, "13:999999", "01:111111", "hotwater_valve"
        )
        is False
    )


def test_strip_and_orchestrate_tcs_orphan_migration() -> None:
    """Test strip_and_orchestrate migrating TCS orphans to root orphans_heat/hvac."""
    schema = {
        "01:111111": {
            SZ_ORPHANS: ["04:123456", "32:654321", "13:001122"],
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }

    sanitized = strip_and_orchestrate(schema)
    assert "04:123456" in sanitized[SZ_ORPHANS_HEAT]
    assert "32:654321" in sanitized[SZ_ORPHANS_HVAC]
    assert sanitized["01:111111"][SZ_ORPHANS] == ["13:001122"]


def test_merge_schemas_empty_device_keys() -> None:
    """Test merge_schemas when config has no devices and cache has non-device keys."""
    config: dict[str, Any] = {}
    cache: dict[str, Any] = {"known_list": {}, "other_key": "val"}

    merged = merge_schemas(config, cache)
    assert merged == {"known_list": {}, "other_key": "val"}


def test_sync_learned_topology_actuator_and_hgi_cleaning() -> None:
    """Test sync_learned_topology cleans non-actuator IDs and removes heating keys on HGI."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:111111",
        "01:111111": {
            SZ_ZONES: {
                "01": {"actuators": ["invalid_actuator_id", "04:123456"]},
            },
        },
        "18:111111": {
            SZ_ZONES: {"01": {}},
            SZ_SYSTEM: {},
            "_skipped": True,
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:111111",
        "01:111111": {
            SZ_ZONES: {
                "01": {"actuators": ["04:123456"]},
            },
        },
    }

    synced = sync_learned_topology(config, learned)
    assert synced is not None
    # Invalid actuator removed
    assert synced["01:111111"][SZ_ZONES]["01"]["actuators"] == ["04:123456"]
    # HGI heating keys and _skipped removed
    assert SZ_ZONES not in synced["18:111111"]
    assert SZ_SYSTEM not in synced["18:111111"]
    assert "_skipped" not in synced["18:111111"]


def test_sync_learned_topology_dhw_valve_and_sensor_reassignment() -> None:
    """Test sync_learned_topology clears valve moved to zone and zone sensor moved to DHW."""
    config: dict[str, Any] = {
        SZ_MAIN_TCS: "01:111111",
        "01:111111": {
            SZ_DHW_SYSTEM: {"hotwater_valve": "13:111111"},
            SZ_ZONES: {
                "01": {SZ_SENSOR: "07:222222"},
            },
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:111111",
        "01:111111": {
            SZ_DHW_SYSTEM: {SZ_SENSOR: "07:222222", "hotwater_valve": None},
            SZ_ZONES: {
                "01": {"actuators": ["13:111111"]},
            },
        },
    }

    synced = sync_learned_topology(config, learned)
    assert synced is not None
    # Valve 13:111111 moved to zone 01 actuators -> cleared from hotwater_valve
    assert synced["01:111111"][SZ_DHW_SYSTEM]["hotwater_valve"] is None
    # Sensor 07:222222 moved to DHW sensor -> cleared from zone 01 sensor
    assert synced["01:111111"][SZ_ZONES]["01"][SZ_SENSOR] is None


def test_merge_schemas_orphans_dropped_when_config_empty() -> None:
    """Test merge_schemas drops cached orphan lists when config is empty."""
    config: dict[str, Any] = {}
    cache: dict[str, Any] = {
        SZ_ORPHANS_HEAT: ["04:123456"],
        "known_list": {},
    }

    merged = merge_schemas(config, cache, schema_is_ssot=True)
    assert merged is not None
    assert SZ_ORPHANS_HEAT not in merged
    assert "known_list" in merged


# ── Issue 1230: child ids (``<tcs>_<idx>``, ``<tcs>_HW``, ``<ufc>_<idx>``) ──


def test_device_in_schema_ufh_circuit() -> None:
    """device_in_schema resolves a UFH circuit nested under a TCS."""
    schema: dict[str, Any] = {
        "01:123456": {
            SZ_UFH_SYSTEM: {
                "02:654321": {SZ_CIRCUITS: {"00": {}}},
            },
        },
    }
    assert device_in_schema(schema, "02:654321_00")
    assert not device_in_schema(schema, "02:654321_01")  # missing circuit


def test_device_in_schema_ufh_skips_malformed() -> None:
    """Non-dict debris under the schema/underfloor_heating is skipped."""
    schema: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",  # non-dict schema value
        "01:111111": {SZ_UFH_SYSTEM: "bogus"},  # ufh not a dict
        "01:222222": {
            SZ_UFH_SYSTEM: {"02:654321": "bogus"},  # ufc not a dict
        },
        "01:333333": {
            SZ_UFH_SYSTEM: {"02:654321": {SZ_CIRCUITS: {"05": {}}}},
        },
    }
    assert not device_in_schema(schema, "02:654321_00")
    assert device_in_schema(schema, "02:654321_05")


def test_remove_device_ufh_circuit_prunes_empty_parents() -> None:
    """Removing the last UFH circuit prunes circuits, the UFC entry and
    the underfloor_heating key."""
    schema: dict[str, Any] = {
        "01:123456": {
            SZ_UFH_SYSTEM: {
                "02:654321": {SZ_CIRCUITS: {"00": {"zone_idx": "00"}}},
            },
        },
    }
    result = remove_device_from_schema(schema, "02:654321_00")
    assert SZ_UFH_SYSTEM not in result["01:123456"]


def test_device_in_schema_ufh_circuit_with_top_level_ufc_traits() -> None:
    """Top-level UFC trait dicts must not shadow nested UFH circuits."""
    schema: dict[str, Any] = {
        "01:123456": {
            SZ_UFH_SYSTEM: {
                "02:654321": {
                    SZ_CIRCUITS: {
                        "00": {"zone_index": "00"},
                        "01": {"zone_index": "01"},
                    }
                },
            },
        },
        "02:654321": {"_class": "UFC", SZ_TR_OWNER: "me"},
    }
    assert device_in_schema(schema, "02:654321_00")
    assert device_in_schema(schema, "02:654321_01")
    assert not device_in_schema(schema, "02:654321_02")


def test_remove_device_ufh_circuit_with_top_level_ufc_traits() -> None:
    """Removing a UFH circuit still works when the UFC has top-level traits."""
    schema: dict[str, Any] = {
        "01:123456": {
            SZ_UFH_SYSTEM: {
                "02:654321": {
                    SZ_CIRCUITS: {
                        "00": {"zone_index": "00"},
                        "01": {"zone_index": "01"},
                    }
                },
            },
        },
        "02:654321": {"_class": "UFC", SZ_TR_OWNER: "me"},
    }
    result = remove_device_from_schema(schema, "02:654321_00")
    assert result["01:123456"][SZ_UFH_SYSTEM]["02:654321"][SZ_CIRCUITS] == {
        "01": {"zone_index": "01"}
    }
    assert result["02:654321"] == {"_class": "UFC", SZ_TR_OWNER: "me"}

    result2 = remove_device_from_schema(result, "02:654321_01")
    assert SZ_UFH_SYSTEM not in result2["01:123456"]
    assert result2["02:654321"] == {"_class": "UFC", SZ_TR_OWNER: "me"}


def test_remove_device_ufh_circuit_skips_malformed() -> None:
    """Malformed UFH structures are skipped without error."""
    schema: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",  # non-dict schema value
        "01:111111": {SZ_UFH_SYSTEM: "bogus"},  # ufh not a dict
        "01:222222": {
            SZ_UFH_SYSTEM: {"02:654321": "bogus"},  # ufc not a dict
        },
        "01:333333": {
            SZ_UFH_SYSTEM: {"02:654321": {SZ_CIRCUITS: {"05": {}}}},
        },
    }
    result = remove_device_from_schema(schema, "02:654321_00")
    # Nothing removed; the malformed entries are untouched
    assert result["01:333333"][SZ_UFH_SYSTEM]["02:654321"][SZ_CIRCUITS] == {
        "05": {}
    }


def test_sync_learned_topology_removed_zone_not_readded() -> None:
    """A zone removed via its child id must not be re-created from the
    learned schema, and device comments must not be rewritten to it.

    Issue 1230: ramses_rf's learned schema still contains the removed zone
    (no remove API), so both the learned-zone sync (step 1b) and the
    comment zone rewrite (step 5) must honour the removed child id.
    """
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "03": {"class": "radiator_valve", "actuators": ["04:005573"]},
            }
        },
        "04:005573": {SZ_TR_OWNER: "me"},
        SZ_DEVICE_COMMENTS: {
            "04:181617": "Likely TRV. bound to 01:123456. codes: 30C9.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "03": {"class": "radiator_valve", "actuators": ["04:005573"]},
                # Zone 04 was removed via remove_device — still learned
                "04": {"actuators": ["04:181617"]},
            }
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(
        config, learned, removed_devices={"01:123456_04"}
    )
    zones = (result or config)["01:123456"][SZ_ZONES]
    assert "04" not in zones
    # Comment must not be rewritten to the removed zone
    comments = (result or config)[SZ_DEVICE_COMMENTS]
    assert comments["04:181617"] == (
        "Likely TRV. bound to 01:123456. codes: 30C9."
    )


def test_sync_learned_topology_removed_zone_comment_not_placed() -> None:
    """A comment binding a device to a removed zone must not recreate it
    (step 1g, issue 1230)."""
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "03": {"class": "radiator_valve", "actuators": ["04:005573"]},
            }
        },
        "04:005573": {SZ_TR_OWNER: "me"},
        "04:181617": {SZ_TR_OWNER: "me"},
        SZ_DEVICE_COMMENTS: {
            "04:181617": (
                "Likely TRV. bound to 01:123456. zone 04. codes: 30C9."
            ),
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "03": {"class": "radiator_valve", "actuators": ["04:005573"]},
            }
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(
        config, learned, removed_devices={"01:123456_04"}
    )
    zones = (result or config)["01:123456"][SZ_ZONES]
    assert "04" not in zones


def test_sync_learned_topology_removed_dhw_sensor_not_placed() -> None:
    """A 07: sensor comment bound to a TCS must not re-place the sensor
    in stored_hotwater when the DHW child was removed (issue 1230)."""
    config: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "03": {"class": "radiator_valve", "actuators": ["04:005573"]},
            }
        },
        "04:005573": {SZ_TR_OWNER: "me"},
        "07:150000": {SZ_TR_OWNER: "me"},
        SZ_DEVICE_COMMENTS: {
            "07:150000": "Likely SEN. bound to 01:123456. codes: 1260.",
        },
    }
    learned: dict[str, Any] = {
        SZ_MAIN_TCS: "01:123456",
        "01:123456": {
            SZ_ZONES: {
                "03": {"class": "radiator_valve", "actuators": ["04:005573"]},
            }
        },
        SZ_ORPHANS_HEAT: [],
        SZ_ORPHANS_HVAC: [],
    }
    result = sync_learned_topology(
        config, learned, removed_devices={"01:123456_HW"}
    )
    assert SZ_DHW_SYSTEM not in (result or config)["01:123456"]


# ── Tests for eligible_devices ────────────────────────────────────────


def test_eligible_devices_owner_only() -> None:
    """Only devices with _owner == root are eligible (issue 1257, 2.3)."""
    schema: dict[str, Any] = {
        SZ_OWNER: "me",
        "01:000001": {SZ_TR_OWNER: "me"},
        "04:000002": {SZ_TR_OWNER: "someone_else"},
        "63:000003": {},  # discovery candidate — no _owner
    }
    assert eligible_devices(schema) == {"01:000001"}


def test_eligible_devices_hgi_infrastructure() -> None:
    """HGIs in the schema are always eligible; foreign HGIs are not."""
    schema: dict[str, Any] = {
        SZ_OWNER: "me",
        "18:001234": {"_class": "HGI"},  # ownerless candidate — in
        "18:009999": {"_class": "HGI", SZ_TR_OWNER: "other"},  # foreign — out
    }
    assert eligible_devices(schema) == {"18:001234"}


def test_eligible_devices_tcs_children() -> None:
    """Members of an accepted TCS inherit eligibility."""
    schema: dict[str, Any] = {
        SZ_OWNER: "me",
        "01:000001": {
            SZ_TR_OWNER: "me",
            SZ_SYSTEM: {SZ_APPLIANCE_CONTROL: "10:000010"},
            SZ_DHW_SYSTEM: {
                SZ_SENSOR: "07:000007",
                "hotwater_valve": "13:000013",
                "heating_valve": "13:000113",
            },
            SZ_ZONES: {
                "01": {SZ_SENSOR: "22:000022", "actuators": ["04:000004"]},
                "02": {SZ_SENSOR: "22:000122"},
            },
            SZ_UFH_SYSTEM: {"02:000002": {SZ_CIRCUITS: {"00": {}}}},
            SZ_ORPHANS: ["13:000999"],
        },
    }
    assert eligible_devices(schema) == {
        "01:000001",
        "10:000010",
        "07:000007",
        "13:000013",
        "13:000113",
        "22:000022",
        "04:000004",
        "22:000122",
        "02:000002",
        "13:000999",
    }


def test_eligible_devices_fan_remotes() -> None:
    """REM/DIS listed under an accepted FAN, and _bound links, inherit."""
    schema: dict[str, Any] = {
        SZ_OWNER: "me",
        "32:000032": {
            SZ_TR_OWNER: "me",
            SZ_REMOTES: ["37:000037"],
            SZ_SENSORS: ["22:000132"],
            SZ_TR_BOUND: "37:000038",
        },
    }
    assert eligible_devices(schema) == {
        "32:000032",
        "37:000037",
        "37:000038",
        "22:000132",
    }


def test_eligible_devices_child_claims_parent() -> None:
    """A child naming an eligible parent via _bound inherits; an accepted
    child never pulls its parent in (maintainer feedback, issue 1257)."""
    schema: dict[str, Any] = {
        SZ_OWNER: "me",
        "32:000032": {SZ_TR_OWNER: "me"},
        "37:000039": {SZ_TR_BOUND: "32:000032"},  # claims FAN -> eligible
        "37:000040": {SZ_TR_OWNER: "me", SZ_TR_BOUND: "32:000033"},
        "32:000033": {},  # unaccepted FAN — must NOT be pulled in
    }
    assert eligible_devices(schema) == {
        "32:000032",
        "37:000039",
        "37:000040",
    }


def test_eligible_devices_disabled_and_foreign_blocked() -> None:
    """_disabled and foreign devices are never eligible — not even as
    members of an eligible parent or the top-level orphan lists."""
    schema: dict[str, Any] = {
        SZ_OWNER: "me",
        "32:000032": {SZ_TR_OWNER: "me", SZ_REMOTES: ["37:000037"]},
        "37:000037": {SZ_TR_DISABLED: True},  # disabled child -> out
        "04:000099": {SZ_TR_OWNER: "other"},
        SZ_ORPHANS_HVAC: ["29:000029", "04:000099"],
    }
    assert eligible_devices(schema) == {"32:000032", "29:000029"}


def test_eligible_devices_orphan_lists_user_authored() -> None:
    """Top-level orphan list members are user-authored — eligible even
    without a schema entry."""
    schema: dict[str, Any] = {
        SZ_OWNER: "me",
        SZ_ORPHANS_HEAT: ["04:000111"],
        SZ_ORPHANS_HVAC: ["29:000029"],
    }
    assert eligible_devices(schema) == {"04:000111", "29:000029"}


def test_eligible_devices_chained_expansion() -> None:
    """Expansion iterates to fixpoint: a parent accepted via one link
    propagates to members named on its own entry."""
    schema: dict[str, Any] = {
        SZ_OWNER: "me",
        "32:000032": {SZ_TR_OWNER: "me", SZ_REMOTES: ["37:000037"]},
        "37:000037": {},  # becomes eligible via FAN's remotes list
        "37:000041": {SZ_TR_BOUND: "32:000032"},
    }
    assert eligible_devices(schema) == {"32:000032", "37:000037", "37:000041"}


def test_sync_learned_topology_union_merges_actuators() -> None:
    """Verify learned actuators are union-merged into existing zone actuators.

    Test that a newly learned actuator is union-merged into an existing
    zone actuator list, while removed devices remain filtered out.
    """
    # Arrange
    config_schema: dict[str, Any] = {
        "01:123456": {
            SZ_ZONES: {
                "01": {
                    SZ_ACTUATORS: ["04:111111"],
                }
            }
        }
    }
    learned_schema: dict[str, Any] = {
        "01:123456": {
            SZ_ZONES: {
                "01": {
                    SZ_ACTUATORS: ["04:111111", "04:222222", "04:333333"],
                },
            }
        }
    }
    removed_devices = {"04:333333"}

    # Act
    result = sync_learned_topology(
        config_schema,
        learned_schema,
        removed_devices=removed_devices,
    )

    # Assert
    assert result is not None
    zone_actuators = result["01:123456"][SZ_ZONES]["01"][SZ_ACTUATORS]
    assert zone_actuators == ["04:111111", "04:222222"]
    assert "04:333333" not in zone_actuators


def test_sync_learned_topology_skips_comment_placement_for_configured_devices() -> (
    None
):
    """Verify configured devices are not reassigned by stale comments.

    Test that when a device is explicitly configured in a zone,
    comment-driven zone placement skips the device so it is not moved
    or duplicated into another zone.
    """
    # Arrange
    config_schema: dict[str, Any] = {
        "01:123456": {
            SZ_ZONES: {
                "00": {},
                "0B": {
                    SZ_SENSOR: "34:124201",
                },
            }
        },
        SZ_DEVICE_COMMENTS: {
            "34:124201": "Likely THM. zone 00. bound to 01:123456.",
        },
    }
    learned_schema: dict[str, Any] = {
        "01:123456": {
            SZ_ZONES: {},
        }
    }

    # Act
    result = sync_learned_topology(config_schema, learned_schema)
    effective_schema = result if result is not None else config_schema

    # Assert
    zones = effective_schema["01:123456"][SZ_ZONES]
    assert zones["0B"].get(SZ_SENSOR) == "34:124201"
    assert zones["00"].get(SZ_SENSOR) is None
    assert "34:124201" not in zones["00"].get(SZ_ACTUATORS, [])


def test_drop_invalid_composite_keys() -> None:
    """drop_invalid_composite_keys removes only composite child keys."""
    from custom_components.ramses_cc.schemas import drop_invalid_composite_keys

    schema: dict[str, Any] = {
        "main_tcs": "01:150000",
        "orphans_heat": [],
        "orphans_hvac": [],
        "_owner": "me",
        "device_comments": {"04:056053": "hall"},
        "removed_children": {},
        "01:150000": {"_class": "CTL", "zones": {}},
        "04:056053": {"_class": "TRV"},
        "01:150000_00": {"_skipped": True},
        "01:150000_HW": {"_skipped": True},
        "02:123456_00": {"_owner": "me"},
    }
    cleaned, dropped = drop_invalid_composite_keys(schema)

    assert dropped == ["01:150000_00", "01:150000_HW", "02:123456_00"]
    for key in dropped:
        assert key not in cleaned
    # everything else preserved
    for key in schema:
        if key not in dropped:
            assert key in cleaned, f"wrongly dropped: {key}"
    # original schema not mutated
    assert "01:150000_00" in schema


def test_drop_invalid_composite_keys_clean_schema() -> None:
    """A clean schema is returned unchanged with no dropped keys."""
    from custom_components.ramses_cc.schemas import drop_invalid_composite_keys

    schema: dict[str, Any] = {
        "main_tcs": "01:150000",
        "orphans_heat": ["04:056053"],
        "01:150000": {"_class": "CTL"},
    }
    cleaned, dropped = drop_invalid_composite_keys(schema)
    assert dropped == []
    assert cleaned == schema
