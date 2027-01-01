"""Service Handler for RAMSES integration."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import logging
import re
from typing import TYPE_CHECKING, Any, Final, cast

from homeassistant.core import ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_call_later

from ramses_rf.address import Address
from ramses_rf.commands.core import Command as Intent
from ramses_rf.const import SZ_ACTUATORS, SZ_SENSOR, SZ_ZONES, DevType
from ramses_rf.devices import (
    Device,
    DeviceHvac,
    Fakeable,
    HvacVentilator,
)
from ramses_rf.enums import Action
from ramses_rf.exceptions import BindingFlowFailed, DeviceNotFoundError
from ramses_rf.protocol.ramses import (
    _2411_PARAMS_SCHEMA as _2411_PARAMS_SCHEMA,
)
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
from ramses_tx.address import is_hgi_id, packet_addrs
from ramses_tx.const import Code, IndexT, Verb
from ramses_tx.dtos import CommandDTO
from ramses_tx.exceptions import (
    PacketAddrSetInvalid,
    ProtocolSendFailed,
    ProtocolTimeoutError,
    TransportError,
)
from ramses_tx.typing import DeviceIdT, PayloadT

from .const import (
    ATTR_POLLING_INTERVAL,
    CONF_SCHEMA,
    DOMAIN,
    SZ_DEVICE_COMMENTS,
    SZ_OWNER,
    SZ_REMOVED_CHILDREN,
    SZ_TR_BOUND,
    SZ_TR_DISABLED,
    SZ_TR_OWNER,
    SZ_TR_SKIPPED,
)
from .discovery import _is_child_id, resolve_bound_ctl
from .exceptions import RamsesBindingError, RamsesProtocolError
from .helpers import (
    add_to_include_lists,
    configured_hvac_strategy,
    device_entries_for_config_entry,
    device_parent_fan,
    device_slug,
    parse_packet_string,
    remove_from_include_lists,
    strategy_param_schema,
)

if TYPE_CHECKING:
    from .coordinator import RamsesCoordinator

_LOGGER = logging.getLogger(__name__)

_CALL_LATER_DELAY: Final = 5  # needed for tests
_DEVICE_ID_RE: Final[re.Pattern[str]] = re.compile(
    r"^[0-9A-F]{2}:[0-9A-F]{6}$", re.I
)


def _device_in_fragment(fragment: dict[str, Any], device_id: str) -> bool:
    """Check if a device_id appears anywhere in a schema fragment."""

    def _search(node: Any) -> bool:
        if isinstance(node, str):
            return node == device_id
        if isinstance(node, list):
            return any(_search(item) for item in node)
        if isinstance(node, dict):
            if device_id in node:
                return True
            return any(_search(v) for v in node.values())
        return False

    return _search(fragment)


# Single-slot schema roles that hold exactly one device ID.  If a fragment
# tries to place a device into one of these slots while a *different* device
# already holds it, the merge would displace the existing device — which then
# becomes an orphan and gets re-discovered, causing a discovery loop (issue
# 834 comment 5044906835).  The guard in _apply_schema_entry detects such
# conflicts and redirects the new device to orphans_heat instead.
# NOTE: zone/DHW sensor slots are intentionally excluded — replacing a sensor
# is a legitimate user action (swapping a TRV), not an automatic
# misclassification loop.  The loop risk is specific to relay/actuator slots
# where the scan engine's heuristic (e.g. 3B00/3EF0 → appliance_control) can
# flag two devices for the same slot.
_SINGLE_SLOT_ROLES: Final[frozenset[str]] = frozenset(
    {SZ_APPLIANCE_CONTROL, "hotwater_valve", "heating_valve"}
)


def _resolve_single_slot_conflicts(
    fragment: dict[str, Any],
    current_schema: dict[str, Any],
    device_id: str,
) -> dict[str, Any]:
    """Prevent fragment displacing another device from a single-slot role.

    Scans the fragment for single-slot keys (``appliance_control``,
    ``hotwater_valve``, ``heating_valve``, ``sensor``) that would overwrite a
    slot already held by a *different* device in ``current_schema``.  When a
    conflict is found, the conflicting key is removed from the fragment and
    the device being accepted is redirected to ``orphans_heat`` so the user
    can resolve the conflict manually.

    This prevents the discovery loop described in issue 834 comment
    5044906835: two relays both broadcasting 3B00/3EF0 are both classified as
    ``appliance_control``; accepting one displaces the other from the slot,
    which is then re-discovered and re-accepted, ad infinitum.

    :param fragment: The schema fragment from generate_schema_entry.
    :param current_schema: The current config entry schema (before merge).
    :param device_id: The device being accepted (the one the fragment is for).
    :return: A possibly-modified fragment with conflicts resolved.
    """
    result = copy.deepcopy(fragment)
    redirected = False

    for tcs_id, tcs_frag in result.items():
        if not isinstance(tcs_id, str) or not isinstance(tcs_frag, dict):
            continue
        if tcs_id in (SZ_ORPHANS_HEAT, SZ_ORPHANS_HVAC, "orphans"):
            continue
        current_tcs = current_schema.get(tcs_id, {})
        if not isinstance(current_tcs, dict):
            current_tcs = {}

        # system.appliance_control
        frag_sys = tcs_frag.get(SZ_SYSTEM)
        if isinstance(frag_sys, dict):
            frag_app = frag_sys.get(SZ_APPLIANCE_CONTROL)
            cur_sys = current_tcs.get(SZ_SYSTEM, {})
            cur_app = (
                cur_sys.get(SZ_APPLIANCE_CONTROL)
                if isinstance(cur_sys, dict)
                else None
            )
            if (
                isinstance(frag_app, str)
                and frag_app == device_id
                and cur_app
                and cur_app != device_id
            ):
                _LOGGER.warning(
                    "accept_discovered_device: %s would displace %s from "
                    "appliance_control slot in %s — redirecting to "
                    "orphans_heat to avoid discovery loop (issue 834)",
                    device_id,
                    cur_app,
                    tcs_id,
                )
                frag_sys.pop(SZ_APPLIANCE_CONTROL)
                if not frag_sys:
                    tcs_frag.pop(SZ_SYSTEM)
                redirected = True

        # stored_hotwater.hotwater_valve / heating_valve (sensor excluded —
        # sensor replacement is a legitimate user action, not a loop risk)
        frag_dhw = tcs_frag.get(SZ_DHW_SYSTEM)
        if isinstance(frag_dhw, dict):
            cur_dhw = current_tcs.get(SZ_DHW_SYSTEM, {})
            if not isinstance(cur_dhw, dict):
                cur_dhw = {}
            for slot_key in ("hotwater_valve", "heating_valve"):
                frag_val = frag_dhw.get(slot_key)
                cur_val = cur_dhw.get(slot_key)
                if (
                    isinstance(frag_val, str)
                    and frag_val == device_id
                    and cur_val
                    and cur_val != device_id
                ):
                    _LOGGER.warning(
                        "accept_discovered_device: %s would displace %s "
                        "from %s slot in %s.stored_hotwater — redirecting "
                        "to orphans_heat to avoid discovery loop (issue 834)",
                        device_id,
                        cur_val,
                        slot_key,
                        tcs_id,
                    )
                    frag_dhw.pop(slot_key)
                    redirected = True
            if not frag_dhw:
                tcs_frag.pop(SZ_DHW_SYSTEM)

    if redirected:
        # Add the device to orphans_heat so it's not lost
        orphans = result.get(SZ_ORPHANS_HEAT, [])
        if not isinstance(orphans, list):
            orphans = []
        if device_id not in orphans:
            orphans = sorted([*orphans, device_id])
            result[SZ_ORPHANS_HEAT] = orphans

    return result


def _preserve_existing_main_tcs(
    fragment: dict[str, Any], current_schema: dict[str, Any]
) -> dict[str, Any]:
    """Drop ``main_tcs`` from a CTL fragment when a valid one exists.

    The CTL branch of ``generate_schema_entry`` always puts
    ``main_tcs: <device_id>`` in its fragment, and the accept paths merge
    the fragment with precedence — so accepting a second controller would
    silently replace the existing ``main_tcs`` and redirect every
    controller-less accept to the wrong system (issue 1500).

    An existing ``main_tcs`` is kept when it points at a device that is
    still in the schema (a dict entry).  When none is set — or it is
    stale, e.g. its controller was removed — the fragment's value stands,
    so first accepts and self-healing behave as before.

    :param fragment: The schema fragment from generate_schema_entry.
    :param current_schema: The current schema (before merge).
    :return: A possibly-modified fragment without a conflicting main_tcs.
    """
    if SZ_MAIN_TCS not in fragment:
        return fragment
    existing = current_schema.get(SZ_MAIN_TCS)
    if isinstance(existing, str) and isinstance(
        current_schema.get(existing), dict
    ):
        result = copy.deepcopy(fragment)
        result.pop(SZ_MAIN_TCS, None)
        return result
    return fragment


class _MockServiceCall:
    """Minimal ServiceCall stand-in when invoking handler internally.

    Only provides ``.data`` — enough for handlers that only read data fields.
    """

    __slots__ = ("data",)

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data


class RamsesServiceHandler:
    """Handler for RAMSES integration service calls."""

    def __init__(self, coordinator: RamsesCoordinator) -> None:
        """Initialize the Service Handler."""
        self._coordinator = coordinator
        self.hass = coordinator.hass
        self._fan_param_sequences: dict[str, asyncio.Task[Any]] = {}
        self._probe_task: asyncio.Task[Any] | None = None
        self._call_later_handles: list[Any] = []
        self._pending_timers: list[asyncio.Task[Any]] = []

    @callback
    def _schedule_refresh(self, _: Any) -> None:
        """Schedule a coordinator refresh.

        :param _: Unused argument (required for callback signature).
        """
        self.hass.async_create_task(self._coordinator.async_request_refresh())

    def _schedule_refresh_later(self) -> None:
        """Schedule refresh via async_call_later, tracking for cleanup."""
        handle = async_call_later(
            self.hass,
            _CALL_LATER_DELAY,
            self._schedule_refresh,
        )
        self._call_later_handles.append(handle)

    def _schedule_clear_pending(self, entity: Any, timeout: int) -> None:
        """Schedule _clear_pending_after_timeout task, tracked for cleanup.

        :param entity: The entity to clear pending state on.
        :param timeout: Timeout in seconds.
        """
        clear_fn = getattr(entity, "_clear_pending_after_timeout", None)
        if not callable(clear_fn):
            return
        # Cancel any previous pending timer on the entity
        prev = getattr(entity, "pending_timer", None)
        if prev and not prev.done():
            prev.cancel()
        task = self.hass.async_create_task(clear_fn(timeout))
        if hasattr(entity, "pending_timer") or entity is not None:
            entity.pending_timer = task
        self._pending_timers.append(task)

    def register_pending_timer(self, task: asyncio.Task[Any]) -> None:
        """Register a pending timer task for central cleanup on shutdown.

        :param task: The asyncio task to track.
        """
        self._pending_timers.append(task)

    async def async_cleanup(self) -> None:
        """Cancel pending tasks and scheduled callbacks during unload."""
        if self._probe_task and not self._probe_task.done():
            self._probe_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._probe_task
            self._probe_task = None

        for task in list(self._fan_param_sequences.values()):
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._fan_param_sequences.clear()

        for task in list(self._pending_timers):
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._pending_timers.clear()

        for handle in self._call_later_handles:
            handle()
        self._call_later_handles.clear()

    async def async_bind_device(self, call: ServiceCall) -> None:
        """Handle the bind_device service call to bind a device to the system.

        :param call: ServiceCall object containing binding details.
        :raises HomeAssistantError: If client not ready or binding fails.
        """
        if not self._coordinator.client:
            raise HomeAssistantError(
                "Cannot bind device: RAMSES RF client is not initialized"
            )

        device: Device | Fakeable

        try:
            device = (
                await self._coordinator.client.device_registry.fake_device(
                    DeviceIdT(call.data["device_id"])
                )
            )
        except (LookupError, DeviceNotFoundError) as err:
            _LOGGER.error("%s", err)
            raise HomeAssistantError(
                f"Device not found: {call.data.get('device_id')}"
            ) from err

        if not isinstance(device, Fakeable):
            raise HomeAssistantError(
                f"Device cannot be faked: {call.data.get('device_id')}"
            )

        cmd = (
            parse_packet_string(call.data["device_info"])
            if call.data["device_info"]
            else None
        )

        _LOGGER.warning("Starting binding process for device %s", device.id)

        try:
            # Extract the first key from the 'confirm' dict as the confirm_code
            confirm_data = call.data.get("confirm", {})
            confirm_key = next(iter(confirm_data), None)
            confirm_code = Code(confirm_key) if confirm_key else None

            offer = call.data["offer"]
            if isinstance(offer, dict):
                offer_bindings = [
                    (cast(IndexT, index or "00"), Code(code))
                    for code, index in offer.items()
                ]
            else:
                offer_bindings = [
                    (cast(IndexT, binding["index"]), Code(binding["code"]))
                    for binding in offer
                ]

            await device.initiate_binding_process_with(
                offer_bindings,
                confirm_code=confirm_code,
                ratify_command=cmd,
            )

            _LOGGER.warning(
                "Success! Binding process completed for device %s", device.id
            )

        except BindingFlowFailed as err:
            raise RamsesBindingError(
                f"Binding failed for device {device.id}: {err}"
            ) from err
        except Exception as err:
            _LOGGER.error(
                "Binding process failed for device %s: %s", device.id, err
            )
            raise HomeAssistantError(
                f"Unexpected error during binding for {device.id}: {err}"
            ) from err

        # A faked REM bound to a FAN: let the FAN use it right away
        fan_id = self._coordinator.fan_handler._fan_bound_to_remote.get(
            str(device.id)
        )
        if fan_id:
            await self._async_apply_fan_binding(fan_id)

        # Schedule a refresh (DataUpdateCoordinator pattern)
        self._schedule_refresh_later()

    async def async_send_packet(self, call: ServiceCall) -> None:
        """Create and send a raw command packet via the transport layer.

        :param call: ServiceCall object containing packet details.
        :raises HomeAssistantError: If the client is not initialized.
        """
        if not self._coordinator.client:
            raise HomeAssistantError(
                "Cannot send packet: RAMSES RF client is not initialized"
            )
        kwargs = dict(call.data.items())  # is ReadOnlyDict
        if (
            call.data["device_id"] == "18:000730"
            and kwargs.get("from_id", "18:000730") == "18:000730"
            and self._coordinator.client.hgi
            and self._coordinator.client.hgi.id
        ):
            kwargs["device_id"] = self._coordinator.client.hgi.id

        cmd = self._coordinator.client.create_cmd(**kwargs)

        cmd = self._adjust_sentinel_packet(cmd)

        try:
            await self._coordinator.client.async_send_raw_command(cmd)
        except (
            ProtocolSendFailed,
            ProtocolTimeoutError,
            TimeoutError,
            TransportError,
        ) as err:
            raise HomeAssistantError(f"Failed to send packet: {err}") from err

        self._schedule_refresh_later()

    def _adjust_sentinel_packet(self, cmd: CommandDTO) -> CommandDTO:
        """Fix address position for specific sentinel packets (18:000730)."""
        # HACK: to fix the device_id when GWY announcing.
        if not self._coordinator.client:
            raise HomeAssistantError(
                "Cannot set parameter: RAMSES RF client is not initialized"
            )
        hgi = self._coordinator.client.hgi
        if not hgi or not hgi.id:
            return cmd

        # CommandDTO uses positional addressing (addr1/addr2/addr3).
        # addr1 is the source (from_id), addr2 is the destination.
        if cmd.addr1 != "18:000730" or cmd.addr2 != hgi.id:
            return cmd

        try:
            # Validate if the current address structure is acceptable
            packet_addrs(f"{hgi.id} {cmd.addr2} {cmd.addr3}")
        except PacketAddrSetInvalid:
            # If invalid, swap addr2 and addr3 to correct the structure.
            # CommandDTO is frozen, so use dataclasses.replace.
            cmd = dataclasses.replace(cmd, addr2=cmd.addr3, addr3=cmd.addr2)
            _LOGGER.debug("Swapped addresses for sentinel packet 18:000730")

        return cmd

    async def async_probe_hvac_binding(
        self, call: ServiceCall
    ) -> dict[str, Any]:
        """Actively probe HVAC topology by sending RQ 22F1 to FANs.

        For each 37:/29: device without a known FAN parent, sends a
        spoofed ``RQ 22F1`` (fan_mode query) to each known FAN (32:).
        The scan engine's REM→FAN inference catches the directed RQ
        itself (REM is source, FAN is destination) and sets
        ``bound_to`` on the 37: device → "belongs to" comment →
        ``remotes[]``/``sensors[]``.  No ``RP 22F1`` response from the
        FAN is needed — the RQ alone is proof of binding because a
        REM only sends directed packets to its 1FC9-paired FAN.

        This is the HVAC equivalent of forcing a 000C binding table
        read — it actively provokes a directed REM→FAN exchange
        instead of waiting passively for the REM to poll.

        :param call: Service call with optional ``device_id`` (probe
            only this 37:/29: device) and ``fan_id`` (probe only this
            FAN).  If both omitted, probes all 37:/29: devices against
            all 32: FANs.
        :returns: A dict with ``probes`` (list of probes sent) and
            ``results`` (list of responses detected).
        """
        if not self._coordinator.client:
            raise HomeAssistantError(
                "Cannot probe: RAMSES RF client is not initialized"
            )

        gwy = self._coordinator.client
        device_id = call.data.get("device_id")
        fan_id = call.data.get("fan_id")

        # Collect 37:/29: devices to probe (REM/CO2/HUM candidates)
        probe_devices: list[str] = []
        if device_id:
            probe_devices = [device_id]
        else:
            for dev in gwy.device_registry.devices:
                dev_id = str(dev.id)
                if dev_id.startswith(("37:", "29:")):
                    # Skip devices that already have a FAN parent
                    if device_parent_fan(dev) is not None:
                        continue
                    probe_devices.append(dev_id)

        # Collect 32: FAN devices to probe against
        fan_devices: list[str] = []
        if fan_id:
            fan_devices = [fan_id]
        else:
            for dev in gwy.device_registry.devices:
                dev_id = str(dev.id)
                if dev_id.startswith("32:"):
                    fan_devices.append(dev_id)

        if not probe_devices:
            return {
                "probes": [],
                "results": [],
                "message": "No devices to probe",
            }
        if not fan_devices:
            return {
                "probes": [],
                "results": [],
                "message": "No FAN devices found",
            }

        _LOGGER.info(
            "probe_hvac_binding: probing %d device(s) against %d FAN(s)",
            len(probe_devices),
            len(fan_devices),
        )

        probes: list[dict[str, str]] = []
        for rem_id in probe_devices:
            for fan in fan_devices:
                try:
                    cmd = gwy.create_cmd(
                        device_id=DeviceIdT(fan),
                        from_id=rem_id,
                        verb=Verb.RQ,
                        code=Code._22F1,
                        payload=PayloadT("00"),
                    )
                    await gwy.async_send_raw_command(cmd)
                    probes.append(
                        {
                            "from": rem_id,
                            "to": fan,
                            "code": "22F1",
                            "verb": "RQ",
                        }
                    )
                    _LOGGER.debug(
                        "probe_hvac_binding: sent RQ 22F1 from %s to %s",
                        rem_id,
                        fan,
                    )
                except Exception as err:
                    _LOGGER.warning(
                        "probe_hvac_binding: failed to send RQ 22F1 from "
                        "%s to %s: %s",
                        rem_id,
                        fan,
                        err,
                    )
                # Small delay between probes to avoid flooding
                await asyncio.sleep(0.5)

        # Wait briefly for RP responses to arrive
        await asyncio.sleep(3)

        # Check which devices now have _parent_fan set
        results: list[dict[str, str]] = []
        for rem_id in probe_devices:
            device = gwy.device_registry.device_by_id.get(DeviceIdT(rem_id))
            if device:
                parent = device_parent_fan(device)
                if parent:
                    results.append(
                        {"device_id": rem_id, "parent_fan": str(parent.id)}
                    )

        _LOGGER.info(
            "probe_hvac_binding: %d probes sent, %d bindings detected",
            len(probes),
            len(results),
        )

        self._schedule_refresh_later()

        return {"probes": probes, "results": results}

    async def async_get_fan_param(
        self, call: dict[str, Any] | ServiceCall
    ) -> None:
        """Handle 'get_fan_param' service call.

        Sends a request to retrieve a specific parameter from a fan device.

        :param call: Service call or dict containing parameter details.
        :raises HomeAssistantError: If client not ready or request fails.
        :raises ServiceValidationError: If the parameters are invalid.
        """
        if not self._coordinator.client:
            raise HomeAssistantError(
                "Cannot get parameter: RAMSES RF client is not initialized"
            )
        entity = None  # Ensure entity is defined for finally/except blocks

        try:
            data = self._normalize_service_call(call)

            _LOGGER.debug(
                "Processing get_fan_param service call with data: %s", data
            )

            # Extract id's
            original_device_id, normalized_device_id, from_id = (
                self._get_device_and_from_id(data)
            )

            # 1. Validate Destination specifically
            if not original_device_id:
                # Use ServiceValidationError for UI feedback
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="service_device_id_missing",
                    translation_placeholders={"data": str(data)},
                )

            param_id = self._get_param_id(data)

            # If no from_id or a bound device was found then try gateway HGI
            if not from_id and original_device_id:
                gateway_id = getattr(
                    getattr(self._coordinator.client, "hgi", None), "id", None
                )
                if isinstance(gateway_id, str) and _DEVICE_ID_RE.match(
                    gateway_id.strip()
                ):
                    from_id = gateway_id.strip()
                    _LOGGER.debug(
                        "No explicit/bound from_id for %s, "
                        "using gateway id %s",
                        original_device_id,
                        from_id,
                    )

            # 2. Validate Source specifically
            if not from_id:
                _LOGGER.warning(
                    "Cannot get parameter: No valid source device available "
                    "for destination %s. Need either: explicit 'from_id', or "
                    "a REM/DIS device that was 'bound' in the configuration.",
                    original_device_id,
                )
                return

            # Find the corresponding entity and set it to pending
            entity = self._coordinator.fan_handler.find_param_entity(
                normalized_device_id, param_id
            )
            set_pending = getattr(entity, "set_pending", None)
            if callable(set_pending):
                set_pending()

            intent = Intent(
                src=Address(DeviceIdT(from_id)),
                dst=Address(DeviceIdT(original_device_id)),
                action=Action.GET_FAN_PARAM,
                data={"param_id": param_id},
            )
            # Use the CQRS CommandDispatcher, which translates the intent
            # to a CommandDTO.
            # Calling build_dto() + async_send_cmd()
            # directly passes a CommandDTO (positional addr1/addr2/addr3) to
            # a code path that expects cmd.src.id, raising AttributeError.
            # See ramses_cc issue 851.
            #
            # wait_for_reply=False restores the original fire-and-forget
            # behaviour (issue 1040): the RQ is sent and the call returns
            # immediately after the TX echo, without blocking for up to 3s
            # per param waiting for an RP that may never come.  The RP, when
            # it arrives, is still processed by the ingestion pipeline and
            # updates the parameter entity via _handle_2411_message.
            _LOGGER.debug("Sending get_fan_param intent: %s", intent)
            await self._coordinator.client.dispatcher.send(
                intent, wait_for_reply=False
            )

            # Clear pending state after timeout (non-blocking)
            self._schedule_clear_pending(entity, 30)

        except ServiceValidationError:
            # Bubble up validation errors directly to the UI
            self._schedule_clear_pending(entity, 0)
            raise

        except (
            ProtocolSendFailed,
            ProtocolTimeoutError,
            TimeoutError,
            TransportError,
        ) as err:
            # Raise friendly error for UI
            self._schedule_clear_pending(entity, 0)
            raise RamsesProtocolError(
                f"Failed to get fan parameter: {err}"
            ) from err

        except ValueError as err:
            # Catch errors from helpers (e.g. _get_param_id)
            _LOGGER.error("Failed to get fan parameter: %s", err)
            self._schedule_clear_pending(entity, 0)
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="service_param_invalid",
                translation_placeholders={"err": str(err)},
            ) from err

        except Exception as err:
            _LOGGER.error(
                "Failed to get fan parameter: %s", err, exc_info=True
            )
            # Clear pending state on error
            self._schedule_clear_pending(entity, 0)
            # Raise friendly error for UI
            raise HomeAssistantError(
                f"Failed to get fan parameter: {err}"
            ) from err

    async def get_all_fan_params(
        self, call: dict[str, Any] | ServiceCall
    ) -> None:
        """Execute parameter retrieval sequence for fan devices.

        Initiates a sequence to retrieve all known fan parameters.

        :param call: Service call or dict containing target details.
        """
        # Background task: the sweep waits per-param for responses (up to
        # ~30s each on a degraded transport), so a tracked task would
        # block HA's startup wrap-up for many minutes.
        self.hass.async_create_background_task(
            self.async_run_fan_param_sequence(call),
            "ramses_cc:fan_param_sequence",
        )

    async def async_run_fan_param_sequence(
        self, call: dict[str, Any] | ServiceCall
    ) -> None:
        """Handle 'update_fan_params' service call (or direct dict)."""
        try:
            data = self._normalize_service_call(call)
            _LOGGER.debug(
                "Processing update_fan_params service call with data: %s", data
            )
            device_id = self._resolve_device_id(data)
            if not device_id:
                _LOGGER.warning(
                    "Cannot run fan param sequence: missing device_id in "
                    "call %s",
                    data,
                )
                return
        except Exception as err:
            _LOGGER.error("Invalid service call data: %s", err)
            return

        device_key = device_id.replace(":", "_").upper()

        existing = self._fan_param_sequences.get(device_key)
        if existing:
            if existing.done():
                self._fan_param_sequences.pop(device_key, None)
            else:
                _LOGGER.debug(
                    "Skipping duplicate fan param sweep for %s (task running)",
                    device_id,
                )
                return

        current_task = asyncio.current_task()
        if current_task is None:
            # Fallback sentinel so we can still clear the tracker.
            current_task = asyncio.create_task(asyncio.sleep(0))
            # The task should never be awaited, cancel immediately once stored.
            current_task.cancel()

        self._fan_param_sequences[device_key] = current_task

        schema = (
            strategy_param_schema(self._coordinator.get_device(device_id))
            or _2411_PARAMS_SCHEMA
        )
        try:
            for index, param_id in enumerate(schema):
                try:
                    try:
                        param_data = dict(data)
                    except (TypeError, ValueError):
                        param_data = (
                            {k: v for k, v in data.items()}
                            if hasattr(data, "items")
                            else data
                        )
                    param_data["param_id"] = param_id
                    await self.async_get_fan_param(param_data)

                    if index < len(schema) - 1:
                        await asyncio.sleep(0.5)

                except ProtocolTimeoutError as err:
                    _LOGGER.warning(
                        "Timeout getting fan parameter %s for device: %s "
                        "(will retry on next poll cycle)",
                        param_id,
                        err,
                    )
                    continue
                except Exception as err:
                    _LOGGER.error(
                        "Failed to get fan parameter %s for device: %s",
                        param_id,
                        err,
                    )
                    continue
        finally:
            tracked = self._fan_param_sequences.get(device_key)
            if tracked is current_task:
                self._fan_param_sequences.pop(device_key, None)

    async def async_set_fan_param(
        self, call: dict[str, Any] | ServiceCall
    ) -> None:
        """Handle 'set_fan_param' service call.

        Sends a command to set a specific parameter on a fan device.

        :param call: Service call or dict with parameter details and value.
        :raises HomeAssistantError: If client not ready or request fails.
        :raises ValueError: If required parameters are missing.
        """
        if not self._coordinator.client:
            raise HomeAssistantError(
                "Cannot set parameter: RAMSES RF client is not initialized"
            )
        entity = None

        try:
            data = self._normalize_service_call(call)

            _LOGGER.debug(
                "Processing set_fan_param service call with data: %s", data
            )

            original_device_id, normalized_device_id, from_id = (
                self._get_device_and_from_id(data)
            )

            # 1. Validate Destination specifically
            if not original_device_id:
                msg = (
                    "Cannot set parameter: Destination 'device_id' is "
                    f"missing or invalid in call: {data}"
                )
                _LOGGER.warning(msg)
                raise HomeAssistantError(msg)

            # If no from_id or a bound device was found then try gateway HGI
            if not from_id and original_device_id:
                gateway_id = getattr(
                    getattr(self._coordinator.client, "hgi", None), "id", None
                )
                if isinstance(gateway_id, str) and _DEVICE_ID_RE.match(
                    gateway_id.strip()
                ):
                    from_id = gateway_id.strip()
                    _LOGGER.debug(
                        "No explicit/bound from_id for %s, "
                        "using gateway id %s",
                        original_device_id,
                        from_id,
                    )

            # 2. Validate Source specifically
            if not from_id:
                msg = (
                    "Cannot set parameter: No valid source device available "
                    f"for destination {original_device_id}. Need either: "
                    "explicit 'from_id', or a REM/DIS device that was 'bound' "
                    "in the configuration."
                )
                _LOGGER.warning(msg)
                raise HomeAssistantError(msg)

            param_id = self._get_param_id(data)

            value = data.get("value")
            if value is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="service_param_invalid",
                    translation_placeholders={
                        "err": "Missing required parameter: value"
                    },
                )

            _LOGGER.debug(
                "Setting parameter %s=%s on device %s from %s",
                param_id,
                value,
                original_device_id,
                from_id,
            )

            entity = self._coordinator.fan_handler.find_param_entity(
                normalized_device_id, param_id
            )
            set_pending = getattr(entity, "set_pending", None)
            if callable(set_pending):
                set_pending()

            param_data: dict[str, Any] = {
                "param_id": param_id,
                "value": value,
            }
            # Vendor parameters are unknown to the generic table
            if strategy := configured_hvac_strategy(
                self._coordinator.get_device(original_device_id)
            ):
                param_data["strategy"] = strategy
            intent = Intent(
                src=Address(DeviceIdT(from_id)),
                dst=Address(DeviceIdT(original_device_id)),
                action=Action.SET_FAN_PARAM,
                data=param_data,
            )
            # Use the CQRS CommandDispatcher (translates intent → CommandDTO).
            # See get_fan_param above / issue 851.
            # Unlike get_fan_param, set_fan_param keeps wait_for_reply=True
            # (the default) because writes should wait for the RP to confirm
            # the parameter was accepted by the device.
            _LOGGER.debug("Sending set_fan_param intent: %s", intent)
            await self._coordinator.client.dispatcher.send(intent)
            await asyncio.sleep(0.2)

            self._schedule_clear_pending(entity, 30)

        except ServiceValidationError:
            self._schedule_clear_pending(entity, 0)
            raise
        except (
            ProtocolSendFailed,
            ProtocolTimeoutError,
            TimeoutError,
            TransportError,
        ) as err:
            self._schedule_clear_pending(entity, 0)
            raise RamsesProtocolError(
                f"Failed to set fan parameter: {err}"
            ) from err
        except ValueError as err:
            self._schedule_clear_pending(entity, 0)
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="service_param_invalid",
                translation_placeholders={"err": str(err)},
            ) from err
        except Exception as err:
            _LOGGER.error(
                "Failed to set fan parameter: %s", err, exc_info=True
            )
            self._schedule_clear_pending(entity, 0)
            raise HomeAssistantError(
                f"Failed to set fan parameter: {err}"
            ) from err

    # Private Helpers

    def _get_param_id(self, call: dict[str, Any]) -> str:
        """Get and validate parameter ID from service call data."""
        data = self._normalize_service_call(call)
        param_id: str | None = data.get("param_id")
        if not param_id:
            _LOGGER.error("Missing required parameter: param_id")
            raise ValueError("required key not provided @ data['param_id']")

        param_id = str(param_id).upper().strip()

        try:
            if (
                len(param_id) != 2
                or int(param_id, 16) < 0
                or int(param_id, 16) > 0xFF
            ):
                raise ValueError
        except (ValueError, TypeError):
            error_msg = (
                f"Invalid parameter ID: '{param_id}'. Must be a 2-digit "
                "hexadecimal value (00-FF)"
            )
            _LOGGER.error(error_msg)
            raise ValueError(error_msg) from None

        return param_id

    def _target_to_device_id(self, target: dict[str, Any]) -> str | None:
        """Translate HA target selectors into a RAMSES device id."""
        if not target:
            return None

        ent_reg = er.async_get(self.hass)
        dev_reg = dr.async_get(self.hass)

        def _device_entry_to_ramses_id(
            _device_entry: dr.DeviceEntry | None,
        ) -> str | None:
            if not _device_entry:
                return None
            for domain, dev_id in _device_entry.identifiers:
                if domain == DOMAIN:
                    return str(dev_id)
            return None

        resolved_ids: list[str] = []

        # 1. Check Entity IDs
        entity_ids = target.get("entity_id")
        if entity_ids:
            if isinstance(entity_ids, str):
                entity_ids = [entity_ids]
            for entity_id in entity_ids:
                if (
                    entity_entry := ent_reg.async_get(entity_id)
                ) and entity_entry.device_id:
                    device_entry = dev_reg.async_get(entity_entry.device_id)
                    if device_id := _device_entry_to_ramses_id(device_entry):
                        resolved_ids.append(device_id)

        # 2. Check Device IDs
        if not resolved_ids:
            device_ids = target.get("device_id")
            if device_ids:
                if isinstance(device_ids, str):
                    device_ids = [device_ids]
                for device_id in device_ids:
                    device_entry = dev_reg.async_get(device_id)
                    if resolved := _device_entry_to_ramses_id(device_entry):
                        resolved_ids.append(resolved)

        # 3. Check Area IDs
        if not resolved_ids:
            area_ids = target.get("area_id")
            if area_ids:
                if isinstance(area_ids, str):
                    area_ids = [area_ids]
                for area_id in area_ids:
                    for device_entry in dev_reg.devices.values():
                        if device_entry.area_id == area_id:
                            if resolved := _device_entry_to_ramses_id(
                                device_entry
                            ):
                                resolved_ids.append(resolved)
                    if resolved_ids:
                        break

        return resolved_ids[0] if resolved_ids else None

    def _resolve_device_id(self, data: dict[str, Any]) -> str | None:
        """Return the FAN device ID from the provided target inputs.

        fan_device, fan_id and the native target inputs may coexist
        (e.g. UI Action, YAML from older versions); they must resolve to
        a single device, otherwise the call is ambiguous.
        """
        candidates: list[str] = []

        if fan_id := data.get("fan_id"):
            candidates.append(str(fan_id))

        if fan_device := data.get("fan_device"):
            if resolved := self._target_to_device_id(
                {"device_id": [fan_device]}
            ):
                candidates.append(str(resolved))

        if resolved := self._resolve_legacy_device_id(data):
            candidates.append(resolved)

        unique = set(candidates)
        if len(unique) > 1:
            raise ValueError(
                f"Conflicting FAN targets resolve to different devices: "
                f"{sorted(unique)}"
            )
        if candidates:
            data["device_id"] = candidates[0]
            return candidates[0]
        return None

    def _resolve_legacy_device_id(self, data: dict[str, Any]) -> str | None:
        """Return device_id from explicit device_id or target selector."""

        def _get_first(key: str) -> Any | None:
            val = data.get(key)
            if val is None:
                return None
            if isinstance(val, list):
                if not val:
                    return None
                if len(val) > 1:
                    _LOGGER.warning(
                        "Multiple values for '%s' provided, using first "
                        "one: %s",
                        key,
                        val[0],
                    )
                data[key] = val[0]
                return val[0]
            return val

        if (device_id := _get_first("device_id")) is not None:
            if isinstance(device_id, str):
                if ":" in device_id or "_" in device_id:
                    return device_id
                if resolved := self._target_to_device_id(
                    {"device_id": [device_id]}
                ):
                    data["device_id"] = resolved
                    return str(resolved)
            res = str(device_id)
            data["device_id"] = res
            return res

        if (ha_device := _get_first("device")) is not None:
            if isinstance(ha_device, str):
                if resolved := self._target_to_device_id(
                    {"device_id": [ha_device]}
                ):
                    data["device_id"] = resolved
                    return str(resolved)

        target = data.get("target") or {
            key: data[key] for key in ("entity_id", "area_id") if data.get(key)
        }
        if target and (resolved := self._target_to_device_id(target)):
            data["device_id"] = resolved
            return str(resolved)

        return None

    def _get_device_and_from_id(
        self, data: dict[str, Any]
    ) -> tuple[str, str, str]:
        """Resolve the target device and the source (from) device IDs."""
        device_id = self._resolve_device_id(data)
        if not device_id:
            return "", "", ""

        device = self._coordinator.get_device(device_id)
        if not device:
            return device_id, device_id.replace(":", "_"), ""

        device_type = device_slug(device)
        if isinstance(device_type, str) and device_type != "FAN":
            raise ValueError(
                f"Target device {device_id} is {device_type}; expected FAN"
            )

        from_id = data.get("from_id")
        if not from_id and isinstance(device, HvacVentilator):
            from_id = device.get_bound_rem()

        if from_id is None:
            from_id = ""

        return device.id, device.id.replace(":", "_"), from_id

    def _normalize_service_call(
        self, call: dict[str, Any] | ServiceCall
    ) -> dict[str, Any]:
        """Return mutable dict with service call data and target info."""
        if isinstance(call, ServiceCall):
            data = dict(call.data)
            target = getattr(call, "target", None)
        else:
            data = dict(call)
            target = data.get("target")

        if target:
            if hasattr(target, "as_dict"):
                data["target"] = target.as_dict()
            elif isinstance(target, dict):
                data["target"] = target

        return data

    # ───────────────────────────────────────────────────────────────────────
    # discover_known_devices
    # ───────────────────────────────────────────────────────────────────────

    @staticmethod
    def _extract_device_ids_from_schema(schema: dict[str, Any]) -> set[str]:
        """Extract all device IDs from a ramses_rf global schema dict.

        The schema structure (SCH_GLOBAL_SCHEMAS_DICT) contains:
        - SZ_MAIN_TCS: the CTL device_id (01:...)
        - <CTL device_id>: a TCS dict with system, dhw, ufh, zones, orphans
        - <FAN device_id>: an HVAC dict with remotes, sensors
        - SZ_ORPHANS_HEAT / SZ_ORPHANS_HVAC: lists of orphan device IDs

        :param schema: The global schema dict (config or merged).
        :return: A set of all device IDs found in the schema.
        """
        device_ids: set[str] = set()

        # Main TCS (the CTL)
        if ctl_id := schema.get(SZ_MAIN_TCS):
            device_ids.add(ctl_id)

        for key, value in schema.items():
            # Skip non-device-id keys and ramses_cc extension keys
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
            # System → appliance_control
            if isinstance(value.get(SZ_SYSTEM), dict):
                if app_id := value[SZ_SYSTEM].get(SZ_APPLIANCE_CONTROL):
                    device_ids.add(app_id)

            # DHW system → sensor, dhw_valve, htg_valve
            if isinstance(value.get(SZ_DHW_SYSTEM), dict):
                dhw = value[SZ_DHW_SYSTEM]
                if sensor_id := dhw.get(SZ_SENSOR):
                    device_ids.add(sensor_id)
                if valve_id := dhw.get(SZ_DHW_VALVE):
                    device_ids.add(valve_id)
                if valve_id := dhw.get(SZ_HTG_VALVE):
                    device_ids.add(valve_id)

            # UFH system → UFC device_ids and circuit zone indices
            if isinstance(value.get(SZ_UFH_SYSTEM), dict):
                for ufc_id in value[SZ_UFH_SYSTEM]:
                    if _DEVICE_ID_RE.match(str(ufc_id)):
                        device_ids.add(str(ufc_id))

            # Zones → sensor, actuators
            if isinstance(value.get(SZ_ZONES), dict):
                for zone_data in value[SZ_ZONES].values():
                    if not isinstance(zone_data, dict):
                        continue
                    if sensor_id := zone_data.get(SZ_SENSOR):
                        device_ids.add(sensor_id)
                    for act_id in zone_data.get(SZ_ACTUATORS, []):
                        device_ids.add(act_id)

            # TCS-level orphans
            for orphan_id in value.get(SZ_ORPHANS, []):
                device_ids.add(orphan_id)

            # HVAC structure: remotes, sensors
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

    async def async_discover_known_devices(self, call: ServiceCall) -> None:
        """Force-create schema devices and trigger their discovery pollers.

        Uses the existing ``DiscoveryService`` in ramses_rf — each device
        class knows its own RQ codes via ``_setup_discovery_cmds()``.  This
        service simply ensures the devices exist in the registry (creating
        them from the schema if needed) and then forces
        an immediate discovery cycle so the pollers send their RQs right
        away instead of waiting for the next scheduled poll.

        HGI-class devices are skipped — they are gateways, not responders,
        and will be detected naturally when they send traffic. Multi-HGI
        support is not yet available in ramses_rf.

        :param call: The service call object (optional ``device_id`` field).
        """
        client = self._coordinator.client
        if not client:
            raise HomeAssistantError(
                "Cannot discover devices: RAMSES RF client is not initialized"
            )

        config_schema: dict[str, Any] = self._coordinator.options.get(
            CONF_SCHEMA, {}
        )

        # known_list derived from schema — use schema device IDs only
        all_device_ids: set[str] = self._extract_device_ids_from_schema(
            config_schema
        )

        if not all_device_ids:
            _LOGGER.warning("discover_known_devices: no schema configured")
            return

        # Optionally restrict to a single device
        target_device_id: str | None = call.data.get("device_id")
        if target_device_id:
            if target_device_id not in all_device_ids:
                _LOGGER.warning(
                    "discover_known_devices: device %s not in schema",
                    target_device_id,
                )
                return
            all_device_ids = {target_device_id}

        device_registry = client.device_registry
        device_by_id = device_registry.device_by_id

        # Classify each device
        created: list[str] = []
        already_present: list[str] = []
        skipped_hgi: list[str] = []

        for device_id in sorted(all_device_ids):
            # Skip the active HGI itself
            if client.hgi and device_id == client.hgi.id:
                continue

            # Check if HGI-class (from schema _class or address prefix)
            entry = config_schema.get(device_id, {})
            is_hgi = (
                isinstance(entry, dict)
                and str(entry.get("_class", "")).upper() == DevType.HGI
            ) or is_hgi_id(device_id)

            if device_id in device_by_id:
                already_present.append(device_id)
            elif is_hgi:
                # Skip HGI gateways — they don't respond to RQs and have no
                # discovery commands. Detected when they send traffic.
                # TODO: add multi-HGI support when ramses_rf supports it
                skipped_hgi.append(device_id)
                _LOGGER.info(
                    "Skipping HGI %s (gateways don't respond to RQs, "
                    "will be detected when it sends traffic)",
                    device_id,
                )
                continue
            else:
                # Force-create the device.  PR 927+ removed the pre-0.60
                # DiscoveryService (dev.discovery), so we can't access
                # dev.discovery.cmds here.  PollingManager handles polling
                # now — just log that the device was created.
                try:
                    dev = device_registry.get_device(device_id)
                    created.append(device_id)
                    _LOGGER.debug(
                        "Created device %s (%s)",
                        device_id,
                        device_slug(dev) or "?",
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning(
                        "Failed to create device %s: %s",
                        device_id,
                        err,
                    )

        _LOGGER.info(
            "Discovering known devices: %d from schema, "
            "%d already present, %d created, %d HGI skipped",
            len(all_device_ids),
            len(already_present),
            len(created),
            len(skipped_hgi),
        )

        if not created and not already_present:
            _LOGGER.info("discover_known_devices: nothing to do")
            return

        # Run the discovery probing and entity creation in the background
        # so the service call returns immediately. Each probe that times out
        # can block for 20s, and with multiple devices this would otherwise
        # freeze the UI for minutes.
        # Cancel any previous probe task before starting a new one.
        if self._probe_task and not self._probe_task.done():
            self._probe_task.cancel()
        self._probe_task = self.hass.async_create_background_task(
            self._async_probe_and_discover(
                created, already_present, zero_cmds_skip=skipped_hgi
            ),
            "ramses_cc:probe_and_discover",
        )

    async def _async_probe_and_discover(
        self,
        created: list[str],
        already_present: list[str],
        *,
        zero_cmds_skip: list[str] | None = None,
    ) -> None:
        """Probe devices and trigger entity discovery (runs in background).

        This is the slow part of ``discover_known_devices`` — it sends RQ
        commands to each device and waits for responses/timeouts.  It should
        not block the event loop or the service call response.
        """
        client = self._coordinator.client
        if not client:
            return

        device_by_id = client.device_registry.device_by_id

        # Force an immediate discovery cycle for all known devices.
        # This sends any due RQ commands right away instead of waiting
        # for the poller's next scheduled cycle.
        # NOTE: devices with zero discovery cmds (TRV, DHW sensor, THM, etc.)
        # will be created but not actively probed — they are verified only
        # when they send traffic or the CTL's 000C response reveals them.
        # PR 927+ removed the pre-0.60 DiscoveryService (dev.discovery), so
        # the old per-device probing is no longer available.  PollingManager
        # handles polling now — skip the probing loop entirely.
        probed = 0
        zero_cmds = 0
        for device_id in created + already_present:
            dev = device_by_id.get(DeviceIdT(device_id))
            if dev is None:
                continue
            if client.hgi and device_id == client.hgi.id:
                continue
            # Pre-0.60 DiscoveryService was removed in PR 927.  If it still
            # exists (older ramses_rf), use it; otherwise skip probing.
            disc = getattr(dev, "discovery", None)
            if disc is None:
                zero_cmds += 1
                continue
            if not disc.cmds:
                zero_cmds += 1
                continue
            try:
                await disc.discover()
                probed += 1
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Discovery cycle failed for %s: %s", device_id, err
                )

        _LOGGER.info(
            "Discovery cycle complete: %d devices probed, %d newly created, "
            "%d with zero discovery cmds (passive only), %d HGI skipped",
            probed,
            len(created),
            zero_cmds,
            len(zero_cmds_skip or []),
        )

        # TODO: — when ramses_rf exposes TopologyChangedEvent via an
        # external callback API, listen to it here to trigger entity creation
        # reactively instead of polling discover_new_entities() on a timer.
        # The minimal API would be:
        #   client.register_topology_event_callback(self._on_topology_event)
        # This depends on the ramses_rf CQRS event bus work.

        # Trigger entity discovery to pick up any new devices
        await self._coordinator.discover_new_entities()

        # Schedule a refresh to update entities
        self._schedule_refresh_later()

    # ------------------------------------------------------------------
    # Passive device scan services
    # ------------------------------------------------------------------

    async def async_get_discovered_devices(self, call: ServiceCall) -> None:
        """Handle the get_discovered_devices service call.

        Returns the list of discovered devices via fire_event so callers
        (scripts, automations, ramses_extras card) can consume it.

        :param call: The service call with optional status/enabled filters.
        :raises HomeAssistantError: If the discovery manager is not running.
        """
        if not self._coordinator.discovery_manager:
            raise HomeAssistantError(
                "Passive device scan is not enabled. "
                "Enable it in the integration's advanced features."
            )

        from .discovery import DiscoveryStatus

        status_str = call.data.get("status")
        status = DiscoveryStatus(status_str) if status_str else None
        enabled = call.data.get("enabled")

        entries = self._coordinator.discovery_manager.get_devices(
            status=status, enabled=enabled
        )

        _LOGGER.info(
            "get_discovered_devices: found %d device(s) (filter: "
            "status=%s, enabled=%s)",
            len(entries),
            status_str,
            enabled,
        )
        for entry in entries:
            dev = entry.device
            mismatch = entry.metadata.class_mismatch
            _LOGGER.info(
                "  %s: type=%s, confidence=%s, status=%s, enabled=%s%s",
                dev.device_id,
                dev.likely_type,
                dev.confidence,
                entry.metadata.status.value,
                entry.metadata.enabled,
                f", class_mismatch={mismatch}" if mismatch else "",
            )

        # Fire an event with the results for automations/scripts
        self.hass.bus.async_fire(
            f"{DOMAIN}_discovered_devices",
            {"devices": [e.to_dict() for e in entries]},
        )

    async def async_accept_discovered_device(self, call: ServiceCall) -> None:
        """Handle the accept_discovered_device service call.

        Accepts a discovered device, auto-generates a schema entry (if
        not provided), merges it into the config entry schema (so
        enforce_known_list allows it), and
        triggers discover_known_devices to create the entity.

        :param call: The service call with device_id and optional
            owner/schema_entry/ctl_id.
        :raises HomeAssistantError: If the discovery manager is not running.
        :raises ServiceValidationError: If device not in discovery list.
        """
        if not self._coordinator.discovery_manager:
            raise HomeAssistantError("Passive device scan is not enabled")

        device_id = call.data["device_id"]
        owner = call.data.get("owner")
        schema_entry = call.data.get("schema_entry")
        ctl_id = call.data.get("ctl_id")

        if _is_child_id(device_id):
            raise ServiceValidationError(
                f"{device_id} is a zone or circuit id, not a device — "
                "composite ids never participate in the device discovery "
                "lifecycle (issue 1520)"
            )

        # Validate a user-supplied schema_entry before it is merged: its
        # top-level keys must be device ids or orphan-list keys.  A bare
        # traits dict (e.g. {"_class": "FAN"} — missing the device-id key)
        # would otherwise merge into the schema ROOT and corrupt it,
        # breaking setup entirely (issue 1428).
        if schema_entry is not None:
            if not isinstance(schema_entry, dict) or not schema_entry:
                raise ServiceValidationError(
                    "schema_entry must be a mapping of device ids to their "
                    'entries, e.g. {"04:123456": {"_class": "TRV"}}'
                )
            valid_keys = {SZ_ORPHANS_HEAT, SZ_ORPHANS_HVAC, "orphans"}
            bad_keys = [
                str(key)
                for key in schema_entry
                if not (
                    isinstance(key, str)
                    and (
                        _DEVICE_ID_RE.match(key) is not None
                        or key in valid_keys
                    )
                )
            ]
            if bad_keys:
                raise ServiceValidationError(
                    f"schema_entry has invalid top-level key(s): "
                    f"{', '.join(bad_keys)}. Keys must be device ids "
                    '(e.g. "04:123456") — did you forget the device-id '
                    "key around the traits?"
                )

        # Auto-detect CTL if not provided, so that OTB/BDR/DHW devices are
        # placed correctly (appliance_control, hotwater_valve, etc.) instead
        # of in orphans_heat.  The scan engine's bound_to — the controller
        # the device is actually bound to, from observed RF traffic — takes
        # precedence over main_tcs, which is merely the first-accepted
        # controller (issue 1480).
        config_schema = self._coordinator.options.get(CONF_SCHEMA, {})
        if not ctl_id and isinstance(config_schema, dict):
            scan_entry = self._coordinator.discovery_manager.get_device(
                device_id
            )
            scan_dev = scan_entry.device if scan_entry else None
            ctl_id = resolve_bound_ctl(
                scan_dev.bound_to if scan_dev else None, config_schema
            )
        if not ctl_id:
            if isinstance(config_schema, dict):
                main_tcs = config_schema.get("main_tcs")
                if isinstance(main_tcs, str):
                    ctl_id = main_tcs
        # Fall back to the runtime client's main TCS (issue 834:
        # main_tcs may not be in the config entry options yet if
        # sync_topology hasn't run since the last profile reload —
        # the coordinator only writes main_tcs to the config entry
        # during async_save_client_state → sync_learned_topology).
        if not ctl_id and self._coordinator.client:
            tcs = getattr(self._coordinator.client, "tcs", None)
            if tcs and isinstance(getattr(tcs, "id", None), str):
                ctl_id = tcs.id
        _LOGGER.debug(
            "accept_discovered_device: device_id=%s, ctl_id=%s, "
            "client=%s, config_main_tcs=%s",
            device_id,
            ctl_id,
            self._coordinator.client is not None,
            self._coordinator.options.get(CONF_SCHEMA, {}).get("main_tcs")
            if isinstance(self._coordinator.options.get(CONF_SCHEMA, {}), dict)
            else None,
        )

        try:
            entry = self._coordinator.discovery_manager.accept_device(
                device_id,
                owner=owner,
                schema_entry=schema_entry,
                ctl_id=ctl_id,
                existing_schema=config_schema
                if isinstance(config_schema, dict)
                else None,
            )
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

        # Warn when the owner makes the device foreign: it will be
        # excluded from the known_list (no device, no entities) and
        # hidden from discovery — a deliberate multi-dwelling feature,
        # but a silent dead end when the owner was meant as a display
        # label (issue 1428).
        if owner is not None and isinstance(config_schema, dict):
            root_owner = config_schema.get(SZ_OWNER) or "me"
            if owner != root_owner:
                _LOGGER.warning(
                    "Device %s accepted with owner %r, which differs from "
                    "the installation owner %r. It will be treated as a "
                    "foreign (neighbour's) device: no entities are created "
                    "and it disappears from discovery review. If %r was "
                    "meant as a display name, correct or remove the device's "
                    "_owner in the schema and reload (issue 1428)",
                    device_id,
                    owner,
                    root_owner,
                    owner,
                )

        # Merge the generated/provided schema entry into the coordinator's
        # local options and add the device to the runtime include
        # lists so enforce_known_list allows it.
        if entry and entry.metadata.schema_entry:
            self._apply_schema_entry(
                entry.metadata.schema_entry, device_id, owner=owner
            )

        # Persist the updated options to the config entry immediately.
        # We suppress the reload by setting a timestamp flag that the update
        # listener checks — the running coordinator already has the updated
        # options, so a reload would be disruptive (tears down the transport
        # while pending tasks are in flight).
        #
        # NOTE: async_update_entry schedules the update listener as an async
        # task, not a synchronous call; persist_options_no_reload counts
        # each real update so the queued listener run skips the reload.
        if entry and entry.metadata.schema_entry:
            self._coordinator.persist_options_no_reload(
                self._coordinator.options
            )

        # Trigger discovery for this specific device (entities created here)
        _LOGGER.info(
            "Accepted discovered device: %s, triggering discovery", device_id
        )
        await self.async_discover_known_devices(
            _MockServiceCall({"device_id": device_id})
        )

    def _apply_schema_entry(
        self,
        fragment: dict[str, Any],
        device_id: str,
        *,
        owner: str | None = None,
    ) -> None:
        """Apply a schema fragment to the coordinator's local options.

        Smart-merges the fragment into the schema.  If the device already
        exists somewhere in the schema (orphans, a zone, DHW), it is removed
        from the old location before merging the new fragment — this prevents
        duplicate entries and overwriting existing zone sensors.

        The known_list is auto-derived from the schema at client creation
        time schema is the sole source).  Trait overrides (e.g.
        owner/alias) are stored as _ traits in the schema.  Also updates
        the running ramses_rf client's include lists so that
        enforce_known_list allows packet processing and device creation.

        Does NOT update the config entry (caller does that separately to
        control when the reload happens).

        :param fragment: Schema dict (e.g. from generate_schema_entry).
        :param device_id: The device ID being accepted.
        :param owner: Optional owner label (stored as _owner in schema).
        """
        from ramses_rf.helpers import deep_merge

        from .schemas import remove_device_from_schema

        # 1. Remove device from old location, then merge fragment
        #    deep_merge(src, dst) — src takes precedence, so fragment is src
        #    to ensure the new placement wins.  User-authored keys (_name,
        #    _class, etc.) stay because the fragment doesn't contain them.
        current_options = dict(self._coordinator.options)
        current_schema: dict[str, Any] = dict(
            current_options.get(CONF_SCHEMA, {})
        )

        # Safeguard: if the device already has a root entry in the schema
        # (e.g. added manually via the schema editor), do NOT let the
        # auto-generated fragment overwrite user-configured keys like
        # _class, remotes, _commands, etc.  The fragment is only needed
        # to place the device in the right location (orphans, remotes[],
        # zones, etc.) — the root entry is already correct.
        existing_root = current_schema.get(device_id)
        has_existing_root = isinstance(existing_root, dict) and bool(
            existing_root
        )

        cleaned = remove_device_from_schema(current_schema, device_id)

        # Loop prevention (issue 834 comment 5044906835): if the fragment
        # would place device_id into a single-slot role (appliance_control,
        # hotwater_valve, heating_valve, sensor) that is already held by a
        # *different* device, strip the conflicting key and redirect the
        # new device to orphans_heat.  Without this, deep_merge overwrites
        # the existing device, which becomes an orphan and gets re-discovered
        # — causing an infinite discovery loop.
        fragment = _resolve_single_slot_conflicts(fragment, cleaned, device_id)
        fragment = _preserve_existing_main_tcs(fragment, cleaned)

        if has_existing_root:
            # Strip the device's root entry from the fragment so deep_merge
            # doesn't overwrite it.  The fragment still has placement keys
            # (orphans_hvac, remotes[], etc.) which are merged normally.
            frag_root = fragment.pop(device_id, None)
            # Ensure the existing root entry is preserved in cleaned
            # (remove_device_from_schema keeps it, but be explicit)
            if device_id not in cleaned:
                cleaned[device_id] = existing_root
            # The caller explicitly declared the binding (e.g. add_faked_rem
            # re-binding an unbound REM, issue 1283) — _bound is not a
            # user-authored key the safeguard protects, so apply it anyway.
            if isinstance(frag_root, dict) and frag_root.get(SZ_TR_BOUND):
                cleaned[device_id] = {
                    **cleaned[device_id],
                    SZ_TR_BOUND: frag_root[SZ_TR_BOUND],
                }

        merged = deep_merge(fragment, cleaned)

        # 1b. Clear _skipped flag — the device is being accepted, so it
        #     should no longer be marked as skipped.  deep_merge can't
        #     remove keys, so we do it explicitly here.
        #     Also clear stale _comment — refresh_device_comments will
        #     regenerate it from the scan engine's latest data.
        for dev_key in merged:
            if not isinstance(dev_key, str) or not dev_key.startswith(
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
                    "34:",
                    "37:",
                )
            ):
                continue
            entry = merged.get(dev_key)
            if not isinstance(entry, dict):
                continue
            # Clear _skipped for the device being accepted and for any
            # devices that are referenced in the fragment (e.g. zone
            # sensors/actuators that were placed by generate_schema_entry)
            if dev_key == device_id or _device_in_fragment(fragment, dev_key):
                entry.pop(SZ_TR_SKIPPED, None)
                # Clear stale _comment — device_comments is the canonical
                # source, refreshed by refresh_device_comments
                entry.pop("_comment", None)

        current_options[CONF_SCHEMA] = merged

        # known_list is no longer stored in config entry options.
        # Trait overrides (owner, class, etc.) live in the schema as _ traits.
        # The owner is stored as _owner — everything that reasons about
        # acceptance keys off it: the review logic treats ownerless entries
        # as not-yours, the accept gate requires a truthy _owner, and the
        # clear-cache flow preserves foreign-owned entries keyed by _owner
        # (issue 1485).  An explicitly passed owner overwrites an existing
        # one: both the service and the review flow only submit deliberate
        # values (the dropdown preselects the current owner), and write-once
        # semantics would make correcting a mistaken owner impossible —
        # the recovery path of issue 1428.
        if owner:
            dev_entry = merged.get(device_id)
            if isinstance(dev_entry, dict):
                dev_entry[SZ_TR_OWNER] = owner

        # Update the coordinator's local copy so discover_known_devices sees it
        self._coordinator.options = current_options

        # 3. Add to the running ramses_rf client's include lists so
        #    enforce_known_list allows packet processing and device creation
        client = self._coordinator.client
        if client:
            add_to_include_lists(client, device_id)
            # The live known_list is derived from the schema only at
            # client creation — a device added at runtime (e.g.
            # add_faked_rem) would otherwise have no traits, so
            # get_device() creates a generic, unfaked class and the
            # binding/unbind FSMs fail (issue 1283).
            kl_traits = self._coordinator.derive_known_list_from_schema(
                merged
            ).get(device_id)
            if kl_traits is not None:
                client.config.known_list[device_id] = kl_traits

        _LOGGER.debug(
            "Applied schema fragment for %s (known_list derived from schema)",
            device_id,
        )

    async def _remove_device_from_config(self, device_id: str) -> None:
        """Remove a device from the config schema + ramses_rf.

        After this, the passive scan can re-discover the device if it is
        still sending traffic.  The device is removed from:

        - ``CONF_SCHEMA`` (top-level key + orphan lists + zone references)
        - ramses_rf's engine/device_filter include lists
        - ramses_rf's device registry (so ``_is_known`` returns False)

        known_list is derived from schema, so removing from schema
        is sufficient.

        The config entry is updated via ``async_update_entry`` which
        triggers a reload (unless suppressed).
        """
        from .schemas import remove_device_from_schema

        current_options = dict(self._coordinator.options)
        current_schema: dict[str, Any] = dict(
            current_options.get(CONF_SCHEMA, {})
        )

        # 1. Remove from all schema locations (orphan lists, zones, etc.)
        cleaned = remove_device_from_schema(current_schema, device_id)
        # 2. Also remove the device's own top-level key
        cleaned.pop(device_id, None)
        current_options[CONF_SCHEMA] = cleaned

        # known_list is no longer stored in config entry options.
        # Removing from schema is sufficient — known_list is derived from it.

        # 4. Remove from ramses_rf's include lists so enforce_known_list
        #    stops processing its packets
        client = self._coordinator.client
        if client:
            remove_from_include_lists(client, device_id)
            # 5. Remove from ramses_rf device registry for cleanliness —
            #    _is_known() no longer checks the registry (SSOT, issue 767),
            #    but a stale ghost entry could still receive state updates
            #    via other code paths.
            dev_registry = getattr(client, "device_registry", None)
            if dev_registry and device_id in dev_registry.device_by_id:
                dev = dev_registry.device_by_id.get(device_id)
                if dev and hasattr(dev_registry, "remove_device"):
                    with contextlib.suppress(Exception):
                        dev_registry.remove_device(dev)

        # Update coordinator's local copy
        self._coordinator.options = current_options

        # 6. Persist to config entry (reload suppressed — the running
        #    coordinator already reflects the change)
        if self._coordinator.entry:
            self._coordinator.persist_options_no_reload(current_options)

        _LOGGER.info(
            "Removed device %s from schema (will be re-discovered if "
            "still active)",
            device_id,
        )

    async def async_discard_discovered_device(self, call: ServiceCall) -> None:
        """Handle the discard_discovered_device service call.

        Discards the device from discovery and removes it from the schema
        so the scan can re-discover it if still active.

        :param call: The service call with device_id.
        :raises HomeAssistantError: If the discovery manager is not running.
        :raises ServiceValidationError: If device not in discovery list.
        """
        if not self._coordinator.discovery_manager:
            raise HomeAssistantError("Passive device scan is not enabled")

        device_id = call.data["device_id"]
        if _is_child_id(device_id):
            raise ServiceValidationError(
                f"{device_id} is a zone or circuit id, not a device — "
                "composite ids never participate in the device discovery "
                "lifecycle (issue 1520)"
            )
        try:
            self._coordinator.discovery_manager.discard_device(device_id)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

        # Remove from schema so scan re-discovers it
        await self._remove_device_from_config(device_id)

    async def async_remove_discovered_device(self, call: ServiceCall) -> None:
        """Handle the remove_discovered_device service call.

        Removes the device from the schema and ramses_rf's
        include lists so the scan can re-discover it if still active.

        :param call: The service call with device_id.
        :raises HomeAssistantError: If the discovery manager is not running.
        :raises ServiceValidationError: If device not in discovery list.
        """
        if not self._coordinator.discovery_manager:
            raise HomeAssistantError("Passive device scan is not enabled")

        device_id = call.data["device_id"]
        if _is_child_id(device_id):
            raise ServiceValidationError(
                f"{device_id} is a zone or circuit id, not a device — "
                "composite ids never participate in the device discovery "
                "lifecycle (issue 1520)"
            )
        try:
            self._coordinator.discovery_manager.remove_device(device_id)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

        # Remove from schema so scan re-discovers it
        await self._remove_device_from_config(device_id)

    async def async_enable_discovered_device(self, call: ServiceCall) -> None:
        """Handle the enable_discovered_device service call.

        :param call: The service call with device_id.
        :raises HomeAssistantError: If the discovery manager is not running.
        :raises ServiceValidationError: If device not in discovery list.
        """
        if not self._coordinator.discovery_manager:
            raise HomeAssistantError("Passive device scan is not enabled")

        device_id = call.data["device_id"]
        try:
            self._coordinator.discovery_manager.enable_device(device_id)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

    async def async_disable_discovered_device(self, call: ServiceCall) -> None:
        """Handle the disable_discovered_device service call.

        :param call: The service call with device_id.
        :raises HomeAssistantError: If the discovery manager is not running.
        :raises ServiceValidationError: If device not in discovery list.
        """
        if not self._coordinator.discovery_manager:
            raise HomeAssistantError("Passive device scan is not enabled")

        device_id = call.data["device_id"]
        try:
            self._coordinator.discovery_manager.disable_device(device_id)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

    async def async_add_faked_rem(self, call: ServiceCall) -> None:
        """Handle the add_faked_rem service call.

        Creates a faked REM entry for sending commands to a FAN.
        Merges the schema entry (with _faked, _bound, _class traits)
        into the config entry, persists it, and triggers entity creation.

        :param call: Service call with device_id, bound_to, optional alias.
        :raises HomeAssistantError: If the discovery manager is not running.
        """
        if not self._coordinator.discovery_manager:
            raise HomeAssistantError("Passive device scan is not enabled")

        device_id = call.data["device_id"]
        bound_to = call.data["bound_to"]
        alias = call.data.get("alias")

        entry = self._coordinator.discovery_manager.add_faked_rem(
            device_id, bound_to=bound_to, alias=alias
        )

        # Merge schema entry into options & persist (accept_discovered_device).
        if entry and entry.metadata.schema_entry:
            self._apply_schema_entry(entry.metadata.schema_entry, device_id)

            self._coordinator.persist_options_no_reload(
                self._coordinator.options
            )

        _LOGGER.info("Added faked REM %s bound to %s", device_id, bound_to)

        # Trigger discovery for this specific device (entity created here)
        await self.async_discover_known_devices(
            _MockServiceCall({"device_id": device_id})
        )

        await self._async_apply_fan_binding(bound_to)

    async def _async_apply_fan_binding(self, fan_id: str) -> None:
        """Make a FAN use a newly added or bound REM without a reload.

        ``add_faked_rem`` only writes the schema, and the FAN registers
        its bound REMs (``add_bound_device``) when it is set up, so until
        a reload ``get_bound_rem()`` returned None: set_fan_param had no
        source and the Reset filter counter button was never created.
        Re-run the FAN's binding setup and re-announce it to the button
        platform (the button is deduplicated there).

        :param fan_id: The FAN the REM is bound to.
        """
        fan = self._coordinator.get_device(fan_id)
        if not isinstance(fan, HvacVentilator):
            return
        fan_handler = self._coordinator.fan_handler
        await fan_handler.setup_fan_bound_devices(fan)
        fan_handler.create_button_entities(fan)

    def hgi_removal_refusal(
        self, device_id: str, schema: dict[str, Any]
    ) -> str | None:
        """Return why an HGI may not be removed, or None when it may.

        Only the gateway the integration relies on is off-limits (PR
        1249 discussion): the HGI the client is currently bound to, and
        pool members that are still selected — those are managed via
        Pool Management so the demotion and auto-promotion logic runs.
        Demoted (``_removed_from_pool``), disabled, foreign
        (``_owner: not-me``) and unaccepted HGIs can be removed like
        any other device.  A still-transmitting HGI resurfaces as a
        discovery candidate, consistent with other removed devices.

        :param device_id: The device id being removed.
        :param schema: The current config-entry schema.
        :return: A refusal reason, or None when removal is allowed.
        """
        dev_entry = schema.get(device_id)
        is_hgi = is_hgi_id(device_id) or (
            isinstance(dev_entry, dict)
            and str(dev_entry.get("_class", "")).upper() == DevType.HGI
        )
        if not is_hgi:
            return None

        # The bound gateway must never be removed — the integration
        # cannot send or receive without it.
        if device_id == self._coordinator.active_hgi_id:
            return f"Cannot remove the active HGI gateway device ({device_id})"

        # A selected pool member (accepted and enabled) is a standby
        # gateway; deselect it in Pool Management first.
        root_owner = schema.get(SZ_OWNER)
        if (
            isinstance(dev_entry, dict)
            and str(dev_entry.get("_class", "")).upper() == DevType.HGI
            and root_owner is not None
            and dev_entry.get(SZ_TR_OWNER) == root_owner
            and not dev_entry.get(SZ_TR_DISABLED)
            and not dev_entry.get("_removed_from_pool")
        ):
            return (
                f"Cannot remove HGI pool member {device_id} — "
                "deselect it in Pool Management first"
            )
        return None

    async def async_remove_device(self, call: ServiceCall) -> None:
        """Handle the remove_device service call.

        Removes a device from the schema (zones, orphans, main_tcs, DHW,
        HVAC remotes/sensors) and from the HA device
        registry.  This is a clean removal for devices that have been
        replaced, are no longer present, or were added by mistake.

        Unlike ``remove_discovered_device`` (which only marks a discovered
        device as removed in the discovery metadata), this service removes
        the device from the actual schema and HA registries — the device
        will not reappear on restart.

        The active HGI gateway and pool members that are still selected
        (accepted and enabled in Pool Management) cannot be removed —
        deselect an HGI in Pool Management first so the demotion and
        promotion logic runs.  Demoted (``_removed_from_pool``),
        disabled, foreign and unaccepted HGIs can be removed like any
        other device (PR 1249 discussion).

        Besides plain device IDs, ``device_id`` also accepts child IDs as
        shown in the HA device registry: ``01:072034_06`` removes zone 06
        under TCS 01:072034, ``01:072034_HW`` removes the DHW zone, and
        ``02:123456_00`` removes a UFH circuit (issue 1230).

        Registry-only orphans — devices no longer in the schema but still
        present in the HA device registry for this config entry (e.g.
        leftovers of a passive device scan, issue 1246) — are removed
        from the registry without touching the schema.

        :param call: The service call with ``device_id``.
        :raises ServiceValidationError: If the device_id is a protected
            HGI or found in neither the schema nor the HA device registry.
        """
        from .schemas import device_in_schema

        # Normalise case: the service schema accepts e.g. 01:072034_hw
        # but schema keys (zones, circuits) are uppercase (issue 1230).
        device_id = str(call.data["device_id"]).upper()

        schema: dict[str, Any] = dict(
            self._coordinator.options.get(CONF_SCHEMA, {})
        )

        # An HGI can only be removed when it is not the gateway the
        # integration relies on (PR 1249 discussion).
        if reason := self.hgi_removal_refusal(device_id, schema):
            raise ServiceValidationError(reason)

        # Check if the device exists anywhere in the schema — child ids
        # (``01:072034_06`` zones, ``_HW`` DHW zones, UFH circuits) map
        # to an entry under their parent, so a plain substring check on
        # the schema would miss them (issue 1230).  Registry-only
        # orphans — e.g. leftovers of a passive device scan once the
        # schema has been cleaned (issue 1246) — are no longer in the
        # schema but can still be removed from the registries.
        registry_entry = self._device_registry_entry(device_id)
        if not device_in_schema(schema, device_id) and registry_entry is None:
            raise ServiceValidationError(
                f"Device {device_id} not found in schema"
            )

        await self.async_remove_ramses_device(device_id)

        # Remove from the HA device registry — children included.  Zone
        # children (``<id>_NN``), DHW (``<id>_HW``) and UFH circuits can
        # only exist under this device, so their registry entries are
        # removed as well rather than left behind as orphans for the user
        # to delete one by one (issue 1257).
        if registry_entry is not None:
            self.remove_registry_entry_and_children(device_id)

        _LOGGER.info("Removed device %s from schema and registries", device_id)

    def _device_registry_entry(
        self, device_id: str
    ) -> dr.DeviceEntry | dr.ChildDeviceEntry | None:
        """Return the HA device-registry entry for a ramses id.

        Since HA 2026.9 child ids (zones, UFH circuits) live in the
        child-device store, so both stores are scanned.

        :param device_id: The device or child id to look up — registry
            identifiers are stored as ``(DOMAIN, device_id)``.
        :return: The device entry, or None when this config entry has no
            device registered under the id.
        """
        config_entry = self._coordinator.entry
        if config_entry is None or config_entry.entry_id is None:
            return None
        dev_reg = dr.async_get(self.hass)
        for dev_entry in device_entries_for_config_entry(
            dev_reg, config_entry.entry_id
        ):
            if (DOMAIN, device_id) in dev_entry.identifiers:
                return dev_entry
        return None

    def remove_registry_entry_and_children(
        self, device_id: str, *, include_self: bool = True
    ) -> None:
        """Remove a device's HA registry entry plus its child entries.

        Child ids are composite — ``<parent>_NN`` zones, ``<parent>_HW``
        DHW, UFH circuits — and can only exist while the parent exists,
        so they are removed together with it (issue 1257).  Children of
        children (``a_b_c``) do not occur.

        :param device_id: The device id whose registry entry (and child
            entries) should be removed.
        :param include_self: False when the caller (HA's delete-device
            hook) removes the parent's registry entry itself.
        """
        config_entry = self._coordinator.entry
        if config_entry is None or config_entry.entry_id is None:
            return
        dev_reg = dr.async_get(self.hass)
        child_prefix = f"{device_id}_"
        removed: list[str] = []
        for dev_entry in device_entries_for_config_entry(
            dev_reg, config_entry.entry_id
        ):
            if any(
                domain == DOMAIN
                and (
                    str(ident).startswith(child_prefix)
                    or (include_self and str(ident) == device_id)
                )
                for domain, ident in dev_entry.identifiers
            ):
                # The entry can be gone already: removing a parent in
                # this same loop cascades to its children, so a child
                # seen in the (pre-computed) list may be removed twice.
                if dev_reg.async_get(dev_entry.id) is None:
                    continue
                dev_reg.async_remove_device(dev_entry.id)
                removed.extend(
                    str(ident)
                    for domain, ident in dev_entry.identifiers
                    if domain == DOMAIN
                )
        if removed:
            _LOGGER.info(
                "Removed HA device registry entries for %s",
                ", ".join(removed),
            )

    async def async_remove_ramses_device(self, device_id: str) -> None:
        """Remove a device from the schema, filters and removal blocklist.

        Shared cleanup for the ``remove_device`` service and HA's
        config-entry device removal hook (issue 1246).  Strips schema
        references (zones, orphans, DHW, HVAC remotes/sensors, child
        entries) and stale ``device_comments`` so
        ``sync_learned_topology`` cannot re-place the device, and
        removes it from ramses_rf's include lists.

        Does NOT touch the HA device registry — the caller handles that
        (HA removes the entry itself when
        ``async_remove_config_entry_device`` returns True).

        :param device_id: The device or child id to remove.
        """
        from .schemas import remove_device_from_schema

        options = dict(self._coordinator.options)
        schema: dict[str, Any] = dict(options.get(CONF_SCHEMA, {}))

        # 1. Remove from schema (zones, orphans, DHW, HVAC, appliance_control)
        cleaned = remove_device_from_schema(schema, device_id)

        # Also remove the device's own top-level key (e.g. "32:153289": {})
        # remove_device_from_schema deliberately keeps it so a new fragment
        # can be merged, but for a full removal we delete it.
        if device_id in cleaned:
            del cleaned[device_id]

        # Clear main_tcs if it points to this device
        if cleaned.get(SZ_MAIN_TCS) == device_id:
            cleaned.pop(SZ_MAIN_TCS, None)

        # Clean up device_comments for the removed device (issue 905):
        # the scan engine keeps tracking ALL RF traffic (including
        # foreign/neighbour devices), so stale comments with zone
        # bindings would cause sync_learned_topology to re-add the
        # removed device to a zone on the next save cycle.
        comments = cleaned.get(SZ_DEVICE_COMMENTS)
        if isinstance(comments, dict) and device_id in comments:
            cleaned[SZ_DEVICE_COMMENTS] = {
                k: v for k, v in comments.items() if k != device_id
            }
            _LOGGER.info(
                "Removed device comment for %s (remove_device)", device_id
            )

        # Composite child ids (zones ``<tcs>_<idx>``, DHW ``<tcs>_HW``,
        # UFH circuits) have no discovery review flow — persist the
        # tombstone in the schema itself so a stale device_comments
        # entry cannot resurrect the zone after a reload (issue 1345).
        if "_" in device_id:
            removed_children = cleaned.get(SZ_REMOVED_CHILDREN)
            if not isinstance(removed_children, list):
                removed_children = []
            if device_id not in removed_children:
                cleaned[SZ_REMOVED_CHILDREN] = sorted(
                    [*removed_children, device_id]
                )

        options[CONF_SCHEMA] = cleaned

        # known_list is no longer stored in config entry options.
        # Removing from schema is sufficient.

        # Track the removed device so sync_learned_topology doesn't re-add it
        # (ramses_rf has no remove_device API, so the learned schema still
        # references the device until restart).
        self._coordinator.removed_devices.add(device_id)

        # 3. Persist to config entry (suppress reload — coordinator will
        #    be reloaded by the caller if needed, or the device simply
        #    disappears on next restart)
        self._coordinator.options = options
        self._coordinator.persist_options_no_reload(options)

        # 5. Remove from running ramses_rf client's include lists so
        #    enforce_known_list stops allowing packets for this device
        client = self._coordinator.client
        if client:
            remove_from_include_lists(client, device_id)

        # 6. Clear stale FAN runtime state (issue 1283): the removed
        #    device may still be in a FAN's _bound_devices (2411
        #    impersonation table), _remote_ids/_sensor_ids membership,
        #    or hold a _parent_fan link — otherwise the FAN keeps
        #    routing 22F1/2411 commands through a dead REM until reload.
        self._detach_device_from_fans(device_id)

    def _detach_device_from_fans(
        self, device_id: str, fan_ids: set[str] | None = None
    ) -> set[str]:
        """Detach a device from FAN runtime state (local only).

        No on-air unbind exists, so this only clears the local runtime
        mirrors: the FAN's ``_bound_devices`` table (2411 impersonation),
        its ``_remote_ids``/``_sensor_ids`` membership (which feed the
        learned schema), the child's ``_parent_fan`` link, and the
        fan_handler's bound-remote reverse map.

        ramses_rf exposes ``remove_bound_device()`` but no public API for
        membership removal — private members are accessed via getattr so
        this degrades to a no-op when internals change.

        :param device_id: The child device to detach.
        :param fan_ids: Limit the detach to these FAN ids; None means
            scan all FAN devices.
        :return: The FAN ids the device was detached from.
        """
        detached: set[str] = set()
        for fan in self._coordinator.devices:
            if not isinstance(fan, HvacVentilator):
                continue
            if fan_ids is not None and fan.id not in fan_ids:
                continue
            bound_devices = getattr(fan, "_bound_devices", None)
            remote_ids = getattr(fan, "_remote_ids", None)
            sensor_ids = getattr(fan, "_sensor_ids", None)
            claimed = (
                (
                    isinstance(bound_devices, dict)
                    and device_id in bound_devices
                )
                or (isinstance(remote_ids, set) and device_id in remote_ids)
                or (isinstance(sensor_ids, set) and device_id in sensor_ids)
            )
            if not claimed:
                continue
            fan.remove_bound_device(device_id)
            if isinstance(remote_ids, set):
                remote_ids.discard(DeviceIdT(device_id))
            if isinstance(sensor_ids, set):
                sensor_ids.discard(DeviceIdT(device_id))
            detached.add(fan.id)

        child = self._coordinator.get_device(device_id)
        if isinstance(child, DeviceHvac) and child._parent_fan is not None:
            if fan_ids is None or child._parent_fan.id in fan_ids:
                child._parent_fan = None

        self._coordinator.fan_handler._fan_bound_to_remote.pop(device_id, None)
        return detached

    async def async_unbind_device(self, call: ServiceCall) -> None:
        """Handle the unbind_device service call (issue 1283).

        Detaches a REM/DIS (or HVAC sensor) from a FAN without removing
        either device: strips it from the FAN's ``remotes``/``sensors``
        schema lists, clears ``_bound`` declarations between the pair,
        records an ``_unbound`` tombstone so sync_learned_topology does
        not re-place it, cleans the FAN's runtime binding state, and
        lists the device under the orphans list for the review flow.

        This is a local, schema-level detach unless ``on_air: true`` —
        only hardware-verified strategies (Orcon, per the issue 1283
        capture) perform the on-air handshake; other schemes log
        "unsupported" and the FAN may keep reporting the device bound
        until a hardware unbind/gesture (the ``_unbound`` tombstone
        suppresses re-placement until then).

        NB: even where a strategy supports it, the on-air gesture is only
        ever best-effort — battery REM/DIS units typically just drop the
        binding on their own side and emit no 1FC9 traffic at all, so
        the FAN keeps the registration until its bound list is wiped
        (e.g. all remotes unbound).  A quiet RF side is expected, not a
        failure — the tombstone carries the detach until then.

        :param call: ServiceCall with ``device_id`` and ``confirm``
            (required), ``fan_id`` (optional — detach from all FANs
            listing it), ``on_air`` (optional, default False — attempt a
            vendor/strategy-specific RF unbind first when supported).
        :raises ServiceValidationError: If confirmation is missing, or
            the device is not bound to a matching FAN.
        """
        from .schemas import unbind_device_from_schema

        if call.data.get("confirm") is not True:
            raise ServiceValidationError(
                "unbind_device requires confirm: true — the device is "
                "detached from the FAN without an on-air unbind, so the "
                "pair may still appear bound until hardware is reset"
            )

        device_id = str(call.data["device_id"]).upper()
        fan_id = call.data.get("fan_id")
        fan_id = str(fan_id).upper() if fan_id else None

        options = dict(self._coordinator.options)
        schema: dict[str, Any] = dict(options.get(CONF_SCHEMA, {}))

        if fan_id and fan_id not in schema:
            raise ServiceValidationError(
                f"FAN device {fan_id} not found in the schema"
            )

        result = unbind_device_from_schema(schema, device_id, fan_id)
        if result is None:
            raise ServiceValidationError(
                f"Device {device_id} is not bound to "
                f"{fan_id or 'any FAN'} in the schema"
            )
        cleaned, detached = result

        if call.data.get("on_air"):
            for f_id in detached:
                await self._attempt_on_air_unbind(f_id, device_id)

        options[CONF_SCHEMA] = cleaned
        self._coordinator.options = options
        self._coordinator.persist_options_no_reload(options)

        runtime_detached = self._detach_device_from_fans(
            device_id, set(detached)
        )
        _LOGGER.info(
            "Unbound %s from FAN(s) %s (runtime: %s)",
            device_id,
            ", ".join(detached),
            ", ".join(sorted(runtime_detached)) or "none",
        )

        self._schedule_refresh_later()

    async def _attempt_on_air_unbind(self, fan_id: str, device_id: str) -> str:
        """Attempt a vendor-specific on-air unbind (issue 1283, TBD).

        Delegates to the FAN's configured HVAC strategy: a strategy may
        implement ``unbind_remote(fan, device_id)`` (async, truthy on
        success) once a real unbind protocol has been captured and
        verified on hardware.  The Orcon strategy implements it based
        on a hardware capture (issue 1283): the standard 1FC9 handshake
        ending in an empty Confirm.  Other schemes report
        ``"unsupported"`` and never block the local detach — and even on
        Orcon, battery devices may unbind only locally (no on-air
        frames), leaving the FAN's registration until a bound-list wipe.

        :param fan_id: The FAN the device was detached from.
        :param device_id: The child device to unbind on-air.
        :return: ``"sent"``, ``"failed"``, or ``"unsupported"``.
        """
        fan = self._coordinator.get_device(fan_id)
        strategy = (
            configured_hvac_strategy(fan)
            if isinstance(fan, HvacVentilator)
            else None
        )
        unbind = getattr(strategy, "unbind_remote", None)  # ramses_rf TBD
        scheme = getattr(strategy, "scheme", None) or "unknown"
        if not callable(unbind):
            _LOGGER.warning(
                "On-air unbind not available for FAN %s (scheme %s) — no "
                "verified strategy; local detach only (issue 1283)",
                fan_id,
                scheme,
            )
            return "unsupported"
        try:
            ok = await unbind(fan, device_id)
        except Exception as err:  # on-air unbind must not block detach
            _LOGGER.warning(
                "On-air unbind of %s on FAN %s (scheme %s) failed: %s",
                device_id,
                fan_id,
                scheme,
                err,
            )
            return "failed"
        _LOGGER.info(
            "On-air unbind of %s on FAN %s (scheme %s) %s",
            device_id,
            fan_id,
            scheme,
            "sent" if ok else "not confirmed",
        )
        return "sent" if ok else "failed"

    async def async_set_polling_interval(self, call: ServiceCall) -> None:
        """Set or reset effective polling interval for a RAMSES device."""
        data = dict(call.data)
        device_id = self._resolve_device_id(data)
        if not device_id:
            raise ServiceValidationError(
                "Missing or invalid device_id in set_polling_interval "
                f"call: {call.data}"
            )

        client = self._coordinator.client
        if not client or not hasattr(client, "device_registry"):
            raise ServiceValidationError(
                "RAMSES client device registry not available"
            )

        device = client.device_registry.device_by_id.get(DeviceIdT(device_id))
        if not device:
            raise ServiceValidationError(
                f"Device {device_id} not found in RAMSES device registry"
            )

        polling_interval = data.get(ATTR_POLLING_INTERVAL)
        int_val = (
            int(polling_interval) if polling_interval is not None else None
        )

        if not hasattr(device, "set_polling_interval"):
            raise ServiceValidationError(
                f"Device {device_id} does not support set_polling_interval"
            )

        try:
            device.set_polling_interval(int_val)
        except ValueError as err:
            raise ServiceValidationError(
                f"Invalid polling interval for device {device_id}: {err}"
            ) from err

        _LOGGER.info(
            "Set effective polling interval for device %s to %s",
            device_id,
            int_val,
        )
