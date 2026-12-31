"""Diagnostics support for AlphaESS."""
from __future__ import annotations

from datetime import date
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.redact import async_redact_data

from .client import SECRET_FIELDS
from .coordinator import PERIODIC_WRITE_GUARDS, AlphaESSDataUpdateCoordinator
from .energy import ENERGY_CYCLES, INCOME_CURRENCIES, INCOME_CYCLES, daily_energy_issues
from .enums import AlphaESSNames

TO_REDACT_CONFIG = SECRET_FIELDS | {
    "_migrated_ip", "ip_address", ENERGY_CYCLES, INCOME_CYCLES, INCOME_CURRENCIES, PERIODIC_WRITE_GUARDS,
}

# AlphaESSNames is a str-mixin enum, so members hash/compare as their values
# and can be used directly alongside plain string keys.
TO_REDACT_DATA = {
    AlphaESSNames.deviceSerialNumber,
    AlphaESSNames.registerKey,
    AlphaESSNames.apn,
    AlphaESSNames.username,
    AlphaESSNames.password,
    AlphaESSNames.connectedSSID,
    AlphaESSNames.localIP,
    AlphaESSNames.wifiIP,
    AlphaESSNames.wifiMask,
    AlphaESSNames.wifiGateway,
    AlphaESSNames.evchargersn,
}


def _energy_diagnostics(entry: ConfigEntry, serial: str, values: dict, *, online: bool) -> dict[str, Any]:
    """Explain missing readings using the same dated counters as the sensors."""
    issues = daily_energy_issues(entry, serial, values, online=online)
    return {
        "source_date": values.get(AlphaESSNames.DailyEnergyDate),
        "battery_charge_kwh": values.get(AlphaESSNames.DailyBatteryCharge),
        "grid_charge_kwh": values.get(AlphaESSNames.DailyGridCharge),
        "pv_generation_kwh": values.get(AlphaESSNames.DailyPvGeneration),
        "feed_in_kwh": values.get(AlphaESSNames.DailyFeedIn),
        **{f"{key}_unavailable_reason": reason for key, reason in issues.items()},
        "today_income_reported": values.get(AlphaESSNames.TodayIncome) is not None,
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator: AlphaESSDataUpdateCoordinator = entry.runtime_data
    # Normal polling replaces one inverter at a time before publishing the
    # completed cycle. Use the coordinator's last complete snapshot so a
    # multi-inverter download cannot mix two poll ticks.
    data_snapshot = coordinator.diagnostics_data_snapshot()
    schedule_snapshot = coordinator.diagnostics_schedule_snapshot()

    # Anonymise inverter serial numbers in the top-level keys
    inverters = {
        f"inverter_{idx + 1}": async_redact_data(
            {key: value.isoformat() if isinstance(value, date) else value for key, value in values.items()},
            TO_REDACT_DATA | SECRET_FIELDS,
        )
        for idx, values in enumerate(data_snapshot.values())
    }

    # Keyed the same way so it lines up with the anonymised data above
    periodic_schedule_read = {
        f"inverter_{idx + 1}": (
            schedule_snapshot.get(serial, {}).get("periodic_read", "unknown")
        )
        for idx, serial in enumerate(data_snapshot)
    }

    # The state behind the schedule surface: which store governs, why the
    # controls are in the state they are, and what the stores actually hold.
    # None of it identifies anyone, and it is what a report needs to be
    # answerable without a round trip.
    schedule = {
        f"inverter_{idx + 1}": schedule_snapshot.get(serial, {})
        for idx, serial in enumerate(data_snapshot)
    }
    # Drafts and in-flight Apply state can change between polls. Keep that
    # useful transaction view separate instead of pretending it belongs to the
    # atomic completed-poll snapshot above.
    schedule_live = {
        f"inverter_{idx + 1}": coordinator.schedule_diagnostics(serial)
        for idx, serial in enumerate(data_snapshot)
    }

    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT_CONFIG),
            "options": async_redact_data(dict(entry.options), TO_REDACT_CONFIG),
            "subentry_types": [
                sub.subentry_type for sub in entry.subentries.values()
            ],
        },
        "coordinator": {
            "alt_polling_mode": coordinator.alt_polling_mode,
            "cloud_available": coordinator.cloud_available,
            "last_update_success": coordinator.last_update_success,
            "update_interval": str(coordinator.update_interval),
            "inverter_count": coordinator.inverter_count,
            "model_list": coordinator.model_list,
            "has_throttle": coordinator.has_throttle,
            "periodic_schedule_read": periodic_schedule_read,
            "api": coordinator.diagnostics_api_snapshot(),
        },
        "schedule": schedule,
        "schedule_live": schedule_live,
        "daily_energy": {
            f"inverter_{idx + 1}": _energy_diagnostics(
                entry, serial, values,
                online=coordinator.last_update_success and values.get("Inverter Cloud Connectivity", True),
            )
            for idx, (serial, values) in enumerate(data_snapshot.items())
        },
        "data": inverters,
    }
