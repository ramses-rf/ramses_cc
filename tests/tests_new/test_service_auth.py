"""Tests for admin enforcement of sensitive ramses_cc services."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.components.sensor import (
    DOMAIN as SENSOR_ENTITY_DOMAIN,
    SensorDeviceClass,
)
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import Unauthorized, UnknownUser
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import DATA_DOMAIN_PLATFORM_ENTITIES
from pytest_homeassistant.common import (  # type: ignore[import-untyped]
    MockConfigEntry,
    MockEntity,
    MockUser,
)

from custom_components.ramses_cc import (
    async_register_domain_services,
    async_setup,
)
from custom_components.ramses_cc.const import (
    CONF_ADVANCED_FEATURES,
    CONF_ENFORCE_SERVICE_ADMIN,
    CONF_SEND_PACKET,
    DOMAIN,
)
from custom_components.ramses_cc.schemas import (
    SCH_ADVANCED_FEATURES,
    SVCS_RAMSES_CLIMATE,
    SVCS_RAMSES_NUMBER,
    SVCS_RAMSES_REMOTE,
    SVCS_RAMSES_SENSOR,
    SVCS_RAMSES_WATER_HEATER,
)
from custom_components.ramses_cc.service_auth import (
    ADMIN_ONLY_DOMAIN_SERVICES,
    ADMIN_ONLY_ENTITY_SERVICES,
    RamsesAdminRequiredError,
    async_verify_service_admin,
)

TEST_DEVICE_ID = "32:123456"
TEST_ENTITY_ID = "sensor.test_room_temperature"


@pytest.fixture
async def hass_user(hass: HomeAssistant, local_auth: Any) -> MockUser:
    """Return a normal, non-admin user."""
    user_group = await hass.auth.async_get_group(GROUP_ID_USER)
    return MockUser(groups=[user_group]).add_to_hass(hass)


def _add_config_entry(
    hass: HomeAssistant, advanced_features: dict[str, Any] | None = None
) -> MockConfigEntry:
    """Add a ramses_cc config entry with the supplied advanced options."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={CONF_ADVANCED_FEATURES: advanced_features or {}},
    )
    entry.add_to_hass(hass)
    return entry


def _service_call(
    hass: HomeAssistant, user_id: str | None = None
) -> ServiceCall:
    """Return a service call with the supplied user context."""
    return ServiceCall(
        hass,
        DOMAIN,
        "send_packet",
        {},
        context=Context(user_id=user_id),
    )


def _mock_coordinator(hass: HomeAssistant) -> MagicMock:
    """Return a coordinator mock for domain service registration tests."""
    coordinator = MagicMock()
    coordinator.hass = hass
    coordinator.async_force_update = AsyncMock()
    coordinator.async_send_packet = AsyncMock()
    return coordinator


def _add_entity_registry_entry(hass: HomeAssistant) -> None:
    """Add a ramses_cc entity registry entry for domain permissions."""
    entity_registry = er.async_get(hass)
    entity_registry.async_get_or_create(
        SENSOR_ENTITY_DOMAIN,
        DOMAIN,
        "test_unique_id",
        suggested_object_id="test_room_temperature",
    )


async def test_system_context_is_allowed_without_user(
    hass: HomeAssistant,
) -> None:
    """Automations and internal calls have no user id and remain allowed."""
    _add_config_entry(hass)

    await async_verify_service_admin(_service_call(hass), "send_packet")


async def test_admin_user_is_allowed(
    hass: HomeAssistant, hass_admin_user: MockUser
) -> None:
    """Admin users can call sensitive services."""
    _add_config_entry(hass)

    await async_verify_service_admin(
        _service_call(hass, hass_admin_user.id), "send_packet"
    )


async def test_owner_user_is_allowed(
    hass: HomeAssistant, hass_owner_user: MockUser
) -> None:
    """Owner users can call sensitive services."""
    _add_config_entry(hass)

    await async_verify_service_admin(
        _service_call(hass, hass_owner_user.id), "send_packet"
    )


async def test_non_admin_user_is_rejected_by_default(
    hass: HomeAssistant, hass_user: MockUser
) -> None:
    """A normal user is rejected when the enforcement key is absent."""
    _add_config_entry(hass)

    with pytest.raises(RamsesAdminRequiredError) as err:
        await async_verify_service_admin(
            _service_call(hass, hass_user.id), "send_packet"
        )

    assert isinstance(err.value, Unauthorized)
    assert err.value.translation_domain == DOMAIN
    assert err.value.translation_key == "service_admin_required"
    assert err.value.translation_placeholders == {
        "service": "ramses_cc.send_packet"
    }
    assert str(err.value) == (
        "Administrator privileges are required to call ramses_cc.send_packet."
    )


async def test_unknown_user_is_rejected(
    hass: HomeAssistant,
) -> None:
    """Unknown users are rejected before the admin policy is evaluated."""
    _add_config_entry(hass)

    with pytest.raises(UnknownUser):
        await async_verify_service_admin(
            _service_call(hass, "missing-user"), "send_packet"
        )


async def test_non_admin_user_is_allowed_when_enforcement_disabled(
    hass: HomeAssistant, hass_user: MockUser
) -> None:
    """The advanced option restores the legacy behaviour when disabled."""
    _add_config_entry(hass, {CONF_ENFORCE_SERVICE_ADMIN: False})

    await async_verify_service_admin(
        _service_call(hass, hass_user.id), "send_packet"
    )


async def test_domain_service_rejects_non_admin_before_handler(
    hass: HomeAssistant, hass_user: MockUser
) -> None:
    """A gated domain service is rejected before reaching the coordinator."""
    entry = _add_config_entry(hass, {CONF_SEND_PACKET: True})
    coordinator = _mock_coordinator(hass)
    async_register_domain_services(hass, entry, coordinator)

    with pytest.raises(RamsesAdminRequiredError):
        await hass.services.async_call(
            DOMAIN,
            "send_packet",
            {
                "device_id": TEST_DEVICE_ID,
                "verb": "RQ",
                "code": "1234",
                "payload": "00",
            },
            blocking=True,
            context=Context(user_id=hass_user.id),
        )

    coordinator.async_send_packet.assert_not_awaited()


async def test_domain_service_allows_admin(
    hass: HomeAssistant, hass_admin_user: MockUser
) -> None:
    """A gated domain service reaches the coordinator for an admin user."""
    entry = _add_config_entry(hass, {CONF_SEND_PACKET: True})
    coordinator = _mock_coordinator(hass)
    async_register_domain_services(hass, entry, coordinator)
    _add_entity_registry_entry(hass)

    await hass.services.async_call(
        DOMAIN,
        "send_packet",
        {
            "device_id": TEST_DEVICE_ID,
            "verb": "RQ",
            "code": "1234",
            "payload": "00",
        },
        blocking=True,
        context=Context(user_id=hass_admin_user.id),
    )

    coordinator.async_send_packet.assert_awaited_once()


async def test_domain_service_allows_system_context(
    hass: HomeAssistant,
) -> None:
    """A gated domain service remains callable without a user context."""
    entry = _add_config_entry(hass, {CONF_SEND_PACKET: True})
    coordinator = _mock_coordinator(hass)
    async_register_domain_services(hass, entry, coordinator)

    await hass.services.async_call(
        DOMAIN,
        "send_packet",
        {
            "device_id": TEST_DEVICE_ID,
            "verb": "RQ",
            "code": "1234",
            "payload": "00",
        },
        blocking=True,
    )

    coordinator.async_send_packet.assert_awaited_once()


async def test_open_domain_service_allows_non_admin(
    hass: HomeAssistant, hass_user: MockUser
) -> None:
    """Ungated domain services remain available to normal users."""
    entry = _add_config_entry(hass)
    coordinator = _mock_coordinator(hass)
    async_register_domain_services(hass, entry, coordinator)

    _add_entity_registry_entry(hass)

    await hass.services.async_call(
        DOMAIN,
        "force_update",
        {},
        blocking=True,
        context=Context(user_id=hass_user.id),
    )

    coordinator.async_force_update.assert_awaited_once()


def _add_sensor_entity(hass: HomeAssistant) -> MockEntity:
    """Add a mock temperature sensor to HA's platform entity mapping."""
    entity = MockEntity(
        entity_id=TEST_ENTITY_ID,
        available=True,
        should_poll=False,
        device_class=SensorDeviceClass.TEMPERATURE,
    )
    entity.async_put_room_temp = AsyncMock()  # type: ignore[attr-defined]

    platform_entities = hass.data.setdefault(DATA_DOMAIN_PLATFORM_ENTITIES, {})
    platform_entities.setdefault((SENSOR_ENTITY_DOMAIN, DOMAIN), {})[
        entity.entity_id
    ] = entity
    return entity


def test_advanced_features_schema_enforces_admin_by_default() -> None:
    """The advanced feature schema defaults to enforcing admin services."""
    assert SCH_ADVANCED_FEATURES({})[CONF_ENFORCE_SERVICE_ADMIN] is True
    assert (
        SCH_ADVANCED_FEATURES({CONF_ENFORCE_SERVICE_ADMIN: False})[
            CONF_ENFORCE_SERVICE_ADMIN
        ]
        is False
    )


def test_admin_only_service_matrix_is_explicit() -> None:
    """The sensitive-service matrix is deliberately maintained."""
    assert (
        frozenset(
            {
                "accept_discovered_device",
                "add_faked_rem",
                "bind_device",
                "disable_discovered_device",
                "discard_discovered_device",
                "discover_known_devices",
                "enable_discovered_device",
                "probe_hvac_binding",
                "remove_device",
                "remove_discovered_device",
                "send_packet",
                "set_fan_param",
                "set_polling_interval",
                "sync_topology",
                "unbind_device",
                "update_fan_params",
            }
        )
        == ADMIN_ONLY_DOMAIN_SERVICES
    )
    assert (
        frozenset(
            {
                "add_command",
                "delete_command",
                "fake_dhw_temp",
                "fake_zone_temp",
                "learn_command",
                "put_co2_level",
                "put_dhw_temp",
                "put_indoor_humidity",
                "put_room_temp",
                "put_ventilation_demand",
                "reset_dhw_params",
                "reset_filter_counter",
                "reset_zone_config",
                "send_command",
                "set_dhw_params",
                "set_zone_config",
            }
        )
        == ADMIN_ONLY_ENTITY_SERVICES
    )


def test_admin_only_entity_services_are_registered_service_names() -> None:
    """Every gated entity service name exists in an entity service map."""
    entity_services = (
        SVCS_RAMSES_CLIMATE.keys()
        | SVCS_RAMSES_REMOTE.keys()
        | SVCS_RAMSES_SENSOR.keys()
        | SVCS_RAMSES_WATER_HEATER.keys()
        | SVCS_RAMSES_NUMBER.keys()
    )

    assert entity_services >= ADMIN_ONLY_ENTITY_SERVICES


async def test_admin_only_domain_services_are_registered_service_names(
    hass: HomeAssistant,
) -> None:
    """Every gated domain service name is registered when available."""
    entry = _add_config_entry(hass, {CONF_SEND_PACKET: True})
    coordinator = _mock_coordinator(hass)
    async_register_domain_services(hass, entry, coordinator)

    for service_name in ADMIN_ONLY_DOMAIN_SERVICES:
        assert hass.services.has_service(DOMAIN, service_name), service_name


async def test_options_flow_exposes_enforce_service_admin(
    hass: HomeAssistant,
) -> None:
    """The advanced options form exposes the enforcement escape hatch."""
    entry = _add_config_entry(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "advanced_features"}
    )

    assert result.get("step_id") == "advanced_features"
    data_schema = result.get("data_schema")
    assert data_schema is not None
    key = next(
        key
        for key in data_schema.schema
        if getattr(key, "schema", key) == CONF_ENFORCE_SERVICE_ADMIN
    )
    assert key.description["suggested_value"] is True


async def test_domain_service_enforcement_option_is_read_at_call_time(
    hass: HomeAssistant, hass_user: MockUser
) -> None:
    """Changing the option takes effect without re-registering services."""
    entry = _add_config_entry(
        hass,
        {
            CONF_SEND_PACKET: True,
            CONF_ENFORCE_SERVICE_ADMIN: False,
        },
    )
    coordinator = _mock_coordinator(hass)
    async_register_domain_services(hass, entry, coordinator)
    _add_entity_registry_entry(hass)
    service_data = {
        "device_id": TEST_DEVICE_ID,
        "verb": "RQ",
        "code": "1234",
        "payload": "00",
    }

    await hass.services.async_call(
        DOMAIN,
        "send_packet",
        service_data,
        blocking=True,
        context=Context(user_id=hass_user.id),
    )
    assert coordinator.async_send_packet.await_count == 1

    hass.config_entries.async_update_entry(
        entry,
        options={
            CONF_ADVANCED_FEATURES: {
                CONF_SEND_PACKET: True,
                CONF_ENFORCE_SERVICE_ADMIN: True,
            }
        },
    )

    with pytest.raises(RamsesAdminRequiredError):
        await hass.services.async_call(
            DOMAIN,
            "send_packet",
            service_data,
            blocking=True,
            context=Context(user_id=hass_user.id),
        )
    assert coordinator.async_send_packet.await_count == 1


async def test_entity_service_rejects_non_admin_before_handler(
    hass: HomeAssistant, hass_user: MockUser
) -> None:
    """A gated entity service is rejected before the entity method runs."""
    _add_config_entry(hass)
    assert await async_setup(hass, {})
    entity = _add_sensor_entity(hass)

    with pytest.raises(RamsesAdminRequiredError):
        await hass.services.async_call(
            DOMAIN,
            "put_room_temp",
            {"temperature": 21.0},
            target={"entity_id": TEST_ENTITY_ID},
            blocking=True,
            context=Context(user_id=hass_user.id),
        )

    entity.async_put_room_temp.assert_not_called()


async def test_entity_service_allows_admin_and_strips_target_fields(
    hass: HomeAssistant, hass_admin_user: MockUser
) -> None:
    """A gated entity service dispatches only service fields for an admin."""
    _add_config_entry(hass)
    assert await async_setup(hass, {})
    entity = _add_sensor_entity(hass)

    await hass.services.async_call(
        DOMAIN,
        "put_room_temp",
        {"temperature": 21.0},
        target={"entity_id": TEST_ENTITY_ID},
        blocking=True,
        context=Context(user_id=hass_admin_user.id),
    )

    entity.async_put_room_temp.assert_awaited_once_with(temperature=21.0)


async def test_entity_service_allows_system_context(
    hass: HomeAssistant,
) -> None:
    """A gated entity service remains callable without a user context."""
    _add_config_entry(hass)
    assert await async_setup(hass, {})
    entity = _add_sensor_entity(hass)

    await hass.services.async_call(
        DOMAIN,
        "put_room_temp",
        {"temperature": 21.0},
        target={"entity_id": TEST_ENTITY_ID},
        blocking=True,
    )

    entity.async_put_room_temp.assert_awaited_once_with(temperature=21.0)
