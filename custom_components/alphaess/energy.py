"""Per-inverter calendar days and energy counter validation."""
from __future__ import annotations

from datetime import UTC, date, datetime, time, tzinfo
from sys import float_info

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.util import dt as dt_util

from .const import CONF_SERIAL_NUMBER, CONF_TIME_ZONE, LIMITED_INVERTER_SENSOR_LIST, SUBENTRY_TYPE_INVERTER
from .enums import AlphaESSNames as N

# Hold only immutable time-zone rules. ZoneInfo must never read a file during
# entity property evaluation, even when more than eight zones are in use.
_ZONES: dict[str, tzinfo] = {}
RESET_AFTER = "_daily_reset_after"
ENERGY_CYCLES = "_daily_energy_cycles"
INCOME_RESET_AFTER = "_income_reset_after"
INCOME_CYCLES = "_income_cycles"
# A site can supply a currency and a lifetime total without ever supplying
# today's income, so this cannot depend on a persisted daily reset cycle.
INCOME_CURRENCIES = "_income_currencies"
DAILY_READ_ISSUE = "Daily Energy Read Issue"
SUMMARY_READ_ISSUE = "Summary Read Issue"
SUMMARY_DAY = "Summary Request Date"
LAST_DAILY_UPDATE = "Last Successful Daily Energy Update"
LAST_SUMMARY_UPDATE = "Last Successful Summary Update"


@callback
def async_save_income(
    hass: HomeAssistant, entry: ConfigEntry, samples: dict[str, tuple[str, float]],
) -> None:
    """Checkpoint the last accepted income in its existing, redacted cycle."""
    cycles = entry.data.get(INCOME_CYCLES, {})
    changed = {
        serial: {**cycle, "amount": amount}
        for serial, (day, amount) in samples.items()
        if (cycle := cycles.get(serial)) and cycle["day"] == day and cycle.get("amount") != amount
    }
    if changed:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, INCOME_CYCLES: {**cycles, **changed}},
        )


@callback
def async_setup_income(hass: HomeAssistant, entry: ConfigEntry | None) -> dict[str, tuple[str, float]]:
    """Restore the previous samples without writing the config entry every poll."""
    if entry is None:
        return {}
    samples = {
        serial: (cycle["day"], cycle["amount"])
        for serial, cycle in entry.data.get(INCOME_CYCLES, {}).items()
        if "amount" in cycle
    }

    @callback
    def save(_event=None) -> None:
        async_save_income(hass, entry, samples)

    # Home Assistant stops without explicitly unloading each config entry.
    entry.async_on_unload(save)
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, save))
    return samples


@callback
def async_prepare_resets(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Do not restart an existing Recorder cycle in the middle of a day.

    Income gained reset metadata separately from daily energy. Keep each
    original cutoff so upgrades don't count today's earnings twice or
    interrupt a previously established energy cycle.
    """
    if RESET_AFTER not in entry.data or INCOME_RESET_AFTER not in entry.data:
        now = dt_util.utcnow().timestamp()
        data = {RESET_AFTER: now, INCOME_RESET_AFTER: now, **entry.data}
        hass.config_entries.async_update_entry(entry, data=data)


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


def reset_time(
    entry: ConfigEntry, serial: str, energy_date: str | None, *, cycles_key: str = ENERGY_CYCLES,
) -> datetime | None:
    """Keep Recorder's reset stable across reloads and time zone changes."""
    try:
        day = date.fromisoformat(energy_date)
        if cycle := entry.data.get(cycles_key, {}).get(serial):
            # A different non-null reset makes Core count the full value again,
            # even when the new timestamp is earlier than the previous one.
            if day.isoformat() < cycle["day"]:
                return None
            if day.isoformat() == cycle["day"]:
                return datetime.fromtimestamp(cycle["reset"], UTC)
        return datetime.combine(day, time.min, inverter_zone(entry, serial)).astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return None


def sensor_reset_time(entry: ConfigEntry, serial: str, key: N, values: dict) -> datetime | None:
    """Return the Recorder timestamp for a dated total or accepted daily income."""
    if key == N.TodayIncome:
        if values.get(key) is None:
            return None
        reset = reset_time(entry, serial, values.get(SUMMARY_DAY), cycles_key=INCOME_CYCLES)
        cutoff = INCOME_RESET_AFTER
    else:
        reset = reset_time(entry, serial, values.get(N.DailyEnergyDate))
        cutoff = RESET_AFTER
    return reset if reset is not None and reset.timestamp() > entry.data.get(cutoff, 0) else None


@callback
def async_accept_energy_day(
    hass: HomeAssistant, entry: ConfigEntry | None, serial: str, requested_day: str, source: str | None,
    *, cycles_key: str = ENERGY_CYCLES,
) -> bool:
    """Validate a response date and record the cycle for usable counters."""
    if entry is None or source is None:
        # Undated replies can still supply the original non-calendar readings.
        # The dated counters remain unavailable without a valid source date.
        return True
    reset = reset_time(entry, serial, source, cycles_key=cycles_key)
    if reset is None:
        return False
    day = date.fromisoformat(source).isoformat()
    if day > requested_day:
        return False
    cycles = entry.data.get(cycles_key, {})
    if cycles.get(serial, {}).get("day") != day:
        # Only persist at rollover, never during a sensor property read. The
        # entry has no update listener, so this does not reload the integration.
        updated = {**cycles, serial: {"day": day, "reset": reset.timestamp()}}
        hass.config_entries.async_update_entry(entry, data={**entry.data, cycles_key: updated})
    return True


def _counter_issue(total: float | None, component: float | None, conflict: str) -> str | None:
    """Use the same checks for calculated values and their explanations."""
    if not all(type(x) in (float, int) and 0 <= x <= float_info.max for x in (total, component)):
        return "missing_or_invalid_counter"
    return conflict if component > total else None


def energy_difference(total: float | None, component: float | None) -> float | None:
    """Inconsistent source counters cannot establish a physical energy flow."""
    if _counter_issue(total, component, "component_exceeds_total"):
        return None
    return round(total - component, 9)


def daily_energy_issues(entry: ConfigEntry, serial: str, values: dict, *, online: bool) -> dict[str, str | None]:
    """Explain the parsed readings without treating a genuine zero as missing."""
    offline = None if online else "cloud_unavailable"
    date_issue = offline or values.get(DAILY_READ_ISSUE)
    if not date_issue and reset_time(entry, serial, values.get(N.DailyEnergyDate)) is None:
        date_issue = "missing_or_invalid_source_date"
    load_issue = "unsupported_model" if values.get("Model") in LIMITED_INVERTER_SENSOR_LIST else date_issue
    return {
        "solar_to_battery": date_issue or _counter_issue(
            values.get(N.DailyBatteryCharge), values.get(N.DailyGridCharge), "grid_charge_exceeds_battery_charge",
        ),
        "solar_to_load": offline or load_issue or _counter_issue(
            values.get(N.DailyPvGeneration), values.get(N.DailyFeedIn), "feed_in_exceeds_generation",
        ),
        # Income comes from the summary endpoint, independent of the daily counters.
        "today_income": offline or values.get(SUMMARY_READ_ISSUE) or (
            "missing_or_invalid_income" if values.get(N.TodayIncome) is None else None
        ),
    }
