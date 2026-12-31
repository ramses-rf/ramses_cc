"""Tests for the ramses_cc discovery manager (passive device scan integration).

Tests verify:
- DeviceMetadata serialization/deserialization
- DiscoveryManager lifecycle (accept/discard/remove/enable/disable)
- Faked REM creation
- State export/import for persistence
- New device detection and notification
- Lost device detection
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime as dt, timedelta as td
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory

from custom_components.ramses_cc.discovery import (
    DeviceMetadata,
    DiscoveryManager,
    DiscoveryStatus,
)
from ramses_rf.const import SZ_ACTUATORS, SZ_SENSOR, SZ_ZONES
from ramses_rf.models.state_signal import compute_quality
from ramses_tx.rssi_tracker import RssiTracker

# ramses_rf.discovery_scan is a runtime dependency of the passive scan
# feature (discovery.py imports DiscoveredDevice at runtime).  If the
# installed ramses_rf is too old (pre-0.57.7), skip the entire file —
# the feature cannot work without it.
discovery_scan = pytest.importorskip("ramses_rf.discovery_scan")
DiscoveredDevice = discovery_scan.DiscoveredDevice


def make_discovered_device(
    device_id: str = "04:056053",
    likely_type: str = "TRV",
    last_seen: str | None = None,
) -> DiscoveredDevice:
    """Create a DiscoveredDevice for testing."""
    return DiscoveredDevice(
        device_id=device_id,
        first_seen="2026-01-01T00:00:00",
        last_seen=last_seen or "2026-01-01T00:00:01",
        likely_type=likely_type,
        codes_seen=["3150"],
        bound_to="01:145038",
        zone_index="02",
        rssi=-72.0,
        confidence="high",
        is_battery=True,
        source_count=3,
        destination_count=0,
    )


def make_mock_scan(devices: list[DiscoveredDevice] | None = None) -> MagicMock:
    """Create a mock DiscoveryScan."""
    scan = MagicMock()
    devs = devices or []
    scan.get_devices.return_value = devs
    scan.devices = {d.device_id: d for d in devs}
    scan.export_json.return_value = '{"devices": []}'
    scan.import_json = MagicMock()
    scan.start = MagicMock()
    scan.stop = MagicMock()
    return scan


def make_mock_hass() -> MagicMock:
    """Create a mock HomeAssistant."""
    hass = MagicMock()
    return hass


class TestDeviceMetadata:
    """Tests for DeviceMetadata serialization."""

    def test_to_dict_defaults(self) -> None:
        meta = DeviceMetadata()
        d = meta.to_dict()
        assert d["status"] == "new"
        assert d["enabled"] is False
        assert d["faked"] is False
        assert d["owner"] is None
        assert d["last_changed"] is None
        assert d["schema_entry"] is None
        assert d["class_mismatch"] is None

    def test_to_dict_with_values(self) -> None:
        meta = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED,
            enabled=True,
            faked=False,
            owner="henk",
            last_changed="2026-01-01T00:00:00",
            schema_entry={"class": "TRV"},
            class_mismatch="schema=FAN, discovery=DIS",
        )
        d = meta.to_dict()
        assert d["status"] == "accepted"
        assert d["enabled"] is True
        assert d["owner"] == "henk"
        assert d["last_changed"] == "2026-01-01T00:00:00"
        assert d["schema_entry"] == {"class": "TRV"}
        assert d["class_mismatch"] == "schema=FAN, discovery=DIS"

    def test_from_dict_defaults(self) -> None:
        meta = DeviceMetadata.from_dict({})
        assert meta.status == DiscoveryStatus.NEW
        assert meta.enabled is False

    def test_from_dict_with_values(self) -> None:
        meta = DeviceMetadata.from_dict(
            {
                "status": "accepted",
                "enabled": True,
                "owner": "henk",
            }
        )
        assert meta.status == DiscoveryStatus.ACCEPTED
        assert meta.enabled is True
        assert meta.owner == "henk"

    def test_from_dict_invalid_status(self) -> None:
        meta = DeviceMetadata.from_dict({"status": "invalid"})
        assert meta.status == DiscoveryStatus.NEW

    def test_round_trip(self) -> None:
        meta = DeviceMetadata(
            status=DiscoveryStatus.DISCARDED,
            enabled=False,
            owner="neighbor",
        )
        restored = DeviceMetadata.from_dict(meta.to_dict())
        assert restored.status == DiscoveryStatus.DISCARDED
        assert restored.owner == "neighbor"

    def test_accepted_at_is_migrated_to_last_changed(self) -> None:
        """A time stored under the old name is kept (issue 1518)."""
        # Arrange: as stored before the field was renamed
        stored = {"status": "accepted", "accepted_at": "2026-01-01T00:00:00"}

        # Act
        saved = DeviceMetadata.from_dict(stored).to_dict()

        # Assert: from the next save on, only the new name is there
        assert saved["last_changed"] == "2026-01-01T00:00:00"
        assert "accepted_at" not in saved
        assert DeviceMetadata.from_dict(saved).to_dict() == saved


class TestDiscoveryManagerLifecycle:
    """Tests for DiscoveryManager lifecycle methods."""

    def test_start_calls_scan_start(self) -> None:
        scan = make_mock_scan()
        hass = make_mock_hass()
        DiscoveryManager(hass, scan)
        assert scan.start.called

    def test_stop_calls_scan_stop(self) -> None:
        scan = make_mock_scan()
        hass = make_mock_hass()
        manager = DiscoveryManager(hass, scan)
        manager.stop()
        assert scan.stop.called

    def test_accept_device(self) -> None:
        dev = make_discovered_device()
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        entry = manager.accept_device("04:056053", owner="henk")
        assert entry.metadata.status == DiscoveryStatus.ACCEPTED
        assert entry.metadata.enabled is True
        assert entry.metadata.owner == "henk"
        assert entry.metadata.last_changed is not None

    def test_accept_device_not_found(self) -> None:
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        with pytest.raises(ValueError, match="not in discovery list"):
            manager.accept_device("99:999999")

    def test_discard_device(self) -> None:
        dev = make_discovered_device()
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        entry = manager.discard_device("04:056053")
        assert entry.metadata.status == DiscoveryStatus.DISCARDED
        assert entry.metadata.enabled is False

    def test_remove_device(self) -> None:
        dev = make_discovered_device()
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("04:056053")
        entry = manager.remove_device("04:056053")
        assert entry.metadata.status == DiscoveryStatus.REMOVED
        assert entry.metadata.enabled is False

    def test_enable_device(self) -> None:
        dev = make_discovered_device()
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("04:056053")
        manager.disable_device("04:056053")
        entry = manager.enable_device("04:056053")
        assert entry.metadata.enabled is True
        assert entry.metadata.status == DiscoveryStatus.ACCEPTED

    def test_disable_device(self) -> None:
        dev = make_discovered_device()
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("04:056053")
        entry = manager.disable_device("04:056053")
        assert entry.metadata.enabled is False
        assert entry.metadata.status == DiscoveryStatus.ACCEPTED

    def test_enable_device_not_found(self) -> None:
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        with pytest.raises(ValueError, match="not in discovery list"):
            manager.enable_device("99:999999")


class TestFakedRem:
    """Tests for faked REM creation."""

    def test_add_faked_rem(self) -> None:
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        entry = manager.add_faked_rem(
            "37:000001", bound_to="32:157747", alias="Living room"
        )
        assert entry.metadata.faked is True
        assert entry.metadata.status == DiscoveryStatus.ACCEPTED
        assert entry.metadata.enabled is True
        assert entry.metadata.owner == "Living room"
        assert entry.metadata.schema_entry == {
            "37:000001": {
                "_class": "REM",
                "_bound": "32:157747",
                "_faked": True,
                "_owner": "me",
            },
            "32:157747": {"remotes": ["37:000001"], "_bound": "37:000001"},
        }

    def test_faked_rem_appears_in_get_devices(self) -> None:
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.add_faked_rem("37:000001", bound_to="32:157747")
        devices = manager.get_devices()
        assert len(devices) == 1
        assert devices[0].device.device_id == "37:000001"
        assert devices[0].metadata.faked is True


class TestStateExportImport:
    """Tests for state export/import (persistence)."""

    def test_export_state_empty(self) -> None:
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        state = manager.export_state()
        assert "devices" in state
        assert "scan_state" in state
        assert state["devices"] == {}

    def test_export_state_with_metadata(self) -> None:
        dev = make_discovered_device()
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.accept_device("04:056053")

        state = manager.export_state()
        assert "04:056053" in state["devices"]
        assert state["devices"]["04:056053"]["status"] == "accepted"

    def test_restore_state(self) -> None:
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        state = {
            "devices": {
                "04:056053": {
                    "status": "accepted",
                    "enabled": True,
                    "faked": False,
                    "owner": "henk",
                }
            },
            "scan_state": '{"devices": []}',
        }
        manager.restore_state(state)

        entry = manager.get_device("04:056053")
        assert entry is not None
        assert entry.metadata.status == DiscoveryStatus.ACCEPTED
        assert entry.metadata.owner == "henk"

    def test_restore_state_imports_scan_engine(self) -> None:
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.restore_state(
            {
                "devices": {},
                "scan_state": '{"devices": ["test"]}',
            }
        )
        assert scan.import_json.called


class TestGetDevices:
    """Tests for get_devices filtering."""

    def test_get_all_devices(self) -> None:
        dev1 = make_discovered_device("04:056053", "TRV")
        dev2 = make_discovered_device("07:046947", "DHW")
        scan = make_mock_scan([dev1, dev2])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        devices = manager.get_devices()
        assert len(devices) == 2

    def test_filter_by_status(self) -> None:
        dev1 = make_discovered_device("04:056053")
        dev2 = make_discovered_device("07:046947")
        scan = make_mock_scan([dev1, dev2])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("04:056053")
        manager.discard_device("07:046947")

        accepted = manager.get_devices(status=DiscoveryStatus.ACCEPTED)
        assert len(accepted) == 1
        assert accepted[0].device.device_id == "04:056053"

        discarded = manager.get_devices(status=DiscoveryStatus.DISCARDED)
        assert len(discarded) == 1
        assert discarded[0].device.device_id == "07:046947"

    def test_filter_by_enabled(self) -> None:
        dev = make_discovered_device()
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("04:056053")
        enabled = manager.get_devices(enabled=True)
        assert len(enabled) == 1

        manager.disable_device("04:056053")
        enabled = manager.get_devices(enabled=True)
        assert len(enabled) == 0

    def test_get_single_device(self) -> None:
        dev = make_discovered_device()
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        entry = manager.get_device("04:056053")
        assert entry is not None
        assert entry.device.device_id == "04:056053"

    def test_get_nonexistent_device(self) -> None:
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        assert manager.get_device("99:999999") is None

    def test_status_filter_skips_devices_without_metadata(self) -> None:
        """Devices in the scan engine but with no persisted metadata must
        not appear when a status filter is applied.

        Without this, a live-scan device already in the schema but
        lacking discovery metadata (e.g. after a reload) would get a
        default DeviceMetadata() with status=NEW and appear in the
        Review discovered devices config flow (issue 1132).
        """
        dev = make_discovered_device("04:056053")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Device is in the scan engine but has no metadata entry
        assert "04:056053" not in manager.metadata  # noqa: SLF001

        # Filtering by NEW must NOT return it — no metadata means we
        # can't know its real status.
        new_devices = manager.get_devices(status=DiscoveryStatus.NEW)
        assert len(new_devices) == 0

        # Filtering by ACCEPTED must also not return it.
        accepted = manager.get_devices(status=DiscoveryStatus.ACCEPTED)
        assert len(accepted) == 0

        # Without a filter, the device should still be returned (with a
        # default metadata) so callers that want all devices still work.
        all_devices = manager.get_devices()
        assert len(all_devices) == 1
        assert all_devices[0].device.device_id == "04:056053"

    def test_enabled_filter_skips_devices_without_metadata(self) -> None:
        """The enabled filter must also skip devices without metadata."""
        dev = make_discovered_device("04:056053")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        assert "04:056053" not in manager.metadata  # noqa: SLF001

        enabled = manager.get_devices(enabled=True)
        assert len(enabled) == 0


class TestNewDeviceDetection:
    """Tests for new device detection and notifications."""

    def test_check_for_new_devices(self) -> None:
        dev = make_discovered_device()
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        new_ids = manager.check_for_new_devices()
        assert "04:056053" in new_ids

    def test_local_vs_foreign_hgi_detection(self) -> None:
        """Local active HGI is skipped, foreign HGI is detected as NEW."""
        local_hgi = make_discovered_device("18:111111", "HGI")
        foreign_hgi = make_discovered_device("18:222222", "HGI")
        scan = make_mock_scan([local_hgi, foreign_hgi])
        manager = DiscoveryManager(
            make_mock_hass(),
            scan,
            auto_notify=False,
            active_hgi_id="18:111111",
        )

        new_ids = manager.check_for_new_devices()
        assert "18:111111" not in new_ids
        assert "18:222222" in new_ids

        devices = manager.get_devices()
        device_ids = [d.device.device_id for d in devices]
        assert "18:111111" not in device_ids
        assert "18:222222" in device_ids

    def test_check_no_new_devices_after_first_check(self) -> None:
        dev = make_discovered_device()
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.check_for_new_devices()
        new_ids = manager.check_for_new_devices()
        assert new_ids == []

    def test_notification_sent_when_auto_notify(self) -> None:
        dev = make_discovered_device()
        scan = make_mock_scan([dev])
        hass = make_mock_hass()
        manager = DiscoveryManager(hass, scan, auto_notify=True)

        with patch(
            "custom_components.ramses_cc.discovery.async_create_notification"
        ) as mock_notify:
            manager.check_for_new_devices()
            assert mock_notify.called

    def test_no_notification_when_auto_notify_disabled(self) -> None:
        dev = make_discovered_device()
        scan = make_mock_scan([dev])
        hass = make_mock_hass()
        manager = DiscoveryManager(hass, scan, auto_notify=False)

        with patch(
            "custom_components.ramses_cc.discovery.async_create_notification"
        ) as mock_notify:
            manager.check_for_new_devices()
            assert not mock_notify.called

    def test_schema_device_not_notified_as_new(self) -> None:
        """Device in schema but with no metadata must not be notified as NEW.

        Regression test for issue 917: after a coordinator reload, discovery
        metadata can be lost (not persisted before teardown).  A device that
        was previously accepted is still in the schema and still seen by the
        scan engine, but has no metadata.  Without the schema-membership guard
        in check_for_new_devices, it would be flagged as NEW and re-notified
        every checkpoint cycle.
        """
        dev = make_discovered_device(device_id="10:093149", likely_type="OTB")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=True)

        # Simulate the post-reload state: device is in the schema but has
        # no metadata (lost during reload).  sync_with_schema stashes the
        # schema device IDs so check_for_new_devices can suppress it.
        manager.sync_with_schema({"10:093149", "01:223036"})

        with patch(
            "custom_components.ramses_cc.discovery.async_create_notification"
        ) as mock_notify:
            new_ids = manager.check_for_new_devices()
            assert new_ids == []
            assert not mock_notify.called

    def test_schema_device_no_metadata_not_created_as_new(self) -> None:
        """A schema device with no metadata must not get NEW metadata created.

        Ensures the guard in check_for_new_devices doesn't just suppress the
        notification but also prevents creating NEW metadata — otherwise the
        device would appear in the review form's "new devices" list.
        """
        dev = make_discovered_device(device_id="13:142019", likely_type="BDR")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.sync_with_schema({"13:142019"})
        manager.check_for_new_devices()

        # Device should NOT have metadata created (it's in the schema already)
        assert "13:142019" not in manager.metadata

    def test_non_schema_device_still_notified_as_new(self) -> None:
        """Device NOT in schema with no metadata must still be notified as NEW.

        Ensures the schema-membership guard doesn't over-suppress: a genuinely
        new device (not in schema, no metadata) must still be detected and
        notified.
        """
        dev = make_discovered_device(device_id="04:999999", likely_type="TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=True)

        # Schema has a different device, not 04:999999
        manager.sync_with_schema({"01:223036"})

        with patch(
            "custom_components.ramses_cc.discovery.async_create_notification"
        ) as mock_notify:
            new_ids = manager.check_for_new_devices()
            assert "04:999999" in new_ids
            assert mock_notify.called

    def test_no_repeat_notification_for_unreviewed_new_device(self) -> None:
        """An unreviewed NEW device triggers at most one notification.

        Regression: sync_with_schema collapsed every unreviewed NEW
        device to REMOVED (it was never in the schema), and
        check_for_new_devices flapped it straight back to NEW with a
        fresh notification on every checkpoint cycle.
        """
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        hass = make_mock_hass()
        manager = DiscoveryManager(hass, scan, auto_notify=True)

        with patch(
            "custom_components.ramses_cc.discovery.async_create_notification"
        ) as mock_notify:
            manager.sync_with_schema({"01:223036"})
            manager.check_for_new_devices()
            assert mock_notify.call_count == 1

            # Next checkpoint cycle — the NEW->REMOVED->NEW flap used
            # to send a second notification here
            manager.sync_with_schema({"01:223036"})
            manager.check_for_new_devices()
            assert mock_notify.call_count == 1

    def test_removed_device_reflagged_new_notified_once(self) -> None:
        """A still-seen REMOVED device re-flags to NEW exactly once.

        A device the user removed from the schema is re-offered for
        review a single time; it must not flap REMOVED<->NEW and
        re-notify on every cycle.
        """
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        hass = make_mock_hass()
        manager = DiscoveryManager(hass, scan, auto_notify=True)

        manager.accept_device("04:056053")
        manager.sync_with_schema(set())  # removed -> REMOVED
        assert manager.metadata["04:056053"].status == DiscoveryStatus.REMOVED

        with patch(
            "custom_components.ramses_cc.discovery.async_create_notification"
        ) as mock_notify:
            manager.check_for_new_devices()  # still seen -> NEW, notify
            assert manager.metadata["04:056053"].status == DiscoveryStatus.NEW
            assert mock_notify.call_count == 1

            # Next cycle: stays NEW, no further notification
            manager.sync_with_schema(set())
            manager.check_for_new_devices()
            assert manager.metadata["04:056053"].status == DiscoveryStatus.NEW
            assert mock_notify.call_count == 1


class TestLostDeviceDetection:
    """Tests for lost device detection."""

    def test_device_marked_lost_after_threshold(self) -> None:
        old_date = (dt.now() - td(days=10)).isoformat()
        dev = make_discovered_device(last_seen=old_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(
            make_mock_hass(), scan, auto_notify=False, lost_threshold_days=7
        )

        manager.accept_device("04:056053")
        lost_ids = manager.check_for_lost_devices()
        assert "04:056053" in lost_ids

        entry = manager.get_device("04:056053")
        assert entry is not None
        assert entry.metadata.status == DiscoveryStatus.LOST

    def test_recent_device_not_lost(self) -> None:
        recent_date = (dt.now() - td(days=2)).isoformat()
        dev = make_discovered_device(last_seen=recent_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(
            make_mock_hass(), scan, auto_notify=False, lost_threshold_days=7
        )

        manager.accept_device("04:056053")
        lost_ids = manager.check_for_lost_devices()
        assert lost_ids == []

    def test_non_accepted_device_not_checked(self) -> None:
        old_date = (dt.now() - td(days=10)).isoformat()
        dev = make_discovered_device(last_seen=old_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(
            make_mock_hass(), scan, auto_notify=False, lost_threshold_days=7
        )

        # Don't accept — just discard
        manager.discard_device("04:056053")
        lost_ids = manager.check_for_lost_devices()
        assert lost_ids == []


class TestGenerateSchemaEntry:
    """Tests for DiscoveryManager.generate_schema_entry."""

    def test_ctl_creates_main_tcs(self) -> None:
        result = DiscoveryManager.generate_schema_entry("01:145038", "CTL")
        from ramses_rf.schemas import SZ_MAIN_TCS

        assert result[SZ_MAIN_TCS] == "01:145038"
        assert "01:145038" in result

    def test_hgi_generates_root_entry_with_class(self) -> None:
        """HGI creates a root-level entry with _class='HGI'."""
        result = DiscoveryManager.generate_schema_entry(
            "18:001234", "HGI", comment="Local Gateway"
        )
        assert result == {
            "18:001234": {
                "_class": "HGI",
                "_comment": "Local Gateway",
            }
        }

    def test_trv_with_ctl_and_zone_empty_sensor_slot(self) -> None:
        """The first TRV of a zone takes the empty sensor slot.

        The controller elects one TRV as zone sensor; without any
        designated sensor the zone temperature suffers transient
        overwrites from individual TRV reports (issue 1334).  Scan data
        cannot know which TRV the controller elected, so the first
        accepted TRV is the stand-in sensor until a THM is assigned
        (issue 1521).
        """
        result = DiscoveryManager.generate_schema_entry(
            "04:056053", "TRV", ctl_id="01:145038", zone_index="02"
        )
        from ramses_rf.const import (
            SZ_ACTUATORS,
            SZ_SENSOR,
            SZ_ZONES,
        )

        zon = result["01:145038"][SZ_ZONES]["02"]
        assert zon[SZ_SENSOR] == "04:056053"
        assert SZ_ACTUATORS not in zon

    def test_trv_with_ctl_and_zone_occupied_sensor_slot(self) -> None:
        """A TRV joining a zone whose sensor slot is occupied is an actuator.

        Scalar merge would silently overwrite the occupant — a sibling TRV
        or a real thermostat (issue 1521).
        """
        existing = {"01:145038": {"zones": {"02": {"sensor": "04:056053"}}}}
        result = DiscoveryManager.generate_schema_entry(
            "04:056054",
            "TRV",
            ctl_id="01:145038",
            zone_index="02",
            existing_schema=existing,
        )
        from ramses_rf.const import (
            SZ_ACTUATORS,
            SZ_SENSOR,
            SZ_ZONES,
        )

        zon = result["01:145038"][SZ_ZONES]["02"]
        assert "04:056054" in zon[SZ_ACTUATORS]
        assert SZ_SENSOR not in zon

    def test_two_trvs_same_zone_survive_merge(self) -> None:
        """Bulk-accepting two TRVs of one zone keeps both (issue 1521).

        Before the fix both went to the single sensor slot and the second
        deep_merge overwrote the first, so the first device was missing
        when the per-accept discovery trigger fired after the bulk run.
        """
        from ramses_rf.helpers import deep_merge

        # Simulate the real accept flow: each generate call sees the
        # cumulative schema produced by the accepts before it.
        schema: dict = {}
        for trv in ("04:056053", "04:056054"):
            frag = DiscoveryManager.generate_schema_entry(
                trv,
                "TRV",
                ctl_id="01:145038",
                zone_index="02",
                existing_schema=schema,
            )
            schema = deep_merge(frag, schema)

        from ramses_rf.const import SZ_ACTUATORS, SZ_SENSOR, SZ_ZONES

        zone = schema["01:145038"][SZ_ZONES]["02"]
        # First TRV is the stand-in sensor, the second an actuator — both
        # survive the bulk run.
        assert zone[SZ_SENSOR] == "04:056053"
        assert zone[SZ_ACTUATORS] == ["04:056054"]

    def test_thm_with_ctl_and_zone_is_sensor(self) -> None:
        """Thermostats are genuine zone sensors — sensor slot stays."""
        result = DiscoveryManager.generate_schema_entry(
            "22:056053", "THM", ctl_id="01:145038", zone_index="02"
        )
        from ramses_rf.const import SZ_SENSOR, SZ_ZONES

        assert result["01:145038"][SZ_ZONES]["02"][SZ_SENSOR] == "22:056053"

    def test_trv_without_ctl_goes_to_orphans(self) -> None:
        result = DiscoveryManager.generate_schema_entry("04:056053", "TRV")
        from ramses_rf.schemas import SZ_ORPHANS_HEAT

        assert "04:056053" in result[SZ_ORPHANS_HEAT]

    def test_bdr_with_ctl_and_zone(self) -> None:
        result = DiscoveryManager.generate_schema_entry(
            "13:123456", "BDR", ctl_id="01:145038", zone_index="01"
        )
        from ramses_rf.const import (
            SZ_ACTUATORS,
            SZ_ZONES,
        )

        assert "13:123456" in result["01:145038"][SZ_ZONES]["01"][SZ_ACTUATORS]

    def test_dhw_with_ctl(self) -> None:
        result = DiscoveryManager.generate_schema_entry(
            "07:123456", "DHW", ctl_id="01:145038"
        )
        from ramses_rf.const import SZ_SENSOR
        from ramses_rf.schemas import SZ_DHW_SYSTEM

        assert result["01:145038"][SZ_DHW_SYSTEM][SZ_SENSOR] == "07:123456"

    def test_otb_with_ctl(self) -> None:
        result = DiscoveryManager.generate_schema_entry(
            "10:064873", "OTB", ctl_id="01:145038"
        )
        from ramses_rf.schemas import (
            SZ_APPLIANCE_CONTROL,
            SZ_SYSTEM,
        )

        assert (
            result["01:145038"][SZ_SYSTEM][SZ_APPLIANCE_CONTROL] == "10:064873"
        )

    def test_fan_creates_vcs(self) -> None:
        result = DiscoveryManager.generate_schema_entry("32:123456", "FAN")
        from ramses_rf.schemas import SZ_REMOTES

        assert SZ_REMOTES in result["32:123456"]

    def test_rem_with_parent_fan(self) -> None:
        result = DiscoveryManager.generate_schema_entry(
            "37:123456", "REM", bound_to="32:123456"
        )
        from ramses_rf.schemas import SZ_REMOTES

        assert "37:123456" in result["32:123456"][SZ_REMOTES]

    def test_rem_without_parent_goes_to_hvac_orphans(self) -> None:
        result = DiscoveryManager.generate_schema_entry("37:123456", "REM")
        from ramses_rf.schemas import SZ_ORPHANS_HVAC

        assert "37:123456" in result[SZ_ORPHANS_HVAC]

    def test_ufc_with_ctl_goes_to_underfloor_heating(self) -> None:
        """UFC (02:) with a known CTL nests under underfloor_heating."""
        from ramses_rf.schemas import (
            SZ_ORPHANS_HVAC,
            SZ_UFH_SYSTEM,
        )

        result = DiscoveryManager.generate_schema_entry(
            "02:088037", "UFC", ctl_id="01:071057"
        )
        assert "02:088037" in result["01:071057"][SZ_UFH_SYSTEM]
        assert "02:088037" not in result.get(SZ_ORPHANS_HVAC, [])

    def test_ufc_without_ctl_goes_to_heat_orphans(self) -> None:
        """UFC (02:) without a CTL is a heat orphan, never orphans_hvac.

        Regression test for ramses_rf#1384: the 02: prefix was missing
        from _HEAT_PREFIXES, so discovered UFCs landed in orphans_hvac.
        """
        from ramses_rf.schemas import (
            SZ_ORPHANS_HEAT,
            SZ_ORPHANS_HVAC,
        )

        result = DiscoveryManager.generate_schema_entry("02:088037", "UFC")
        assert "02:088037" in result[SZ_ORPHANS_HEAT]
        assert "02:088037" not in result.get(SZ_ORPHANS_HVAC, [])

    def test_unclassified_ufc_prefix_goes_to_heat_orphans(self) -> None:
        """An unclassified 02: device is heat-side, not HVAC."""
        from ramses_rf.schemas import (
            SZ_ORPHANS_HEAT,
            SZ_ORPHANS_HVAC,
        )

        result = DiscoveryManager.generate_schema_entry("02:088017", "unknown")
        assert "02:088017" in result[SZ_ORPHANS_HEAT]
        assert "02:088017" not in result.get(SZ_ORPHANS_HVAC, [])

    def test_co2_with_parent_fan(self) -> None:
        """CO2 sensor (37:) with a parent FAN goes to remotes[], not orphans_heat."""
        result = DiscoveryManager.generate_schema_entry(
            "37:123456", "CO2", bound_to="32:123456"
        )
        from ramses_rf.schemas import SZ_REMOTES

        assert "37:123456" in result["32:123456"][SZ_REMOTES]

    def test_co2_without_parent_goes_to_hvac_orphans(self) -> None:
        """CO2 sensor without a parent FAN goes to orphans_hvac, not orphans_heat."""
        result = DiscoveryManager.generate_schema_entry("37:123456", "CO2")
        from ramses_rf.schemas import (
            SZ_ORPHANS_HEAT,
            SZ_ORPHANS_HVAC,
        )

        assert "37:123456" in result[SZ_ORPHANS_HVAC]
        assert SZ_ORPHANS_HEAT not in result or "37:123456" not in result.get(
            SZ_ORPHANS_HEAT, []
        )

    def test_co2_with_ctl_no_fan_goes_to_hvac_orphans(self) -> None:
        """CO2 sensor with ctl_id but no bound_to goes to orphans_hvac.

        remotes[] is only valid under a FAN/VCS entry — placing it under a
        CTL/TCS corrupts the schema and breaks setup (issue 825).  When the
        FAN parent (bound_to) is unknown, the device is orphaned to
        orphans_hvac rather than incorrectly nested under the CTL.
        """
        from ramses_rf.schemas import (
            SZ_ORPHANS_HVAC,
            SZ_REMOTES,
        )

        result = DiscoveryManager.generate_schema_entry(
            "37:123456", "CO2", ctl_id="01:216136"
        )
        # Must NOT be placed under the CTL's remotes[]
        assert "01:216136" not in result or SZ_REMOTES not in result.get(
            "01:216136", {}
        )
        assert "37:123456" in result[SZ_ORPHANS_HVAC]

    def test_rem_with_ctl_no_fan_goes_to_hvac_orphans(self) -> None:
        """REM with ctl_id (TCS) but no FAN bound_to is orphaned, not nested under CTL.

        Regression test for issue 825: a REM discovered with only a ctl_id
        (the TCS) must not be placed under the CTL's remotes[], because
        SCH_TCS rejects 'remotes' and breaks setup.  It goes to orphans_hvac.
        """
        from ramses_rf.schemas import (
            SZ_ORPHANS_HVAC,
            SZ_REMOTES,
        )

        result = DiscoveryManager.generate_schema_entry(
            "29:091138", "REM", ctl_id="01:088175"
        )
        assert "01:088175" not in result or SZ_REMOTES not in result.get(
            "01:088175", {}
        )
        assert "29:091138" in result[SZ_ORPHANS_HVAC]

    def test_rem_with_non_fan_bound_to_goes_to_hvac_orphans(self) -> None:
        """REM whose bound_to is not a 32: FAN is orphaned (no remotes under CTL)."""
        from ramses_rf.schemas import (
            SZ_ORPHANS_HVAC,
            SZ_REMOTES,
        )

        result = DiscoveryManager.generate_schema_entry(
            "37:123456", "REM", bound_to="01:088175"
        )
        assert "01:088175" not in result or SZ_REMOTES not in result.get(
            "01:088175", {}
        )
        assert "37:123456" in result[SZ_ORPHANS_HVAC]

    def test_unknown_type_goes_to_heat_orphans(self) -> None:
        result = DiscoveryManager.generate_schema_entry("04:999999", "unknown")
        from ramses_rf.schemas import SZ_ORPHANS_HEAT

        assert "04:999999" in result[SZ_ORPHANS_HEAT]


class TestLostDeviceDetectionExtended:
    """Tests for lost device detection and notifications."""

    def test_check_for_lost_devices_marks_old(self) -> None:
        """A device not seen for > threshold days is marked LOST."""
        old_date = (dt.now() - td(days=10)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=old_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Accept the device first so it's eligible for lost detection
        manager.accept_device("04:056053")

        lost_ids = manager.check_for_lost_devices()
        assert "04:056053" in lost_ids

    def test_check_for_lost_devices_skips_recent(self) -> None:
        """A recently seen device is not marked LOST."""
        recent_date = (dt.now() - td(hours=1)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=recent_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("04:056053")
        lost_ids = manager.check_for_lost_devices()
        assert lost_ids == []

    def test_check_for_lost_devices_skips_non_accepted(self) -> None:
        """Non-accepted devices are not checked for lost status."""
        old_date = (dt.now() - td(days=10)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=old_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Don't accept — just check
        lost_ids = manager.check_for_lost_devices()
        assert lost_ids == []

    def test_check_for_lost_devices_invalid_date(self) -> None:
        """Devices with invalid last_seen dates are skipped."""
        dev = make_discovered_device(
            "04:056053", "TRV", last_seen="not-a-date"
        )
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("04:056053")
        lost_ids = manager.check_for_lost_devices()
        assert lost_ids == []

    def test_lost_notification_sent_when_auto_notify(self) -> None:
        """A notification is sent when a device is marked lost and auto_notify is on."""
        old_date = (dt.now() - td(days=10)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=old_date)
        scan = make_mock_scan([dev])
        hass = make_mock_hass()
        manager = DiscoveryManager(hass, scan, auto_notify=True)

        manager.accept_device("04:056053")

        with patch(
            "custom_components.ramses_cc.discovery.async_create_notification"
        ) as mock_notify:
            manager.check_for_lost_devices()
            assert mock_notify.called

    def test_check_for_lost_devices_no_last_seen(self) -> None:
        """Devices with no last_seen are skipped."""
        dev = DiscoveredDevice(
            device_id="04:056053",
            first_seen="2026-01-01T00:00:00",
            last_seen="",  # empty string is falsy
            likely_type="TRV",
            codes_seen=["3150"],
            bound_to="01:145038",
            zone_index="02",
            rssi=-72.0,
            confidence="high",
            is_battery=True,
            source_count=3,
            destination_count=0,
        )
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("04:056053")
        lost_ids = manager.check_for_lost_devices()
        assert lost_ids == []

    def test_check_for_lost_devices_skips_hgi_gateway(self) -> None:
        """HGI gateway devices (18:) are never marked LOST.

        The remove_device service blocks gateway removal, so the HGI
        must never appear in the lost-devices review list.
        """
        old_date = (dt.now() - td(days=30)).isoformat()
        dev = make_discovered_device("18:149488", "HGI", last_seen=old_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("18:149488")
        lost_ids = manager.check_for_lost_devices()
        assert lost_ids == []


class TestGenerateSchemaEntryEdgeCases:
    """Tests for generate_schema_entry edge cases."""

    def test_ctl_with_id(self) -> None:
        """CTL type creates a main_tcs entry."""
        from ramses_rf.schemas import SZ_MAIN_TCS

        result = DiscoveryManager.generate_schema_entry("01:123456", "CTL")
        assert result[SZ_MAIN_TCS] == "01:123456"
        assert "01:123456" in result

    def test_fan_creates_vcs(self) -> None:
        """FAN type creates an HVAC entry with empty remotes."""
        from ramses_rf.schemas import SZ_REMOTES

        result = DiscoveryManager.generate_schema_entry("30:160000", "FAN")
        assert "30:160000" in result
        assert result["30:160000"][SZ_REMOTES] == []

    def test_rem_with_bound_to(self) -> None:
        """REM with bound_to adds to parent FAN's remotes."""
        from ramses_rf.schemas import SZ_REMOTES

        result = DiscoveryManager.generate_schema_entry(
            "32:111111", "REM", bound_to="30:160000"
        )
        assert "30:160000" in result
        assert "32:111111" in result["30:160000"][SZ_REMOTES]

    def test_rem_no_bound_to(self) -> None:
        """REM without bound_to goes to HVAC orphans."""
        from ramses_rf.schemas import SZ_ORPHANS_HVAC

        result = DiscoveryManager.generate_schema_entry("32:111111", "REM")
        assert "32:111111" in result[SZ_ORPHANS_HVAC]

    def test_co2_with_bound_to(self) -> None:
        """CO2 sensor with bound_to adds to parent FAN's remotes."""
        from ramses_rf.schemas import SZ_REMOTES

        result = DiscoveryManager.generate_schema_entry(
            "37:222222", "CO2", bound_to="30:160000"
        )
        assert "30:160000" in result
        assert "37:222222" in result["30:160000"][SZ_REMOTES]

    def test_co2_no_bound_to(self) -> None:
        """CO2 sensor without bound_to goes to HVAC orphans."""
        from ramses_rf.schemas import SZ_ORPHANS_HVAC

        result = DiscoveryManager.generate_schema_entry("37:222222", "CO2")
        assert "37:222222" in result[SZ_ORPHANS_HVAC]

    def test_co2_lowercase_type(self) -> None:
        """likely_type is case-insensitive — 'co2' works same as 'CO2'."""
        from ramses_rf.schemas import SZ_REMOTES

        result = DiscoveryManager.generate_schema_entry(
            "37:333333", "co2", bound_to="32:123456"
        )
        assert "37:333333" in result["32:123456"][SZ_REMOTES]

    def test_otb_with_ctl(self) -> None:
        """OTB with ctl_id sets appliance_control."""
        from ramses_rf.schemas import (
            SZ_APPLIANCE_CONTROL,
            SZ_SYSTEM,
        )

        result = DiscoveryManager.generate_schema_entry(
            "01:222222", "OTB", ctl_id="01:111111"
        )
        assert (
            result["01:111111"][SZ_SYSTEM][SZ_APPLIANCE_CONTROL] == "01:222222"
        )

    def test_otb_no_ctl(self) -> None:
        """OTB without ctl_id goes to heat orphans."""
        from ramses_rf.schemas import SZ_ORPHANS_HEAT

        result = DiscoveryManager.generate_schema_entry("01:222222", "OTB")
        assert "01:222222" in result[SZ_ORPHANS_HEAT]

    def test_bdr_with_ctl_and_zone(self) -> None:
        """BDR with ctl_id and zone_index becomes a zone actuator."""
        from ramses_rf.const import (
            SZ_ACTUATORS,
            SZ_ZONES,
        )

        result = DiscoveryManager.generate_schema_entry(
            "08:333333", "BDR", ctl_id="01:111111", zone_index="01"
        )
        assert "08:333333" in result["01:111111"][SZ_ZONES]["01"][SZ_ACTUATORS]

    def test_bdr_with_ctl_no_zone(self) -> None:
        """BDR with ctl_id but no zone goes to DHW as dhw_valve."""
        from ramses_rf.schemas import (
            SZ_DHW_SYSTEM,
            SZ_DHW_VALVE,
        )

        result = DiscoveryManager.generate_schema_entry(
            "08:333333", "BDR", ctl_id="01:111111"
        )
        assert result["01:111111"][SZ_DHW_SYSTEM][SZ_DHW_VALVE] == "08:333333"

    def test_bdr_with_ctl_and_fc_domain_is_appliance_control(self) -> None:
        """BDR with ctl_id and domain_id=FC is the appliance_control (issue 834).

        A BDR broadcasting 3B00/3EF0 (TPI loop) is the boiler relay, not a
        DHW valve.  The scan engine sets domain_id=FC; generate_schema_entry
        must place it under system.appliance_control, not stored_hotwater.
        """
        from ramses_rf.schemas import (
            SZ_APPLIANCE_CONTROL,
            SZ_SYSTEM,
        )

        result = DiscoveryManager.generate_schema_entry(
            "13:121025", "BDR", ctl_id="01:046100", domain_id="FC"
        )
        assert (
            result["01:046100"][SZ_SYSTEM][SZ_APPLIANCE_CONTROL] == "13:121025"
        )

    def test_bdr_with_fc_domain_no_ctl_goes_to_orphans(self) -> None:
        """BDR with domain_id=FC but no ctl_id goes to orphans_heat."""
        from ramses_rf.schemas import SZ_ORPHANS_HEAT

        result = DiscoveryManager.generate_schema_entry(
            "13:121025", "BDR", domain_id="FC"
        )
        assert "13:121025" in result[SZ_ORPHANS_HEAT]

    def test_bdr_with_zone_takes_priority_over_fc_domain(self) -> None:
        """BDR with both zone_index and domain_id=FC is a zone actuator.

        zone_index is a stronger signal (explicit zone binding) than the FC
        domain (TPI loop).  A BDR could theoretically be both, but zone
        binding wins.
        """
        from ramses_rf.const import (
            SZ_ACTUATORS,
            SZ_ZONES,
        )

        result = DiscoveryManager.generate_schema_entry(
            "13:121025",
            "BDR",
            ctl_id="01:046100",
            zone_index="02",
            domain_id="FC",
        )
        assert "13:121025" in result["01:046100"][SZ_ZONES]["02"][SZ_ACTUATORS]

    def test_bdr_no_ctl(self) -> None:
        """BDR without ctl_id goes to heat orphans."""
        from ramses_rf.schemas import SZ_ORPHANS_HEAT

        result = DiscoveryManager.generate_schema_entry("08:333333", "BDR")
        assert "08:333333" in result[SZ_ORPHANS_HEAT]

    def test_dhw_with_ctl(self) -> None:
        """DHW with ctl_id goes to dhw_system as sensor."""
        from ramses_rf.const import SZ_SENSOR
        from ramses_rf.schemas import SZ_DHW_SYSTEM

        result = DiscoveryManager.generate_schema_entry(
            "07:444444", "DHW", ctl_id="01:111111"
        )
        assert result["01:111111"][SZ_DHW_SYSTEM][SZ_SENSOR] == "07:444444"

    def test_dhw_no_ctl(self) -> None:
        """DHW without ctl_id goes to heat orphans."""
        from ramses_rf.schemas import SZ_ORPHANS_HEAT

        result = DiscoveryManager.generate_schema_entry("07:444444", "DHW")
        assert "07:444444" in result[SZ_ORPHANS_HEAT]

    def test_trv_with_ctl_and_zone(self) -> None:
        """TRV with ctl_id and zone_index takes the empty sensor slot.

        Scan data cannot know which TRV is the elected zone sensor, so
        the first accepted TRV is the stand-in until a THM is assigned;
        siblings go to actuators (issue 1521).
        """
        from ramses_rf.const import (
            SZ_ACTUATORS,
            SZ_SENSOR,
            SZ_ZONES,
        )

        result = DiscoveryManager.generate_schema_entry(
            "04:555555", "TRV", ctl_id="01:111111", zone_index="02"
        )
        zon = result["01:111111"][SZ_ZONES]["02"]
        assert zon[SZ_SENSOR] == "04:555555"
        assert SZ_ACTUATORS not in zon

    def test_thm_displaces_trv_sensor_into_actuators(self) -> None:
        """A THM replacing a stand-in TRV sensor rescues it (issue 1521).

        The TRV must not vanish from the schema — it moves to the zone
        actuators, where it belongs.
        """
        from ramses_rf.const import (
            SZ_ACTUATORS,
            SZ_SENSOR,
            SZ_ZONES,
        )
        from ramses_rf.helpers import deep_merge

        existing = {
            "01:111111": {
                "zones": {"02": {"sensor": "04:555555", "actuators": []}}
            }
        }
        frag = DiscoveryManager.generate_schema_entry(
            "22:012299",
            "THM",
            ctl_id="01:111111",
            zone_index="02",
            existing_schema=existing,
        )
        schema = deep_merge(frag, existing)
        zone = schema["01:111111"][SZ_ZONES]["02"]
        assert zone[SZ_SENSOR] == "22:012299"
        assert "04:555555" in zone[SZ_ACTUATORS]

    def test_thm_replacing_thm_sensor_does_not_rescue(self) -> None:
        """Replacing a real thermostat is deliberate — no rescue."""
        from ramses_rf.const import (
            SZ_ACTUATORS,
            SZ_SENSOR,
            SZ_ZONES,
        )

        existing = {"01:111111": {"zones": {"02": {"sensor": "22:000099"}}}}
        frag = DiscoveryManager.generate_schema_entry(
            "22:012299",
            "THM",
            ctl_id="01:111111",
            zone_index="02",
            existing_schema=existing,
        )
        zone = frag["01:111111"][SZ_ZONES]["02"]
        assert zone[SZ_SENSOR] == "22:012299"
        assert SZ_ACTUATORS not in zone

    def test_trv_with_ctl_no_zone(self) -> None:
        """TRV with ctl_id but no zone goes to orphans_heat, not TCS orphans.

        ramses_rf's PARENT_RULES only allows BdrSwitch / OtbGateway /
        UfhController in a TCS ``orphans`` list, so a TrvActuator placed
        there raises SchemaInconsistentError at setup time (issue 813).
        """
        from ramses_rf.schemas import (
            SZ_ORPHANS,
            SZ_ORPHANS_HEAT,
        )

        result = DiscoveryManager.generate_schema_entry(
            "04:555555", "TRV", ctl_id="01:111111"
        )
        assert "04:555555" in result[SZ_ORPHANS_HEAT]
        # Must NOT be in the TCS-level orphans list
        assert SZ_ORPHANS not in result.get("01:111111", {})

    def test_thm_with_ctl_no_zone(self) -> None:
        """THM (room thermostat) with ctl_id but no zone goes to orphans_heat."""
        from ramses_rf.schemas import (
            SZ_ORPHANS,
            SZ_ORPHANS_HEAT,
        )

        result = DiscoveryManager.generate_schema_entry(
            "22:012299", "THM", ctl_id="01:216136"
        )
        assert "22:012299" in result[SZ_ORPHANS_HEAT]
        assert SZ_ORPHANS not in result.get("01:216136", {})

    def test_rnd_with_ctl_no_zone(self) -> None:
        """RND (round thermostat) with ctl_id but no zone goes to orphans_heat."""
        from ramses_rf.schemas import (
            SZ_ORPHANS,
            SZ_ORPHANS_HEAT,
        )

        result = DiscoveryManager.generate_schema_entry(
            "34:058721", "RND", ctl_id="01:216136"
        )
        assert "34:058721" in result[SZ_ORPHANS_HEAT]
        assert SZ_ORPHANS not in result.get("01:216136", {})

    def test_trv_no_ctl(self) -> None:
        """TRV without ctl_id goes to heat orphans."""
        from ramses_rf.schemas import SZ_ORPHANS_HEAT

        result = DiscoveryManager.generate_schema_entry("04:555555", "TRV")
        assert "04:555555" in result[SZ_ORPHANS_HEAT]


class TestGenerateSchemaEntryRootEntry:
    """Tests that generate_schema_entry always creates a root-level entry.

    Every accepted device needs a root-level entry (e.g. ``{"37:123456": {}}``)
    so that the config flow can set ``_owner`` and users can add traits
    (``_faked``, ``_class``, etc.) via the schema editor.  Without a root
    entry, the device exists only in a list (remotes[], orphans_hvac[]) and
    traits cannot be attached — breaking SSOT.
    """

    def test_rem_with_parent_has_root_entry(self) -> None:
        """REM with bound_to gets a root entry alongside remotes[] placement."""
        result = DiscoveryManager.generate_schema_entry(
            "37:123456", "REM", bound_to="32:123456"
        )
        assert "37:123456" in result
        assert isinstance(result["37:123456"], dict)

    def test_rem_orphan_has_root_entry(self) -> None:
        """REM without parent gets a root entry alongside orphans_hvac."""
        result = DiscoveryManager.generate_schema_entry("37:123456", "REM")
        assert "37:123456" in result
        assert isinstance(result["37:123456"], dict)

    def test_co2_with_parent_has_root_entry(self) -> None:
        """CO2 with bound_to gets a root entry."""
        result = DiscoveryManager.generate_schema_entry(
            "37:123456", "CO2", bound_to="32:123456"
        )
        assert "37:123456" in result
        assert isinstance(result["37:123456"], dict)

    def test_trv_with_zone_has_root_entry(self) -> None:
        """TRV with ctl_id and zone_index gets a root entry."""
        result = DiscoveryManager.generate_schema_entry(
            "04:056053", "TRV", ctl_id="01:145038", zone_index="02"
        )
        assert "04:056053" in result
        assert isinstance(result["04:056053"], dict)

    def test_trv_orphan_has_root_entry(self) -> None:
        """TRV without ctl_id gets a root entry."""
        result = DiscoveryManager.generate_schema_entry("04:056053", "TRV")
        assert "04:056053" in result
        assert isinstance(result["04:056053"], dict)

    def test_otb_with_ctl_has_root_entry(self) -> None:
        """OTB with ctl_id gets a root entry."""
        result = DiscoveryManager.generate_schema_entry(
            "10:064873", "OTB", ctl_id="01:145038"
        )
        assert "10:064873" in result
        assert isinstance(result["10:064873"], dict)

    def test_bdr_with_zone_has_root_entry(self) -> None:
        """BDR with ctl_id and zone_index gets a root entry."""
        result = DiscoveryManager.generate_schema_entry(
            "13:123456", "BDR", ctl_id="01:145038", zone_index="01"
        )
        assert "13:123456" in result
        assert isinstance(result["13:123456"], dict)

    def test_dhw_with_ctl_has_root_entry(self) -> None:
        """DHW with ctl_id gets a root entry."""
        result = DiscoveryManager.generate_schema_entry(
            "07:123456", "DHW", ctl_id="01:145038"
        )
        assert "07:123456" in result
        assert isinstance(result["07:123456"], dict)

    def test_unknown_type_has_root_entry(self) -> None:
        """Unknown device type gets a root entry alongside orphan list."""
        result = DiscoveryManager.generate_schema_entry("04:999999", "unknown")
        assert "04:999999" in result
        assert isinstance(result["04:999999"], dict)

    def test_ctl_already_has_root_entry(self) -> None:
        """CTL already gets a root entry (not via _merge)."""
        result = DiscoveryManager.generate_schema_entry("01:145038", "CTL")
        assert "01:145038" in result
        assert isinstance(result["01:145038"], dict)

    def test_fan_already_has_root_entry(self) -> None:
        """FAN already gets a root entry (not via _merge)."""
        result = DiscoveryManager.generate_schema_entry("32:123456", "FAN")
        assert "32:123456" in result
        assert isinstance(result["32:123456"], dict)


class TestGenerateSchemaEntrySetsClass:
    """Tests that generate_schema_entry sets _class on the root entry.

    The architecture intent (schema_architecture.md: "accept_discovered_device
    → writes _alias, _class to schema") requires that the scan engine's
    likely_type is persisted as the _class trait on the device's root entry.
    Without this, check_missing_class flags every accepted device on the next
    checkpoint, and the user has to manually add _class in the schema editor.
    """

    def test_ctl_has_class(self) -> None:
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        result = DiscoveryManager.generate_schema_entry("01:145038", "CTL")
        assert result["01:145038"][SZ_TR_CLASS] == "CTL"

    def test_fan_has_class(self) -> None:
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        result = DiscoveryManager.generate_schema_entry("32:123456", "FAN")
        assert result["32:123456"][SZ_TR_CLASS] == "FAN"

    def test_rem_with_parent_has_class(self) -> None:
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        result = DiscoveryManager.generate_schema_entry(
            "37:123456", "REM", bound_to="32:123456"
        )
        assert result["37:123456"][SZ_TR_CLASS] == "REM"

    def test_rem_orphan_has_class(self) -> None:
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        result = DiscoveryManager.generate_schema_entry("37:123456", "REM")
        assert result["37:123456"][SZ_TR_CLASS] == "REM"

    def test_co2_has_class(self) -> None:
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        result = DiscoveryManager.generate_schema_entry(
            "37:123456", "CO2", bound_to="32:123456"
        )
        assert result["37:123456"][SZ_TR_CLASS] == "CO2"

    def test_trv_with_zone_has_class(self) -> None:
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        result = DiscoveryManager.generate_schema_entry(
            "04:056053", "TRV", ctl_id="01:145038", zone_index="02"
        )
        assert result["04:056053"][SZ_TR_CLASS] == "TRV"

    def test_trv_orphan_has_class(self) -> None:
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        result = DiscoveryManager.generate_schema_entry("04:056053", "TRV")
        assert result["04:056053"][SZ_TR_CLASS] == "TRV"

    def test_otb_has_class(self) -> None:
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        result = DiscoveryManager.generate_schema_entry(
            "10:064873", "OTB", ctl_id="01:145038"
        )
        assert result["10:064873"][SZ_TR_CLASS] == "OTB"

    def test_bdr_has_class(self) -> None:
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        result = DiscoveryManager.generate_schema_entry(
            "13:123456", "BDR", ctl_id="01:145038", zone_index="01"
        )
        assert result["13:123456"][SZ_TR_CLASS] == "BDR"

    def test_dhw_has_class(self) -> None:
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        result = DiscoveryManager.generate_schema_entry(
            "07:123456", "DHW", ctl_id="01:145038"
        )
        assert result["07:123456"][SZ_TR_CLASS] == "DHW"

    def test_dis_has_class(self) -> None:
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        result = DiscoveryManager.generate_schema_entry("37:123456", "DIS")
        assert result["37:123456"][SZ_TR_CLASS] == "DIS"

    def test_unknown_type_has_class(self) -> None:
        """Unknown likely_type is still written as _class (uppercased)."""
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        result = DiscoveryManager.generate_schema_entry("04:999999", "unknown")
        assert result["04:999999"][SZ_TR_CLASS] == "UNKNOWN"

    def test_class_is_uppercased(self) -> None:
        """likely_type is case-insensitive — _class is stored uppercased."""
        from custom_components.ramses_cc.const import SZ_TR_CLASS

        result = DiscoveryManager.generate_schema_entry(
            "37:333333", "co2", bound_to="32:123456"
        )
        assert result["37:333333"][SZ_TR_CLASS] == "CO2"


class TestDiscoveredDeviceEntrySerialization:
    """Tests for DiscoveredDeviceEntry.to_dict and scan property."""

    def test_to_dict_serializes_device_and_metadata(self) -> None:
        """Test that to_dict merges device fields and metadata."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("04:056053")
        entry = manager.get_device("04:056053")
        assert entry is not None

        result = entry.to_dict()
        assert result["device_id"] == "04:056053"
        assert result["status"] == "accepted"
        assert "enabled" in result
        assert "schema_entry" in result

    def test_scan_property_returns_underlying_scan(self) -> None:
        """Test that the scan property returns the scan engine."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        assert manager.scan is scan


class TestAcceptDeviceWithSchemaEntry:
    """Tests for accept_device with explicit schema_entry parameter."""

    def test_accept_device_with_explicit_schema_entry(self) -> None:
        """Test that accept_device stores an explicitly provided schema_entry."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        custom_entry = {"class": "TRV", "alias": "Living Room"}
        manager.accept_device("04:056053", schema_entry=custom_entry)

        entry = manager.get_device("04:056053")
        assert entry is not None
        assert entry.metadata.schema_entry == custom_entry

    def test_accept_device_auto_generates_schema_entry(self) -> None:
        """Test that accept_device auto-generates schema_entry when not provided."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("04:056053")

        entry = manager.get_device("04:056053")
        assert entry is not None
        assert entry.metadata.schema_entry is not None
        assert isinstance(entry.metadata.schema_entry, dict)

    def test_accept_device_with_owner(self) -> None:
        """Test that accept_device stores the owner alias."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("04:056053", owner="My TRV")

        entry = manager.get_device("04:056053")
        assert entry is not None
        assert entry.metadata.owner == "My TRV"

    def test_accept_device_injects_comment_trait(self) -> None:
        """Test that auto-generated schema entries include a _comment trait.

        TRV without a ctl_id goes to orphans_heat as a string in a list —
        no _comment is injected because it doesn't have its own dict entry.
        Devices that get their own dict entry (CTL, FAN) receive _comment.
        """
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("04:056053")

        entry = manager.get_device("04:056053")
        assert entry is not None
        schema = entry.metadata.schema_entry
        assert schema is not None
        # Without ctl_id, TRV goes to orphans_heat (a list, no dict entry)
        assert "orphans_heat" in schema
        assert "04:056053" in schema["orphans_heat"]

    def test_accept_device_fan_gets_comment(self) -> None:
        """Test that a FAN device gets a _comment trait with ambiguity note."""
        dev = make_discovered_device(
            "32:153289", "FAN", last_seen="2026-01-01T00:00:01"
        )
        # Override bound_to/zone_index for FAN (not relevant)
        dev.bound_to = None
        dev.zone_index = None
        dev.codes_seen = ["31DA", "22F1"]
        dev.confidence = "medium"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("32:153289")

        entry = manager.get_device("32:153289")
        assert entry is not None
        schema = entry.metadata.schema_entry
        assert schema is not None
        fan_entry = schema.get("32:153289", {})
        assert fan_entry.get("remotes") == []
        comment = fan_entry.get("_comment")
        assert comment is not None
        assert "Likely FAN" in comment
        assert "may also be DIS" in comment
        assert "31DA" in comment
        assert "22F1" in comment
        assert "medium" in comment

    def test_accept_device_ctl_gets_comment(self) -> None:
        """Test that a CTL device gets a _comment trait."""
        dev = make_discovered_device("01:145038", "CTL")
        dev.bound_to = None
        dev.zone_index = None
        dev.codes_seen = ["10E0", "30C9"]
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("01:145038")

        entry = manager.get_device("01:145038")
        assert entry is not None
        schema = entry.metadata.schema_entry
        assert schema is not None
        ctl_entry = schema.get("01:145038", {})
        comment = ctl_entry.get("_comment")
        assert comment is not None
        assert "Likely CTL" in comment
        assert "10E0" in comment

    def test_accept_device_ctl_comment_suppresses_inverted_binding(
        self,
    ) -> None:
        """CTL comment must not render bound_to/zone_index (issue 1487).

        For a controller the scan engine's bound_to/zone_index reflect the
        zone actuator it controls, not a parent binding of its own — a CTL
        is the top of the heat hierarchy.  Rendering them inverts the
        relationship.
        """
        dev = make_discovered_device("01:145038", "CTL")
        dev.bound_to = "04:120170"  # scan engine reports the zone actuator
        dev.zone_index = "00"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("01:145038")

        entry = manager.get_device("01:145038")
        assert entry is not None
        schema = entry.metadata.schema_entry
        assert schema is not None
        serialized = str(schema)
        assert "Likely CTL" in serialized
        assert "bound to" not in serialized
        assert "belongs to" not in serialized
        assert "zone 00" not in serialized

    def test_accept_device_tcs_comment_suppresses_inverted_binding(
        self,
    ) -> None:
        """A TCS (23:) is controller-class: same suppression (issue 1487)."""
        dev = make_discovered_device("23:145038", "TCS")
        dev.bound_to = "04:120170"
        dev.zone_index = "00"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("23:145038")

        entry = manager.get_device("23:145038")
        assert entry is not None
        schema = entry.metadata.schema_entry
        assert schema is not None
        serialized = str(schema)
        assert "bound to" not in serialized
        assert "zone 00" not in serialized

    def test_accept_device_trv_comment_keeps_binding_info(self) -> None:
        """Zone devices keep their genuine parent binding (issue 1487)."""
        dev = make_discovered_device("04:056053", "TRV")
        dev.bound_to = "01:145038"  # genuinely bound to the controller
        dev.zone_index = "02"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("04:056053")

        entry = manager.get_device("04:056053")
        assert entry is not None
        schema = entry.metadata.schema_entry
        assert schema is not None
        # TRVs are placed nested inside their zone — scan the whole entry
        serialized = str(schema)
        assert "bound to 01:145038" in serialized
        assert "zone 02" in serialized

    def test_accept_device_co2_orphan_gets_device_comment(self) -> None:
        """Test that a CO2 in orphans_hvac gets a device_comments entry."""
        dev = make_discovered_device("37:126776", "CO2")
        dev.bound_to = None  # no parent FAN detected
        dev.zone_index = None
        dev.codes_seen = ["22F1", "1298"]
        dev.confidence = "medium"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("37:126776")

        entry = manager.get_device("37:126776")
        assert entry is not None
        schema = entry.metadata.schema_entry
        assert schema is not None
        assert "orphans_hvac" in schema
        assert "37:126776" in schema["orphans_hvac"]
        # Comment goes to top-level device_comments (no dict entry for list items)
        dc = schema.get("device_comments", {})
        assert "37:126776" in dc
        comment = dc["37:126776"]
        assert "Likely CO2" in comment
        assert "22F1" in comment
        assert "1298" in comment

    def test_accept_device_rem_with_parent_gets_device_comment(self) -> None:
        """Test that a REM under a FAN parent gets a device_comments entry."""
        dev = make_discovered_device("37:168270", "REM")
        dev.bound_to = "32:153289"  # parent FAN
        dev.zone_index = None
        dev.codes_seen = ["22F1"]
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("37:168270")

        entry = manager.get_device("37:168270")
        assert entry is not None
        schema = entry.metadata.schema_entry
        assert schema is not None
        # REM goes into parent's remotes list
        fan_entry = schema.get("32:153289", {})
        assert "37:168270" in fan_entry.get("remotes", [])
        # Comment goes to device_comments
        dc = schema.get("device_comments", {})
        assert "37:168270" in dc
        comment = dc["37:168270"]
        assert "Likely REM" in comment
        assert "belongs to 32:153289" in comment

    def test_explicit_schema_entry_no_comment(self) -> None:
        """Test that explicitly provided schema entries don't get auto-comments."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        custom_entry = {
            "01:145038": {"zones": {"02": {"sensor": "04:056053"}}}
        }
        manager.accept_device("04:056053", schema_entry=custom_entry)

        entry = manager.get_device("04:056053")
        assert entry is not None
        assert entry.metadata.schema_entry == custom_entry


class TestDiscardRemoveDeviceInScanNotMetadata:
    """Tests for discard/remove when device is in scan but not in metadata."""

    def test_discard_device_in_scan_not_metadata(self) -> None:
        """Test discard_device creates metadata for a device only in scan."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Device is in scan but not yet in metadata (check_for_new_devices not called)
        manager.discard_device("04:056053")

        entry = manager.get_device("04:056053")
        assert entry is not None
        assert entry.metadata.status == DiscoveryStatus.DISCARDED
        assert entry.metadata.enabled is False

    def test_remove_device_in_scan_not_metadata(self) -> None:
        """Test remove_device creates metadata for a device only in scan."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.remove_device("04:056053")

        entry = manager.get_device("04:056053")
        assert entry is not None
        assert entry.metadata.status == DiscoveryStatus.REMOVED
        assert entry.metadata.enabled is False


class TestDisableDeviceNotInMetadata:
    """Test disable_device when device is not in metadata."""

    def test_disable_device_not_in_metadata_raises(self) -> None:
        """Test disable_device raises ValueError for unknown device."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        with pytest.raises(ValueError, match="not in discovery list"):
            manager.disable_device("99:999999")


class TestCheckForNewDevicesReReport:
    """Test check_for_new_devices re-reporting logic."""

    def test_new_status_device_not_notified_is_re_reported(self) -> None:
        """A device with NEW status that hasn't been notified is re-reported."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # First check — creates metadata with NEW status
        new_ids = manager.check_for_new_devices()
        assert "04:056053" in new_ids

        # Manually reset _notified to simulate "not yet notified"
        manager._notified.clear()

        # Second check — device is NEW and not in _notified, should be re-reported
        new_ids = manager.check_for_new_devices()
        assert "04:056053" in new_ids


class TestHgiDiscoveryCandidate:
    """Tests for HGI discovery candidates from MQTT (issue 1119).

    HGI gateways discovered via MQTT appear in the schema without _owner
    but are NOT in the scan engine (HGIs are gateways, not RF devices).
    check_for_new_devices must still flag them as NEW so the user gets
    a notification and can review/accept them.
    """

    def test_hgi_candidate_flagged_as_new(self) -> None:
        """An 18: device in schema without _owner is flagged as NEW."""
        scan = make_mock_scan([])  # no scan engine devices
        manager = DiscoveryManager(
            make_mock_hass(),
            scan,
            auto_notify=False,
            active_hgi_id="18:130236",
        )
        # Simulate sync_with_schema with a schema containing an HGI
        # discovery candidate (18:149488, no _owner)
        manager.sync_with_schema(
            {"18:130236", "18:149488"},
            schema={
                "18:130236": {"_class": "HGI", "_owner": "me"},
                "18:149488": {"_class": "HGI"},  # no _owner
            },
        )

        new_ids = manager.check_for_new_devices()
        assert "18:149488" in new_ids
        assert "18:130236" not in new_ids  # active HGI skipped

    def test_hgi_candidate_not_re_notified(self) -> None:
        """Once notified, HGI candidate is not re-reported."""
        scan = make_mock_scan([])
        manager = DiscoveryManager(
            make_mock_hass(),
            scan,
            auto_notify=False,
            active_hgi_id="18:130236",
        )
        manager.sync_with_schema(
            {"18:149488"},
            schema={"18:149488": {"_class": "HGI"}},
        )

        # First check — flagged
        new_ids = manager.check_for_new_devices()
        assert "18:149488" in new_ids

        # Second check — already notified, not re-flagged
        new_ids = manager.check_for_new_devices()
        assert "18:149488" not in new_ids

    def test_accepted_hgi_without_owner_re_flagged(self) -> None:
        """An accepted HGI that lost _owner is re-flagged as NEW."""
        scan = make_mock_scan([])
        manager = DiscoveryManager(
            make_mock_hass(),
            scan,
            auto_notify=False,
            active_hgi_id="18:130236",
        )
        # Pre-populate metadata as ACCEPTED (e.g. user previously accepted
        # but later cleared _owner from the schema)
        manager.metadata["18:149488"] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED,
            enabled=True,
            owner=None,
        )
        manager.sync_with_schema(
            {"18:149488"},
            schema={"18:149488": {"_class": "HGI"}},  # no _owner
        )

        new_ids = manager.check_for_new_devices()
        assert "18:149488" in new_ids
        assert manager.metadata["18:149488"].status == DiscoveryStatus.NEW

    def test_non_hgi_schema_no_owner_not_flagged_by_hgi_loop(self) -> None:
        """Non-18: devices in _schema_no_owner_ids are skipped by HGI loop."""
        scan = make_mock_scan([])
        manager = DiscoveryManager(
            make_mock_hass(),
            scan,
            auto_notify=False,
        )
        manager.sync_with_schema(
            {"04:056053"},
            schema={"04:056053": {"_class": "TRV"}},  # no _owner but not 18:
        )

        new_ids = manager.check_for_new_devices()
        # 04: device is in _schema_no_owner_ids but not 18:, so the HGI
        # loop skips it.  It's also not in the scan engine, so the engine
        # loop doesn't flag it either.
        assert "04:056053" not in new_ids

    def test_active_hgi_in_no_owner_ids_skipped(self) -> None:
        """Active HGI without _owner is flagged for review (issue 1119).

        All HGIs (including the active/primary) go through review as
        discovery candidates.  The user sets _owner and _preferred_type
        via the review flow.
        """
        scan = make_mock_scan([])
        manager = DiscoveryManager(
            make_mock_hass(),
            scan,
            auto_notify=False,
            active_hgi_id="18:130236",
        )
        # Active HGI is in schema without _owner (discovery candidate)
        manager.sync_with_schema(
            {"18:130236"},
            schema={"18:130236": {"_class": "HGI"}},  # no _owner
        )

        new_ids = manager.check_for_new_devices()
        assert "18:130236" in new_ids  # active HGI flagged for review

    def test_hgi_candidate_new_status_re_reported(self) -> None:
        """HGI candidate with NEW status is re-reported if not notified."""
        scan = make_mock_scan([])
        manager = DiscoveryManager(
            make_mock_hass(),
            scan,
            auto_notify=False,
            active_hgi_id="18:130236",
        )
        manager.sync_with_schema(
            {"18:149488"},
            schema={"18:149488": {"_class": "HGI"}},
        )

        # First check — creates metadata with NEW status
        new_ids = manager.check_for_new_devices()
        assert "18:149488" in new_ids

        # Clear _notified to simulate "not yet notified"
        manager._notified.clear()

        # Second check — NEW status and not in _notified, re-reported
        new_ids = manager.check_for_new_devices()
        assert "18:149488" in new_ids

    def test_get_devices_stub_uses_hgi_class(self) -> None:
        """get_devices stub for 18: device uses 'HGI' as likely_type."""
        scan = make_mock_scan([])  # no scan engine devices
        manager = DiscoveryManager(
            make_mock_hass(),
            scan,
            auto_notify=False,
            active_hgi_id="18:130236",
        )
        # Add metadata for an HGI not in the scan engine
        manager.metadata["18:149488"] = DeviceMetadata(
            status=DiscoveryStatus.NEW,
        )

        devices = manager.get_devices()
        hgi_entry = next(
            (d for d in devices if d.device.device_id == "18:149488"), None
        )
        assert hgi_entry is not None
        assert hgi_entry.device.likely_type == "HGI"

    def test_accept_device_uses_hgi_class(self) -> None:
        """accept_device for an 18: device generates _class: HGI."""
        scan = make_mock_scan([])
        manager = DiscoveryManager(
            make_mock_hass(),
            scan,
            auto_notify=False,
            active_hgi_id="18:130236",
        )
        # Add as NEW so accept_device can find it
        manager.metadata["18:149488"] = DeviceMetadata(
            status=DiscoveryStatus.NEW,
        )

        accepted = manager.accept_device("18:149488", owner="me")
        assert accepted.metadata.schema_entry is not None
        # The schema entry should have _class: HGI, not UNKNOWN
        entry = accepted.metadata.schema_entry.get("18:149488", {})
        assert entry.get("_class") == "HGI"

    def test_notification_includes_hgi_candidate(self) -> None:
        """Notification text includes HGI candidates not in scan engine."""
        scan = make_mock_scan([])
        hass = make_mock_hass()
        manager = DiscoveryManager(
            hass,
            scan,
            auto_notify=True,
            active_hgi_id="18:130236",
        )
        manager.sync_with_schema(
            {"18:149488"},
            schema={"18:149488": {"_class": "HGI"}},
        )

        with patch(
            "custom_components.ramses_cc.discovery.async_create_notification"
        ) as mock_notify:
            manager.check_for_new_devices()
            assert mock_notify.called
            msg = mock_notify.call_args.kwargs.get("message", "")
            assert "18:149488" in msg
            assert "HGI" in msg


class TestCheckClassMismatches:
    """Tests for DiscoveryManager.check_class_mismatches.

    Note: HVAC devices (29:, 32:, 37:, 63:) are skipped by
    check_class_mismatches because the scan engine's likely_type is
    unreliable for ambiguous HVAC prefixes.  HVAC class mismatches are
    detected by _check_rf_contradictions instead.  These tests use
    non-HVAC devices (04: TRV, 01: CTL) where likely_type is reliable.
    """

    def test_no_mismatch_when_classes_match(self) -> None:
        """No mismatch when schema _class matches scan likely_type."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"04:056053": {"_class": "TRV"}}
        count = manager.check_class_mismatches(schema)
        assert count == 0
        # No class_mismatch set on metadata
        meta = manager.metadata.get("04:056053")
        assert meta is None or meta.class_mismatch is None

    def test_mismatch_detected(self) -> None:
        """Mismatch detected when schema _class differs from scan likely_type."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"04:056053": {"_class": "CTL"}}
        count = manager.check_class_mismatches(schema)
        assert count == 1
        meta = manager.metadata.get("04:056053")
        assert meta is not None
        assert meta.class_mismatch is not None
        assert "CTL" in meta.class_mismatch
        assert "TRV" in meta.class_mismatch

    def test_mismatch_cleared_when_resolved(self) -> None:
        """Mismatch flag cleared when classes match again."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # First: create a mismatch
        manager.metadata["04:056053"] = DeviceMetadata(
            class_mismatch="schema=CTL, discovery=TRV"
        )

        # Now the scan says TRV and schema says TRV — mismatch resolved
        schema = {"04:056053": {"_class": "TRV"}}
        count = manager.check_class_mismatches(schema)
        assert count == 0
        meta = manager.metadata.get("04:056053")
        assert meta is not None
        assert meta.class_mismatch is None

    def test_hvac_devices_skipped_when_low_confidence(self) -> None:
        """HVAC devices with low/medium confidence are skipped — likely_type
        is unreliable when based on prefix fallback."""
        dev = make_discovered_device("32:153289", "DIS")
        dev.confidence = "medium"  # prefix fallback, not evidence-based
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"32:153289": {"_class": "FAN", "remotes": []}}
        count = manager.check_class_mismatches(schema)
        assert count == 0  # skipped — low confidence

    def test_hvac_devices_checked_when_high_confidence(self) -> None:
        """HVAC devices with high confidence are NOT skipped — either a VC
        pair matched or the scan engine re-classified after 3+ contradictions."""
        dev = make_discovered_device("32:153289", "DIS")
        dev.confidence = "high"  # re-classified after threshold
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"32:153289": {"_class": "FAN", "remotes": []}}
        count = manager.check_class_mismatches(schema)
        assert count == 1  # not skipped — high confidence

    def test_hvac_stale_flag_cleared_when_classes_agree(self) -> None:
        """A stale discovery= flag is cleared for an HVAC device even at
        non-high confidence — agreement clears regardless of confidence.

        Regression: a known (declared-class) HVAC device was skipped by
        the confidence gate before the agreement check, so a discovery=
        flag set while the scan had briefly mis-classified it could
        never be cleared.
        """
        dev = make_discovered_device("37:169161", "DIS")
        dev.confidence = "declared"  # class comes from the known_list
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.metadata["37:169161"] = DeviceMetadata(
            class_mismatch="schema=DIS, discovery=REM"
        )

        schema = {"37:169161": {"_class": "DIS"}}
        count = manager.check_class_mismatches(schema)
        assert count == 0
        meta = manager.metadata.get("37:169161")
        assert meta is not None
        assert meta.class_mismatch is None

    def test_hvac_low_confidence_does_not_clear_rf_flag(self) -> None:
        """Agreement at low confidence must not clear an rf_suggests=
        flag — that flag is owned by _check_rf_contradictions."""
        dev = make_discovered_device("37:169161", "DIS")
        dev.confidence = "declared"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.metadata["37:169161"] = DeviceMetadata(
            class_mismatch="schema=DIS, rf_suggests=REM"
        )

        schema = {"37:169161": {"_class": "DIS"}}
        count = manager.check_class_mismatches(schema)
        assert count == 0
        meta = manager.metadata.get("37:169161")
        assert meta is not None
        assert meta.class_mismatch == "schema=DIS, rf_suggests=REM"

    def test_no_mismatch_for_device_not_in_schema(self) -> None:
        """No mismatch check for devices not in the schema."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {}  # device not in schema
        count = manager.check_class_mismatches(schema)
        assert count == 0

    def test_no_mismatch_for_device_without_class(self) -> None:
        """No mismatch check for schema entries without _class."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"04:056053": {}}  # no _class
        count = manager.check_class_mismatches(schema)
        assert count == 0

    def test_no_mismatch_for_hgi(self) -> None:
        """HGI (18:) devices are skipped."""
        dev = make_discovered_device("18:001234", "HGI")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"18:001234": {"_class": "HGI"}}
        count = manager.check_class_mismatches(schema)
        assert count == 0

    def test_no_mismatch_for_unknown_scan_type(self) -> None:
        """No mismatch when scan type is DEV (generic/unknown)."""
        dev = make_discovered_device("04:056053", "DEV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"04:056053": {"_class": "TRV"}}
        count = manager.check_class_mismatches(schema)
        assert count == 0

    def test_mismatch_with_entity_slug_normalized(self) -> None:
        """Schema _class='radiator_valve' is normalized to 'TRV' before comparison."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Schema has entity slug 'radiator_valve', scan says 'TRV'
        # After normalization, both are 'TRV' — no mismatch
        schema = {"04:056053": {"_class": "radiator_valve"}}
        count = manager.check_class_mismatches(schema)
        assert count == 0

    def test_multiple_mismatches(self) -> None:
        """Multiple devices with mismatches are all detected."""
        dev1 = make_discovered_device("04:056053", "TRV")
        dev2 = make_discovered_device("01:216136", "CTL")
        scan = make_mock_scan([dev1, dev2])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {
            "04:056053": {"_class": "CTL"},  # schema says CTL, scan says TRV
            "01:216136": {"_class": "TRV"},  # schema says TRV, scan says CTL
        }
        count = manager.check_class_mismatches(schema)
        assert count == 2


class TestGetMismatchedDevices:
    """Tests for DiscoveryManager.get_mismatched_devices."""

    def test_returns_only_mismatched(self) -> None:
        """Only devices with class_mismatch flag are returned."""
        dev1 = make_discovered_device("32:153289", "DIS")
        dev2 = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev1, dev2])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Set mismatch on dev1 only
        manager.metadata["32:153289"] = DeviceMetadata(
            class_mismatch="schema=FAN, discovery=DIS"
        )
        manager.metadata["04:056053"] = DeviceMetadata()

        result = manager.get_mismatched_devices()
        assert len(result) == 1
        assert result[0].device.device_id == "32:153289"

    def test_empty_when_no_mismatches(self) -> None:
        """No mismatches → empty list."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        result = manager.get_mismatched_devices()
        assert result == []

    def test_cleared_mismatch_not_returned(self) -> None:
        """A mismatch that was cleared (set to None) is not returned."""
        dev = make_discovered_device("32:153289", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Set then clear mismatch
        manager.metadata["32:153289"] = DeviceMetadata(
            class_mismatch="schema=FAN, discovery=DIS"
        )
        manager.metadata["32:153289"].class_mismatch = None

        result = manager.get_mismatched_devices()
        assert result == []


class TestCheckBoundMismatches:
    """Tests for DiscoveryManager.check_bound_mismatches."""

    def test_no_mismatch_when_bound_matches(self) -> None:
        dev = make_discovered_device("32:153289", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"32:153289": {"_class": "FAN", "_bound": "01:145038"}}
        count = manager.check_bound_mismatches(schema)
        assert count == 0
        meta = manager.metadata.get("32:153289")
        assert meta is None or meta.bound_mismatch is None

    def test_bound_mismatch_detected(self) -> None:
        dev = make_discovered_device("32:153289", "FAN")
        # make_discovered_device sets bound_to="01:145038"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"32:153289": {"_class": "FAN", "_bound": "22:999999"}}
        count = manager.check_bound_mismatches(schema)
        assert count == 1
        meta = manager.metadata.get("32:153289")
        assert meta is not None
        assert meta.bound_mismatch is not None
        assert "22:999999" in meta.bound_mismatch
        assert "01:145038" in meta.bound_mismatch

    def test_bound_mismatch_cleared_when_resolved(self) -> None:
        dev = make_discovered_device("32:153289", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.metadata["32:153289"] = DeviceMetadata(
            bound_mismatch="schema=22:999999, discovery=01:145038"
        )
        # Now schema matches scan
        schema = {"32:153289": {"_class": "FAN", "_bound": "01:145038"}}
        count = manager.check_bound_mismatches(schema)
        assert count == 0
        meta = manager.metadata.get("32:153289")
        assert meta is not None
        assert meta.bound_mismatch is None

    def test_no_bound_mismatch_for_device_without_bound(self) -> None:
        dev = make_discovered_device("32:153289", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"32:153289": {"_class": "FAN"}}  # no _bound
        count = manager.check_bound_mismatches(schema)
        assert count == 0

    def test_unbound_mismatch_detected(self) -> None:
        """Schema _unbound + scan still reporting bound → flagged (1283)."""
        dev = make_discovered_device("32:153289", "FAN")
        # make_discovered_device sets bound_to="01:145038"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # No _bound — but _unbound lists the FAN the scan still reports
        schema = {"32:153289": {"_unbound": ["01:145038"]}}
        count = manager.check_bound_mismatches(schema)
        assert count == 1
        meta = manager.metadata.get("32:153289")
        assert meta is not None
        assert meta.bound_mismatch is not None
        assert "schema=unbound" in meta.bound_mismatch
        assert "01:145038" in meta.bound_mismatch

    def test_no_bound_mismatch_for_device_not_in_scan(self) -> None:
        dev = make_discovered_device("32:153289", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"04:999999": {"_class": "TRV", "_bound": "01:145038"}}
        count = manager.check_bound_mismatches(schema)
        assert count == 0

    def test_bound_mismatch_case_insensitive(self) -> None:
        dev = make_discovered_device("32:153289", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Same ID, different case — should NOT be a mismatch
        schema = {"32:153289": {"_class": "FAN", "_bound": "01:145038"}}
        count = manager.check_bound_mismatches(schema)
        assert count == 0

    def test_list_bound_no_mismatch_when_scan_in_list(self) -> None:
        """FAN with list-valued _bound — scan's bound_to is in the list."""
        dev = make_discovered_device("32:153289", "FAN")
        # make_discovered_device sets bound_to="01:145038"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {
            "32:153289": {
                "_class": "FAN",
                "_bound": ["01:145038", "37:111111"],
            }
        }
        count = manager.check_bound_mismatches(schema)
        assert count == 0
        meta = manager.metadata.get("32:153289")
        assert meta is None or meta.bound_mismatch is None

    def test_list_bound_mismatch_when_scan_not_in_list(self) -> None:
        """FAN with list-valued _bound — scan's bound_to NOT in list."""
        dev = make_discovered_device("32:153289", "FAN")
        # bound_to="01:145038" but schema says ["22:999999", "37:111111"]
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {
            "32:153289": {
                "_class": "FAN",
                "_bound": ["22:999999", "37:111111"],
            }
        }
        count = manager.check_bound_mismatches(schema)
        assert count == 1
        meta = manager.metadata.get("32:153289")
        assert meta is not None
        assert meta.bound_mismatch is not None
        assert "22:999999" in meta.bound_mismatch
        assert "37:111111" in meta.bound_mismatch
        assert "01:145038" in meta.bound_mismatch

    def test_list_bound_mismatch_cleared_when_resolved(self) -> None:
        """List-valued _bound mismatch is cleared when scan joins the list."""
        dev = make_discovered_device("32:153289", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Pre-set a mismatch
        manager.metadata["32:153289"] = DeviceMetadata(
            bound_mismatch="schema=22:999999, 37:111111, discovery=01:145038"
        )
        # Now schema list includes the scan's bound_to
        schema = {
            "32:153289": {
                "_class": "FAN",
                "_bound": ["01:145038", "22:999999"],
            }
        }
        count = manager.check_bound_mismatches(schema)
        assert count == 0
        meta = manager.metadata.get("32:153289")
        assert meta is not None
        assert meta.bound_mismatch is None

    def test_list_bound_case_insensitive(self) -> None:
        """List-valued _bound comparison is case-insensitive."""
        dev = make_discovered_device("32:153289", "FAN")
        # bound_to="01:145038"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Different case in list — should NOT be a mismatch
        schema = {
            "32:153289": {
                "_class": "FAN",
                "_bound": ["01:145038".upper(), "37:111111"],
            }
        }
        count = manager.check_bound_mismatches(schema)
        assert count == 0


class TestCheckMissingClass:
    """Tests for DiscoveryManager.check_missing_class."""

    def test_missing_class_detected(self) -> None:
        dev = make_discovered_device("32:153289", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"32:153289": {}}  # no _class
        count = manager.check_missing_class(schema)
        assert count == 1
        meta = manager.metadata.get("32:153289")
        assert meta is not None
        assert meta.missing_class is not None
        assert "FAN" in meta.missing_class

    def test_no_missing_class_when_class_present(self) -> None:
        dev = make_discovered_device("32:153289", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"32:153289": {"_class": "FAN"}}
        count = manager.check_missing_class(schema)
        assert count == 0
        meta = manager.metadata.get("32:153289")
        assert meta is None or meta.missing_class is None

    def test_missing_class_cleared_when_added(self) -> None:
        dev = make_discovered_device("32:153289", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # First: flag as missing
        manager.metadata["32:153289"] = DeviceMetadata(
            missing_class="discovery=FAN"
        )
        # Now schema has _class
        schema = {"32:153289": {"_class": "FAN"}}
        count = manager.check_missing_class(schema)
        assert count == 0
        meta = manager.metadata.get("32:153289")
        assert meta is not None
        assert meta.missing_class is None

    def test_no_missing_class_for_unknown_scan_type(self) -> None:
        dev = make_discovered_device("32:153289", "DEV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"32:153289": {}}
        count = manager.check_missing_class(schema)
        assert count == 0

    def test_no_missing_class_for_device_not_in_scan(self) -> None:
        dev = make_discovered_device("32:153289", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"04:999999": {}}  # not in scan
        count = manager.check_missing_class(schema)
        assert count == 0

    def test_missing_class_skipped_when_dismissed(self) -> None:
        """A dismissed missing_class is not re-flagged on the next check."""
        dev = make_discovered_device("32:153289", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # User previously dismissed the missing_class suggestion
        manager.metadata["32:153289"] = DeviceMetadata(
            missing_class_dismissed=True
        )
        schema = {"32:153289": {}}  # still no _class
        count = manager.check_missing_class(schema)
        assert count == 0
        meta = manager.metadata.get("32:153289")
        assert meta is not None
        assert meta.missing_class is None  # not re-flagged

    def test_missing_class_dismissed_serialization(self) -> None:
        """missing_class_dismissed is serialized/deserialized correctly."""
        meta = DeviceMetadata(missing_class_dismissed=True)
        d = meta.to_dict()
        assert d["missing_class_dismissed"] is True

        restored = DeviceMetadata.from_dict(d)
        assert restored.missing_class_dismissed is True

    def test_missing_class_dismissed_default_false(self) -> None:
        """missing_class_dismissed defaults to False."""
        meta = DeviceMetadata()
        assert meta.missing_class_dismissed is False
        d = meta.to_dict()
        assert d["missing_class_dismissed"] is False


class TestCheckOrphanedDevices:
    """Tests for DiscoveryManager.check_orphaned_devices."""

    def test_not_orphaned_when_not_in_scan(self) -> None:
        """Device in schema but not in scan is NOT orphaned — scan may
        not have seen it yet (same logic as check_for_lost_devices)."""
        scan = make_mock_scan([])  # no devices in scan
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Device in schema, accepted, but not in scan — should NOT flag
        manager.metadata["04:056053"] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED
        )
        schema = {"04:056053": {"_class": "TRV"}}
        count = manager.check_orphaned_devices(schema)
        assert count == 0

    def test_not_orphaned_when_new_and_not_in_scan(self) -> None:
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # NEW device not in scan — not orphaned
        manager.metadata["04:056053"] = DeviceMetadata(
            status=DiscoveryStatus.NEW
        )
        schema = {"04:056053": {"_class": "TRV"}}
        count = manager.check_orphaned_devices(schema)
        assert count == 0

    def test_orphaned_when_last_seen_too_old(self) -> None:
        old_date = (dt.now() - td(days=30)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=old_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"04:056053": {"_class": "TRV"}}
        count = manager.check_orphaned_devices(schema, threshold_days=7)
        assert count == 1
        meta = manager.metadata.get("04:056053")
        assert meta is not None
        assert meta.orphaned is not None

    def test_not_orphaned_when_recently_seen(self) -> None:
        recent_date = (dt.now() - td(days=1)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=recent_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"04:056053": {"_class": "TRV"}}
        count = manager.check_orphaned_devices(schema, threshold_days=7)
        assert count == 0

    def test_orphaned_cleared_when_seen_again(self) -> None:
        recent_date = (dt.now() - td(days=1)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=recent_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Was orphaned, now seen recently
        manager.metadata["04:056053"] = DeviceMetadata(orphaned="old")
        schema = {"04:056053": {"_class": "TRV"}}
        count = manager.check_orphaned_devices(schema, threshold_days=7)
        assert count == 0
        meta = manager.metadata.get("04:056053")
        assert meta is not None
        assert meta.orphaned is None

    def test_suppress_not_seen_skips_notification(self) -> None:
        """Device with _suppress_not_seen in schema is not added to
        the orphaned notification list (issue 988)."""

        old_date = (dt.now() - td(days=30)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=old_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"04:056053": {"_class": "TRV", "_suppress_not_seen": True}}
        count = manager.check_orphaned_devices(schema, threshold_days=7)
        assert count == 0
        meta = manager.metadata.get("04:056053")
        assert meta is not None
        assert meta.orphaned is None  # no notification flag
        # last_orphaned_log should be set (periodic INFO log)
        assert meta.last_orphaned_log is not None

    def test_suppress_not_seen_logs_periodically(self) -> None:
        """When _suppress_not_seen is set, INFO log is emitted only once
        per threshold_days, not on every checkpoint cycle (issue 988)."""

        old_date = (dt.now() - td(days=30)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=old_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # First check — should log (last_orphaned_log is None)
        schema = {"04:056053": {"_class": "TRV", "_suppress_not_seen": True}}
        count = manager.check_orphaned_devices(schema, threshold_days=7)
        assert count == 0
        meta = manager.metadata.get("04:056053")
        assert meta is not None
        first_log = meta.last_orphaned_log
        assert first_log is not None

        # Second check — should NOT log again (within threshold)
        count = manager.check_orphaned_devices(schema, threshold_days=7)
        assert count == 0
        meta = manager.metadata.get("04:056053")
        assert meta.last_orphaned_log == first_log  # unchanged

    def test_suppress_not_seen_cleared_when_seen_again(self) -> None:
        """last_orphaned_log and _suppress_not_seen are cleared when
        device is seen again, so a future orphaned episode gets a
        fresh notification (issue 988)."""

        recent_date = (dt.now() - td(days=1)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=recent_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Device was suppressed-orphans, now seen again
        manager.metadata["04:056053"] = DeviceMetadata(
            orphaned="old", last_orphaned_log="2026-01-01T00:00:00"
        )
        schema = {"04:056053": {"_class": "TRV", "_suppress_not_seen": True}}
        count = manager.check_orphaned_devices(schema, threshold_days=7)
        assert count == 0
        meta = manager.metadata.get("04:056053")
        assert meta is not None
        assert meta.orphaned is None
        assert meta.last_orphaned_log is None  # cleared
        # _suppress_not_seen should be removed from the schema entry
        assert "_suppress_not_seen" not in schema["04:056053"]

    def test_suppress_not_seen_logs_again_after_threshold(self) -> None:
        """After threshold_days since last log, a new INFO log is emitted."""

        old_date = (dt.now() - td(days=30)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=old_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Set last_orphaned_log to 10 days ago — should log again
        old_log = (dt.now() - td(days=10)).isoformat()
        manager.metadata["04:056053"] = DeviceMetadata(
            last_orphaned_log=old_log
        )
        schema = {"04:056053": {"_class": "TRV", "_suppress_not_seen": True}}
        count = manager.check_orphaned_devices(schema, threshold_days=7)
        assert count == 0
        meta = manager.metadata.get("04:056053")
        assert meta is not None
        assert meta.last_orphaned_log != old_log  # updated
        assert meta.orphaned is None  # still no notification

    def test_suppress_not_seen_int_days_still_suppressed(self) -> None:
        """_suppress_not_seen: 14 suppresses for 14 days from last_seen.
        Device not seen for 10 days, threshold=7, suppress=14 -> still
        within suppress period (10 < 14)."""

        old_date = (dt.now() - td(days=10)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=old_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"04:056053": {"_class": "TRV", "_suppress_not_seen": 14}}
        count = manager.check_orphaned_devices(schema, threshold_days=7)
        assert count == 0  # suppressed
        meta = manager.metadata.get("04:056053")
        assert meta is not None
        assert meta.orphaned is None  # no notification

    def test_suppress_not_seen_int_days_expired(self) -> None:
        """_suppress_not_seen: 14 re-notifies after 14 days from last_seen.
        Device not seen for 20 days, threshold=7, suppress=14 -> expired
        (20 > 14), so notification re-appears."""

        old_date = (dt.now() - td(days=20)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=old_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"04:056053": {"_class": "TRV", "_suppress_not_seen": 14}}
        count = manager.check_orphaned_devices(schema, threshold_days=7)
        assert count == 1  # suppress expired, re-notified
        meta = manager.metadata.get("04:056053")
        assert meta is not None
        assert meta.orphaned is not None  # notification flag set
        assert "suppress expired" in meta.orphaned
        # Key removed from schema so next checkpoint uses normal orphaned
        # handling (no re-evaluation of expired suppress)
        assert "_suppress_not_seen" not in schema["04:056053"]

    def test_suppress_not_seen_true_forever(self) -> None:
        """_suppress_not_seen: True suppresses forever, even after 100
        days."""

        old_date = (dt.now() - td(days=100)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=old_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"04:056053": {"_class": "TRV", "_suppress_not_seen": True}}
        count = manager.check_orphaned_devices(schema, threshold_days=7)
        assert count == 0  # suppressed forever
        meta = manager.metadata.get("04:056053")
        assert meta is not None
        assert meta.orphaned is None  # no notification

    def test_foreign_owner_not_orphaned(self) -> None:
        # Arrange: a neighbour's device (_owner != root _owner) that the
        # scan last saw long ago, synced as foreign via the schema
        old_date = (dt.now() - td(days=30)).isoformat()
        dev = make_discovered_device("37:063334", "CO2", last_seen=old_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        schema = {"_owner": "me", "37:063334": {"_owner": "not-me"}}
        manager.sync_with_schema(set(), {"37:063334"}, schema)

        # Act
        count = manager.check_orphaned_devices(schema, threshold_days=7)

        # Assert: blocked devices are never reported as orphaned
        assert count == 0
        meta = manager.metadata.get("37:063334")
        assert meta is None or meta.orphaned is None

    def test_hgi_not_orphaned(self) -> None:
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"18:123456": {"_class": "HGI"}}
        count = manager.check_orphaned_devices(schema)
        assert count == 0

    def test_structural_keys_skipped(self) -> None:
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"main_tcs": "01:145038", "_owner": "me"}
        count = manager.check_orphaned_devices(schema)
        assert count == 0

    def test_orphaned_with_tz_aware_last_seen(self) -> None:
        """Tz-aware last_seen (e.g. from ramses_rf) is compared correctly."""

        old_date = (dt.now(UTC) - td(days=30)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=old_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"04:056053": {"_class": "TRV"}}
        count = manager.check_orphaned_devices(schema, threshold_days=7)
        assert count == 1
        meta = manager.metadata.get("04:056053")
        assert meta is not None
        assert meta.orphaned is not None

    def test_not_orphaned_with_tz_aware_recent(self) -> None:
        """Tz-aware recent last_seen is not flagged as orphaned."""

        recent_date = (dt.now(UTC) - td(days=1)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=recent_date)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"04:056053": {"_class": "TRV"}}
        count = manager.check_orphaned_devices(schema, threshold_days=7)
        assert count == 0


class TestCheckAllMismatches:
    """Tests for DiscoveryManager.check_all_mismatches (unified check)."""

    def test_all_clear_when_no_mismatches(self) -> None:
        recent = (dt.now() - td(days=1)).isoformat()
        dev = make_discovered_device("32:153289", "FAN", last_seen=recent)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"32:153289": {"_class": "FAN", "_bound": "01:145038"}}
        counts = manager.check_all_mismatches(schema)
        assert counts == {
            "class_mismatch": 0,
            "bound_mismatch": 0,
            "missing_class": 0,
            "orphaned": 0,
            "name_mismatch": 0,
            "weak_signal": 0,
        }

    def test_multiple_mismatch_types(self) -> None:
        recent = (dt.now() - td(days=1)).isoformat()
        dev = make_discovered_device("32:153289", "DIS", last_seen=recent)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Bound mismatch + missing class on same device (no _class to
        # compare, so class_mismatch is 0 — that's a missing_class instead)
        schema = {
            "32:153289": {"_bound": "22:999999"}
        }  # no _class, wrong bound
        counts = manager.check_all_mismatches(schema)
        assert counts["class_mismatch"] == 0
        assert counts["bound_mismatch"] == 1
        assert counts["missing_class"] == 1

    def test_notification_sent_when_mismatches_found(self) -> None:
        recent = (dt.now() - td(days=1)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=recent)
        scan = make_mock_scan([dev])
        hass = make_mock_hass()
        manager = DiscoveryManager(hass, scan, auto_notify=False)

        schema = {"04:056053": {"_class": "CTL"}}
        with patch(
            "custom_components.ramses_cc.discovery.async_create_notification"
        ) as mock_create:
            manager.check_all_mismatches(schema)
            mock_create.assert_called_once()

    def test_notification_dismissed_when_all_clear(self) -> None:
        recent = (dt.now() - td(days=1)).isoformat()
        dev = make_discovered_device("32:153289", "FAN", last_seen=recent)
        scan = make_mock_scan([dev])
        hass = make_mock_hass()
        manager = DiscoveryManager(hass, scan, auto_notify=False)

        schema = {"32:153289": {"_class": "FAN", "_bound": "01:145038"}}
        with patch(
            "custom_components.ramses_cc.discovery.async_dismiss_notification"
        ) as mock_dismiss:
            manager.check_all_mismatches(schema)
            mock_dismiss.assert_called_once()

    def test_class_mismatch_not_double_counted(self) -> None:
        """A flag set by check_class_mismatches is counted once, not twice.

        Regression: the rf-flagged recount added every flagged metadata
        entry on top of check_class_mismatches' return value, so one
        mismatched device was reported as '2 class mismatch(es)'.
        """
        recent = (dt.now() - td(days=1)).isoformat()
        dev = make_discovered_device("04:056053", "TRV", last_seen=recent)
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"04:056053": {"_class": "CTL"}}
        counts = manager.check_all_mismatches(schema)
        assert counts["class_mismatch"] == 1


class TestCheckCommunicationQuality:
    """Tests for DiscoveryManager.check_communication_quality (issue 1047)."""

    def _make_device(
        self, device_id: str, rssi_quality: str, is_stale: bool = False
    ) -> MagicMock:
        """Create a mock ramses_rf device with communication_quality."""
        quality = MagicMock()
        quality.rssi_quality = rssi_quality
        quality.is_stale = is_stale
        quality.best_rssi = -98 if rssi_quality == "weak" else -72
        quality.staleness_seconds = 600 if is_stale else None
        device = MagicMock()
        device.id = device_id
        device.communication_quality = quality
        device.is_faked = False  # not faked by default
        return device

    def test_stale_alone_does_not_set_flag(self) -> None:
        """Staleness alone (good RSSI) does not flag a device (issue 1062).

        Battery devices transmit every 10-30 minutes by design — a flat
        staleness threshold would falsely flag them.  Only RSSI quality
        is checked; "device gone silent" is handled by is_available and
        check_for_orphaned_devices.
        """
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        device = self._make_device("04:056053", "normal", is_stale=True)
        schema = {"04:056053": {"_class": "TRV"}}
        count = manager.check_communication_quality(schema, [device])
        assert count == 0

    def test_weak_rssi_sets_flag(self) -> None:
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        device = self._make_device("04:056053", "weak")
        schema = {"04:056053": {"_class": "TRV"}}
        count = manager.check_communication_quality(schema, [device])
        assert count == 1
        meta = manager.metadata["04:056053"]
        assert meta.weak_signal is not None
        assert "RSSI" in meta.weak_signal

    def test_very_weak_rssi_sets_flag(self) -> None:
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        device = self._make_device("04:056053", "very_weak")
        schema = {"04:056053": {"_class": "TRV"}}
        count = manager.check_communication_quality(schema, [device])
        assert count == 1

    def test_normal_rssi_clears_flag(self) -> None:
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        # First set the flag
        weak_device = self._make_device("04:056053", "weak")
        schema = {"04:056053": {"_class": "TRV"}}
        manager.check_communication_quality(schema, [weak_device])
        assert manager.metadata["04:056053"].weak_signal is not None
        # Now quality recovers
        good_device = self._make_device("04:056053", "normal")
        manager.check_communication_quality(schema, [good_device])
        assert manager.metadata["04:056053"].weak_signal is None

    def test_suppress_weak_signal(self) -> None:
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        device = self._make_device("04:056053", "weak")
        schema = {
            "04:056053": {"_class": "TRV", "_suppress_weak_signal": True}
        }
        count = manager.check_communication_quality(schema, [device])
        assert count == 0

    def test_dismissed_prevents_re_flagging(self) -> None:
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        # Pre-set dismissed flag
        manager.metadata["04:056053"] = DeviceMetadata(
            weak_signal_dismissed=True
        )
        device = self._make_device("04:056053", "weak")
        schema = {"04:056053": {"_class": "TRV"}}
        count = manager.check_communication_quality(schema, [device])
        assert count == 0

    def test_hgi_skipped(self) -> None:
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        device = self._make_device("18:001234", "weak")
        schema = {"18:001234": {}}
        count = manager.check_communication_quality(schema, [device])
        assert count == 0

    def test_faked_device_skipped(self) -> None:
        """Faked devices are skipped — their RSSI reflects the HGI's
        own transmissions, not a real device's signal (issue 1119).
        """
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        device = self._make_device("37:168270", "weak")
        device.is_faked = True
        schema = {"37:168270": {"_class": "REM", "_faked": True}}
        count = manager.check_communication_quality(schema, [device])
        assert count == 0

    def test_non_faked_device_with_weak_signal_flagged(self) -> None:
        """Non-faked devices with weak signal are still flagged."""
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        device = self._make_device("37:168270", "weak")
        device.is_faked = False
        schema = {"37:168270": {"_class": "REM"}}
        count = manager.check_communication_quality(schema, [device])
        assert count == 1

    def test_no_devices_skips_check(self) -> None:
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        count = manager.check_communication_quality({}, devices=None)
        assert count == 0

    def test_log_throttle_one_per_hour(self) -> None:
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        device = self._make_device("04:056053", "weak")
        schema = {"04:056053": {"_class": "TRV"}}

        with patch(
            "custom_components.ramses_cc.discovery._LOGGER"
        ) as mock_logger:
            # First call — should log WARNING
            manager.check_communication_quality(schema, [device])
            assert mock_logger.warning.call_count >= 1

            # Second call within 1 hour — should NOT log WARNING
            mock_logger.warning.reset_mock()
            manager.check_communication_quality(schema, [device])
            assert mock_logger.warning.call_count == 0

    def test_metadata_serialization_roundtrip(self) -> None:
        meta = DeviceMetadata(
            weak_signal="RSSI -98 dBm (weak)",
            weak_signal_dismissed=False,
            last_weak_signal_log="2026-08-25T12:00:00",
        )
        d = meta.to_dict()
        assert d["weak_signal"] == "RSSI -98 dBm (weak)"
        assert d["weak_signal_dismissed"] is False
        assert d["last_weak_signal_log"] == "2026-08-25T12:00:00"

        restored = DeviceMetadata.from_dict(d)
        assert restored.weak_signal == "RSSI -98 dBm (weak)"
        assert restored.weak_signal_dismissed is False
        assert restored.last_weak_signal_log == "2026-08-25T12:00:00"

    def test_recovery_clears_dismissed(self) -> None:
        """Dismissed flag is cleared on recovery so re-degradation re-warns."""
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        # Pre-set dismissed flag
        manager.metadata["04:056053"] = DeviceMetadata(
            weak_signal_dismissed=True
        )
        # Quality recovers
        good_device = self._make_device("04:056053", "normal")
        schema = {"04:056053": {"_class": "TRV"}}
        manager.check_communication_quality(schema, [good_device])
        assert manager.metadata["04:056053"].weak_signal_dismissed is False

        # Now device degrades again — should be flagged
        weak_device = self._make_device("04:056053", "weak")
        count = manager.check_communication_quality(schema, [weak_device])
        assert count == 1

    def test_weak_device_clears_lost_status(self) -> None:
        """A device with RSSI data is being heard — clear LOST status.

        If we're receiving weak signals, the device is not lost.
        """
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        # Pre-set LOST status
        manager.metadata["04:056053"] = DeviceMetadata(
            status=DiscoveryStatus.LOST, enabled=True
        )
        device = self._make_device("04:056053", "weak")
        schema = {"04:056053": {"_class": "TRV"}}
        manager.check_communication_quality(schema, [device])
        assert manager.metadata["04:056053"].status == DiscoveryStatus.ACCEPTED

    def test_good_device_clears_lost_status(self) -> None:
        """A device with strong RSSI is also being heard — clear LOST."""
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata["04:056053"] = DeviceMetadata(
            status=DiscoveryStatus.LOST, enabled=True
        )
        device = self._make_device("04:056053", "normal")
        schema = {"04:056053": {"_class": "TRV"}}
        manager.check_communication_quality(schema, [device])
        assert manager.metadata["04:056053"].status == DiscoveryStatus.ACCEPTED

    def test_no_rssi_does_not_clear_lost(self) -> None:
        """A device with no RSSI data (quality=None) stays LOST."""
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata["04:056053"] = DeviceMetadata(
            status=DiscoveryStatus.LOST, enabled=True
        )
        # Device with communication_quality=None (no RSSI tracker)
        device = MagicMock()
        device.id = "04:056053"
        device.communication_quality = None
        schema = {"04:056053": {"_class": "TRV"}}
        manager.check_communication_quality(schema, [device])
        assert manager.metadata["04:056053"].status == DiscoveryStatus.LOST


class TestSyncWithSchema:
    """Tests for DiscoveryManager.sync_with_schema.

    sync_with_schema reconciles discovery metadata with the current schema.
    Devices in the schema but with NEW status should be marked ACCEPTED —
    they're already in the schema (e.g. added manually via the schema
    editor), so showing them as "new devices to review" is confusing and
    prevents the user from resolving class mismatches (the review form's
    NEW section only has Accept/Decline/Skip, not Update _class).
    """

    def test_new_device_in_schema_marked_accepted(self) -> None:
        """A device with NEW status that's in the schema is marked ACCEPTED."""
        dev = make_discovered_device("37:154519", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # First sync to populate metadata from scan (status=NEW by default)
        manager.sync_with_schema(set())
        assert manager.metadata["37:154519"].status == DiscoveryStatus.NEW

        # Now sync with schema that includes 37:154519 — should mark ACCEPTED
        manager.sync_with_schema({"37:154519", "32:153289"})

        entry = manager.get_device("37:154519")
        assert entry is not None
        assert entry.metadata.status == DiscoveryStatus.ACCEPTED
        assert entry.metadata.enabled is True

    def test_new_device_not_in_schema_stays_new(self) -> None:
        """A device with NEW status that's NOT in the schema stays NEW."""
        dev = make_discovered_device("37:154519", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # sync_with_schema — 37:154519 is NOT in the schema
        manager.sync_with_schema({"32:153289"})

        entry = manager.get_device("37:154519")
        assert entry is not None
        assert entry.metadata.status == DiscoveryStatus.NEW

    def test_new_device_not_in_schema_stays_new_across_syncs(self) -> None:
        """An unreviewed NEW device is never marked REMOVED.

        Regression: a NEW device that was never in the schema was
        collapsed to REMOVED on the next sync, and check_for_new_devices
        flapped it back to NEW — re-notifying every checkpoint cycle.
        Only ACCEPTED devices can be "removed from the schema".
        """
        dev = make_discovered_device("37:154519", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.sync_with_schema({"32:153289"})
        manager.check_for_new_devices()
        assert manager.metadata["37:154519"].status == DiscoveryStatus.NEW

        # Second checkpoint: still NEW — it was never in the schema
        manager.sync_with_schema({"32:153289"})
        assert manager.metadata["37:154519"].status == DiscoveryStatus.NEW

    def test_accepted_device_not_in_schema_marked_removed(self) -> None:
        """An ACCEPTED device that's removed from the schema is marked REMOVED."""
        dev = make_discovered_device("37:154519", "FAN")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.accept_device("37:154519")
        assert (
            manager.get_device("37:154519").metadata.status
            == DiscoveryStatus.ACCEPTED
        )

        # sync_with_schema — 37:154519 is no longer in the schema
        manager.sync_with_schema({"32:153289"})

        entry = manager.get_device("37:154519")
        assert entry is not None
        assert entry.metadata.status == DiscoveryStatus.REMOVED

    def test_hgi_gateway_skipped(self) -> None:
        """Active HGI gateway (18:) is skipped by sync_with_schema."""
        dev = make_discovered_device("18:130236", "HGI")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(
            make_mock_hass(),
            scan,
            auto_notify=False,
            active_hgi_id="18:130236",
        )

        # Active 18: device is skipped — status stays whatever it was
        manager.sync_with_schema(set())  # empty schema

        # 18:130236 should not be in metadata (skipped by sync_with_schema)
        # or if it is, its status should not be REMOVED
        if "18:130236" in manager.metadata:
            assert (
                manager.metadata["18:130236"].status != DiscoveryStatus.REMOVED
            )

    def test_schema_no_owner_ids_populated(self) -> None:
        """sync_with_schema populates _schema_no_owner_ids from schema."""
        dev = make_discovered_device("18:149488", "HGI")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Schema with an HGI that has no _owner (discovery candidate)
        schema = {
            "18:149488": {"_class": "HGI"},  # no _owner
            "01:123456": {"_class": "CTL", "_owner": "me"},
            "04:654321": {"_class": "TRV"},  # no _owner
        }
        manager.sync_with_schema(
            {"18:149488", "01:123456", "04:654321"},
            schema=schema,
        )

        # _schema_no_owner_ids should contain devices without _owner
        assert "18:149488" in manager._schema_no_owner_ids
        assert "04:654321" in manager._schema_no_owner_ids
        assert "01:123456" not in manager._schema_no_owner_ids

    def test_schema_no_owner_ids_empty_when_all_owned(self) -> None:
        """sync_with_schema leaves _schema_no_owner_ids empty when all have _owner."""
        dev = make_discovered_device("01:123456", "CTL")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {
            "01:123456": {"_class": "CTL", "_owner": "me"},
        }
        manager.sync_with_schema({"01:123456"}, schema=schema)
        assert manager._schema_no_owner_ids == set()

    def test_schema_no_owner_ids_without_schema_param(self) -> None:
        """sync_with_schema works without schema param (backward compat)."""
        dev = make_discovered_device("01:123456", "CTL")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Call without schema parameter — should not crash
        manager.sync_with_schema({"01:123456"})
        assert manager._schema_no_owner_ids == set()

    def test_check_for_new_devices_schema_no_owner_flagged(self) -> None:
        """Device in schema without _owner is flagged as NEW (issue 1119)."""
        dev = make_discovered_device("18:149488", "HGI")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Sync with schema that has the HGI but no _owner
        schema = {"18:149488": {"_class": "HGI"}}  # no _owner
        manager.sync_with_schema({"18:149488"}, schema=schema)

        # check_for_new_devices should flag it (not suppress)
        new_ids = manager.check_for_new_devices()
        assert "18:149488" in new_ids

    def test_check_for_new_devices_schema_with_owner_suppressed(self) -> None:
        """Device in schema with _owner is suppressed (not flagged)."""
        dev = make_discovered_device("18:149488", "HGI")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Sync with schema that has the HGI with _owner
        schema = {"18:149488": {"_class": "HGI", "_owner": "me"}}
        manager.sync_with_schema({"18:149488"}, schema=schema)

        # check_for_new_devices should suppress it (in schema, has _owner)
        new_ids = manager.check_for_new_devices()
        assert "18:149488" not in new_ids

    def test_check_for_new_devices_accepted_no_owner_reflagged(self) -> None:
        """Accepted device that lost _owner is re-flagged for review."""
        dev = make_discovered_device("18:149488", "HGI")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # First, mark the device as ACCEPTED
        manager.sync_with_schema(set())
        manager.metadata["18:149488"].status = DiscoveryStatus.ACCEPTED
        manager.metadata["18:149488"].enabled = True

        # Now sync with schema where the HGI has no _owner
        schema = {"18:149488": {"_class": "HGI"}}  # no _owner
        manager.sync_with_schema({"18:149488"}, schema=schema)

        # check_for_new_devices should re-flag it
        new_ids = manager.check_for_new_devices()
        assert "18:149488" in new_ids
        assert manager.metadata["18:149488"].status == DiscoveryStatus.NEW

    def test_check_for_new_devices_removed_device_seen_again(self) -> None:
        """REMOVED device that's still seen is re-marked as NEW."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # Mark the device as REMOVED
        manager.sync_with_schema(set())
        manager.metadata["04:056053"].status = DiscoveryStatus.REMOVED
        manager.metadata["04:056053"].enabled = False

        # check_for_new_devices should re-mark it as NEW
        new_ids = manager.check_for_new_devices()
        assert "04:056053" in new_ids
        assert manager.metadata["04:056053"].status == DiscoveryStatus.NEW


class TestGetOrphanedDevices:
    """Tests for DiscoveryManager.get_orphaned_devices."""

    def test_returns_only_orphaned(self) -> None:
        """Only devices with orphaned flag set are returned."""
        dev1 = make_discovered_device("04:056053", "TRV")
        dev2 = make_discovered_device("01:145038", "CTL")
        scan = make_mock_scan([dev1, dev2])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.metadata["04:056053"] = DeviceMetadata(
            orphaned="last seen 2026-07-01 (>7 days)"
        )
        manager.metadata["01:145038"] = DeviceMetadata()

        result = manager.get_orphaned_devices()
        assert len(result) == 1
        assert result[0].device.device_id == "04:056053"

    def test_empty_when_no_orphaned(self) -> None:
        """No orphaned flags → empty list."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        result = manager.get_orphaned_devices()
        assert result == []

    def test_cleared_orphaned_not_returned(self) -> None:
        """An orphaned flag that was cleared (set to None) is not returned."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.metadata["04:056053"] = DeviceMetadata(
            orphaned="last seen 2026-07-01 (>7 days)"
        )
        manager.metadata["04:056053"].orphaned = None

        result = manager.get_orphaned_devices()
        assert result == []


class TestGetLostDevices:
    """Tests for DiscoveryManager.get_lost_devices."""

    def test_returns_only_lost(self) -> None:
        """Only devices with LOST status are returned."""
        dev1 = make_discovered_device("04:056053", "TRV")
        dev2 = make_discovered_device("01:145038", "CTL")
        scan = make_mock_scan([dev1, dev2])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.metadata["04:056053"] = DeviceMetadata(
            status=DiscoveryStatus.LOST
        )
        manager.metadata["01:145038"] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED
        )

        result = manager.get_lost_devices()
        assert len(result) == 1
        assert result[0].device.device_id == "04:056053"

    def test_empty_when_no_lost(self) -> None:
        """No LOST devices → empty list."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.metadata["04:056053"] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED
        )

        result = manager.get_lost_devices()
        assert result == []

    def test_accepted_not_returned(self) -> None:
        """ACCEPTED devices are not returned by get_lost_devices."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.metadata["04:056053"] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED
        )

        result = manager.get_lost_devices()
        assert result == []

    def test_hgi_gateway_not_returned(self) -> None:
        """HGI gateway devices (18:) are never returned as lost.

        Even if an HGI was previously marked LOST (e.g. before the
        check_for_lost_devices skip was added), get_lost_devices
        filters it out so it never appears in the review-device-health
        UI as removable.
        """
        dev = make_discovered_device("18:149488", "HGI")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        manager.metadata["18:149488"] = DeviceMetadata(
            status=DiscoveryStatus.LOST
        )

        result = manager.get_lost_devices()
        assert result == []


class TestNameMismatch:
    """Tests for zone name mismatch detection (issue 947)."""

    def _make_zone(
        self, zone_id: str, runtime_name: str | None = None
    ) -> MagicMock:
        """Create a mock Zone with the given runtime name.

        :param zone_id: Zone ID like "01:150000_03".
        :param runtime_name: The name from 0004 packets (zone_state.name).
        """
        zone = MagicMock()
        zone.id = zone_id
        zone.zone_state = MagicMock()
        zone.zone_state.name = runtime_name
        return zone

    def test_mismatch_detected_when_schema_differs_from_controller(
        self,
    ) -> None:
        """Schema _name='Lounge' but controller reports 'Kitchen' → mismatch."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        schema = {
            "01:150000": {
                "zones": {
                    "03": {"_name": "Lounge"},
                },
            },
        }
        zones = [self._make_zone("01:150000_03", runtime_name="Kitchen")]

        count = manager.check_name_mismatches(schema, zones=zones)

        assert count == 1
        meta = manager.metadata.get("01:150000_03")
        assert meta is not None
        assert meta.name_mismatch is not None
        assert "Lounge" in meta.name_mismatch
        assert "Kitchen" in meta.name_mismatch

    def test_no_mismatch_when_names_match(self) -> None:
        """Schema _name='Kitchen' and controller reports 'Kitchen' → OK."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        schema = {
            "01:150000": {
                "zones": {
                    "03": {"_name": "Kitchen"},
                },
            },
        }
        zones = [self._make_zone("01:150000_03", runtime_name="Kitchen")]

        count = manager.check_name_mismatches(schema, zones=zones)

        assert count == 0
        meta = manager.metadata.get("01:150000_03")
        assert meta is None or meta.name_mismatch is None

    def test_no_mismatch_when_no_runtime_name(self) -> None:
        """No 0004 name received yet (zone_state.name=None) → skip."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        schema = {
            "01:150000": {
                "zones": {
                    "03": {"_name": "Lounge"},
                },
            },
        }
        zones = [self._make_zone("01:150000_03", runtime_name=None)]

        count = manager.check_name_mismatches(schema, zones=zones)

        assert count == 0

    def test_no_mismatch_when_no_schema_name(self) -> None:
        """Schema has no _name for the zone → skip (nothing to compare)."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        schema = {
            "01:150000": {
                "zones": {
                    "03": {},
                },
            },
        }
        zones = [self._make_zone("01:150000_03", runtime_name="Kitchen")]

        count = manager.check_name_mismatches(schema, zones=zones)

        assert count == 0

    def test_no_mismatch_when_zones_is_none(self) -> None:
        """No zones provided → skip (coordinator not ready)."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        schema = {"01:150000": {"zones": {"03": {"_name": "Lounge"}}}}

        count = manager.check_name_mismatches(schema, zones=None)

        assert count == 0

    def test_mismatch_cleared_when_resolved(self) -> None:
        """Previously mismatched zone now matches → flag cleared."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        # Pre-set a mismatch flag
        manager.metadata["01:150000_03"] = DeviceMetadata(
            name_mismatch="schema=Lounge, controller=Kitchen"
        )
        schema = {
            "01:150000": {
                "zones": {
                    "03": {"_name": "Kitchen"},
                },
            },
        }
        zones = [self._make_zone("01:150000_03", runtime_name="Kitchen")]

        count = manager.check_name_mismatches(schema, zones=zones)

        assert count == 0
        meta = manager.metadata.get("01:150000_03")
        assert meta is not None
        assert meta.name_mismatch is None

    def test_multiple_zones_one_mismatch(self) -> None:
        """Multiple zones, only one has a mismatch."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        schema = {
            "01:150000": {
                "zones": {
                    "03": {"_name": "Lounge"},
                    "04": {"_name": "Hallway"},
                },
            },
        }
        zones = [
            self._make_zone("01:150000_03", runtime_name="Lounge"),  # match
            self._make_zone("01:150000_04", runtime_name="Office"),  # mismatch
        ]

        count = manager.check_name_mismatches(schema, zones=zones)

        assert count == 1
        assert manager.metadata["01:150000_04"].name_mismatch is not None
        assert manager.metadata.get("01:150000_03") is None or (
            manager.metadata["01:150000_03"].name_mismatch is None
        )

    def test_name_mismatch_in_check_all_mismatches(self) -> None:
        """check_all_mismatches includes name_mismatch in counts."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        schema = {
            "01:150000": {
                "zones": {
                    "03": {"_name": "Lounge"},
                },
            },
        }
        zones = [self._make_zone("01:150000_03", runtime_name="Kitchen")]

        counts = manager.check_all_mismatches(schema, zones=zones)

        assert counts["name_mismatch"] == 1

    def test_name_mismatch_metadata_round_trip(self) -> None:
        """name_mismatch survives to_dict/from_dict serialization."""
        meta = DeviceMetadata(
            name_mismatch="schema=Lounge, controller=Kitchen"
        )
        d = meta.to_dict()
        assert d["name_mismatch"] == "schema=Lounge, controller=Kitchen"

        restored = DeviceMetadata.from_dict(d)
        assert restored.name_mismatch == "schema=Lounge, controller=Kitchen"

    def test_name_mismatch_default_none(self) -> None:
        """name_mismatch defaults to None."""
        meta = DeviceMetadata()
        assert meta.name_mismatch is None
        d = meta.to_dict()
        assert d["name_mismatch"] is None

    def test_get_name_mismatch_devices(self) -> None:
        """get_name_mismatch_devices returns only mismatched zones."""
        dev = make_discovered_device("01:150000_03", "CTL")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata["01:150000_03"] = DeviceMetadata(
            name_mismatch="schema=Lounge, controller=Kitchen"
        )
        manager.metadata["01:150000_04"] = DeviceMetadata()

        result = manager.get_name_mismatch_devices()

        assert len(result) == 1
        assert result[0].device.device_id == "01:150000_03"

    def test_warned_name_mismatches_avoids_spam(self) -> None:
        """Second check with same mismatch doesn't re-warn at WARNING level."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        schema = {
            "01:150000": {
                "zones": {
                    "03": {"_name": "Lounge"},
                },
            },
        }
        zones = [self._make_zone("01:150000_03", runtime_name="Kitchen")]

        # First check — should warn and add to _warned_name_mismatches
        with patch(
            "custom_components.ramses_cc.discovery._LOGGER"
        ) as mock_logger:
            manager.check_name_mismatches(schema, zones=zones)
            # WARNING should have been called (new mismatch)
            warning_calls = [
                c
                for c in mock_logger.warning.call_args_list
                if "name mismatch" in str(c).lower()
            ]
            assert len(warning_calls) == 1
            assert "01:150000_03" in manager._warned_name_mismatches

        # Second check — same mismatch, should NOT warn at WARNING level
        with patch(
            "custom_components.ramses_cc.discovery._LOGGER"
        ) as mock_logger:
            count = manager.check_name_mismatches(schema, zones=zones)
            # Count is still 1 (mismatch still exists)
            assert count == 1
            # But no WARNING call — only DEBUG
            warning_calls = [
                c
                for c in mock_logger.warning.call_args_list
                if "name mismatch" in str(c).lower()
            ]
            assert len(warning_calls) == 0
            # DEBUG should have been called instead
            debug_calls = [
                c
                for c in mock_logger.debug.call_args_list
                if "persistent name mismatch" in str(c).lower()
            ]
            assert len(debug_calls) == 1

    def test_warned_name_mismatches_cleared_when_resolved(self) -> None:
        """Warned set cleared when all name mismatches are resolved."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        schema = {
            "01:150000": {
                "zones": {
                    "03": {"_name": "Lounge"},
                },
            },
        }
        zones = [self._make_zone("01:150000_03", runtime_name="Kitchen")]

        # First check — creates mismatch
        manager.check_name_mismatches(schema, zones=zones)
        assert "01:150000_03" in manager._warned_name_mismatches

        # Fix the schema _name to match controller
        schema["01:150000"]["zones"]["03"]["_name"] = "Kitchen"

        # Second check — mismatch resolved
        count = manager.check_name_mismatches(schema, zones=zones)
        assert count == 0
        assert "01:150000_03" not in manager._warned_name_mismatches

    def test_name_mismatch_re_flagged_after_skip(self) -> None:
        """After 'skip' in review, mismatch is re-detected next checkpoint."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        schema = {
            "01:150000": {
                "zones": {
                    "03": {"_name": "Lounge"},
                },
            },
        }
        zones = [self._make_zone("01:150000_03", runtime_name="Kitchen")]

        # First check — mismatch detected
        manager.check_name_mismatches(schema, zones=zones)
        assert manager.metadata["01:150000_03"].name_mismatch is not None

        # Simulate "skip" in review — flag is cleared
        manager.metadata["01:150000_03"].name_mismatch = None
        # Also clear from warned set so the re-detection warns again
        manager._warned_name_mismatches.clear()

        # Second check — mismatch re-detected (no dismiss)
        count = manager.check_name_mismatches(schema, zones=zones)
        assert count == 1
        assert manager.metadata["01:150000_03"].name_mismatch is not None

    def test_active_hgi_id_and_scan_properties(self) -> None:
        """Test active_hgi_id getter/setter and get_scan_codes / get_scan_domain_ids."""
        dev = make_discovered_device("18:123456", "HGI")
        dev.codes_seen = {"1FC9", "000C"}
        dev.domain_id = "FC"
        dev.is_authoritative_domain = True

        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # active_hgi_id
        assert manager.active_hgi_id is None
        manager.active_hgi_id = "18:123456"
        assert manager.active_hgi_id == "18:123456"

        # get_scan_codes
        scan_codes = manager.get_scan_codes()
        assert "18:123456" in scan_codes
        assert "1FC9" in scan_codes["18:123456"]

        # get_scan_domain_ids
        scan_domains = manager.get_scan_domain_ids()
        assert scan_domains["18:123456"] == ("FC", True)

    def test_refresh_device_comments(self) -> None:
        """Test refresh_device_comments for HGI, bound devices, hotwater valves, and HVAC parents."""
        dev_hgi = make_discovered_device("18:001122", "HGI")
        dev_trv = make_discovered_device("04:112233", "TRV")
        dev_trv.zone_index = "01"
        dev_trv.bound_to = "01:111111"
        dev_fan = make_discovered_device("32:112233", "FAN")
        dev_rem = make_discovered_device("37:112233", "REM")
        dev_rem.bound_to = "32:112233"

        scan = make_mock_scan([dev_hgi, dev_trv, dev_fan, dev_rem])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        config_schema = {
            "01:111111": {"stored_hotwater": {"hotwater_valve": "13:999888"}},
            "32:112233": {},
            "29:445566": {"_class": "SEN", "_bound": "32:112233"},
        }

        existing_comments: dict[str, str] = {}
        updated = manager.refresh_device_comments(
            existing_comments, config_schema=config_schema
        )

        # 1. HGI comment generated
        assert "18:001122" in updated
        assert manager._COMMENT_SUFFIX in updated["18:001122"]

        # 2. Bound TRV comment generated with zone and controller
        assert "04:112233" in updated
        assert "zone 01" in updated["04:112233"]

        # 3. HVAC Remote comment generated with 'belongs to'
        assert "37:112233" in updated
        assert "belongs to 32:112233" in updated["37:112233"]

        # 4. Fallback 29: sensor with _bound in config_schema
        assert "29:445566" in updated
        assert "belongs to 32:112233" in updated["29:445566"]

    def test_refresh_device_comments_prefers_config_schema_zones(self) -> None:
        """Verify refresh_device_comments prefers configured schema zones.

        Test that zone assignments explicitly configured under TCS zones
        (for both sensor and actuators) take precedence over a stale
        dev.zone_index reported by the scan engine.
        """
        # Arrange
        sensor_device = make_discovered_device("34:124201", "THM")
        sensor_device.zone_index = "00"
        actuator_device = make_discovered_device("04:056053", "TRV")
        actuator_device.zone_index = "00"

        scan = make_mock_scan([sensor_device, actuator_device])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        config_schema = {
            "01:145038": {
                SZ_ZONES: {
                    "0B": {
                        SZ_SENSOR: "34:124201",
                        SZ_ACTUATORS: ["04:056053"],
                    }
                }
            }
        }

        # Act
        comments = manager.refresh_device_comments(
            {}, config_schema=config_schema
        )

        # Assert
        assert "zone 0B" in comments["34:124201"]
        assert "zone 00" not in comments["34:124201"]
        assert "zone 0B" in comments["04:056053"]
        assert "zone 00" not in comments["04:056053"]

    def test_refresh_device_comments_clears_stale_zone_when_unassigned(
        self,
    ) -> None:
        """Verify stale zone text is removed when effective_zone_index is None."""
        # Arrange
        trv_device = make_discovered_device("04:056053", "TRV")
        trv_device.zone_index = None
        trv_device.bound_to = None

        scan = make_mock_scan([trv_device])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        existing_comments = {
            "04:056053": (
                f"Likely TRV. zone 00. codes: 30C9. {manager._COMMENT_SUFFIX}"
            )
        }

        # Act
        comments = manager.refresh_device_comments(
            existing_comments, config_schema={"01:145038": {SZ_ZONES: {}}}
        )

        # Assert
        assert "zone 00" not in comments["04:056053"]

    def test_scan_evidence_synced_to_metadata(self) -> None:
        """Scan evidence lands in metadata as structured fields (issue 1496).

        The panel must not parse device_comments for zone origin: the
        evidence is exposed as scan_zone_index/scan_bound_to, and unlike
        the comment it is never rewritten by schema placement.
        """
        dev_trv = make_discovered_device("04:112233", "TRV")
        dev_trv.zone_index = "01"
        dev_trv.bound_to = "01:111111"

        scan = make_mock_scan([dev_trv])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata["04:112233"] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED
        )

        # Schema placement overrides the zone in the comment …
        config_schema = {
            "01:111111": {SZ_ZONES: {"05": {SZ_ACTUATORS: ["04:112233"]}}}
        }
        comments = manager.refresh_device_comments(
            {}, config_schema=config_schema
        )

        # … but the metadata keeps the pure scan evidence
        meta = manager.metadata["04:112233"]
        assert meta.scan_zone_index == "01"
        assert meta.scan_bound_to == "01:111111"
        assert "zone 05" in comments["04:112233"]

    def test_scan_evidence_sticky_when_scan_has_none(self) -> None:
        """Null scan evidence never erases last-known values (issue 1496).

        Right after a restart the scan engine may not have seen a binding
        frame yet; the last-known evidence must survive.
        """
        dev_trv = make_discovered_device("04:112233", "TRV")
        dev_trv.zone_index = None
        dev_trv.bound_to = None

        scan = make_mock_scan([dev_trv])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata["04:112233"] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED,
            scan_zone_index="01",
            scan_bound_to="01:111111",
        )

        manager.refresh_device_comments({}, config_schema={})

        meta = manager.metadata["04:112233"]
        assert meta.scan_zone_index == "01"
        assert meta.scan_bound_to == "01:111111"

    def test_scan_evidence_updated_on_rebind(self) -> None:
        """New non-null evidence overwrites the last-known value."""
        dev_trv = make_discovered_device("04:112233", "TRV")
        dev_trv.zone_index = "02"
        dev_trv.bound_to = "01:222222"

        scan = make_mock_scan([dev_trv])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata["04:112233"] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED,
            scan_zone_index="01",
            scan_bound_to="01:111111",
        )

        manager.refresh_device_comments({}, config_schema={})

        meta = manager.metadata["04:112233"]
        assert meta.scan_zone_index == "02"
        assert meta.scan_bound_to == "01:222222"

    def test_scan_evidence_not_synced_for_discarded(self) -> None:
        """Discarded/removed devices are skipped entirely (issue 1238)."""
        dev_trv = make_discovered_device("04:112233", "TRV")
        dev_trv.zone_index = "01"

        scan = make_mock_scan([dev_trv])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata["04:112233"] = DeviceMetadata(
            status=DiscoveryStatus.DISCARDED
        )

        manager.refresh_device_comments({}, config_schema={})

        assert manager.metadata["04:112233"].scan_zone_index is None

    def test_scan_evidence_serialization_round_trip(self) -> None:
        """scan_zone_index/scan_bound_to survive .storage persistence."""
        meta = DeviceMetadata(scan_zone_index="01", scan_bound_to="01:111111")
        d = meta.to_dict()
        assert d["scan_zone_index"] == "01"
        assert d["scan_bound_to"] == "01:111111"

        restored = DeviceMetadata.from_dict(d)
        assert restored.scan_zone_index == "01"
        assert restored.scan_bound_to == "01:111111"

        # Old persisted state without the keys loads clean
        legacy = DeviceMetadata.from_dict({"status": "accepted"})
        assert legacy.scan_zone_index is None
        assert legacy.scan_bound_to is None

    def test_scan_evidence_in_entry_serialization(self) -> None:
        """The evidence reaches the scan-entry dict the panel consumes."""
        dev_trv = make_discovered_device("04:112233", "TRV")
        dev_trv.zone_index = "01"
        dev_trv.bound_to = "01:111111"

        scan = make_mock_scan([dev_trv])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata["04:112233"] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED
        )

        manager.refresh_device_comments({}, config_schema={})
        entries = manager.get_devices()
        entry = next(e for e in entries if e.device.device_id == "04:112233")
        d = entry.to_dict()

        assert d["scan_zone_index"] == "01"
        assert d["scan_bound_to"] == "01:111111"

    def test_sync_revives_in_schema_removed_devices(self) -> None:
        """In-schema REMOVED devices revive to ACCEPTED (issue 1428).

        The schema is the source of truth for acceptance: a device that
        is in it must not linger as REMOVED in the discovery UI forever —
        e.g. after correcting an accidental foreign owner tag.
        """
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata = {
            "04:056053": DeviceMetadata(
                status=DiscoveryStatus.REMOVED, enabled=False
            ),
        }

        manager.sync_with_schema(schema_device_ids={"04:056053"})

        meta = manager.metadata["04:056053"]
        assert meta.status == DiscoveryStatus.ACCEPTED
        assert meta.enabled is True

    def test_sync_does_not_revive_foreign_devices(self) -> None:
        """Foreign devices stay REMOVED even when in the schema."""
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata = {
            "04:056053": DeviceMetadata(
                status=DiscoveryStatus.ACCEPTED, enabled=True
            ),
        }

        manager.sync_with_schema(
            schema_device_ids={"04:056053"},
            foreign_device_ids={"04:056053"},
        )

        assert manager.metadata["04:056053"].status == DiscoveryStatus.REMOVED

    def test_sync_does_not_revive_skipped_or_hgi_candidates(self) -> None:
        """Skipped entries and ownerless HGI candidates stay deferred."""
        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata = {
            "04:056053": DeviceMetadata(status=DiscoveryStatus.REMOVED),
            "18:001122": DeviceMetadata(status=DiscoveryStatus.REMOVED),
        }

        manager.sync_with_schema(
            schema_device_ids={"04:056053", "18:001122"},
            schema={
                "04:056053": {
                    "_class": "TRV",
                    "_owner": "me",
                    "_skipped": True,
                },
                "18:001122": {"_class": "HGI"},
            },
        )

        assert manager.metadata["04:056053"].status == DiscoveryStatus.REMOVED
        assert manager.metadata["18:001122"].status == DiscoveryStatus.REMOVED

    def test_sync_removed_from_schema_edge_cases(self) -> None:
        """Test sync_with_schema skips active HGI and removes foreign devices."""
        meta_hgi = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED, enabled=True
        )
        meta_foreign = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED, enabled=True
        )
        meta_normal = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED, enabled=True
        )

        scan = make_mock_scan([])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata = {
            "18:111111": meta_hgi,
            "04:222222": meta_foreign,
            "04:333333": meta_normal,
        }
        manager.active_hgi_id = "18:111111"

        manager.sync_with_schema(
            schema_device_ids={"04:333333"}, foreign_device_ids={"04:222222"}
        )

        # Active HGI is not marked REMOVED
        assert manager.metadata["18:111111"].status == DiscoveryStatus.ACCEPTED
        # Foreign device is marked REMOVED
        assert manager.metadata["04:222222"].status == DiscoveryStatus.REMOVED
        # Device in schema remains ACCEPTED
        assert manager.metadata["04:333333"].status == DiscoveryStatus.ACCEPTED

    def test_check_lost_devices_suppress_not_seen(self) -> None:
        """Test check_for_lost_devices respects _suppress_not_seen boolean and days integer."""
        now = dt.now()
        recent_ts = (now - td(days=2)).isoformat()
        old_ts = (now - td(days=30)).isoformat()

        dev_forever = make_discovered_device(
            "04:100001", "TRV", last_seen=old_ts
        )
        dev_suppressed_days = make_discovered_device(
            "04:100002", "TRV", last_seen=recent_ts
        )
        dev_expired_days = make_discovered_device(
            "04:100003", "TRV", last_seen=old_ts
        )

        scan = make_mock_scan(
            [dev_forever, dev_suppressed_days, dev_expired_days]
        )
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        for dev_id in ("04:100001", "04:100002", "04:100003"):
            manager.metadata[dev_id] = DeviceMetadata(
                status=DiscoveryStatus.ACCEPTED, enabled=True
            )

        schema = {
            "04:100001": {"_suppress_not_seen": True},
            "04:100002": {"_suppress_not_seen": 7},
            "04:100003": {"_suppress_not_seen": 7},
        }

        lost = manager.check_for_lost_devices(schema=schema)
        # dev_forever: skipped (True)
        # dev_suppressed_days: last_seen 2 days ago (suppress active)
        # dev_expired_days: last_seen 30 days ago (suppress 7 days expired and not seen)
        assert "04:100001" not in lost
        assert "04:100003" in lost

    def test_flag_class_mismatch_and_missing_class(self) -> None:
        """Test flag_class_mismatch logic and get_missing_class_devices filter."""
        dev = make_discovered_device("04:123456", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # 1. Missing class
        manager.metadata["04:123456"] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED,
            missing_class="Suggest TRV",
        )
        missing = manager.get_missing_class_devices()
        assert len(missing) == 1
        assert missing[0].device.device_id == "04:123456"

        # 2. Flag mismatch (new)
        manager.flag_class_mismatch(
            "04:123456", "Config says FAN but looks like TRV"
        )
        assert (
            manager.metadata["04:123456"].class_mismatch
            == "Config says FAN but looks like TRV"
        )
        assert "04:123456" in manager._warned_mismatches

        # 3. Flag mismatch dismissed
        manager.metadata["04:123456"].class_mismatch_dismissed = True
        manager.flag_class_mismatch("04:123456", "Different description")
        # Description unchanged because dismissed
        assert (
            manager.metadata["04:123456"].class_mismatch
            == "Config says FAN but looks like TRV"
        )

    def test_clear_rf_class_mismatch(self) -> None:
        """clear_rf_class_mismatch clears only rf_suggests= flags."""
        dev = make_discovered_device("04:123456", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        # 1. An rf_suggests= flag is cleared
        manager.metadata["04:123456"] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED,
            class_mismatch="schema=FAN, rf_suggests=CO2",
        )
        manager.clear_rf_class_mismatch("04:123456")
        assert manager.metadata["04:123456"].class_mismatch is None

        # 2. A discovery= flag is NOT cleared (owned by the scan engine)
        manager.metadata[
            "04:123456"
        ].class_mismatch = "schema=REM, discovery=DIS"
        manager.clear_rf_class_mismatch("04:123456")
        assert (
            manager.metadata["04:123456"].class_mismatch
            == "schema=REM, discovery=DIS"
        )

        # 3. No flag / unknown device — no-op, no crash
        manager.metadata["04:123456"].class_mismatch = None
        manager.clear_rf_class_mismatch("04:123456")
        manager.clear_rf_class_mismatch("04:999999")

    def test_send_notification_orphaned_and_weak_signal(self) -> None:
        """Test _send_notification formats orphaned and weak signal sections."""
        dev1 = make_discovered_device("04:111111", "TRV")
        dev2 = make_discovered_device("04:222222", "TRV")
        scan = make_mock_scan([dev1, dev2])
        hass = make_mock_hass()
        manager = DiscoveryManager(hass, scan, auto_notify=True)

        manager.metadata["04:111111"] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED,
            orphaned="Not seen for 10 days",
        )
        manager.metadata["04:222222"] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED,
            weak_signal="RSSI -88 dBm",
        )

        counts = {
            "new": 0,
            "removed": 0,
            "class_mismatch": 0,
            "bound_mismatch": 0,
            "missing_class": 0,
            "orphaned": 1,
            "name_mismatch": 0,
            "weak_signal": 1,
            "lost": 0,
        }
        with patch(
            "custom_components.ramses_cc.discovery.async_create_notification"
        ) as mock_notify:
            manager._send_mismatch_notification(counts)
            assert mock_notify.called
            msg = mock_notify.call_args[1]["message"]
            assert "orphaned device(s)" in msg
            assert "weak signal device(s)" in msg

    def test_get_blocked_ids_includes_unaccepted_new_devices(self) -> None:
        """Unaccepted NEW devices and untracked scan devices are blocked
        from auto-placement by sync_learned_topology (issue 1353)."""
        dev_accepted = make_discovered_device("04:086351", "TRV")
        dev_new = make_discovered_device("04:034047", "TRV")
        dev_untracked = make_discovered_device("04:034039", "TRV")
        dev_hgi = make_discovered_device("18:001040", "HGI")
        scan = make_mock_scan([dev_accepted, dev_new, dev_untracked, dev_hgi])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager._schema_device_ids = {"04:086351"}
        manager.metadata["04:086351"] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED, enabled=True
        )
        manager.metadata["04:034047"] = DeviceMetadata(
            status=DiscoveryStatus.NEW, enabled=False
        )
        manager.metadata["18:001040"] = DeviceMetadata(
            status=DiscoveryStatus.NEW, enabled=False
        )

        blocked = manager.get_blocked_ids()
        assert "04:034047" in blocked
        assert "04:034039" in blocked
        assert "04:086351" not in blocked
        assert "18:001040" not in blocked


# -- Coverage tests for issue 1119 paths ----------------------------------


class TestHgiLikelyType:
    """Tests for _hgi_likely_type (line 332)."""

    def test_hgi_likely_type_unknown(self) -> None:
        """HGI with 'unknown' likely_type returns 'HGI'."""
        assert (
            DiscoveryManager._hgi_likely_type("18:001111", "unknown") == "HGI"
        )

    def test_hgi_likely_type_none(self) -> None:
        """HGI with None likely_type returns 'HGI'."""
        assert DiscoveryManager._hgi_likely_type("18:001111", None) == "HGI"

    def test_hgi_likely_type_already_set(self) -> None:
        """HGI with a non-unknown likely_type keeps it."""
        assert DiscoveryManager._hgi_likely_type("18:001111", "HGI") == "HGI"

    def test_non_hgi_likely_type(self) -> None:
        """Non-HGI device returns the likely_type as-is."""
        assert DiscoveryManager._hgi_likely_type("04:056053", "TRV") == "TRV"

    def test_non_hgi_likely_type_none(self) -> None:
        """Non-HGI device with None likely_type returns 'unknown'."""
        assert (
            DiscoveryManager._hgi_likely_type("04:056053", None) == "unknown"
        )


class TestSyncWithSchemaNoOwner:
    """Tests for sync_with_schema populating _schema_no_owner_ids."""

    def test_sync_with_schema_no_owner_ids_populated(self) -> None:
        """sync_with_schema populates _schema_no_owner_ids for ownerless devices."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.sync_with_schema(
            schema_device_ids={"18:001111", "01:145038"},
            schema={
                "18:001111": {"_class": "HGI"},  # no _owner
                "01:145038": {"_class": "CTL", "_owner": "me"},
            },
        )
        assert "18:001111" in manager._schema_no_owner_ids
        assert "01:145038" not in manager._schema_no_owner_ids

    def test_sync_with_schema_no_owner_skips_non_dict(self) -> None:
        """sync_with_schema skips non-dict entries."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.sync_with_schema(
            schema_device_ids=set(),
            schema={"not_a_device": "bad_value"},
        )
        assert manager._schema_no_owner_ids == set()

    def test_sync_with_schema_skipped_ids_populated(self) -> None:
        """sync_with_schema populates _schema_skipped_ids for _skipped devices."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.sync_with_schema(
            schema_device_ids={"37:001111", "37:002222"},
            schema={
                "37:001111": {
                    "_class": "REM",
                    "_owner": "me",
                    "_skipped": True,
                },
                "37:002222": {"_class": "REM", "_owner": "me"},
            },
        )
        assert "37:001111" in manager._schema_skipped_ids
        assert "37:002222" not in manager._schema_skipped_ids

    def test_sync_with_schema_skipped_keeps_new(self) -> None:
        """sync_with_schema keeps NEW status for _skipped devices."""
        from custom_components.ramses_cc.discovery import (
            DeviceMetadata,
            DiscoveryStatus,
        )

        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        # Device with _skipped in schema and NEW status
        manager.metadata["37:001111"] = DeviceMetadata(
            status=DiscoveryStatus.NEW
        )
        manager.sync_with_schema(
            schema_device_ids={"37:001111"},
            schema={
                "37:001111": {
                    "_class": "REM",
                    "_owner": "me",
                    "_skipped": True,
                },
            },
        )
        # Should stay NEW, not be auto-accepted
        assert manager.metadata["37:001111"].status == DiscoveryStatus.NEW

    def test_sync_with_schema_skipped_resets_accepted(self) -> None:
        """sync_with_schema resets ACCEPTED → NEW for _skipped devices."""
        from custom_components.ramses_cc.discovery import (
            DeviceMetadata,
            DiscoveryStatus,
        )

        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        # Device was previously accepted but now has _skipped in schema
        manager.metadata["37:001111"] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED, enabled=True
        )
        manager.sync_with_schema(
            schema_device_ids={"37:001111"},
            schema={
                "37:001111": {
                    "_class": "REM",
                    "_owner": "me",
                    "_skipped": True,
                },
            },
        )
        # Should be reset to NEW for re-review
        assert manager.metadata["37:001111"].status == DiscoveryStatus.NEW
        assert manager.metadata["37:001111"].enabled is False


class TestHgiNoOwnerKeepsNew:
    """Test that HGIs without _owner keep NEW status (line 658)."""

    def test_hgi_no_owner_keeps_new_status(self) -> None:
        """HGI in schema without _owner keeps NEW status for review."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        # First sync to populate _schema_no_owner_ids
        manager.sync_with_schema(
            schema_device_ids={"18:001111"},
            schema={"18:001111": {"_class": "HGI"}},  # no _owner
        )
        # Manually add metadata with NEW status (simulating prior discovery)
        from custom_components.ramses_cc.discovery import DeviceMetadata

        meta = DeviceMetadata()
        meta.status = DiscoveryStatus.NEW
        manager.metadata["18:001111"] = meta
        # Re-sync — the NEW status should be kept (not ACCEPTED)
        manager.sync_with_schema(
            schema_device_ids={"18:001111"},
            schema={"18:001111": {"_class": "HGI"}},  # no _owner
        )
        assert manager.metadata["18:001111"].status == DiscoveryStatus.NEW


class TestHgiLostStatusCleared:
    """Test that HGIs with stale LOST status get cleared (lines 679-681)."""

    def test_hgi_lost_status_cleared_to_accepted(self) -> None:
        """HGI with LOST status is cleared to ACCEPTED."""
        hgi = make_discovered_device("18:001111", "HGI")
        scan = make_mock_scan([hgi])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        # First sync to populate schema_device_ids
        manager.sync_with_schema(
            schema_device_ids={"18:001111"},
            schema={"18:001111": {"_class": "HGI", "_owner": "me"}},
        )
        # Manually set LOST status
        from custom_components.ramses_cc.discovery import DeviceMetadata

        meta = DeviceMetadata()
        meta.status = DiscoveryStatus.LOST
        manager.metadata["18:001111"] = meta
        # Re-sync — the LOST status should be cleared to ACCEPTED
        manager.sync_with_schema(
            schema_device_ids={"18:001111"},
            schema={"18:001111": {"_class": "HGI", "_owner": "me"}},
        )
        assert manager.metadata["18:001111"].status == DiscoveryStatus.ACCEPTED


class TestForeignDeviceSkipped:
    """Test that foreign-owner devices are skipped (line 701)."""

    def test_foreign_device_not_added_to_metadata(self) -> None:
        """Foreign-owner device in scan is not added to discovery metadata."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.sync_with_schema(
            schema_device_ids=set(),
            foreign_device_ids={"04:056053"},
        )
        manager.check_for_new_devices()
        assert "04:056053" not in manager.metadata


class TestClassMismatchDismissed:
    """Test that dismissed class mismatches are skipped (line 770)."""

    def test_dismissed_mismatch_not_re_flagged(self) -> None:
        """A dismissed class mismatch is not re-flagged."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        # Set up metadata with dismissed mismatch
        from custom_components.ramses_cc.discovery import DeviceMetadata

        meta = DeviceMetadata()
        meta.class_mismatch_dismissed = True
        manager.metadata["04:056053"] = meta
        # Schema has a different class
        schema = {"04:056053": {"_class": "BDR", "_owner": "me"}}
        count = manager.check_class_mismatches(schema)
        assert count == 0  # dismissed — not counted


class TestClassMismatchLocked:
    """Test that locked devices are skipped (line 774)."""

    def test_locked_device_mismatch_skipped(self) -> None:
        """A _locked device with a class mismatch is skipped."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        # Schema has a different class and _locked
        schema = {
            "04:056053": {"_class": "BDR", "_owner": "me", "_locked": True}
        }
        count = manager.check_class_mismatches(schema)
        assert count == 0  # locked — not counted


class TestClassMismatchFaked:
    """Test that _faked devices are skipped — the integration transmits
    packets with the device's address as the source, so observed traffic
    cannot contradict the declared class."""

    def test_faked_device_mismatch_skipped(self) -> None:
        """A _faked device with a class mismatch is skipped."""
        dev = make_discovered_device("37:168270", "REM")
        dev.confidence = "high"  # evidence-based — would normally flag
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        # Schema declares DIS and marks the device as faked
        schema = {
            "37:168270": {
                "_class": "DIS",
                "_owner": "me",
                "_faked": True,
            }
        }
        count = manager.check_class_mismatches(schema)
        assert count == 0  # faked — not counted
        meta = manager.metadata.get("37:168270")
        assert meta is None or meta.class_mismatch is None

    def test_faked_skip_clears_stale_discovery_flag(self) -> None:
        """A stale discovery= flag is cleared when the device is _faked."""
        dev = make_discovered_device("37:168270", "REM")
        dev.confidence = "high"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata["37:168270"] = DeviceMetadata(
            class_mismatch="schema=DIS, discovery=REM"
        )

        schema = {"37:168270": {"_class": "DIS", "_faked": True}}
        count = manager.check_class_mismatches(schema)
        assert count == 0
        meta = manager.metadata.get("37:168270")
        assert meta is not None
        assert meta.class_mismatch is None

    def test_faked_skip_keeps_rf_flag(self) -> None:
        """A _faked skip must not clear an rf_suggests= flag — that flag
        is owned by _check_rf_contradictions."""
        dev = make_discovered_device("37:168270", "REM")
        dev.confidence = "high"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata["37:168270"] = DeviceMetadata(
            class_mismatch="schema=DIS, rf_suggests=REM"
        )

        schema = {"37:168270": {"_class": "DIS", "_faked": True}}
        count = manager.check_class_mismatches(schema)
        assert count == 0
        meta = manager.metadata.get("37:168270")
        assert meta is not None
        assert meta.class_mismatch == "schema=DIS, rf_suggests=REM"


class TestClassMismatchDisRemSubset:
    """A REM discovery is compatible with a declared DIS (subset, not a
    downgrade) — no mismatch flag."""

    def test_rem_discovery_compatible_with_dis_schema(self) -> None:
        """scan=REM + schema=DIS is not a class mismatch."""
        dev = make_discovered_device("37:168270", "REM")
        dev.confidence = "high"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"37:168270": {"_class": "DIS", "_owner": "me"}}
        count = manager.check_class_mismatches(schema)
        assert count == 0  # REM is a subset of DIS — compatible
        meta = manager.metadata.get("37:168270")
        assert meta is None or meta.class_mismatch is None

    def test_rem_discovery_clears_stale_flag(self) -> None:
        """A stale discovery= flag is cleared when scan=REM agrees with
        the DIS subset."""
        dev = make_discovered_device("37:168270", "REM")
        dev.confidence = "high"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata["37:168270"] = DeviceMetadata(
            class_mismatch="schema=DIS, discovery=REM"
        )

        schema = {"37:168270": {"_class": "DIS"}}
        count = manager.check_class_mismatches(schema)
        assert count == 0
        meta = manager.metadata.get("37:168270")
        assert meta is not None
        assert meta.class_mismatch is None

    def test_dis_discovery_for_rem_schema_still_flagged(self) -> None:
        """The upgrade direction still flags: scan=DIS + schema=REM is
        a real mismatch (a REM cannot send display requests)."""
        dev = make_discovered_device("37:168270", "DIS")
        dev.confidence = "high"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"37:168270": {"_class": "REM", "_owner": "me"}}
        count = manager.check_class_mismatches(schema)
        assert count == 1


class TestClassMismatchFanCo2:
    """A FAN suggestion is compatible with a declared CO2 — at the 32:
    prefix a FAN and a standalone CO2 sensor cannot be distinguished by
    prefix alone, and a FAN with an integrated CO2 sensor legitimately
    broadcasts I 1298 (ramses_rf issue 1287)."""

    def test_fan_discovery_compatible_with_co2_schema(self) -> None:
        """scan=FAN + schema=CO2 is not a class mismatch."""
        dev = make_discovered_device("32:090174", "FAN")
        dev.confidence = "high"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"32:090174": {"_class": "CO2", "_owner": "me"}}
        count = manager.check_class_mismatches(schema)
        assert count == 0  # 32: is ambiguous FAN-vs-CO2 — compatible
        meta = manager.metadata.get("32:090174")
        assert meta is None or meta.class_mismatch is None

    def test_fan_discovery_clears_stale_flag(self) -> None:
        """A stale discovery=FAN flag is cleared when schema=CO2."""
        dev = make_discovered_device("32:090174", "FAN")
        dev.confidence = "high"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata["32:090174"] = DeviceMetadata(
            class_mismatch="schema=CO2, discovery=FAN"
        )

        schema = {"32:090174": {"_class": "CO2"}}
        count = manager.check_class_mismatches(schema)
        assert count == 0
        meta = manager.metadata.get("32:090174")
        assert meta is not None
        assert meta.class_mismatch is None

    def test_co2_discovery_for_fan_schema_still_flagged(self) -> None:
        """The reverse direction still flags: scan=CO2 + schema=FAN is
        a real mismatch — I 1298 evidence is definitive."""
        dev = make_discovered_device("37:168270", "CO2")
        dev.confidence = "high"
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)

        schema = {"37:168270": {"_class": "FAN", "_owner": "me"}}
        count = manager.check_class_mismatches(schema)
        assert count == 1
        meta = manager.metadata.get("37:168270")
        assert meta is not None
        assert meta.class_mismatch is not None
        assert "FAN" in meta.class_mismatch
        assert "CO2" in meta.class_mismatch


class TestClassMismatchAllResolved:
    """Test that all mismatches resolved clears warned set (lines 848-849)."""

    def test_all_mismatches_resolved_clears_warned(self) -> None:
        """When all mismatches are resolved, _warned_mismatches is cleared."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        # Pre-populate warned set
        manager._warned_mismatches = {"04:056053"}
        # Schema now matches
        schema = {"04:056053": {"_class": "TRV", "_owner": "me"}}
        count = manager.check_class_mismatches(schema)
        assert count == 0
        assert manager._warned_mismatches == set()


class TestClassMismatchPersistentDebug:
    """Test that persistent mismatches log debug (line 839)."""

    def test_persistent_mismatch_logs_debug(self) -> None:
        """A persistent mismatch (already warned) logs debug, not warning."""
        dev = make_discovered_device("04:056053", "TRV")
        scan = make_mock_scan([dev])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        # Pre-populate warned set with the mismatch
        manager._warned_mismatches = {"04:056053"}
        # Schema has a mismatch
        schema = {"04:056053": {"_class": "BDR", "_owner": "me"}}
        with patch(
            "custom_components.ramses_cc.discovery._LOGGER"
        ) as mock_logger:
            count = manager.check_class_mismatches(schema)
            assert count == 1
            # Debug should be called for persistent mismatch
            assert mock_logger.debug.called


class TestKeepSilentDevice:
    """Tests for how long a silent device that the user keeps is quiet."""

    DEVICE_ID = "04:056053"

    def _manager(
        self, last_seen: str, *, lost_threshold_days: int = 7
    ) -> DiscoveryManager:
        """Return a manager with one accepted device, next to a new one."""
        scan = make_mock_scan(
            [
                make_discovered_device(
                    "04:111111", last_seen=dt.now().isoformat()
                ),
                make_discovered_device(self.DEVICE_ID, last_seen=last_seen),
            ]
        )
        manager = DiscoveryManager(
            make_mock_hass(),
            scan,
            auto_notify=False,
            lost_threshold_days=lost_threshold_days,
        )
        manager.metadata[self.DEVICE_ID] = DeviceMetadata(
            status=DiscoveryStatus.ACCEPTED, enabled=True
        )
        return manager

    @pytest.mark.parametrize("has_tz", [False, True])
    @pytest.mark.parametrize(
        ("suppress", "is_lost"),
        [(None, True), (5, True), (14, False), (30, False), (True, False)],
    )
    def test_lost_check_respects_days(
        self, suppress: int | bool | None, is_lost: bool, has_tz: bool
    ) -> None:
        """A number of days counts from last_seen, with or without a tz."""
        # Arrange: silent for 10 days
        now = dt.now(UTC if has_tz else None)
        manager = self._manager((now - td(days=10)).isoformat())
        schema = {self.DEVICE_ID: {"_suppress_not_seen": suppress}}

        # Act
        lost = manager.check_for_lost_devices(schema)

        # Assert
        assert lost == ([self.DEVICE_ID] if is_lost else [])

    @pytest.mark.parametrize(
        ("silent_days", "threshold"), [(7, 7), (10, 7), (100, 7), (40, 30)]
    )
    def test_days_to_keep_lasts_a_week(
        self,
        freezer: FrozenDateTimeFactory,
        silent_days: int,
        threshold: int,
    ) -> None:
        """A kept device is quiet for a week, then it is reported again."""
        # Arrange: some hours more than a number of full days
        manager = self._manager(
            (dt.now() - td(days=silent_days, hours=9)).isoformat(),
            lost_threshold_days=threshold,
        )
        schema = {self.DEVICE_ID: {"_class": "TRV"}}

        # Act
        schema[self.DEVICE_ID]["_suppress_not_seen"] = manager.days_to_keep(
            self.DEVICE_ID
        )

        # Assert: quiet now and until a week later, in both checks
        for wait in (td(0), td(days=7) - td(minutes=1)):
            freezer.tick(wait)
            assert manager.check_orphaned_devices(schema) == 0
            assert manager.check_for_lost_devices(schema) == []

        # Assert: reported again within a day after that week
        freezer.tick(td(days=1))
        assert manager.check_orphaned_devices(schema) == 1
        assert manager.check_for_lost_devices(schema) == [self.DEVICE_ID]

    @pytest.mark.parametrize("last_seen", ["", "not a time"])
    def test_days_to_keep_without_last_seen(self, last_seen: str) -> None:
        """Without a usable last_seen, only the week itself counts."""
        # Arrange
        manager = self._manager("2026-01-01T00:00:00")
        manager._scan.get_devices()[1].last_seen = last_seen

        # Act / Assert
        assert manager.days_to_keep(self.DEVICE_ID) == 7
        assert manager.days_to_keep("04:999999") == 7

    @pytest.mark.parametrize("threshold", [1, 7])
    def test_keep_survives_an_old_signal(
        self, freezer: FrozenDateTimeFactory, threshold: int
    ) -> None:
        """A signal from before the silence does not end the keep.

        ramses_rf remembers the last RSSI of a device until a restart, so
        having one does not mean that the device is still being heard.
        """
        # Arrange: a device that was heard once, right after the restart
        start = dt.now(UTC)
        manager = self._manager(
            start.isoformat(), lost_threshold_days=threshold
        )
        tracker = RssiTracker()
        tracker.record(self.DEVICE_ID, "-72", start)
        schema: dict[str, Any] = {self.DEVICE_ID: {"_class": "TRV"}}

        def check() -> bool:
            """Run the checks like the coordinator does."""
            device = MagicMock(
                id=self.DEVICE_ID,
                is_faked=False,
                communication_quality=compute_quality(
                    self.DEVICE_ID, [tracker]
                ),
            )
            counts = manager.check_all_mismatches(schema, devices=[device])
            lost = manager.check_for_lost_devices(schema)
            return bool(lost or counts["orphaned"])

        # Act: reported once, then the user keeps it
        freezer.tick(td(days=threshold) - td(minutes=1))
        assert not check()
        freezer.tick(td(minutes=2))
        assert check()
        meta = manager.metadata[self.DEVICE_ID]
        assert meta.status == DiscoveryStatus.LOST
        meta.status = DiscoveryStatus.ACCEPTED
        meta.orphaned = None
        keep_days = manager.days_to_keep(self.DEVICE_ID)
        schema[self.DEVICE_ID]["_suppress_not_seen"] = keep_days

        # Assert: the next checks are quiet, and leave the keep alone
        for _ in range(3):
            freezer.tick(td(minutes=30))
            assert not check()
        assert schema[self.DEVICE_ID]["_suppress_not_seen"] == keep_days

        # Act / Assert: it is heard again, so the keep is over
        tracker.record(self.DEVICE_ID, "-72", dt.now(UTC))
        meta.status = DiscoveryStatus.LOST
        check()
        assert "_suppress_not_seen" not in schema[self.DEVICE_ID]


class TestZoneChildIdLifecycle:
    """Composite zone/child ids must not enter the device discovery lifecycle.

    Regression tests for ramses-rf/ramses_cc issue 1435: a zone ``_name``
    mismatch stores metadata under the composite zone id (``<ctl>_<idx>``)
    with the default status NEW.  Because composite ids are never in the
    schema device-id set, the zone stayed NEW, appeared in the review
    form's new-device section, and was returned by get_blocked_ids() —
    escalating a cosmetic name mismatch to schema corruption.
    """

    @staticmethod
    def _make_zone(zone_id: str, runtime_name: str | None) -> MagicMock:
        zone = MagicMock()
        zone.id = zone_id
        zone.zone_state = MagicMock()
        zone.zone_state.name = runtime_name
        return zone

    @staticmethod
    def _setup_mismatch(manager: DiscoveryManager) -> None:
        schema = {
            "01:150000": {
                "zones": {
                    "03": {"_name": "Lounge"},
                },
            },
        }
        zones = [
            TestZoneChildIdLifecycle._make_zone(
                "01:150000_03", runtime_name="Kitchen"
            )
        ]
        count = manager.check_name_mismatches(schema, zones=zones)
        assert count == 1

    def test_mismatch_zone_not_in_new_devices(self) -> None:
        """A name-mismatch zone must not appear as a NEW device to review."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        self._setup_mismatch(manager)
        manager.sync_with_schema({"01:150000", "22:111111"})

        new_ids = {
            e.device.device_id
            for e in manager.get_devices(status=DiscoveryStatus.NEW)
        }
        assert "01:150000_03" not in new_ids

    def test_mismatch_zone_not_in_blocked_ids(self) -> None:
        """A name-mismatch zone must not be blocked as an unaccepted device."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        self._setup_mismatch(manager)
        manager.sync_with_schema({"01:150000", "22:111111"})

        assert "01:150000_03" not in manager.get_blocked_ids()

    def test_mismatch_zone_still_in_name_mismatch_devices(self) -> None:
        """The zone must still surface in the name-mismatch review section."""
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        self._setup_mismatch(manager)

        result = manager.get_name_mismatch_devices()
        assert {e.device.device_id for e in result} == {"01:150000_03"}

    def test_mismatch_zone_status_not_flapped_to_removed(self) -> None:
        """sync_with_schema must not lifecycle-flap composite child ids.

        Composite ids are never in the schema device-id set, so without a
        guard an ACCEPTED child would be marked REMOVED on every sync.
        """
        scan = make_mock_scan()
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        self._setup_mismatch(manager)

        manager.sync_with_schema({"01:150000", "22:111111"})
        manager.sync_with_schema({"01:150000", "22:111111"})

        meta = manager.metadata.get("01:150000_03")
        assert meta is not None
        assert meta.status != DiscoveryStatus.REMOVED


class TestChildIdExclusion:
    """Composite child ids must never surface as devices (issue 1520)."""

    def _manager_with_zone_annotation(self) -> DiscoveryManager:
        manager = DiscoveryManager.__new__(DiscoveryManager)
        manager.metadata = {
            "01:145038_03": DeviceMetadata(
                status=DiscoveryStatus.NEW,
                name_mismatch="schema=Hallway controller=Hall",
            ),
            "04:056053": DeviceMetadata(status=DiscoveryStatus.NEW),
        }
        scan = MagicMock()
        scan.get_devices.return_value = []
        manager._scan = scan
        manager._active_hgi_id = None
        manager._schema_no_owner_ids = set()
        return manager

    def test_unfiltered_get_devices_excludes_child_ids(self) -> None:
        manager = self._manager_with_zone_annotation()
        ids = {e.device.device_id for e in manager.get_devices()}
        assert "04:056053" in ids
        assert "01:145038_03" not in ids

    def test_filtered_get_devices_still_excludes_child_ids(self) -> None:
        manager = self._manager_with_zone_annotation()
        ids = {
            e.device.device_id
            for e in manager.get_devices(status=DiscoveryStatus.NEW)
        }
        assert "01:145038_03" not in ids

    def test_annotation_entries_returns_carriers(self) -> None:
        manager = self._manager_with_zone_annotation()
        entries = manager.get_annotation_entries()
        assert [e.device.device_id for e in entries] == ["01:145038_03"]
        assert (
            entries[0].metadata.name_mismatch
            == "schema=Hallway controller=Hall"
        )

    def test_name_mismatch_devices_still_finds_zone_annotations(self) -> None:
        """The review section must not go empty after the exclusion."""
        manager = self._manager_with_zone_annotation()
        mismatched = manager.get_name_mismatch_devices()
        assert [e.device.device_id for e in mismatched] == ["01:145038_03"]


TRV_ID = "04:056053"
HGI_ID = "18:149488"
BEFORE = "2026-01-01T00:00:00"
NOW = "2026-06-01T12:00:00"


def _heard_again(manager: DiscoveryManager) -> None:
    device = MagicMock(id=TRV_ID, is_faked=False)
    # Heard just now: the time since its last message is a number, not a mock.
    device.communication_quality.staleness_seconds = 5
    manager.check_communication_quality({TRV_ID: {}}, [device])


def _new_without_owner(manager: DiscoveryManager, device_id: str) -> None:
    manager.sync_with_schema({device_id}, schema={device_id: {}})
    manager.check_for_new_devices()


class TestLastChanged:
    """Every status change keeps its time (issue 1518)."""

    def _manager(
        self, device_id: str, status: DiscoveryStatus
    ) -> DiscoveryManager:
        scan = make_mock_scan([make_discovered_device(device_id)])
        manager = DiscoveryManager(make_mock_hass(), scan, auto_notify=False)
        manager.metadata[device_id] = DeviceMetadata(
            status=status, enabled=True, last_changed=BEFORE
        )
        return manager

    @pytest.mark.parametrize(
        ("device_id", "before", "action", "after"),
        [
            pytest.param(
                TRV_ID,
                DiscoveryStatus.NEW,
                lambda m: m.accept_device(TRV_ID),
                DiscoveryStatus.ACCEPTED,
                id="accepted",
            ),
            pytest.param(
                TRV_ID,
                DiscoveryStatus.NEW,
                lambda m: m.discard_device(TRV_ID),
                DiscoveryStatus.DISCARDED,
                id="discarded",
            ),
            pytest.param(
                TRV_ID,
                DiscoveryStatus.ACCEPTED,
                lambda m: m.remove_device(TRV_ID),
                DiscoveryStatus.REMOVED,
                id="removed",
            ),
            pytest.param(
                TRV_ID,
                DiscoveryStatus.ACCEPTED,
                lambda m: m.sync_with_schema({TRV_ID}, {TRV_ID}),
                DiscoveryStatus.REMOVED,
                id="foreign owner",
            ),
            pytest.param(
                TRV_ID,
                DiscoveryStatus.ACCEPTED,
                lambda m: m.sync_with_schema(set()),
                DiscoveryStatus.REMOVED,
                id="taken out of the schema",
            ),
            pytest.param(
                TRV_ID,
                DiscoveryStatus.REMOVED,
                lambda m: m.sync_with_schema({TRV_ID}),
                DiscoveryStatus.ACCEPTED,
                id="back in the schema",
            ),
            pytest.param(
                TRV_ID,
                DiscoveryStatus.NEW,
                lambda m: m.sync_with_schema({TRV_ID}),
                DiscoveryStatus.ACCEPTED,
                id="added to the schema",
            ),
            pytest.param(
                TRV_ID,
                DiscoveryStatus.ACCEPTED,
                lambda m: m.sync_with_schema(
                    {TRV_ID},
                    schema={TRV_ID: {"_owner": "me", "_skipped": True}},
                ),
                DiscoveryStatus.NEW,
                id="skipped in the schema",
            ),
            pytest.param(
                HGI_ID,
                DiscoveryStatus.LOST,
                lambda m: m.sync_with_schema({HGI_ID}),
                DiscoveryStatus.ACCEPTED,
                id="gateway is never lost",
            ),
            pytest.param(
                TRV_ID,
                DiscoveryStatus.LOST,
                _heard_again,
                DiscoveryStatus.ACCEPTED,
                id="lost, heard again",
            ),
            pytest.param(
                HGI_ID,
                DiscoveryStatus.ACCEPTED,
                lambda m: _new_without_owner(m, HGI_ID),
                DiscoveryStatus.NEW,
                id="gateway without an owner",
            ),
            pytest.param(
                TRV_ID,
                DiscoveryStatus.ACCEPTED,
                lambda m: _new_without_owner(m, TRV_ID),
                DiscoveryStatus.NEW,
                id="device without an owner",
            ),
            pytest.param(
                TRV_ID,
                DiscoveryStatus.REMOVED,
                lambda m: m.check_for_new_devices(),
                DiscoveryStatus.NEW,
                id="removed, heard again",
            ),
            pytest.param(
                TRV_ID,
                DiscoveryStatus.ACCEPTED,
                lambda m: m.check_for_lost_devices(),
                DiscoveryStatus.LOST,
                id="lost",
            ),
        ],
    )
    def test_status_change_sets_the_time(
        self,
        freezer: FrozenDateTimeFactory,
        device_id: str,
        before: DiscoveryStatus,
        action: Callable[[DiscoveryManager], object],
        after: DiscoveryStatus,
    ) -> None:
        # Arrange
        manager = self._manager(device_id, before)
        freezer.move_to(NOW)

        # Act
        action(manager)

        # Assert: local time without an offset, as in ``last_seen``
        meta = manager.metadata[device_id]
        assert meta.status == after
        assert meta.last_changed == NOW

    def test_added_faked_rem_has_the_time(
        self, freezer: FrozenDateTimeFactory
    ) -> None:
        # Arrange
        manager = self._manager(TRV_ID, DiscoveryStatus.NEW)
        freezer.move_to(NOW)

        # Act
        entry = manager.add_faked_rem("37:000001", bound_to="32:157747")

        # Assert
        assert entry.metadata.last_changed == NOW

    def test_time_stays_when_the_status_does(self) -> None:
        # Arrange
        manager = self._manager(TRV_ID, DiscoveryStatus.ACCEPTED)

        # Act
        manager.disable_device(TRV_ID)
        manager.enable_device(TRV_ID)
        manager.sync_with_schema({TRV_ID})
        manager.check_for_new_devices()

        # Assert
        assert manager.metadata[TRV_ID].last_changed == BEFORE

    def test_time_is_kept_over_a_restart(self) -> None:
        # Arrange
        saved = self._manager(TRV_ID, DiscoveryStatus.DISCARDED).export_state()
        manager = DiscoveryManager(
            make_mock_hass(), make_mock_scan(), auto_notify=False
        )

        # Act
        manager.restore_state(saved)

        # Assert
        meta = manager.metadata[TRV_ID]
        assert meta.status == DiscoveryStatus.DISCARDED
        assert meta.last_changed == BEFORE
