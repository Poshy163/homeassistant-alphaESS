"""Per-inverter calendar days and energy counter validation."""
from __future__ import annotations

from datetime import UTC, date, datetime, time, tzinfo
from math import isfinite

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.util import dt as dt_util

from .const import CONF_SERIAL_NUMBER, CONF_TIME_ZONE, SUBENTRY_TYPE_INVERTER

# Hold only immutable time-zone rules. ZoneInfo must never read a file during
# entity property evaluation, even when more than eight zones are in use.
_ZONES: dict[str, tzinfo] = {}
RESET_AFTER = "_daily_reset_after"
ENERGY_CYCLES = "_daily_energy_cycles"


@callback
def async_prepare_resets(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Do not restart an existing Recorder cycle in the middle of a day.

    This timestamp is persisted once, across reloads and upgrades. When the
    source reports the next day, Core can safely count from zero.
    """
    if RESET_AFTER not in entry.data:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, RESET_AFTER: dt_util.utcnow().timestamp()}
        )


async def async_load_time_zones(entry: ConfigEntry) -> None:
    """Resolve explicit site zones outside the event loop before polling."""
    for sub in entry.subentries.values():
        if sub.subentry_type == SUBENTRY_TYPE_INVERTER and (name := sub.data.get(CONF_TIME_ZONE)):
            zone = await dt_util.async_get_time_zone(name)
            if zone is None:
                raise ConfigEntryError(f"Invalid inverter time zone {name}")
            _ZONES[name] = zone


def inverter_zone(entry: ConfigEntry | None, serial: str) -> tzinfo:
    """An unspecified site follows changes to Home Assistant's time zone."""
    if entry is not None:
        for sub in entry.subentries.values():
            if sub.subentry_type == SUBENTRY_TYPE_INVERTER and sub.data.get(CONF_SERIAL_NUMBER) == serial:
                return _ZONES.get(sub.data.get(CONF_TIME_ZONE), dt_util.DEFAULT_TIME_ZONE)
    return dt_util.DEFAULT_TIME_ZONE


def query_date(entry: ConfigEntry | None, serial: str) -> str:
    """Return the calendar date at the installation, including DST."""
    return dt_util.now(inverter_zone(entry, serial)).date().isoformat()


def reset_time(entry: ConfigEntry, serial: str, energy_date: str | None) -> datetime | None:
    """Keep Recorder's reset stable across reloads and time zone changes."""
    try:
        day = date.fromisoformat(energy_date)
        if cycle := entry.data.get(ENERGY_CYCLES, {}).get(serial):
            # A different non-null reset makes Core count the full value again,
            # even when the new timestamp is earlier than the previous one.
            if day.isoformat() < cycle["day"]:
                return None
            if day.isoformat() == cycle["day"]:
                return datetime.fromtimestamp(cycle["reset"], UTC)
        return datetime.combine(day, time.min, inverter_zone(entry, serial)).astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return None


@callback
def async_daily_energy(
    hass: HomeAssistant, entry: ConfigEntry | None, serial: str, requested_day: str, payload: object,
) -> dict | None:
    """Reject out-of-order responses before publishing any of their counters."""
    if not isinstance(payload, dict):
        return None
    if entry is None or (source := payload.get("theDate")) is None:
        # Undated replies can still supply the original non-calendar readings.
        # The dated counters remain unavailable without a valid source date.
        return payload
    reset = reset_time(entry, serial, source)
    if reset is None:
        return None
    day = date.fromisoformat(source).isoformat()
    if day > requested_day:
        return None
    cycles = entry.data.get(ENERGY_CYCLES, {})
    if cycles.get(serial, {}).get("day") != day:
        # Only persist at rollover, never during a sensor property read. The
        # entry has no update listener, so this does not reload the integration.
        updated = {**cycles, serial: {"day": day, "reset": reset.timestamp()}}
        hass.config_entries.async_update_entry(entry, data={**entry.data, ENERGY_CYCLES: updated})
    return payload


def energy_difference(total: float | None, component: float | None) -> float | None:
    """Inconsistent source counters cannot establish a physical energy flow."""
    if not all(type(x) in (float, int) and isfinite(x) and x >= 0 for x in (total, component)):
        return None
    if component > total:
        return None
    return round(total - component, 9)
