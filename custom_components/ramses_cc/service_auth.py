"""Runtime admin enforcement for sensitive ramses_cc services."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any, Final

from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    HomeAssistantError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.service import remove_entity_service_fields

from .const import CONF_ADVANCED_FEATURES, CONF_ENFORCE_SERVICE_ADMIN, DOMAIN

_LOGGER = logging.getLogger(__name__)

ADMIN_ONLY_DOMAIN_SERVICES: Final = frozenset(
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

ADMIN_ONLY_ENTITY_SERVICES: Final = frozenset(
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

ServiceHandler = Callable[[ServiceCall], Awaitable[None]]
EntityServiceHandler = Callable[[Entity, ServiceCall], Awaitable[Any]]

DATA_ADMIN_BYPASS_LOGGED: Final = f"{DOMAIN}_admin_bypass_logged"


class RamsesAdminRequiredError(Unauthorized):
    """Raised when a non-admin user calls a sensitive service."""

    def __init__(self, context: Context, service_name: str) -> None:
        """Initialise the error with REST and websocket metadata."""
        HomeAssistantError.__init__(
            self,
            f"Administrator privileges are required to call {service_name}.",
            translation_domain=DOMAIN,
            translation_key="service_admin_required",
            translation_placeholders={"service": service_name},
        )
        self.context = context
        self.user_id = context.user_id
        self.entity_id = None
        self.config_entry_id = None
        self.perm_category = None
        self.permission = None


def service_admin_enforcement_enabled(hass: HomeAssistant) -> bool:
    """Return True when sensitive services require an administrator."""
    entries = hass.config_entries.async_entries(DOMAIN)
    if not entries:
        return True

    advanced_features = entries[0].options.get(CONF_ADVANCED_FEATURES, {})
    return bool(advanced_features.get(CONF_ENFORCE_SERVICE_ADMIN, True))


async def async_verify_service_admin(
    call: ServiceCall, service_name: str
) -> None:
    """Verify that a user-context service call is made by an admin."""
    await async_verify_admin(call.hass, call.context, service_name)


async def async_verify_admin(
    hass: HomeAssistant, context: Context, service_name: str
) -> None:
    """Verify that an action in a user context is made by an admin.

    Calls without a user id are system/automation calls and remain allowed.
    Unknown users are always rejected when enforcement is enabled. When the
    compatibility option disables enforcement, no user lookup is performed.
    """
    user_id = context.user_id
    if user_id is None:
        return

    full_service_name = service_name
    if not full_service_name.startswith(f"{DOMAIN}."):
        full_service_name = f"{DOMAIN}.{service_name}"

    if not service_admin_enforcement_enabled(hass):
        logged = hass.data.setdefault(DATA_ADMIN_BYPASS_LOGGED, set())
        if full_service_name not in logged:
            _LOGGER.warning(
                "%s called while service admin enforcement is disabled",
                full_service_name,
            )
            logged.add(full_service_name)
        return

    user = await hass.auth.async_get_user(user_id)
    if user is None:
        raise UnknownUser(context=context)
    if user.is_admin:
        return

    raise RamsesAdminRequiredError(context, full_service_name)


def admin_guarded_domain_service(handler: ServiceHandler) -> ServiceHandler:
    """Return a domain service handler guarded by the runtime admin check."""

    @wraps(handler)
    async def _guarded_handler(call: ServiceCall) -> None:
        await async_verify_service_admin(call, call.service)
        await handler(call)

    return _guarded_handler


def register_domain_service(
    hass: HomeAssistant,
    service_name: str,
    handler: ServiceHandler,
    schema: Any,
) -> None:
    """Register a domain service, adding the admin guard when required."""
    if service_name in ADMIN_ONLY_DOMAIN_SERVICES:
        handler = admin_guarded_domain_service(handler)
    hass.services.async_register(DOMAIN, service_name, handler, schema=schema)


def admin_guarded_entity_service(service_name: str) -> EntityServiceHandler:
    """Return an entity service handler guarded by the runtime admin check."""
    method_name = f"async_{service_name}"

    async def _guarded_entity_service(
        entity: Entity, call: ServiceCall
    ) -> Any:
        await async_verify_service_admin(call, service_name)
        data = remove_entity_service_fields(call)
        return await getattr(entity, method_name)(**data)

    return _guarded_entity_service
