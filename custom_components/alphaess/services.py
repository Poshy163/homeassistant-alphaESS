"""Register domain actions once and resolve their targets at call time."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.loader import async_get_integration

from alphaess.alphaess import AlphaESSApiError

from .const import DOMAIN, MAX_SCHEDULE_POWER_WATTS
from .coordinator import AlphaESSDataUpdateCoordinator
from .snapshot import build_raw_snapshot

_LOGGER = logging.getLogger(__name__)


def _api_time(value: Any) -> str:
    """Normalise a service time to what the API accepts.

    It wants zero-padded HH:mm on the quarter hour: "9:00" comes back as 6001,
    and an off-grid minute is silently unusable. The time entities already round
    the same way, so this only makes the services behave consistently.
    """
    parsed = cv.time(value)
    minutes = round((parsed.hour * 60 + parsed.minute) / 15) * 15 % (24 * 60)
    normalised = f"{minutes // 60:02d}:{minutes % 60:02d}"
    if normalised != f"{parsed.hour:02d}:{parsed.minute:02d}":
        _LOGGER.debug("Rounded service time %s to %s", value, normalised)
    return normalised


def _whole_number(value: Any) -> int:
    """Accept integer strings and whole floats without truncating fractions."""
    if isinstance(value, str):
        return vol.Coerce(int)(value)
    if type(value) is int or (isinstance(value, float) and value.is_integer()):
        return int(value)
    raise vol.Invalid("Expected a whole number")


_SOC_CUTOFF = vol.All(_whole_number, vol.Range(min=10, max=100))
_PERIOD_POWER = vol.All(_whole_number, vol.Range(min=1, max=MAX_SCHEDULE_POWER_WATTS))


SERVICE_BATTERY_CHARGE_SCHEMA = vol.Schema(
    {
        vol.Required('serial'): cv.string,
        vol.Required('enabled'): cv.boolean,
        vol.Required('cp1start'): _api_time,
        vol.Required('cp1end'): _api_time,
        vol.Required('cp2start'): _api_time,
        vol.Required('cp2end'): _api_time,
        vol.Required('chargestopsoc'): _SOC_CUTOFF,
        vol.Optional('cp1power'): _PERIOD_POWER,
        vol.Optional('cp2power'): _PERIOD_POWER,
    }
)

SERVICE_BATTERY_DISCHARGE_SCHEMA = vol.Schema(
    {
        vol.Required('serial'): cv.string,
        vol.Required('enabled'): cv.boolean,
        vol.Required('dp1start'): _api_time,
        vol.Required('dp1end'): _api_time,
        vol.Required('dp2start'): _api_time,
        vol.Required('dp2end'): _api_time,
        vol.Required('dischargecutoffsoc'): _SOC_CUTOFF,
        vol.Optional('dp1power'): _PERIOD_POWER,
        vol.Optional('dp2power'): _PERIOD_POWER,
    }
)

SERVICE_EXPORT_RAW_SNAPSHOT = "export_raw_snapshot"
SERVICE_SET_BACKUP_RESERVE = "set_backup_reserve"
SERVICE_SET_BACKUP_RESERVE_SCHEMA = vol.Schema({
    vol.Required("serial"): cv.string,
    vol.Required("reserve"): vol.All(vol.Coerce(float), vol.Range(min=10, max=100)),
})

# Any one of these picks the entry; with a single loaded entry none is needed.
SERVICE_EXPORT_RAW_SNAPSHOT_SCHEMA = vol.Schema(
    {
        vol.Optional("serial"): cv.string,
        vol.Optional("config_entry_id"): cv.string,
        vol.Optional("device_id"): cv.string,
    }
)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Keep actions available for validation even while all entries are offline."""
    hass.services.async_register(
        DOMAIN, 'setbatterycharge', _async_service_battery_charge,
        SERVICE_BATTERY_CHARGE_SCHEMA)

    hass.services.async_register(
        DOMAIN, 'setbatterydischarge', _async_service_battery_discharge,
        SERVICE_BATTERY_DISCHARGE_SCHEMA)

    hass.services.async_register(
        DOMAIN, SERVICE_SET_BACKUP_RESERVE, _async_service_backup_reserve,
        SERVICE_SET_BACKUP_RESERVE_SCHEMA)

    hass.services.async_register(
        DOMAIN, SERVICE_EXPORT_RAW_SNAPSHOT,
        _async_service_export_raw_snapshot,
        SERVICE_EXPORT_RAW_SNAPSHOT_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )


def _resolve_coordinator_for_serial(
    hass: HomeAssistant, serial: str
) -> AlphaESSDataUpdateCoordinator:
    """Find the coordinator managing the given inverter serial.

    Resolved at call time so services keep working across entry reloads.
    """
    return _entry_for_serial(_loaded_entries(hass), serial).runtime_data


def _entry_for_serial(entries: list[ConfigEntry], serial: str) -> ConfigEntry:
    """Decline ambiguous targets instead of picking the first account."""
    matches = [entry for entry in entries if serial in (entry.runtime_data.data or {})]
    if not matches:
        raise ServiceValidationError(
            f"No loaded AlphaESS config entry currently manages serial {serial}"
        )
    if len(matches) > 1:
        raise ServiceValidationError(
            f"More than one loaded AlphaESS config entry manages serial {serial}"
        )
    return matches[0]


async def _async_service_battery_charge(call: ServiceCall) -> None:
    """Handle the setbatterycharge service."""
    serial = call.data["serial"]
    coordinator = _resolve_coordinator_for_serial(call.hass, serial)
    try:
        await coordinator.async_write_charge_config(
            serial,
            bat_high_cap=call.data["chargestopsoc"],
            grid_charge=int(call.data["enabled"] is True),
            times={
                "timeChaf1": call.data["cp1start"], "timeChae1": call.data["cp1end"],
                "timeChaf2": call.data["cp2start"], "timeChae2": call.data["cp2end"],
            },
            powers={
                key: call.data[source]
                for key, source in (
                    ("chargePower1", "cp1power"),
                    ("chargePower2", "cp2power"),
                )
                if source in call.data
            },
        )
    except AlphaESSApiError as err:
        raise HomeAssistantError(
            f"AlphaESS rejected the charge settings for {serial}: {err}") from err


async def _async_service_backup_reserve(call: ServiceCall) -> None:
    """Set the Self-Consumption reserve independently of schedule entities."""
    serial = call.data["serial"]
    coordinator = _resolve_coordinator_for_serial(call.hass, serial)
    await coordinator.async_set_backup_reserve(serial, call.data["reserve"])


async def _async_service_battery_discharge(call: ServiceCall) -> None:
    """Handle the setbatterydischarge service."""
    serial = call.data["serial"]
    coordinator = _resolve_coordinator_for_serial(call.hass, serial)
    try:
        await coordinator.async_write_discharge_config(
            serial,
            bat_use_cap=call.data["dischargecutoffsoc"],
            ctr_dis=int(call.data["enabled"] is True),
            times={
                "timeDisf1": call.data["dp1start"], "timeDise1": call.data["dp1end"],
                "timeDisf2": call.data["dp2start"], "timeDise2": call.data["dp2end"],
            },
            powers={
                key: call.data[source]
                for key, source in (
                    ("chargePower1", "dp1power"),
                    ("chargePower2", "dp2power"),
                )
                if source in call.data
            },
        )
    except AlphaESSApiError as err:
        raise HomeAssistantError(
            f"AlphaESS rejected the discharge settings for {serial}: {err}") from err


def _loaded_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Return the AlphaESS entries that currently carry a coordinator."""
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
        and isinstance(getattr(entry, "runtime_data", None), AlphaESSDataUpdateCoordinator)
    ]


def _resolve_entry_for_export(hass: HomeAssistant, data: Mapping[str, Any]) -> ConfigEntry:
    """Pick the entry an export call addresses.

    A serial is matched the way the schedule services match one; a
    config_entry_id or device_id is looked up directly; with neither, the
    sole loaded entry is used. Anything ambiguous is a validation error that
    says what to pass, since a troubleshooting export must not guess.
    """
    entries = _loaded_entries(hass)

    targets: list[ConfigEntry] = []
    if serial := data.get("serial"):
        targets.append(_entry_for_serial(entries, serial))

    entry_id = data.get("config_entry_id")
    if entry_id:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry not in entries:
            raise ServiceValidationError(
                f"No loaded AlphaESS config entry has id {entry_id}"
            )
        targets.append(entry)

    device_id = data.get("device_id")
    if device_id:
        # Resolves a charger's child device as well as an inverter.
        device, entry = dr.async_get_device_and_config_entry_for_domain(
            hass, device_id, domain=DOMAIN,
        )
        if device is None:
            raise ServiceValidationError(f"No device has id {device_id}")
        if entry not in entries:
            raise ServiceValidationError(
                f"Device {device_id} does not belong to a loaded AlphaESS config entry"
            )
        targets.append(entry)

    if targets:
        if any(target is not targets[0] for target in targets[1:]):
            raise ServiceValidationError("The supplied selectors refer to different AlphaESS accounts")
        return targets[0]
    if len(entries) == 1:
        return entries[0]
    if not entries:
        raise ServiceValidationError("No AlphaESS config entry is loaded")
    raise ServiceValidationError(
        "More than one AlphaESS config entry is loaded; pass serial, "
        "config_entry_id or device_id to choose one"
    )


async def _async_service_export_raw_snapshot(call: ServiceCall) -> ServiceResponse:
    """Handle export_raw_snapshot: the last API responses, identities removed."""
    entry = _resolve_entry_for_export(call.hass, call.data)
    try:
        integration = await async_get_integration(call.hass, DOMAIN)
        version = str(integration.version)
    except Exception:  # The export must not fail on metadata.
        version = "unknown"
    return build_raw_snapshot(entry, entry.runtime_data, version=version)
