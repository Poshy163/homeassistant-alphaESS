"""Coordinator for AlphaEss integration."""
import asyncio
import logging
import math
import re
import time as time_mod
from copy import deepcopy
from datetime import UTC, datetime, timedelta, tzinfo
from functools import wraps
from sys import float_info
from typing import Any, NamedTuple

import aiohttp
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import update_coordinator as ha_coordinator
from homeassistant.helpers.redact import REDACTED, async_redact_data
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from alphaess.alphaess import AlphaESSApiError

from .client import SECRET_FIELDS, AlphaESSClient, AlphaESSRateLimited, systems_by_serial
from .const import (
    AUTH_FAILURE_CODES,
    CONF_CONTROL_PROFILE,
    CONF_INVERTER_MODEL,
    CONF_SERIAL_NUMBER,
    CONTROL_PROFILES,
    DATA_RETRY_DEADLINES,
    DEFAULT_FAST_SCAN_INTERVAL_SECONDS,
    DOMAIN,
    FAST_API_CALL_INTERVAL_SECONDS,
    LOWER_INVERTER_API_CALL_LIST,
    MAX_LOGGED_RESPONSE_CHARS,
    MIN_API_CALL_INTERVAL_SECONDS,
    MIN_POLL_READ_GAP_SECONDS,
    PROFILE_AUTOMATIC,
    PROFILE_LEGACY_SCHEDULE_ON_NULL,
    PROFILE_SELF_CONSUMPTION_PLUS,
    PROFILE_SELF_CONSUMPTION_RESERVE,
    RATE_LIMIT_CODE,
    SCAN_INTERVAL,
    STARTUP_READ_GAP_SECONDS,
    STARTUP_READ_INTERVAL_SECONDS,
    SUBENTRY_TYPE_INVERTER,
)
from .currency import currency_candidates, normalize_currency_unit
from .device import inverter_serials
from .energy import (
    DAILY_READ_ISSUE,
    INCOME_CURRENCIES,
    INCOME_CYCLES,
    LAST_DAILY_UPDATE,
    LAST_SUMMARY_UPDATE,
    SUMMARY_DAY,
    SUMMARY_READ_ISSUE,
    async_accept_energy_day,
    async_save_income,
    async_setup_income,
    energy_difference,
    inverter_zone,
    query_date,
    reset_time,
)
from .enums import EV_CONNECTOR_POWER_KEYS, AlphaESSNames

# Core 2026.12 distinguishes transport loss from invalid response data.
_Unreachable = getattr(ha_coordinator, "UpdateFailedUnreachable", UpdateFailed)

_LOGGER = logging.getLogger(__name__)
# A successful response may contain JSON null. Keep it distinct from a
# rejected or interrupted read for diagnostics that explain missing values.
_READ_FAILED = object()
_TIMED_SCHEDULE_PROFILES = (PROFILE_AUTOMATIC, PROFILE_LEGACY_SCHEDULE_ON_NULL)
_SELF_CONSUMPTION_PLUS_READ_ONLY = (
    "The Self-Consumption Plus profile is read-only in Home Assistant "
    "and disables timed schedule and backup reserve changes."
)

# --- Periodic (setTimeChargeBySn) schedule -----------------------------------
# executeCycleType 0 = daily, 1 = weekly. Existing values are preserved. The
# two-slot HA surface has no weekday selector. A new weekly period can therefore
# only inherit the explicit weekdays of an existing period on the same side.
PERIODIC_DAILY = 0

# chargeLimit is documented as [10, 100]; anything outside returns 6001.
PERIODIC_MIN_CHARGE_LIMIT = 10
PERIODIC_MAX_CHARGE_LIMIT = 100

# Values for the "Periodic Schedule Read" diagnostic sensor. This reports
# whether getTimeChargeBySn can be read on this account. A partial write cannot
# safely preserve this full-replacement resource unless the read succeeds.
PERIODIC_READ_OK = "readable"
PERIODIC_READ_UNAVAILABLE = "unreadable"
PERIODIC_READ_UNKNOWN = "unknown"
PERIODIC_READ_EMPTY = "no_schedule_data"
PERIODIC_WRITE_GUARDS = "_periodic_write_guards"
_BOTH_TIMERS_OFF = {"gridChargeCycle": 0, "ctrDisCycle": 0}

_PERIODIC_FIELDS = (
    "executeCycleType", "gridChargeCycle", "ctrDisCycle",
    "chargeTimeList", "dischargeTimeList",
)
_EMPTY_PERIODIC_MESSAGE = (
    "AlphaESS returned no periodic schedule data. The active working mode "
    "and its schedule settings cannot be determined from this response"
)

# "No operation permissions" — this system is not entitled to the periodic
# endpoints. Documented as permanent, so it is worth caching rather than
# retrying. See docs/RETURN_CODES.md in alphaess-openAPI.
PERIODIC_NOT_ENTITLED = 6017

# "Set failed". Overlap is one possible cause documented by the upstream
# project, but the return code itself is generic.
PERIODIC_OVERLAP = 6008


# Scope under which responses from calls that name no system (getESSList)
# are retained for the export_raw_snapshot service.
RAW_ACCOUNT_SCOPE = "account"
# Bind/unbind calls carry a check code or a verification code in their
# arguments; those arguments are never retained.
RAW_UNRECORDED_ARGS = frozenset({"getVerificationCode", "bindSn", "unBindSn"})


class _PollRead(NamedTuple):
    """Timing of the last successful, serialised polling request."""

    endpoint: str
    started: float
    setup_discovery: bool = False


class ScheduleWriteError(HomeAssistantError):
    """Raised when a full-replacement schedule cannot be applied safely."""


class _EmptyPeriodicSchedule(ScheduleWriteError):
    """The cloud explicitly returned null for all five periodic fields."""


def _is_empty_periodic_schedule(payload: Any) -> bool:
    """Recognize explicit nulls without counting missing fields."""
    return isinstance(payload, dict) and all(
        key in payload and payload[key] is None for key in _PERIODIC_FIELDS
    )


class ScheduleConflictError(ScheduleWriteError):
    """Raised when a remote schedule changed while a local draft was open."""


class SchedulePartialWriteError(ScheduleWriteError):
    """Raised when one backup store accepted a change and another did not.

    Only possible in legacy backup mode, where charge and discharge are two
    separate stores. The periodic (primary) mode is a single store and cannot
    partially fail.
    """


class ScheduleWriteUnknownError(ScheduleWriteError):
    """Raised when a write response was lost and remote state is unknown."""


class SchedulePartialWriteUnknownError(
    SchedulePartialWriteError, ScheduleWriteUnknownError
):
    """Raised when one store is known-good and another write is indeterminate."""



def describe_api_error(err: AlphaESSApiError) -> str:
    """Render a return code with the meaning the library has on file.

    The English text comes from RETURN_CODES / UNDOCUMENTED_RETURN_CODES in
    alphaess-openAPI, via the exception, so the wording stays in one place. A
    code the library doesn't recognise still shows its number.
    """
    described = str(err.code)
    if err.description:
        described += f" ({err.description})"
    if err.expMsg:
        described += f" - {err.expMsg}"
    return described




def _format_periods(periods: list[dict[str, Any]]) -> str:
    """Render a period list for a log line."""
    if not periods:
        return "none"
    return ", ".join(f"{p['beginTime']}-{p['endTime']}" for p in periods)


def _format_window(begin: Any, end: Any) -> str:
    """Render one two-slot window for the period sensors.

    AlphaESS has no "empty" value: an unused slot is stored with start equal
    to end (usually 00:00-00:00), which reads better as "Not set" than as a
    zero-length midnight window.
    """
    if not begin or not end or begin == end:
        return "Not set"
    return f"{begin} - {end}"


# getOneDayPowerBySn is a history feed with roughly one point every five minutes.
_STORION_SAMPLE_INTERVAL = timedelta(minutes=5)


def _latest_soc(samples: object, zone: tzinfo) -> tuple[float | None, datetime | None]:
    """Choose the newest valid Storion-S5 sample, preserving a genuine 0%.

    AlphaESS normally returns newest first. Prefer a dated sample when
    available, even when an API response is out of order.
    """
    latest = None
    result = None
    if not isinstance(samples, list):
        return None, None
    now = dt_util.now(UTC)
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        soc = sample.get("cbat")
        if type(soc) not in (int, float) or not 0 <= soc <= 100:
            continue
        stamp = sample.get("uploadTime")
        if stamp is None:
            # Older firmware can omit uploadTime. Only use an undated sample
            # when there is no valid dated point in the response.
            if result is None:
                result = soc
            continue
        try:
            timestamp = datetime.fromisoformat(stamp)
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=zone)
            timestamp = timestamp.astimezone(UTC)
        except (TypeError, ValueError, OverflowError):
            continue
        if timestamp <= now and (latest is None or timestamp > latest):
            result, latest = soc, timestamp
    return result, latest


class DataProcessor:
    """Helper class for data processing utilities."""

    @staticmethod
    def safe_get(dictionary: dict | None, key: str) -> Any:
        """Treat blank metadata as missing while preserving zero and False."""
        value = dictionary.get(key) if isinstance(dictionary, dict) else None
        return None if isinstance(value, str) and not value.strip() else value

    @staticmethod
    def measurement(
        payload: dict | None, key: str, *, minimum: float = -float_info.max, maximum: float = float_info.max,
    ) -> float | None:
        """Accept only finite JSON numbers in the field's physical range."""
        value = payload.get(key) if isinstance(payload, dict) else None
        if type(value) not in (int, float) or not minimum <= value <= maximum:
            return None
        return value

    @staticmethod
    def has_measurement(readings: dict | None) -> bool:
        """Check parsed measurements without counting dates, currency or raw metadata."""
        return any(
            isinstance(key, AlphaESSNames) and type(value) in (int, float)
            for key, value in (readings or {}).items()
        )


class TimeHelper:
    """Helper class for time-related operations."""

    @staticmethod
    def calculate_time_window(time_period_minutes: int, zone: tzinfo) -> tuple[datetime, datetime]:
        """Round once at the site, keeping the weekday even if the API call waits."""
        now = dt_util.now(zone)
        # Advance in real minutes so the next quarter never lands in a DST gap.
        instant = now.astimezone(UTC).replace(second=0, microsecond=0)
        instant += timedelta(minutes=15 - now.minute % 15)
        start = instant.astimezone(zone)
        end = (instant + timedelta(minutes=time_period_minutes)).astimezone(zone)
        # AlphaESS accepts only HH:mm. A repeated hour or offset change cannot
        # identify the requested interval unambiguously in that representation.
        if start.utcoffset() != end.utcoffset() or any(
            point.replace(fold=0).utcoffset() != point.replace(fold=1).utcoffset()
            for point in (start, end)
        ):
            raise ScheduleWriteError("This interval crosses a clock change or repeated hour. Try again after the change.")
        return start, end


class InverterDataParser:
    """Parse inverter data into structured format."""

    def __init__(self, data_processor: DataProcessor):
        self.dp = data_processor

    def parse_basic_info(self, invertor: dict) -> dict[str, Any]:
        """Parse basic inverter information."""
        return {
            "Model": self.dp.safe_get(invertor, "minv"),
            AlphaESSNames.mbat: self.dp.safe_get(invertor, "mbat"),
            AlphaESSNames.poinv: self.dp.measurement(invertor, "poinv", minimum=0),
            AlphaESSNames.popv: self.dp.measurement(invertor, "popv", minimum=0),
            AlphaESSNames.EmsStatus: self.dp.safe_get(invertor, "emsStatus"),
            AlphaESSNames.usCapacity: self.dp.measurement(invertor, "usCapacity", minimum=0, maximum=100),
            AlphaESSNames.surplusCobat: self.dp.measurement(invertor, "surplusCobat", minimum=0),
            AlphaESSNames.cobat: self.dp.measurement(invertor, "cobat", minimum=0),
        }

    def parse_local_ip_data(self, local_ip_data: dict) -> dict[str, Any]:
        """Parse local IP system data."""
        if not isinstance(local_ip_data, dict):
            return {}
        # The two local logger requests can fail independently.
        status = local_ip_data.get("status")
        device_info = local_ip_data.get("device_info")
        status = status if isinstance(status, dict) else {}
        device_info = device_info if isinstance(device_info, dict) else {}

        data = {
            AlphaESSNames.deviceStatus: self.dp.safe_get(status, "devstatus"),
            AlphaESSNames.cloudConnectionStatus: self.dp.safe_get(status, "serverstatus"),
            AlphaESSNames.wifiStatus: self.dp.safe_get(status, "wifistatus"),
            AlphaESSNames.connectedSSID: self.dp.safe_get(status, "connssid"),
            AlphaESSNames.wifiDHCP: self.dp.safe_get(status, "wifidhcp"),
            AlphaESSNames.wifiIP: self.dp.safe_get(status, "wifiip"),
            AlphaESSNames.wifiMask: self.dp.safe_get(status, "wifimask"),
            AlphaESSNames.wifiGateway: self.dp.safe_get(status, "wifigateway"),
            AlphaESSNames.deviceSerialNumber: self.dp.safe_get(device_info, "sn"),
            AlphaESSNames.hardwareVersion: self.dp.safe_get(device_info, "hw"),
            AlphaESSNames.softwareVersion: self.dp.safe_get(device_info, "sw"),
            # The logger's Local Info page uses these devinfo fields for module
            # presence. Connection state comes from the corresponding status field.
            AlphaESSNames.ethernetModule: self.dp.safe_get(status, "ethstatus")
            if device_info.get("ethmoudle") in (None, 0, "0") else None,
            AlphaESSNames.fourGModule: self.dp.safe_get(status, "g4status")
            if device_info.get("g4moudle") in (None, 0, "0") else None,
        }
        if not any(value is not None for value in data.values()):
            return {}
        data[AlphaESSNames.localIP] = local_ip_data.get("ip")
        return data

    @staticmethod
    def parse_ev_status(payload: Any, ev_serial: str | None) -> int | None:
        """Read the requested charger's status from a list or a legacy object."""
        if isinstance(payload, list):
            # The documented single-charger response can omit the serial.
            # With multiple entries, only an explicit match identifies it.
            if len(payload) > 1:
                payload = [
                    row for row in payload
                    if isinstance(row, dict) and ev_serial and row.get("evchargerSn") == ev_serial
                ]
            if len(payload) != 1:
                return None
            payload = payload[0]

        if not isinstance(payload, dict):
            return None
        reported_serial = payload.get("evchargerSn")
        if reported_serial is not None and reported_serial != ev_serial:
            return None
        status = payload.get("evchargerStatus")
        if isinstance(status, bool) or not isinstance(status, (int, str)):
            return None
        try:
            return int(status)
        except ValueError:
            return None

    @staticmethod
    def ev_current(payload: Any) -> float | None:
        """Accept numeric household limits, including numeric strings."""
        value = payload.get("currentsetting") if isinstance(payload, dict) else None
        if type(value) not in (int, float, str):
            return None
        try:
            amps = float(value)
        except (ValueError, OverflowError):
            return None
        return amps if math.isfinite(amps) and amps >= 0 else None

    def parse_ev_data(
        self, ev_data: list[dict[str, Any]] | dict[str, Any] | None, invertor: dict
    ) -> dict[str, Any]:
        """Parse EV charger data."""
        if not ev_data:
            return {}

        ev_count = len(ev_data) if isinstance(ev_data, list) else 1
        ev_data = ev_data[0] if isinstance(ev_data, list) else ev_data
        ev_serial = self.dp.safe_get(ev_data, "evchargerSn")
        model = self.dp.safe_get(ev_data, "evchargerModel")
        status = self.parse_ev_status(invertor.get("EVStatus"), ev_serial)
        ev_current = invertor.get("EVCurrent", {})

        return {
            AlphaESSNames.evchargersn: ev_serial,
            AlphaESSNames.evchargermodel: model if isinstance(model, str) else None,
            AlphaESSNames.evchargercount: ev_count,
            AlphaESSNames.evchargerstatus: status,
            AlphaESSNames.evchargerstatusraw: status,
            AlphaESSNames.evcurrentsetting: self.ev_current(ev_current),
        }

    def parse_summary_data(self, sum_data: dict, fallback_currency: str | None = None) -> dict[str, Any]:
        """Parse summary statistics."""
        currency = self.dp.safe_get(sum_data, "moneyType")

        data = {
            AlphaESSNames.TotalLoad: self.dp.measurement(sum_data, "eload", minimum=0),
            AlphaESSNames.Income: self.dp.measurement(sum_data, "totalIncome"),
            AlphaESSNames.Total_Generation: self.dp.measurement(sum_data, "epvtotal", minimum=0),
            AlphaESSNames.treePlanted: self.dp.measurement(sum_data, "treeNum", minimum=0),
            AlphaESSNames.carbonReduction: self.dp.measurement(sum_data, "carbonNum", minimum=0),
            AlphaESSNames.TodayGeneration: self.dp.measurement(sum_data, "epvtoday", minimum=0),
            AlphaESSNames.TodayIncome: self.dp.measurement(sum_data, "todayIncome"),
        }

        # Handle self consumption and sufficiency correctly
        self_consumption = self.dp.measurement(sum_data, "eselfConsumption", minimum=0, maximum=1)
        self_sufficiency = self.dp.measurement(sum_data, "eselfSufficiency", minimum=0, maximum=1)

        data[AlphaESSNames.SelfConsumption] = self_consumption * 100 if self_consumption is not None else None
        data[AlphaESSNames.SelfSufficiency] = self_sufficiency * 100 if self_sufficiency is not None else None

        # Income units are fixed at discovery. An all-null placeholder must
        # not select HA's currency before the site's first real summary.
        resolved = None
        if self.dp.has_measurement(data) or currency_candidates(currency):
            resolved = normalize_currency_unit(currency, fallback_currency) or "Unknown"
        data[AlphaESSNames.CurrencyCode] = resolved
        data["Currency"] = resolved
        return data

    def parse_energy_data(self, energy_data: dict) -> dict[str, Any]:
        """Parse daily energy flow data."""
        pv = self.dp.measurement(energy_data, "epv", minimum=0)
        feedin = self.dp.measurement(energy_data, "eOutput", minimum=0)
        gridcharge = self.dp.measurement(energy_data, "eGridCharge", minimum=0)
        charge = self.dp.measurement(energy_data, "eCharge", minimum=0)
        grid_consumption = self.dp.measurement(energy_data, "eInput", minimum=0)
        discharge = self.dp.measurement(energy_data, "eDischarge", minimum=0)
        ev_energy = self.dp.measurement(energy_data, "eChargingPile", minimum=0)
        energy_date = self.dp.safe_get(energy_data, "theDate")

        return {
            AlphaESSNames.SolarProduction: pv,
            AlphaESSNames.SolarToLoad: energy_difference(pv, feedin),
            AlphaESSNames.SolarToGrid: feedin,
            AlphaESSNames.SolarToBattery: energy_difference(charge, gridcharge),
            AlphaESSNames.GridToLoad: grid_consumption,
            AlphaESSNames.GridToBattery: gridcharge,
            AlphaESSNames.Charge: charge,
            AlphaESSNames.Discharge: discharge,
            AlphaESSNames.EVCharger: ev_energy,
            AlphaESSNames.DailyPvGeneration: pv,
            AlphaESSNames.DailyGridConsumption: grid_consumption,
            AlphaESSNames.DailyFeedIn: feedin,
            AlphaESSNames.DailyGridCharge: gridcharge,
            AlphaESSNames.DailyBatteryCharge: charge,
            AlphaESSNames.DailyBatteryDischarge: discharge,
            AlphaESSNames.DailyEvChargingEnergy: ev_energy,
            AlphaESSNames.DailyEnergyDate: energy_date if isinstance(energy_date, str) else None,
        }

    def parse_power_data(self, power_data: dict) -> dict[str, Any]:
        """Parse instantaneous power data."""
        soc = self.dp.measurement(power_data, "soc", minimum=0, maximum=100)
        grid_details = power_data.get("pgridDetail", {})
        pv_details = power_data.get("ppvDetail", {})
        ev_details = power_data.get("pevDetail", {})

        data = {
            AlphaESSNames.BatterySOC: soc,
            AlphaESSNames.BatteryIO: self.dp.measurement(power_data, "pbat"),
            AlphaESSNames.Load: self.dp.measurement(power_data, "pload"),
            AlphaESSNames.Generation: self.dp.measurement(power_data, "ppv"),
            AlphaESSNames.GridIOTotal: self.dp.measurement(power_data, "pgrid"),
            AlphaESSNames.pev: self.dp.measurement(power_data, "pev"),
            AlphaESSNames.PrealL1: self.dp.measurement(power_data, "prealL1"),
            AlphaESSNames.PrealL2: self.dp.measurement(power_data, "prealL2"),
            AlphaESSNames.PrealL3: self.dp.measurement(power_data, "prealL3"),
        }

        # PV string data
        for i in range(1, 5):
            data[getattr(AlphaESSNames, f"PPV{i}")] = self.dp.measurement(pv_details, f"ppv{i}")

        data[AlphaESSNames.pmeterDc] = self.dp.measurement(pv_details, "pmeterDc")

        # Grid phase data
        for i in range(1, 4):
            data[getattr(AlphaESSNames, f"GridIOL{i}")] = self.dp.measurement(grid_details, f"pmeterL{i}")

        # EV power data
        for i, key in enumerate(EV_CONNECTOR_POWER_KEYS, 1):
            ev_power = self.dp.measurement(ev_details, f"ev{i}Power")
            if ev_power is not None:
                data[key] = ev_power

        return data


class AlphaESSDataUpdateCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Class to manage fetching data from the API."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: AlphaESSClient,
        ip_address_map: dict[str, str | None] | None = None,
        inverter_models: list[str] | None = None,
        entry: ConfigEntry | None = None,
        scan_interval: timedelta | None = None,
        alt_polling_mode: bool = False,
        fast_scan_interval: timedelta | None = None,
        assume_schedule_flags_enabled: bool = False,
    ) -> None:
        """Initialize coordinator."""
        self.alt_polling_mode = alt_polling_mode
        self._full_poll_interval = scan_interval or SCAN_INTERVAL
        effective_interval = self._full_poll_interval
        if alt_polling_mode:
            effective_interval = fast_scan_interval or timedelta(seconds=DEFAULT_FAST_SCAN_INTERVAL_SECONDS)

        super().__init__(
            hass,
            _LOGGER,
            # Pass the entry explicitly: relying on the ContextVar is
            # deprecated and breaks in HA 2026.8.
            config_entry=entry,
            name=DOMAIN,
            update_interval=effective_interval,
        )
        self.api = client
        self.data: dict[str, dict[str, Any]] = {}
        # A completed coordinator cycle is published atomically, but normal
        # polling assembles the next cycle in ``self.data`` one inverter at a
        # time. Diagnostics must use the last complete cycle rather than
        # observing that in-progress mutation.
        self._diagnostics_data_snapshot: dict[str, dict[str, Any]] | None = None
        self._diagnostics_api_snapshot: dict[str, Any] | None = None
        self._diagnostics_schedule_snapshot: dict[str, dict[str, Any]] | None = None
        self._prefetched_ess_list: list[dict[str, Any]] | None = None
        self.startup_pending = False
        self._startup_units: list[dict[str, Any]] | None = None
        # Work queue referencing the original discovered units. A system stays
        # in this queue until its energy and summary reads have been attempted.
        self._startup_readings: list[dict[str, Any]] = []
        self._startup_task: asyncio.Task | None = None
        self._discovery_error: Exception | None = None
        self._last_power_update: dict[str, datetime] = {}
        self._last_daily_update: dict[str, datetime] = {}
        self._last_summary_update: dict[str, datetime] = {}
        # Keep the previous income across gaps in the ESS list. Reappearing
        # under the same serial does not start a new Recorder cycle.
        self._last_income_sample = async_setup_income(hass, entry)
        # Monetary sensors keep their registered unit until entry reload,
        # even when a site temporarily disappears from discovery.
        self._income_currency: dict[str, str] = {}
        self._currency_conflicts: set[str] = set()
        self._power_sample_time: dict[str, datetime | None] = {}
        self._power_sweep_offset = 0
        self._last_full_by_serial: dict[str, str] = {}
        self._transport_failure: Exception | None = None
        self._power_fresh: dict[str, bool] = {}
        self._cloud_by_serial: dict[str, bool] = {}
        self.entry = entry

        self._last_full_poll: float | None = None  # monotonic timestamp of last full poll

        # Stagger fast polls: round-robin index across inverters
        self._fast_poll_index: int = 0

        # Per-inverter consecutive error count for backoff
        self._inverter_error_count: dict[str, int] = {}
        self._retry_poll_tick: dict[str, int] = {}
        self._ERROR_BACKOFF_THRESHOLD = 3  # skip inverter after this many consecutive failures
        self._ERROR_BACKOFF_CYCLES = 5     # retry every N cycles when backed off

        # Poll diagnostics (exposed as sensor data per-serial)
        self._last_poll_type: str = "none"
        self._last_full_poll_utc: str | None = None
        self._poll_tick_count: int = 0

        # Per-inverter IP address mapping
        self.ip_address_map = ip_address_map or {}

        # Track whether cloud API is reachable
        self.cloud_available = True
        self._auth_failed = False

        # Initialize helpers
        self.data_processor = DataProcessor()
        self.parser = InverterDataParser(self.data_processor)

        # Store inverter info as instance state (no more globals)
        self.model_list = inverter_models or []
        self.inverter_count = len(self.model_list)

        # Fallback spacing applies to every model on this account.
        self.throttle_multiplier = float(MIN_API_CALL_INTERVAL_SECONDS)
        self.has_throttle = True
        # All OpenAPI reads and writes share one gate. Poll sleeps alone cannot
        # protect a button/service call that arrives during a coordinator poll.
        self._api_request_lock = asyncio.Lock()
        self._last_api_request_completed: float | None = None
        self._api_retry_at = 0.0
        self._fast_api_lane = True
        # Only a successful poll read can shorten the next wait. Keep the
        # timing of that request and anonymous totals for HA diagnostics.
        self._last_poll_read: _PollRead | None = None
        self._startup_power_timing: dict[str, float] | None = None
        self._read_wait_saved = 0.0
        self._shortened_waits = 0
        self._min_read_gap: float | None = None
        self._min_read_interval: float | None = None

        # Per-serial throttle tracking for charge/discharge buttons (monotonic timestamps)
        self.last_discharge_update: dict[str, float] = {}
        self.last_charge_update: dict[str, float] = {}

        # Per-serial user settings from number entities (batUseCap/batHighCap),
        # keyed by serial then setting key. Replaces the old hass.data[DOMAIN][serial] store.
        self.number_settings: dict[str, dict[str, float]] = {}

        # The periodic schedule API is the primary schedule store; keep its
        # last-known-good snapshot per serial. Legacy and periodic snapshots
        # remain separate even when a system changes stores (issue #269).
        self._periodic_schedules: dict[str, dict[str, Any]] = {}
        self._legacy_schedules: dict[str, dict[str, dict[str, Any]]] = {}
        self._legacy_refresh_required: set[str] = set()
        # A service retry must not silently switch from periodic to legacy.
        # Require a poll to publish both legacy sides before permitting it.
        self._legacy_review_required: set[str] = set()
        # A fresh read can change slot identities before the poll or command
        # has notified HA. A new draft must not use those unseen targets.
        self._unpublished_schedules: set[str] = set()

        # Periodic schedule (getTimeChargeBySn) readability per serial.
        # Missing = inconclusive, None = an explicit five-null response,
        # True = a usable schedule, False = read permission denied (6017).
        self._periodic_readable: dict[str, bool | None] = {}
        self._periodic_read_warnings: dict[str, str] = {}

        # gridChargeCycle/ctrDisCycle are write-only. getTimeChargeBySn answers
        # 0 for both whatever the inverter is doing, while setTimeChargeBySn
        # accepts the explicit pair. The read cannot be echoed back, and the
        # only record of what Home Assistant asked for is the one kept here,
        # fed by the two switches and confirmed by each successful write.
        self._periodic_enable_intent: dict[str, dict[str, int]] = {}
        self._periodic_enable_sent: dict[str, dict[str, int]] = {}
        # A lost schedule or POST reply must not turn a possible "on" into
        # permission to change the reserve. A veto cannot supply a flag.
        self._reserve_veto: set[str] = set()
        # Entity restore data can be older than a service call, or absent
        # when both switches are disabled. Keep only the flags known after
        # our last POST, solely to veto unsafe restores and reserve changes.
        self._periodic_write_guards: dict[str, dict[str, int]] = (
            dict(entry.data.get(PERIODIC_WRITE_GUARDS, {})) if entry is not None else {}
        )
        # Every periodic write needs that pair. With this option on, a flag
        # Home Assistant has no record of is sent as 1 rather than refusing
        # the write: the escape hatch for systems that read the pair back as
        # 0/0 (#267) and have never had the switches set. It never overrides
        # a value the user gave, and the pair is recorded once a write lands.
        self.assume_schedule_flags_enabled = assume_schedule_flags_enabled
        self._assumed_flags_logged: set[str] = set()

        # The last answer from every endpoint, per system, for the
        # export_raw_snapshot service: what the API actually returned, as
        # opposed to the entity view parsed from it. Keyed by serial (or the
        # account scope for calls that name none) and then endpoint name.
        self._raw_responses: dict[str, dict[str, dict[str, Any]]] = {}

        # Last logged schedule capability state per serial, so changes are
        # reported once with their reason rather than on every poll.
        self._schedule_state_logged: dict[str, tuple] = {}

        # Entity changes are drafts. A user can edit start/end/limits/switches
        # without emitting a series of unsafe intermediate full replacements,
        # then commit once with the Apply Schedule button.
        self._schedule_drafts: dict[str, dict[str, dict[str, Any]]] = {}
        self._schedule_draft_dirty: dict[str, dict[str, set[str]]] = {}
        self._schedule_draft_base_periodic: dict[str, dict[str, Any]] = {}
        self._schedule_draft_base_legacy: dict[str, dict[str, dict[str, Any]]] = {}
        self._schedule_draft_conflicts: dict[str, str] = {}
        self._schedule_draft_revisions: dict[str, int] = {}
        self._schedule_write_revisions: dict[str, int] = {}
        self._schedule_apply_in_progress: set[str] = set()

        # Serialise every schedule read/modify/write transaction across time,
        # number, switch, button and service platforms.
        self._schedule_locks: dict[str, asyncio.Lock] = {}
        self._backup_reserves: dict[str, float] = {}

        # Serials whose periodic *write* came back 6017. Unlike the read, this
        # is the endpoint we actually care about answering for itself, so once
        # it refuses there is no point asking again.
        self._periodic_write_denied: set[str] = set()

        # The first charger retains the inverter-scoped identity across restarts.
        # Additional chargers have serial-specific identities on child devices.
        self._multi_ev_warned: set[str] = set()
        # Charger child-device info by inverter serial, set by setup's migration.
        self.charger_device_info: dict[str | tuple[str, str], Any] = {}
        # None reserves legacy IDs when the registry cannot identify their charger.
        self.primary_chargers: dict[str, str | None] = {}
        # Device matching is case-insensitive, but API targets and entity IDs are not.
        self.charger_spellings: dict[str, dict[str, str | None]] = {}
        self._ev_reserved_serials = inverter_serials(entry, ())
        self._ev_claims: dict[str, set[str]] = {}
        self.extra_chargers: dict[str, dict[str, dict]] = {}
        self._pending_ev_targets: dict[str, set[str]] = {}
        self._ev_current_reads: set[str] = set()
        self._ev_status_reads: dict[str, set[str]] = {}
        self.discovery_callbacks = []

        # Build subentry lookup for device info
        self._inverter_subentry_map: dict[str, str] = {}
        if entry:
            for subentry_id, subentry in entry.subentries.items():
                if subentry.subentry_type == SUBENTRY_TYPE_INVERTER:
                    self._inverter_subentry_map[subentry.data.get(CONF_SERIAL_NUMBER, "")] = subentry_id

    def _call_interval(self) -> float:
        """Return the normal post-response gap, or the slower fallback."""
        if self._fast_api_lane:
            return min(
                float(FAST_API_CALL_INTERVAL_SECONDS), self.throttle_multiplier
            )
        return self.throttle_multiplier

    @staticmethod
    def _describe_call(endpoint: str, args, kwargs) -> str:
        """Omit code-bearing arguments even with debug logging enabled."""
        if endpoint in RAW_UNRECORDED_ARGS:
            return f"{endpoint}({REDACTED})"
        shown = [repr(arg) for arg in args]
        shown += [f"{key}={value!r}" for key, value in kwargs.items()]
        return f"{endpoint}({', '.join(shown)})"

    @staticmethod
    def _describe_response(value: Any) -> str:
        """Render a response, capping the ones that run to thousands of lines."""
        text = repr(async_redact_data(value, SECRET_FIELDS))
        if len(text) <= MAX_LOGGED_RESPONSE_CHARS:
            return text
        return f"{text[:MAX_LOGGED_RESPONSE_CHARS]}... [{len(text)} chars]"

    async def _wait_for_request(self, poll_endpoint: str | None, *, startup_power: bool) -> float:
        """Serialise requests and count network time only between distinct reads."""
        completed = self._last_api_request_completed
        if completed is None:
            return 0.0
        interval = self._call_interval()
        deadline = completed + interval
        previous = self._last_poll_read
        if poll_endpoint is not None and previous is not None and poll_endpoint != previous.endpoint:
            # Only the successful discovery -> first live power pair changes.
            # Keep both limits and continue to respect any server cooldown.
            spacing = min(interval, STARTUP_READ_INTERVAL_SECONDS) if startup_power else interval
            gap = STARTUP_READ_GAP_SECONDS if startup_power else MIN_POLL_READ_GAP_SECONDS
            deadline = max(previous.started + spacing, completed + min(interval, gap))
        now = time_mod.monotonic()
        if self._api_retry_at - now > interval:
            # Honour a long Retry-After without parking a queued control or
            # holding the lock for the duration of the server's cooldown.
            raise aiohttp.ClientError("AlphaESS HTTP 429 cooldown is still active")
        remaining = max(deadline, self._api_retry_at) - now
        if remaining > 0:
            await asyncio.sleep(remaining)
            return remaining
        return 0.0

    def _measure_poll_gap(self, started: float, *, startup_power: bool) -> None:
        """Count actual time saved after any scheduling or lock contention."""
        previous = self._last_poll_read
        completed = self._last_api_request_completed
        if previous is None or completed is None:
            return
        gap = started - completed
        spacing = started - previous.started
        if startup_power:
            # Report the actual separation and how much of the ordinary
            # read delay remained when the first power request began.
            interval = self._call_interval()
            self._startup_power_timing = {
                "discovery_seconds": completed - previous.started,
                "gap_seconds": gap,
                "start_interval_seconds": spacing,
                "wait_saved_seconds": max(0.0, interval - spacing, min(interval, MIN_POLL_READ_GAP_SECONDS) - gap),
            }
        if self._min_read_gap is None or gap < self._min_read_gap:
            self._min_read_gap = gap
        if self._min_read_interval is None or spacing < self._min_read_interval:
            self._min_read_interval = spacing
        if gap < self._call_interval():
            self._shortened_waits += 1
            self._read_wait_saved += self._call_interval() - gap

    async def _call_cloud_api(
        self, method, *args, expected_profile: str | None = None, poll_read: bool = False, **kwargs,
    ) -> Any:
        """Call one OpenAPI endpoint after the currently required interval.

        With debug logging on, binding codes and responses are withheld.
        Establishing what this API actually returns has needed hand-signed
        requests more than once (#267); it should come out of a log instead.
        The last answer from every endpoint is also retained per system, so
        the export_raw_snapshot service can hand over the same evidence
        without a log.
        """
        def check_write_target() -> None:
            # The lock and a 6053 retry can outlast device removal, reload or reauth.
            if expected_profile is None and endpoint not in {"remoteControlEvCharger", "setEvChargerCurrentsBySn"}:
                return
            serial = kwargs["sysSn"]
            self._require_cloud_control(serial)
            if expected_profile is None:
                present = (
                    self.has_ev_charger(serial, kwargs["evchargerSn"])
                    if endpoint == "remoteControlEvCharger" else self.has_ev_chargers(serial)
                )
                if not present:
                    raise ScheduleConflictError("The selected AlphaESS EV charger cannot be uniquely linked to this inverter")
            elif self.control_profile(serial) != expected_profile:
                raise ScheduleConflictError("Battery controls changed while waiting to write to AlphaESS")
            elif expected_profile == PROFILE_SELF_CONSUMPTION_RESERVE and self.reserve_veto_active(serial):
                raise ScheduleConflictError("An enabled schedule prevents changing the backup reserve")

        async def invoke() -> Any:
            try:
                return await method(*args, **kwargs)
            except AlphaESSApiError as err:
                if err.code in AUTH_FAILURE_CODES:
                    self._auth_failed = True
                raise
            except (aiohttp.ClientResponseError, AlphaESSRateLimited) as err:
                if isinstance(err, aiohttp.ClientResponseError):
                    if err.status == 401:
                        self._auth_failed = True
                    if err.status != 429:
                        raise
                    limited = AlphaESSRateLimited(err)
                else:
                    limited = err
                # A 429 can also occur on the one 6053 retry. Do not replay it.
                self._fast_api_lane = False
                self._api_retry_at = time_mod.monotonic() + max(self.throttle_multiplier, limited.retry_after)
                if self.entry is not None:
                    self.hass.data.setdefault(DATA_RETRY_DEADLINES, {})[self.entry.entry_id] = self._api_retry_at
                _LOGGER.info("AlphaESS HTTP 429, switching to %ss spacing", self.throttle_multiplier)
                raise limited from None

        tracing = _LOGGER.isEnabledFor(logging.DEBUG)
        endpoint = self._endpoint_name(method)
        private = endpoint in RAW_UNRECORDED_ARGS
        call = self._describe_call(endpoint, args, kwargs) if tracing else ""
        async with self._api_request_lock:
            # Recheck the lane inside the lock. A preceding call may have
            # switched this account to the slow pace while we were queued.
            eligible = poll_read and self._fast_api_lane and not private and expected_profile is None
            startup_power = (
                eligible and self.startup_pending and endpoint == "getLastPowerData"
                and self._last_poll_read is not None and self._last_poll_read.setup_discovery
            )
            waited = await self._wait_for_request(endpoint if eligible else None, startup_power=startup_power)
            check_write_target()
            started = time_mod.monotonic() if tracing or eligible else 0.0
            if eligible:
                self._measure_poll_gap(started, startup_power=startup_power)
            # Clear before awaiting so timeouts, cancellation and rejected
            # calls cannot pass an old read's timing to another request.
            self._last_poll_read = None
            try:
                result = await invoke()
                if tracing:
                    _LOGGER.debug(
                        "API %s -> %s (%.2fs, waited %.2fs)",
                        call, REDACTED if private else self._describe_response(result),
                        time_mod.monotonic() - started, waited,
                    )
                self._record_raw(method, args, kwargs, response=result)
                if eligible and result is not None:
                    self._last_poll_read = _PollRead(endpoint, started)
                return result
            except AlphaESSApiError as err:
                if err.code == RATE_LIMIT_CODE and self._fast_api_lane:
                    # The fast lane overshot this server's limits. Fall back
                    # to the documented spacing for the rest of the session
                    # and retry this one call once.
                    self._fast_api_lane = False
                    _LOGGER.info(
                        "AlphaESS rate-limited the fast lane (6053); "
                        "dropping to %ss spacing", self.throttle_multiplier,
                    )
                    await asyncio.sleep(self.throttle_multiplier)
                    check_write_target()
                    try:
                        retried = await invoke()
                    except AlphaESSApiError as retry_err:
                        self._record_raw(method, args, kwargs, error=retry_err)
                        raise
                    if tracing:
                        _LOGGER.debug(
                            "API %s retried after 6053 -> %s",
                            call, REDACTED if private else self._describe_response(retried),
                        )
                    self._record_raw(method, args, kwargs, response=retried)
                    return retried
                if tracing:
                    _LOGGER.debug(
                        "API %s -> %s (%.2fs, waited %.2fs)",
                        call, err.code if private else describe_api_error(err),
                        time_mod.monotonic() - started, waited,
                    )
                self._record_raw(method, args, kwargs, error=err)
                raise
            except Exception as err:
                if tracing:
                    _LOGGER.debug(
                        "API %s raised %s: %s (%.2fs, waited %.2fs)",
                        call, type(err).__name__, REDACTED if private else err,
                        time_mod.monotonic() - started, waited,
                    )
                self._record_raw(method, args, kwargs, exception=err)
                raise
            finally:
                # A rejected or indeterminate request still consumed an API
                # attempt and must participate in the next-call delay.
                self._last_api_request_completed = time_mod.monotonic()

    @staticmethod
    def _endpoint_name(method) -> str:
        """Return the OpenAPI method name a call went to."""
        return getattr(method, "__name__", None) or str(method)

    def _record_raw(
        self,
        method,
        args,
        kwargs,
        *,
        response: Any = None,
        error: AlphaESSApiError | None = None,
        exception: Exception | None = None,
    ) -> None:
        """Retain what an endpoint last answered, for export_raw_snapshot.

        One record per endpoint per system: the most recent call replaces the
        previous one, so memory stays bounded however long the entry runs.
        A rejection is kept as its return code, a transport failure as the
        exception, so a report can show which it was.
        """
        endpoint = self._endpoint_name(method)
        serial = kwargs.get("sysSn")
        if serial is None and args and isinstance(args[0], str):
            serial = args[0]
        scope = serial if isinstance(serial, str) and serial else RAW_ACCOUNT_SCOPE
        record: dict[str, Any] = {
            "captured_at": dt_util.utcnow().isoformat(timespec="seconds"),
        }
        private = endpoint in RAW_UNRECORDED_ARGS
        if not private:
            record["request"] = {
                "args": [deepcopy(arg) for arg in args],
                "kwargs": deepcopy(kwargs),
            }
        if error is not None:
            record["error"] = {"code": error.code, "message": REDACTED if private else str(error)}
        elif exception is not None:
            record["exception"] = f"{type(exception).__name__}: {REDACTED if private else exception}"
        else:
            # The binding API normally returns null. Do not retain a server
            # echo of the submitted code in any other response shape.
            record["response"] = None if private else async_redact_data(response, SECRET_FIELDS)
        self._raw_responses.setdefault(scope, {})[endpoint] = record

    def _record_local_raw(self, serial: str, ip: str | None, response: Any) -> None:
        """Retain a local dongle answer; it bypasses the cloud gate."""
        self._raw_responses.setdefault(serial, {})["getIPData"] = {
            "captured_at": dt_util.utcnow().isoformat(timespec="seconds"),
            "request": {"ip": ip},
            "response": async_redact_data(response, SECRET_FIELDS),
        }

    def raw_responses(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Return a copy of the last response from every endpoint."""
        return deepcopy(self._raw_responses)

    async def _async_wait_for_api_interval(self) -> None:
        """Hold the API gate until a just-completed request is safe to follow."""
        async with self._api_request_lock:
            if self._last_api_request_completed is None:
                return
            remaining = self.throttle_multiplier - (
                time_mod.monotonic() - self._last_api_request_completed
            )
            if remaining > 0:
                await asyncio.sleep(remaining)

    async def async_request_verification_code(
        self, serial: str, check_code: str
    ) -> Any:
        """Request a bind code through the shared OpenAPI gate."""
        return await self._call_cloud_api(
            self.api.getVerificationCode, serial, check_code
        )

    async def async_bind_system(self, serial: str, code: str) -> Any:
        """Bind a system and leave enough space before setup reloads."""
        try:
            return await self._call_cloud_api(self.api.bindSn, serial, code)
        finally:
            await self._async_wait_for_api_interval()

    async def async_unbind_system(self, serial: str) -> Any:
        """Unbind a system and leave enough space before setup reloads."""
        try:
            return await self._call_cloud_api(self.api.unBindSn, serial)
        finally:
            await self._async_wait_for_api_interval()

    async def _read(self, method, *args, on_error: Any = None) -> Any:
        """Run a polling read, tolerating an API-level rejection.

        The client runs with raise_on_error so writes can tell success from
        failure. Reads want the older, softer behaviour: an endpoint this
        account cannot use (6017) or a momentarily unhappy one should leave that
        one value missing, not abort the whole inverter fetch and trip the
        error backoff. Transport errors still propagate — those really do mean
        the inverter is unreachable.
        """
        try:
            return await self._call_cloud_api(method, *args, poll_read=True)
        except aiohttp.ClientResponseError as err:
            if err.status == 401:
                raise ConfigEntryAuthFailed("AlphaESS credentials rejected") from err
            raise
        except AlphaESSApiError as err:
            if err.code in AUTH_FAILURE_CODES:
                raise ConfigEntryAuthFailed(
                    f"AlphaESS credentials rejected: {err}"
                ) from err
            _LOGGER.debug(
                "%s returned %s; continuing without it",
                self._endpoint_name(method), describe_api_error(err),
            )
            return on_error

    async def _async_get_ess_list(self) -> Any:
        """Consume setup's successful discovery result before polling again."""
        if self._prefetched_ess_list is not None:
            units = self._prefetched_ess_list
            self._prefetched_ess_list = None
            return units
        return await self._read(self.api.getESSList)

    def set_prefetched_ess_list(
        self, units: list[dict[str, Any]], *, started_at: float | None = None, completed_at: float | None = None,
    ) -> None:
        """Reuse discovery, including its actual request timing when available."""
        self._prefetched_ess_list = units
        self._record_raw(self.api.getESSList, (), {}, response=units)
        self._last_api_request_completed = completed_at if completed_at is not None else time_mod.monotonic()
        self._last_poll_read = (
            _PollRead("getESSList", started_at, setup_discovery=True)
            if started_at is not None and completed_at is not None else None
        )

    def _prune_unbound_systems(self, active_serials: set[str]) -> None:
        """Drop state for systems absent from a successful ESS-list response."""
        # A newly discovered sibling may not yet be in data during this poll.
        self._ev_reserved_serials = inverter_serials(self.entry, active_serials)
        stale_serials = set(self.data) - active_serials
        for serial in stale_serials:
            _LOGGER.info("Removing unbound AlphaESS system %s from coordinator state", serial)
            self.data.pop(serial, None)
            for cache in (
                self._periodic_schedules,
                self._legacy_schedules,
                self._periodic_readable,
                self._periodic_read_warnings,
                self._schedule_state_logged,
                self._schedule_drafts,
                self._schedule_draft_dirty,
                self._schedule_draft_base_periodic,
                self._schedule_draft_base_legacy,
                self._schedule_draft_revisions,
                self._schedule_write_revisions,
                self._periodic_enable_intent,
                self._periodic_enable_sent,
                self.number_settings,
                self._backup_reserves,
                self._last_power_update,
                self._last_daily_update,
                self._last_summary_update,
                self._power_sample_time,
                self._last_full_by_serial,
                self._power_fresh,
                self._cloud_by_serial,
                self._inverter_error_count,
                self._retry_poll_tick,
                self._pending_ev_targets,
                self._ev_claims,
                self._ev_status_reads,
                self.last_charge_update,
                self.last_discharge_update,
            ):
                cache.pop(serial, None)
            self._periodic_write_denied.discard(serial)
            self._legacy_refresh_required.discard(serial)
            self._legacy_review_required.discard(serial)
            self._unpublished_schedules.discard(serial)
            self._reserve_veto.discard(serial)
            self._schedule_draft_conflicts.pop(serial, None)
            self._multi_ev_warned.discard(serial)
            self._ev_current_reads.discard(serial)
            self.extra_chargers.pop(serial, None)
            # Drop the write lock too, but never while a transaction holds it:
            # popping a held lock would let a new one be created alongside it.
            lock = self._schedule_locks.get(serial)
            if lock is not None and not lock.locked():
                self._schedule_locks.pop(serial, None)

    def get_inverter_subentry_id(self, serial: str) -> str | None:
        """Get the subentry ID for an inverter by its serial number."""
        return self._inverter_subentry_map.get(serial)

    def control_profile(self, serial: str) -> str | None:
        """Return the owner's control selection for this inverter."""
        subentry_id = self.get_inverter_subentry_id(serial)
        if subentry_id is None:
            return PROFILE_AUTOMATIC if self.entry is None else None
        # A removed subentry can still have an in-flight poll while HA reloads.
        subentry = self.entry.subentries.get(subentry_id)
        if subentry is None or subentry.data.get(CONF_SERIAL_NUMBER) != serial:
            return None
        return subentry.data.get(CONF_CONTROL_PROFILE, PROFILE_AUTOMATIC)

    def schedule_writes_allowed(self, serial: str) -> bool:
        """Only the automatic and legacy schedule profiles allow timed writes."""
        return (
            not self.startup_pending
            and self.inverter_cloud_available(serial)
            and self.control_profile(serial) in _TIMED_SCHEDULE_PROFILES
        )

    def inverter_cloud_available(self, serial: str) -> bool:
        """Whether this specific inverter returned usable cloud data."""
        return (
            not self._auth_failed
            and self.cloud_available
            and self._cloud_by_serial.get(serial, self.entry is None and not self.startup_pending)
        )

    def _require_cloud_control(self, serial: str) -> None:
        """Never act on a partial initial snapshot or an offline system."""
        if (
            self.startup_pending or not self.last_update_success or serial not in self.data
            or not self.inverter_cloud_available(serial)
        ):
            raise ScheduleConflictError("Wait for AlphaESS to finish loading this inverter's cloud settings")
        if self.entry is not None and (
            self.entry.state is not ConfigEntryState.LOADED
            or getattr(self.entry, "runtime_data", None) is not self
            or self.control_profile(serial) is None
        ):
            raise ScheduleConflictError("This AlphaESS inverter is no longer configured for control")

    def _require_schedule_writes(self, serial: str) -> str:
        self._require_cloud_control(serial)
        profile = self.control_profile(serial)
        if profile == PROFILE_SELF_CONSUMPTION_PLUS:
            raise ScheduleWriteError(_SELF_CONSUMPTION_PLUS_READ_ONLY)
        if profile not in _TIMED_SCHEDULE_PROFILES:
            raise ScheduleWriteError("The Battery controls selection for this inverter disables timed schedule changes")
        return profile

    def reserve_enabled(self, serial: str) -> bool:
        """The owner confirms Self-Consumption separately for each inverter."""
        return self.control_profile(serial) == PROFILE_SELF_CONSUMPTION_RESERVE

    def remember_reserve_veto(self, serial: str) -> None:
        """Remember a possibly enabled timer without restoring it as intent."""
        self._reserve_veto.add(serial)

    def _record_write_guard(self, serial: str, known: dict[str, int]) -> None:
        """Persist changes even if HA has no switch entities to restore."""
        if self._periodic_write_guards.get(serial) == known:
            return
        self._periodic_write_guards[serial] = dict(known)
        if self.entry is not None:
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, PERIODIC_WRITE_GUARDS: dict(self._periodic_write_guards)},
            )

    def periodic_write_guard(self, serial: str) -> dict[str, int] | None:
        """Return known flags after a POST, or None for pre-upgrade restore data."""
        return self._periodic_write_guards.get(serial)

    def reserve_veto_active(self, serial: str) -> bool:
        """A previously enabled periodic timer overrides an inconclusive GET."""
        if self._periodic_write_guards.get(serial, _BOTH_TIMERS_OFF) != _BOTH_TIMERS_OFF:
            return True
        return serial in self._reserve_veto or any(
            1 in state.get(serial, {}).values()
            for state in (self._periodic_enable_sent, self._periodic_enable_intent)
        )

    def _reserve_allows_periodic(self, serial: str, payload: Any, *, denied: bool = False) -> bool:
        """Recognise an empty schedule or valid disabled placeholder periods."""
        if self.reserve_veto_active(serial):
            return False
        if denied or _is_empty_periodic_schedule(payload):
            return True
        if not isinstance(payload, dict) or not all(
            type(payload.get(key)) is int and payload[key] == 0
            for key in ("gridChargeCycle", "ctrDisCycle")
        ):
            return False
        try:
            schedule = self._normalise_periodic_schedule(payload)
            self._validate_periodic_periods(schedule, require_both_sides=False)
        except ScheduleWriteError:
            return False
        return True

    def backup_reserve_value(self, serial: str) -> float | None:
        """Return the latest verified legacy value when the schedule permits it."""
        read = self._raw_responses.get(serial, {}).get("getTimeChargeBySn", {})
        if self._reserve_allows_periodic(
            serial, read.get("response"), denied=read.get("error", {}).get("code") == PERIODIC_NOT_ENTITLED,
        ):
            return self._backup_reserves.get(serial)
        return None

    @staticmethod
    def _reserve_discharge_config(charge: Any, discharge: Any) -> dict[str, Any]:
        """Require both legacy schedules off and a reproducible discharge payload."""
        if AlphaESSDataUpdateCoordinator._normalise_legacy_side("charge", charge)["gridCharge"] != 0:
            raise HomeAssistantError("Backup reserve requires disabled timed charging")
        config = AlphaESSDataUpdateCoordinator._normalise_legacy_side("discharge", discharge)
        if config["ctrDis"] != 0:
            raise HomeAssistantError("Backup reserve requires disabled timed discharging")
        return config

    async def async_set_backup_reserve(self, serial: str, value: float) -> None:
        """Update only batUseCap and verify the complete discharge readback."""
        self._require_cloud_control(serial)
        if type(value) not in (int, float) or not 10 <= value <= 100 or int(value) != value:
            raise HomeAssistantError("Backup reserve must be a whole percentage from 10 to 100")
        async with self._schedule_locks.setdefault(serial, asyncio.Lock()):
            if not self.reserve_enabled(serial):
                if self.control_profile(serial) == PROFILE_SELF_CONSUMPTION_PLUS:
                    raise HomeAssistantError(_SELF_CONSUMPTION_PLUS_READ_ONLY)
                raise HomeAssistantError("Select the Self-Consumption backup reserve profile for this inverter")
            self._backup_reserves.pop(serial, None)
            try:
                denied = False
                try:
                    periodic = await self._call_cloud_api(self.api.getTimeChargeBySn, serial)
                except AlphaESSApiError as err:
                    if err.code != PERIODIC_NOT_ENTITLED:
                        raise
                    periodic, denied = None, True
                if not self._reserve_allows_periodic(serial, periodic, denied=denied):
                    raise HomeAssistantError(
                        "Backup reserve requires disabled timed schedules and a complete periodic API response. "
                        "If Home Assistant previously enabled a schedule, confirm both schedules should be off, "
                        "select the Automatic profile, turn off both schedule switches and apply. Reconfirm "
                        "Self-Consumption in the AlphaESS app before reselecting the reserve profile"
                    )
                charge = await self._call_cloud_api(self.api.getChargeConfigInfo, serial)
                discharge = await self._call_cloud_api(self.api.getDisChargeConfigInfo, serial)
                current = self._reserve_discharge_config(charge, discharge)
                proposed = {**current, "batUseCap": int(value)}
                if current != proposed:
                    if not self.reserve_enabled(serial):
                        raise HomeAssistantError("The inverter control profile changed while reading its reserve")
                    self._mark_schedule_write(serial)
                    await self._async_write_legacy_discharge(serial, proposed, PROFILE_SELF_CONSUMPTION_RESERVE)
                    readback = await self._call_cloud_api(self.api.getDisChargeConfigInfo, serial)
                    current = self._reserve_discharge_config(charge, readback)
                self._backup_reserves[serial] = current["batUseCap"]
                if current != proposed:
                    raise HomeAssistantError("The AlphaESS discharge settings readback differs from the requested backup reserve or saved windows. Check the app before retrying")
            except HomeAssistantError:
                raise
            except Exception as err:
                raise HomeAssistantError(f"AlphaESS could not confirm the backup reserve for {serial}: {err}") from err
            finally:
                self.async_update_listeners()

    def set_number_setting(self, serial: str, key: str, value: float) -> None:
        """Store a per-inverter number setting (e.g. batUseCap/batHighCap)."""
        self.number_settings.setdefault(serial, {})[key] = value

    def get_number_setting(self, serial: str, key: str, default: float | None = None) -> float | None:
        """Read a per-inverter number setting."""
        return self.number_settings.get(serial, {}).get(key, default)

    def clear_number_setting(self, serial: str, key: str) -> None:
        """Forget a stored setting so callers fall back to their default.

        Storing None instead would shadow that default, since get_number_setting
        only substitutes when the key is absent.
        """
        self.number_settings.get(serial, {}).pop(key, None)

    async def set_ev_charger_current(self, serial: str, value: int) -> None:
        """Set EV charger current setting."""
        self._require_cloud_control(serial)
        result = await self._call_cloud_api(
            self.api.setEvChargerCurrentsBySn,
            sysSn=serial, currentsetting=value,
        )
        _LOGGER.info(
            "Set EV charger current for %s to %sA - Result: %s",
            serial, value, result,
        )
        if self.alt_polling_mode:
            # The next refresh may be a fast poll for a different inverter.
            self._ev_current_reads.add(serial)
        await self.async_request_refresh()

    def get_ev_charger_status_raw(self, serial: str, extra_serial: str | None = None) -> int | None:
        """Return EV charger raw status if available."""
        serial_data = (
            self.extra_chargers.get(serial, {}).get(extra_serial, {}) if extra_serial
            else self.data.get(serial, {})
        )
        status = serial_data.get(AlphaESSNames.evchargerstatusraw)
        if status is None:
            status = serial_data.get(AlphaESSNames.evchargerstatus)

        try:
            return int(status) if status is not None else None
        except (TypeError, ValueError):
            return None

    def can_control_ev(self, serial: str, direction: int, extra_serial: str | None = None) -> bool:
        """Whether an EV command looks compatible with the last known state.

        Direction: 0 = stop, 1 = start.

        Advisory only, and used for the Can Start/Stop Charging binary sensors.
        It deliberately does not gate control_ev: the status behind it is as
        old as the last poll, and our mapping of states to allowed commands is
        our reading of the API rather than the API's own rule.
        """
        status = self.get_ev_charger_status_raw(serial, extra_serial)
        if status is None:
            return False

        if direction == 1:
            return status in (2, 4, 5, 6)
        if direction == 0:
            return status in (3, 4, 5)
        return False

    async def control_ev(self, serial: str, ev_serial: str, direction: int | str) -> None:
        """Control EV charger.

        Sent regardless of the last known charger state. Refusing locally meant
        a status that was merely stale, or missing because the status endpoint
        had failed, silently swallowed the command; and with no status at all it
        blocked every command indefinitely. The charger is the authority on what
        it will accept, so ask it and report what it says.
        """
        self._require_cloud_control(serial)
        control_mode = int(direction)
        extra_serial = ev_serial if ev_serial in self.extra_chargers.get(serial, {}) else None
        if not self.can_control_ev(serial, control_mode, extra_serial):
            _LOGGER.debug(
                "EV command for %s (%s) direction=%s does not match the last known "
                "state=%s; sending anyway",
                serial, ev_serial, direction, self.get_ev_charger_status_raw(serial, extra_serial),
            )

        result = await self._call_cloud_api(
            self.api.remoteControlEvCharger,
            sysSn=serial,
            evchargerSn=ev_serial,
            controlMode=control_mode,
        )
        _LOGGER.info(
            "Control EV Charger: %s for serial: %s Direction: %s - Result: %s",
            ev_serial, serial, direction, result,
        )
        if self.alt_polling_mode:
            # An acknowledgement doesn't tell us the charger's actual state.
            self._ev_status_reads.setdefault(serial, set()).add(ev_serial)
        await self.async_request_refresh()

    async def reset_config(self, serial: str) -> None:
        """Reset both legacy backup stores (backup mode only).

        The periodic store cannot be cleared — AlphaESS rejects empty period
        lists — so on periodic-governed systems this action raises and the
        Reset button reports unavailable instead.
        """
        await self._safe_async_apply_schedule(
            serial,
            clear_all=True,
            charge={
                "gridCharge": 1,
                "timeChaf1": "00:00", "timeChae1": "00:00",
                "timeChaf2": "00:00", "timeChae2": "00:00",
            },
            discharge={
                "ctrDis": 1,
                "timeDisf1": "00:00", "timeDise1": "00:00",
                "timeDisf2": "00:00", "timeDise2": "00:00",
            },
        )
        _LOGGER.info("Reset charge and discharge configuration for %s", serial)

    async def update_discharge(self, serial: str, time_period: int) -> None:
        """Update discharge configuration for specified time period.

        Only slot 1 is written. The buttons used to zero slot 2 as well, which
        on the periodic store deleted an app-configured second period — the
        same class of app-state stomp as issue #269.
        """
        start, end = TimeHelper.calculate_time_window(time_period, inverter_zone(self.entry, serial))
        start_time, end_time = start.strftime("%H:%M"), end.strftime("%H:%M")

        await self._safe_async_apply_schedule(
            serial,
            discharge={
                "ctrDis": 1,
                "timeDisf1": start_time, "timeDise1": end_time,
            },
            window_start=start,
        )

        _LOGGER.info(
            "Updated discharge config - Period: %s to %s",
            start_time, end_time,
        )

    async def update_charge(self, serial: str, time_period: int) -> None:
        """Update charge configuration for specified time period.

        Only slot 1 is written; see update_discharge.
        """
        start, end = TimeHelper.calculate_time_window(time_period, inverter_zone(self.entry, serial))
        start_time, end_time = start.strftime("%H:%M"), end.strftime("%H:%M")

        await self._safe_async_apply_schedule(
            serial,
            charge={
                "gridCharge": 1,
                "timeChaf1": start_time, "timeChae1": end_time,
            },
            window_start=start,
        )

        _LOGGER.info(
            "Updated charge config - Period: %s to %s",
            start_time, end_time,
        )

    # ------------------------------------------------------------------
    # Charge / discharge schedule writes
    #
    # The periodic schedule API (getTimeChargeBySn / setTimeChargeBySn) is
    # the PRIMARY and preferred schedule store: it is what the AlphaESS app
    # manages on the new backend. A read-side 6017 selects the legacy stores.
    # An owner can also select them for one inverter when the periodic read
    # returns five null fields and both legacy configurations are complete.
    #
    # A system is in exactly one mode. Periodic mode never reads or writes
    # the legacy stores; backup mode never builds state from the periodic
    # projection. Mixing the two caused issue #269 (hidden legacy periods,
    # phantom overlaps, accepted-but-inert writes). Note the backup's limits:
    # live probing (2026-08, SN AL7011023030623) showed the new backend
    # round-trips legacy writes but may not act on the discharge store.
    # ------------------------------------------------------------------

    def _should_read_legacy_schedule(self, serial: str) -> bool:
        """Select legacy GETs on a read-side 6017 or an explicit null override."""
        if serial in self._periodic_write_denied:
            return False
        if self._periodic_readable.get(serial) is False:
            return True
        return (
            self.control_profile(serial) == PROFILE_LEGACY_SCHEDULE_ON_NULL
            and self.get_periodic_read_state(serial) == PERIODIC_READ_EMPTY
        )

    def is_legacy_backup_active(self, serial: str) -> bool:
        """Allow a 6017 backup unless a transition or failed read needs review."""
        if serial in self._legacy_review_required or not self._should_read_legacy_schedule(serial):
            return False
        if self._periodic_readable.get(serial) is False:
            return serial not in self._legacy_refresh_required
        cached = self._legacy_schedules.get(serial, {})
        return "charge" in cached and "discharge" in cached

    @staticmethod
    def _normalise_legacy_side(side: str, payload: Any) -> dict[str, Any]:
        """Validate one full legacy GET response without inventing defaults."""
        fields = {
            "charge": (
                "batHighCap", "gridCharge", "timeChaf1", "timeChae1",
                "timeChaf2", "timeChae2",
            ),
            "discharge": (
                "batUseCap", "ctrDis", "timeDisf1", "timeDise1",
                "timeDisf2", "timeDise2",
            ),
        }[side]
        if not isinstance(payload, dict):
            raise ScheduleWriteError(
                f"Cannot update the {side} schedule: its full current configuration "
                "could not be read"
            )
        missing = [key for key in fields if payload.get(key) is None]
        if missing:
            raise ScheduleWriteError(
                f"Cannot update the {side} schedule without resetting unknown fields; "
                f"the API omitted {', '.join(missing)}"
            )
        soc_key, flag_key, *time_keys = fields
        soc, flag = payload[soc_key], payload[flag_key]
        if type(soc) not in (int, float) or not 0 <= soc <= 100:
            raise ScheduleWriteError(f"AlphaESS returned an invalid {side} SOC for {soc_key}")
        if type(flag) is not int or flag not in (0, 1):
            raise ScheduleWriteError(f"AlphaESS returned an invalid {side} flag for {flag_key}")
        for key in time_keys:
            if not isinstance(payload[key], str) or not re.fullmatch(
                r"(?:[01]\d|2[0-3]):(?:00|15|30|45)", payload[key]
            ):
                raise ScheduleWriteError(f"AlphaESS returned an invalid {side} time for {key}")
        return {key: payload[key] for key in fields}

    def _cache_legacy_state(
        self,
        serial: str,
        state: dict[str, dict[str, Any]] | None,
        *,
        expected_revision: int,
    ) -> None:
        """Retain complete legacy snapshots from successful backup-mode polls."""
        if self._schedule_write_revisions.get(serial, 0) != expected_revision:
            _LOGGER.debug(
                "Ignoring a legacy schedule poll for %s that started before a write",
                serial,
            )
            return
        if state is not None:
            if serial in self._legacy_refresh_required or self._legacy_schedules.get(serial, state) != state:
                self._unpublished_schedules.add(serial)
            self._legacy_schedules[serial] = deepcopy(state)
            self._legacy_refresh_required.discard(serial)
        else:
            self._expire_legacy_override(serial)

    def _mark_schedule_write(self, serial: str) -> None:
        """Invalidate legacy snapshots older than a write attempt."""
        self._schedule_write_revisions[serial] = (
            self._schedule_write_revisions.get(serial, 0) + 1
        )

    async def _async_write_legacy_charge(self, serial: str, charge: dict[str, Any], profile: str) -> None:
        """Write the two-slot charge config via updateChargeConfigInfo."""
        result = await self._call_cloud_api(
            self.api.updateChargeConfigInfo,
            expected_profile=profile,
            sysSn=serial,
            batHighCap=charge["batHighCap"],
            gridCharge=charge["gridCharge"],
            timeChae1=charge["timeChae1"],
            timeChae2=charge["timeChae2"],
            timeChaf1=charge["timeChaf1"],
            timeChaf2=charge["timeChaf2"],
        )
        _LOGGER.info("Updated charge config for %s: %s - Result: %s", serial, charge, result)

    async def _async_write_legacy_discharge(self, serial: str, discharge: dict[str, Any], profile: str) -> None:
        """Write the two-slot discharge config via updateDisChargeConfigInfo."""
        result = await self._call_cloud_api(
            self.api.updateDisChargeConfigInfo,
            expected_profile=profile,
            sysSn=serial,
            batUseCap=discharge["batUseCap"],
            ctrDis=discharge["ctrDis"],
            timeDise1=discharge["timeDise1"],
            timeDise2=discharge["timeDise2"],
            timeDisf1=discharge["timeDisf1"],
            timeDisf2=discharge["timeDisf2"],
        )
        _LOGGER.info("Updated discharge config for %s: %s - Result: %s", serial, discharge, result)

    @staticmethod
    def _normalise_periodic_schedule(payload: Any) -> dict[str, Any]:
        """Keep the complete writable periodic payload and strip read-only fields."""
        if not isinstance(payload, dict):
            raise ScheduleWriteError("The periodic schedule response was not an object")
        if type(payload.get("executeCycleType")) is not int or payload["executeCycleType"] not in (0, 1):
            raise ScheduleWriteError("The periodic schedule omitted a valid executeCycleType")

        # gridChargeCycle/ctrDisCycle are deliberately dropped: the endpoint
        # can answer 0 for both regardless of the inverter's actual mode.
        # Echoing them would overwrite write-only intent with an untrustworthy
        # read. See _resolve_periodic_enable.
        result: dict[str, Any] = {
            "executeCycleType": int(payload["executeCycleType"]),
        }

        writable_fields = (
            "beginTime", "endTime", "weeks", "chargePower", "chargeLimit",
        )
        for list_key in ("chargeTimeList", "dischargeTimeList"):
            periods = payload.get(list_key)
            if not isinstance(periods, list):
                raise ScheduleWriteError(f"The periodic schedule omitted {list_key}")
            normalised: list[dict[str, Any]] = []
            for period in periods:
                if not isinstance(period, dict):
                    raise ScheduleWriteError(f"{list_key} contained a non-object period")
                cleaned = {
                    key: deepcopy(period[key])
                    for key in writable_fields
                    if period.get(key) is not None
                }
                if cleaned.get("beginTime") is None or cleaned.get("endTime") is None:
                    raise ScheduleWriteError(f"{list_key} contained a period without both times")
                normalised.append(cleaned)
            result[list_key] = normalised
        return result

    def _state_from_periodic(
        self, serial: str, schedule: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        """Map the first two periodic periods onto the existing entity surface."""
        charge_periods = schedule["chargeTimeList"]
        discharge_periods = schedule["dischargeTimeList"]

        state = {
            "charge": {
                # The only fallbacks for an empty period list are the user's
                # own number settings and the long-standing defaults.
                "batHighCap": (
                    charge_periods[0].get("chargeLimit") if charge_periods
                    else self.get_number_setting(serial, "batHighCap", 90)
                ),
                "gridCharge": (self._periodic_enable_intent.get(serial) or {}).get(
                    "gridChargeCycle"
                ),
                "timeChaf1": "00:00", "timeChae1": "00:00",
                "timeChaf2": "00:00", "timeChae2": "00:00",
                "chargePower1": None, "chargePower2": None,
            },
            "discharge": {
                # The legacy discharge store is retired; the only fallbacks
                # for an empty periodic list are the user's own number
                # settings and the long-standing defaults.
                "batUseCap": (
                    discharge_periods[0].get("chargeLimit") if discharge_periods
                    else self.get_number_setting(serial, "batUseCap", 10)
                ),
                "ctrDis": (self._periodic_enable_intent.get(serial) or {}).get(
                    "ctrDisCycle"
                ),
                "timeDisf1": "00:00", "timeDise1": "00:00",
                "timeDisf2": "00:00", "timeDise2": "00:00",
                "chargePower1": None, "chargePower2": None,
            },
        }
        for index, period in enumerate(charge_periods[:2], start=1):
            state["charge"][f"timeChaf{index}"] = period["beginTime"]
            state["charge"][f"timeChae{index}"] = period["endTime"]
            state["charge"][f"chargePower{index}"] = period.get("chargePower")
        for index, period in enumerate(discharge_periods[:2], start=1):
            state["discharge"][f"timeDisf{index}"] = period["beginTime"]
            state["discharge"][f"timeDise{index}"] = period["endTime"]
            state["discharge"][f"chargePower{index}"] = period.get("chargePower")
        return state

    def _committed_schedule_entity_state(
        self, serial: str
    ) -> dict[str, dict[str, Any]]:
        """Return the latest committed periodic or legacy schedule view."""
        if self.has_periodic_schedule_snapshot(serial):
            return self._state_from_periodic(serial, self._periodic_schedules[serial])
        if self.is_legacy_backup_active(serial) and len(self._legacy_schedules.get(serial, {})) == 2:
            return deepcopy(self._legacy_schedules[serial])
        raise ScheduleWriteError(
            f"Cannot edit the schedule for {serial}: no schedule store is "
            "usable yet for this system"
        )

    @staticmethod
    def _put_schedule_state(data: dict[str, Any], state: dict[str, dict[str, Any]]) -> None:
        """Overlay the authoritative/draft schedule onto coordinator entity data."""
        charge = state["charge"]
        data[AlphaESSNames.batHighCap] = charge["batHighCap"]
        data["gridCharge"] = charge["gridCharge"]
        data["charge_timeChaf1"] = charge["timeChaf1"]
        data["charge_timeChae1"] = charge["timeChae1"]
        data["charge_timeChaf2"] = charge["timeChaf2"]
        data["charge_timeChae2"] = charge["timeChae2"]
        data[AlphaESSNames.ChargeTime1] = _format_window(
            charge["timeChaf1"], charge["timeChae1"]
        )
        data[AlphaESSNames.ChargeTime2] = _format_window(
            charge["timeChaf2"], charge["timeChae2"]
        )
        data[AlphaESSNames.ChargePower1] = charge.get("chargePower1")
        data[AlphaESSNames.ChargePower2] = charge.get("chargePower2")
        discharge = state["discharge"]
        data[AlphaESSNames.batUseCap] = discharge["batUseCap"]
        data["ctrDis"] = discharge["ctrDis"]
        data["discharge_timeDisf1"] = discharge["timeDisf1"]
        data["discharge_timeDise1"] = discharge["timeDise1"]
        data["discharge_timeDisf2"] = discharge["timeDisf2"]
        data["discharge_timeDise2"] = discharge["timeDise2"]
        data[AlphaESSNames.DischargeTime1] = _format_window(
            discharge["timeDisf1"], discharge["timeDise1"]
        )
        data[AlphaESSNames.DischargeTime2] = _format_window(
            discharge["timeDisf2"], discharge["timeDise2"]
        )
        data[AlphaESSNames.DischargePower1] = discharge.get("chargePower1")
        data[AlphaESSNames.DischargePower2] = discharge.get("chargePower2")
        data[AlphaESSNames.ChargeRange] = (
            f"{discharge['batUseCap']}% - {charge['batHighCap']}%"
        )

    def _overlay_schedule_view(self, serial: str, data: dict[str, Any]) -> None:
        """Keep drafts/periodic state from being reset by a stale legacy poll."""
        state = self._schedule_drafts.get(serial)
        try:
            if (
                state is None
                or serial in self._schedule_draft_conflicts
                or (serial in self._schedule_draft_base_periodic and not self.has_periodic_schedule_snapshot(serial))
                or (serial in self._schedule_draft_base_legacy and not self.is_legacy_backup_active(serial))
            ):
                # Keep the draft for conflict detection or discard. Display
                # the fresh store when it is different from the draft's base.
                state = self._committed_schedule_entity_state(serial)
        except ScheduleWriteError:
            # A 6017 backup can confirm one switch before both legacy stores
            # have been read. Expose only the known flag, without enabling edits.
            if self.is_legacy_backup_active(serial):
                for key in ("gridCharge", "ctrDis"):
                    if (flag := self.recorded_schedule_flag(serial, key)) is not None:
                        data[key] = flag
            return
        self._put_schedule_state(data, state)
        # The diagnostic reflects recorded intent even while editing a draft.
        data[AlphaESSNames.ScheduleFlagsEnabled] = self.recorded_schedule_flags_enabled(serial)

    def _note_schedule_surface(self, serial: str) -> None:
        """Log schedule-surface capability changes once.

        A user reports "the controls went away"; this is the line that says
        when, and on the strength of what.
        """
        state = (
            self.get_periodic_read_state(serial),
            self.can_stage_schedule(serial),
        )
        if self._schedule_state_logged.get(serial) == state:
            return
        first_time = serial not in self._schedule_state_logged
        self._schedule_state_logged[serial] = state
        read_state, modifiable = state
        message = (
            "Schedule surface for %s is %s: periodic read %s, recorded enable "
            "flags %s (working mode unavailable through OpenAPI)"
        )
        args = (
            serial,
            "editable" if modifiable else "locked",
            read_state,
            self._periodic_enable_intent.get(serial) or "none recorded",
        )
        if first_time:
            _LOGGER.debug(message, *args)
        else:
            _LOGGER.info(message, *args)

    def _publish_schedule_view(self, serial: str) -> None:
        """Publish a schedule view change to all coordinator entities."""
        if serial not in self.data:
            return
        self._overlay_schedule_view(serial, self.data[serial])
        self._unpublished_schedules.discard(serial)
        self.data[serial][AlphaESSNames.PeriodicScheduleRead] = self.get_periodic_read_state(serial)
        self._note_schedule_surface(serial)
        # A draft edit or a command is not a telemetry poll. Core's manual
        # data setter would mark the cloud healthy and reschedule the next poll.
        self.async_update_listeners()

    def stage_schedule_change(
        self,
        serial: str,
        *,
        charge: dict[str, Any] | None = None,
        discharge: dict[str, Any] | None = None,
    ) -> None:
        """Stage entity edits; no remote replacement occurs until Apply."""
        if not charge and not discharge:
            return
        self._require_schedule_writes(serial)
        self._check_draft_conflict(serial)
        readable = self._periodic_readable.get(serial)
        if readable is None and not self.is_legacy_backup_active(serial):
            if serial in self._periodic_readable:
                raise ScheduleWriteError(_EMPTY_PERIODIC_MESSAGE)
            raise ScheduleWriteError(
                "Cannot stage schedule changes until AlphaESS confirms whether the "
                "periodic schedule can be read"
            )
        if serial in self._periodic_write_denied:
            raise ScheduleWriteError(
                "Schedule control requires the AlphaESS periodic schedule API "
                "(setTimeChargeBySn), whose writes AlphaESS refuses for this "
                "system; ask AlphaESS to enable the timed charge/discharge "
                "permission for your account"
            )
        if readable is True and serial not in self._periodic_schedules:
            raise ScheduleWriteError(
                "Cannot stage schedule changes until the complete periodic schedule "
                "has been read"
            )
        power_fields = {"chargePower1", "chargePower2"}
        if readable is not True and any(
            changes and power_fields.intersection(changes)
            for changes in (charge, discharge)
        ):
            raise ScheduleWriteError(
                "Per-period power exists only in the periodic schedule API, "
                "which AlphaESS has not enabled for this system; the legacy "
                "backup endpoints have no power field"
            )
        if serial not in self._schedule_drafts:
            state = self._committed_schedule_entity_state(serial)
            if serial in self._unpublished_schedules:
                raise ScheduleConflictError(
                    "The AlphaESS schedule changed. Wait for the updated periods "
                    "to appear and review them before editing"
                )
            self._schedule_drafts[serial] = state
            self._schedule_draft_dirty[serial] = {"charge": set(), "discharge": set()}
            if readable is True:
                self._schedule_draft_base_periodic[serial] = deepcopy(
                    self._periodic_schedules[serial]
                )
            else:
                self._schedule_draft_base_legacy[serial] = deepcopy(
                    self._legacy_schedules[serial]
                )

        for side, changes in (("charge", charge), ("discharge", discharge)):
            if changes:
                _LOGGER.debug(
                    "Staged %s for %s: %s (draft now %s)",
                    side, serial, changes, self._schedule_drafts[serial][side],
                )
                self._schedule_drafts[serial][side].update(changes)
                self._schedule_draft_dirty[serial][side].update(changes)
        self._schedule_draft_revisions[serial] = (
            self._schedule_draft_revisions.get(serial, 0) + 1
        )
        self._publish_schedule_view(serial)

    def has_schedule_draft(self, serial: str) -> bool:
        """Return whether this inverter has unapplied schedule changes."""
        return serial in self._schedule_drafts

    def _check_draft_conflict(self, serial: str) -> None:
        """Keep a draft blocked once its source or period targets have changed."""
        if self._schedule_draft_conflicts.get(serial) == "draft_periods_changed":
            raise ScheduleConflictError(
                "The AlphaESS schedule periods changed. Discard the pending "
                "schedule and review the current periods before editing again"
            )
        if serial in self._schedule_draft_conflicts:
            raise ScheduleConflictError(
                "The AlphaESS schedule source changed. Discard the pending "
                "schedule and review the current settings before editing again"
            )

    def _rebase_open_schedule_draft(self, serial: str) -> None:
        """Rebase an open draft onto the latest committed schedule.

        Quick buttons and immediate services can write while entity edits are
        still staged. Preserve fields the user actually changed, refresh every
        other field from the transaction that just succeeded. Only a confirmed
        write to an unchanged store may advance the conflict baseline.
        """
        draft = self._schedule_drafts.get(serial)
        if draft is None:
            return
        # A service can succeed on a different store after the next poll.
        # Keep the original conflict baseline so Apply still rejects the draft.
        periodic = serial in self._schedule_draft_base_periodic
        if serial in self._schedule_draft_conflicts or periodic != self.has_periodic_schedule_snapshot(serial):
            return
        dirty = self._schedule_draft_dirty.get(serial) or {}
        committed = self._committed_schedule_entity_state(serial)
        for side in ("charge", "discharge"):
            dirty_fields = dirty.get(side, set())
            for field, value in committed[side].items():
                if field not in dirty_fields:
                    draft[side][field] = deepcopy(value)

    def is_schedule_field_staged(self, serial: str, coordinator_key: str) -> bool:
        """Return whether this schedule field was explicitly staged in the draft.

        The entity keys are "<side>_<api field>", e.g. charge_timeChaf1.
        """
        dirty = self._schedule_draft_dirty.get(serial)
        if not dirty or serial in self._schedule_draft_conflicts:
            return False
        side, _, field = coordinator_key.partition("_")
        return field in dirty.get(side, ())

    def is_schedule_apply_in_progress(self, serial: str) -> bool:
        """Return whether this inverter has a remote Apply transaction in flight."""
        return serial in self._schedule_apply_in_progress

    def has_periodic_schedule_snapshot(self, serial: str) -> bool:
        """Return whether a complete periodic schedule has been read."""
        return (
            self._periodic_readable.get(serial) is True
            and serial in self._periodic_schedules
        )

    def is_periodic_schedule_readable(self, serial: str) -> bool:
        """Return whether per-period fields can be read and written safely."""
        return (
            self.schedule_writes_allowed(serial)
            and self.has_periodic_schedule_snapshot(serial)
            and serial not in self._periodic_write_denied
            and serial not in self._schedule_draft_conflicts
        )

    def can_stage_schedule(self, serial: str) -> bool:
        """Return whether schedule edits have a live, known base.

        Periodic mode needs a readable, writable resource. The legacy
        backup and explicit legacy override need complete legacy snapshots.
        """
        if (
            serial in self._schedule_draft_conflicts
            or serial not in self.data
            or not self.schedule_writes_allowed(serial)
        ):
            return False
        return self.is_periodic_schedule_readable(serial) or (
            self.is_legacy_backup_active(serial) and len(self._legacy_schedules.get(serial, {})) == 2
        )

    def set_periodic_enable_intent(
        self, serial: str, *, grid_charge: int | None = None, ctr_dis: int | None = None
    ) -> None:
        """Record what the enable switches were last known to be set to.

        Restored by the switch entities at startup: the API cannot report these,
        so a value Home Assistant has never been told is a value it must not
        invent.
        """
        intent = dict(self._periodic_enable_intent.get(serial) or {})
        if grid_charge is not None:
            intent["gridChargeCycle"] = int(grid_charge)
        if ctr_dis is not None:
            intent["ctrDisCycle"] = int(ctr_dis)
        if intent:
            # One switch may restore before the other; a half-filled record is
            # still refused by _resolve_periodic_enable until it is complete.
            self._periodic_enable_intent[serial] = intent

    def _resolve_periodic_enable(
        self,
        serial: str,
        charge: dict[str, Any] | None,
        discharge: dict[str, Any] | None,
    ) -> dict[str, int] | None:
        """Return the enable pair to send, or None when it is not known.

        This write wins over the stored intent; with neither, there is nothing
        truthful to send and the caller must refuse rather than guess.
        """
        stored = self._periodic_enable_intent.get(serial) or {}
        # Only fields owned by this transaction may override the committed
        # pair. In particular, quick buttons and immediate services must not
        # consume unrelated values waiting in an open Apply/Discard draft.
        grid = (charge or {}).get("gridCharge", stored.get("gridChargeCycle"))
        dis = (discharge or {}).get("ctrDis", stored.get("ctrDisCycle"))
        if (grid is None or dis is None) and self.assume_schedule_flags_enabled:
            # The option stands in only for a flag nobody has answered for.
            # Once this write lands the pair is recorded, so the assumption
            # is used at most once per system per session.
            assumed = [
                name for name, value in (("gridChargeCycle", grid), ("ctrDisCycle", dis))
                if value is None
            ]
            if serial not in self._assumed_flags_logged:
                self._assumed_flags_logged.add(serial)
                _LOGGER.info(
                    "Assuming %s enabled for %s: Home Assistant has no record "
                    "of the pair and the assume-enabled option is on; the pair "
                    "is recorded once AlphaESS accepts the write",
                    " and ".join(assumed), serial,
                )
            grid = 1 if grid is None else grid
            dis = 1 if dis is None else dis
        if grid is None or dis is None:
            return None
        return {"gridChargeCycle": int(grid), "ctrDisCycle": int(dis)}

    def _invalidate_uncertain_flags(self, serial: str, attempted: dict[str, int]) -> None:
        """Preserve only flags that agree in both possible POST outcomes."""
        previous = self._periodic_enable_intent.get(serial, {})
        if previous == attempted:
            return  # A times-only write leaves the known pair intact.
        self.remember_reserve_veto(serial)
        self._periodic_enable_sent.pop(serial, None)
        unchanged = {key: value for key, value in previous.items() if value == attempted[key]}
        self._record_write_guard(serial, unchanged)
        if unchanged:
            self._periodic_enable_intent[serial] = unchanged
        else:
            self._periodic_enable_intent.pop(serial, None)

    def recorded_schedule_flags_enabled(self, serial: str) -> bool | None:
        """Report recorded intent only when both remote flags are known."""
        grid = self.recorded_schedule_flag(serial, "gridCharge")
        discharge = self.recorded_schedule_flag(serial, "ctrDis")
        return None if grid is None or discharge is None else grid == 1 or discharge == 1

    def recorded_schedule_flag(self, serial: str, key: str) -> int | None:
        """Return one recorded enable flag for persisted entity attributes."""
        if self.has_periodic_schedule_snapshot(serial):
            intent_key = {
                "gridCharge": "gridChargeCycle",
                "ctrDis": "ctrDisCycle",
            }.get(key)
            value = (self._periodic_enable_intent.get(serial) or {}).get(intent_key)
            return None if value is None else int(value)
        if self.is_legacy_backup_active(serial):
            side = {"gridCharge": "charge", "ctrDis": "discharge"}.get(key)
            value = (self._legacy_schedules.get(serial, {}).get(side or "") or {}).get(
                key
            )
            return None if value is None else int(value)
        return None

    def can_reset_schedule(self, serial: str) -> bool:
        """Return whether Reset Charge/Discharge can possibly succeed.

        Only the legacy backup stores can be cleared; the periodic store
        rejects empty period lists. Reporting this lets the button become
        unavailable instead of failing on every press.
        """
        return self.schedule_writes_allowed(serial) and self.is_legacy_backup_active(serial)

    def _clear_schedule_draft(self, serial: str) -> None:
        """Forget the local entity edits and show the committed schedule."""
        self._schedule_drafts.pop(serial, None)
        self._schedule_draft_dirty.pop(serial, None)
        self._schedule_draft_base_periodic.pop(serial, None)
        self._schedule_draft_base_legacy.pop(serial, None)
        self._schedule_draft_conflicts.pop(serial, None)
        self._publish_schedule_view(serial)

    def discard_schedule_draft(self, serial: str) -> None:
        """Discard local entity edits and restore the latest remote view."""
        if serial in self._schedule_apply_in_progress:
            raise ScheduleWriteError(
                "Cannot discard schedule changes while Apply is still in progress"
            )
        self._schedule_draft_revisions[serial] = (
            self._schedule_draft_revisions.get(serial, 0) + 1
        )
        self._clear_schedule_draft(serial)

    async def async_apply_schedule_draft(self, serial: str) -> None:
        """Apply all dirty entity fields as one read/modify/write transaction."""
        draft = self._schedule_drafts.get(serial)
        dirty = self._schedule_draft_dirty.get(serial)
        if draft is None or dirty is None:
            raise ScheduleWriteError(f"There are no pending schedule changes for {serial}")
        revision = self._schedule_draft_revisions.get(serial, 0)
        if serial in self._schedule_apply_in_progress:
            raise ScheduleWriteError(f"A schedule Apply is already in progress for {serial}")

        charge = {key: draft["charge"][key] for key in dirty["charge"]} or None
        discharge = {
            key: draft["discharge"][key] for key in dirty["discharge"]
        } or None
        self._schedule_apply_in_progress.add(serial)
        self._publish_schedule_view(serial)
        try:
            # Freeze the user's edits at button press, but take the baseline
            # only after any earlier immediate action has finished publishing.
            async with self._schedule_locks.setdefault(serial, asyncio.Lock()):
                if self._schedule_drafts.get(serial) is not draft:
                    raise ScheduleConflictError("The pending schedule is no longer available")
                await self._safe_async_apply_schedule_locked(
                    serial,
                    charge=charge,
                    discharge=discharge,
                    expected_periodic=self._schedule_draft_base_periodic.get(serial),
                    expected_legacy=self._schedule_draft_base_legacy.get(serial),
                )
        finally:
            self._schedule_apply_in_progress.discard(serial)
            self._publish_schedule_view(serial)
        if self._schedule_draft_revisions.get(serial, 0) != revision:
            # Another edit (or Discard followed by a new edit) happened while
            # the API calls were awaiting responses. Keep that newer intent;
            # the next Apply starts from the state this transaction committed.
            current_draft = self._schedule_drafts.get(serial)
            if current_draft is draft:
                # Remove fields this transaction committed unless their value
                # changed again while the request awaited AlphaESS.
                current_dirty = self._schedule_draft_dirty.get(serial) or {}
                for side, applied in (
                    ("charge", charge),
                    ("discharge", discharge),
                ):
                    for field, value in (applied or {}).items():
                        if current_draft[side].get(field) == value:
                            current_dirty.get(side, set()).discard(field)
                if not any(
                    current_dirty.get(side) for side in ("charge", "discharge")
                ):
                    self._clear_schedule_draft(serial)
                    return
            self._rebase_open_schedule_draft(serial)
            self._publish_schedule_view(serial)
            return
        self._clear_schedule_draft(serial)

    async def async_write_charge_config(
        self,
        serial: str,
        *,
        bat_high_cap: float | None = None,
        grid_charge: int | None = None,
        times: dict[str, str] | None = None,
        powers: dict[str, float] | None = None,
    ) -> None:
        """Apply a charge configuration change.

        `times` is keyed by the legacy API names (timeChaf1/timeChae1/
        timeChaf2/timeChae2); anything omitted keeps its current value.
        """
        overrides: dict[str, Any] = {**(times or {}), **(powers or {})}
        if bat_high_cap is not None:
            overrides["batHighCap"] = bat_high_cap
        if grid_charge is not None:
            overrides["gridCharge"] = grid_charge
        await self._safe_async_apply_schedule(serial, charge=overrides)

    async def async_write_discharge_config(
        self,
        serial: str,
        *,
        bat_use_cap: float | None = None,
        ctr_dis: int | None = None,
        times: dict[str, str] | None = None,
        powers: dict[str, float] | None = None,
    ) -> None:
        """Apply a discharge configuration change.

        `times` is keyed by the legacy API names (timeDisf1/timeDise1/
        timeDisf2/timeDise2); anything omitted keeps its current value.
        """
        overrides: dict[str, Any] = {**(times or {}), **(powers or {})}
        if bat_use_cap is not None:
            overrides["batUseCap"] = bat_use_cap
        if ctr_dis is not None:
            overrides["ctrDis"] = ctr_dis
        await self._safe_async_apply_schedule(serial, discharge=overrides)

    async def _async_refresh_periodic_schedules(self, units: list[dict]) -> None:
        """Read exactly once per inverter per full poll, except cached 6017s."""
        for unit in units:
            serial = unit["sysSn"]
            if self._periodic_readable.get(serial) is not False:
                await self.async_probe_periodic_readable(serial)

    def _remove_schedule_view(self, serial: str, state: dict[str, dict[str, Any]]) -> None:
        """Remove the expired projection without disturbing telemetry."""
        if serial in self.data:
            fields: dict[str, Any] = {}
            self._put_schedule_state(fields, state)
            self.data[serial].pop(AlphaESSNames.ScheduleFlagsEnabled, None)
            for key in fields:
                self.data[serial].pop(key, None)

    def _leave_empty_periodic_state(self, serial: str) -> None:
        """Expire a five-null result and any legacy authority derived from it."""
        if self.get_periodic_read_state(serial) == PERIODIC_READ_EMPTY:
            self._periodic_readable.pop(serial, None)
            self._expire_legacy_override(serial)
            self._periodic_read_warnings.pop(serial, None)

    def _expire_legacy_override(self, serial: str) -> None:
        """Invalidate the confirmed legacy baseline and its displayed fields."""
        self._legacy_refresh_required.add(serial)
        legacy = self._legacy_schedules.pop(serial, {})
        if "charge" in legacy and "discharge" in legacy:
            self._remove_schedule_view(serial, legacy)

    def _record_schedule_source(self, serial: str, readable: bool | None) -> None:
        """Latch only a switch between stores, never a temporary loss of data."""
        if readable is True:
            self._legacy_review_required.discard(serial)
        elif self._periodic_readable.get(serial) is True:
            self._legacy_review_required.add(serial)
            self._unpublished_schedules.add(serial)
        self._periodic_readable[serial] = readable
        if (
            (readable is True and serial in self._schedule_draft_base_legacy)
            or (serial in self._schedule_draft_base_periodic and self._should_read_legacy_schedule(serial))
        ):
            self._schedule_draft_conflicts[serial] = "draft_source_changed"

    async def _read_current_periodic_schedule(self, serial: str, *, poll_read: bool = False) -> dict[str, Any]:
        """Use the same fresh response to select the store in polls and writes."""
        try:
            payload = await self._call_cloud_api(self.api.getTimeChargeBySn, serial, poll_read=poll_read)
        except AlphaESSApiError as err:
            self._leave_empty_periodic_state(serial)
            if err.code == PERIODIC_NOT_ENTITLED:
                self._record_schedule_source(serial, False)
                if previous := self._periodic_schedules.pop(serial, None):
                    self._remove_schedule_view(serial, self._state_from_periodic(serial, previous))
                    self._expire_legacy_override(serial)
                self._periodic_read_warnings.pop(serial, None)
            raise
        except Exception:
            self._leave_empty_periodic_state(serial)
            raise

        if _is_empty_periodic_schedule(payload):
            previous = self._periodic_schedules.pop(serial, None)
            self._record_schedule_source(serial, None)
            if previous is not None:
                self._remove_schedule_view(serial, self._state_from_periodic(serial, previous))
            if self.reserve_veto_active(serial):
                self.remember_reserve_veto(serial)
            self._periodic_enable_sent.pop(serial, None)
            self._periodic_enable_intent.pop(serial, None)
            raise _EmptyPeriodicSchedule(_EMPTY_PERIODIC_MESSAGE)

        self._leave_empty_periodic_state(serial)
        if payload is None:
            raise ScheduleWriteError("The periodic schedule returned no data")
        schedule = self._normalise_periodic_schedule(payload)
        self._record_schedule_source(serial, True)
        if self._periodic_schedules.get(serial) != schedule:
            self._unpublished_schedules.add(serial)
        self._periodic_schedules[serial] = schedule
        self._periodic_read_warnings.pop(serial, None)
        return schedule

    def _note_periodic_read_error(self, serial: str, error: ScheduleWriteError) -> None:
        """Report one warning for each distinct condition on this inverter."""
        reason = str(error)
        if self._periodic_read_warnings.get(serial) != reason:
            self._periodic_read_warnings[serial] = reason
            if isinstance(error, _EmptyPeriodicSchedule):
                _LOGGER.warning("No periodic schedule data for %s: the cloud returned five null fields", serial)
            else:
                _LOGGER.warning("Periodic schedule for %s is not safely writable: %s", serial, reason)

    async def async_probe_periodic_readable(self, serial: str) -> bool | None:
        """Serialise a periodic refresh with schedule write transactions."""
        lock = self._schedule_locks.setdefault(serial, asyncio.Lock())
        async with lock:
            try:
                await self._read_current_periodic_schedule(serial, poll_read=True)
            except aiohttp.ClientResponseError as err:
                if err.status == 401:
                    raise ConfigEntryAuthFailed("AlphaESS credentials rejected") from err
                _LOGGER.debug("Periodic schedule probe failed for %s: %s", serial, err)
                return None
            except AlphaESSApiError as err:
                if err.code in AUTH_FAILURE_CODES:
                    raise ConfigEntryAuthFailed(f"AlphaESS credentials rejected: {err}") from err
                _LOGGER.debug("Periodic schedule read for %s: %s", serial, describe_api_error(err))
                return False if err.code == PERIODIC_NOT_ENTITLED else None
            except ScheduleWriteError as err:
                self._note_periodic_read_error(serial, err)
                return None
            except Exception as err:
                _LOGGER.debug("Periodic schedule probe failed for %s: %s", serial, err)
                return None

            if serial in self.data:
                self._overlay_schedule_view(serial, self.data[serial])
            return True

    def _patch_periodic_schedule(
        self,
        serial: str,
        schedule: dict[str, Any],
        *,
        charge: dict[str, Any] | None,
        discharge: dict[str, Any] | None,
        window_start: datetime | None = None,
    ) -> tuple[dict[str, Any], dict[str, set[str]]]:
        """Return the patched resource and fields whose period targets shift.

        Duration buttons supply the rounded start in the inverter's time zone.
        Other edits preserve the original weekly recurrence without checking it.
        """
        proposed = deepcopy(schedule)
        cycle_type = proposed["executeCycleType"]
        shifted: dict[str, set[str]] = {}

        side_specs = {
            "charge": {
                "changes": charge,
                "list": "chargeTimeList",
                "limit": "batHighCap",
                "start": "timeChaf",
                "end": "timeChae",
            },
            "discharge": {
                "changes": discharge,
                "list": "dischargeTimeList",
                "limit": "batUseCap",
                "start": "timeDisf",
                "end": "timeDise",
            },
        }

        for side, spec in side_specs.items():
            changes = spec["changes"]
            if not changes:
                continue

            # gridCharge/ctrDis are not part of the periodic resource; they
            # are resolved separately and sent as their own parameters.

            list_key = spec["list"]
            original = proposed[list_key]
            if spec["limit"] in changes:
                # Apply the HA cutoff only to the two slots it represented in
                # the original resource. If slot 1 is removed below, an unseen
                # third app period must not shift into index 2 and be changed.
                for period in original[:2]:
                    period["chargeLimit"] = changes[spec["limit"]]
            start_prefix = spec["start"]
            end_prefix = spec["end"]
            slot_keys = {
                f"{prefix}{index}"
                for prefix in (start_prefix, end_prefix, "chargePower")
                for index in (1, 2)
            }
            if slot_keys.intersection(changes):
                managed: list[dict[str, Any]] = []
                for index in (1, 2):
                    existing = original[index - 1] if len(original) >= index else None
                    start_key = f"{start_prefix}{index}"
                    end_key = f"{end_prefix}{index}"
                    power_key = f"chargePower{index}"
                    begin = changes.get(
                        start_key,
                        existing.get("beginTime") if existing else "00:00",
                    )
                    end = changes.get(
                        end_key,
                        existing.get("endTime") if existing else "00:00",
                    )
                    changed_slot_keys = {start_key, end_key, power_key}.intersection(changes)
                    if existing is None and changed_slot_keys:
                        if start_key not in changes or end_key not in changes:
                            raise ScheduleWriteError(
                                f"Set both the start and end for new {side} period {index} "
                                "before applying the schedule"
                            )
                    elif existing is None:
                        continue
                    if begin == end:
                        if existing is not None:
                            # Deletion compacts this list. The cutoff also
                            # targets the first two periods as a group.
                            affected = shifted.setdefault(side, set())
                            affected.update(key for key in slot_keys if int(key[-1]) >= index)
                            affected.add(spec["limit"])
                        continue

                    if existing is not None:
                        if (
                            window_start is not None
                            and changed_slot_keys
                            and cycle_type != PERIODIC_DAILY
                            and (
                                not isinstance(existing.get("weeks"), list)
                                or window_start.isoweekday() not in existing["weeks"]
                            )
                        ):
                            # Retargeting would be accepted, run on other
                            # weekdays, and do nothing now — an inert write of
                            # exactly the issue #269 kind.
                            raise ScheduleWriteError(
                                f"The periodic schedule is weekly and {side} period "
                                f"{index} ({existing['beginTime']}-"
                                f"{existing['endTime']}) does not run on the scheduled start day "
                                f"({window_start:%Y-%m-%d}). A quick button cannot retarget it without silently "
                                "rescheduling its other weekdays. Adjust the "
                                "schedule in the AlphaESS app instead"
                            )
                        period = deepcopy(existing)
                        period["beginTime"] = begin
                        period["endTime"] = end
                        if power_key in changes:
                            period["chargePower"] = changes[power_key]
                    else:
                        weeks = None
                        if cycle_type != PERIODIC_DAILY:
                            # The two-slot entities cannot choose weekdays, but
                            # the new app writes "every day" as a weekly schedule
                            # covering all seven, so refusing outright blocks most
                            # systems on the new backend (#267). Inherit the days
                            # a sibling period already runs on instead: visible in
                            # the app, and reversible there.
                            sibling = original[0] if original else None
                            weeks = (sibling or {}).get("weeks")
                            if not weeks:
                                raise ScheduleWriteError(
                                    f"Cannot add {side} period {index} to a weekly "
                                    "schedule with no existing period to take its "
                                    "weekdays from; create it in the AlphaESS app"
                                )
                            _LOGGER.info(
                                "New %s period %s on %s inherits weekdays %s from the "
                                "existing period; change them in the AlphaESS app",
                                side, index, serial, weeks,
                            )
                        power = changes.get(power_key)
                        if power is None:
                            if window_start is not None:
                                raise ScheduleWriteError(
                                    f"The quick {side} button cannot create {side} "
                                    f"period {index}: AlphaESS needs an explicit "
                                    "positive power (chargePower) for a new period. "
                                    "Create the period in the AlphaESS app, or stage "
                                    "its times and power with the schedule entities "
                                    "and select Apply Charge/Discharge Schedule"
                                )
                            raise ScheduleWriteError(
                                f"Set an explicit positive power for new {side} period "
                                f"{index} before applying the schedule"
                            )
                        limit = changes.get(spec["limit"])
                        if limit is None and original:
                            limit = original[0].get("chargeLimit")
                        if limit is None:
                            if window_start is not None:
                                raise ScheduleWriteError(
                                    f"The quick {side} button cannot create {side} "
                                    f"period {index} without a cutoff SOC. Create the "
                                    "period in the AlphaESS app, or stage it with the "
                                    "schedule entities and select Apply "
                                    "Charge/Discharge Schedule"
                                )
                            raise ScheduleWriteError(
                                f"Set an explicit cutoff SOC for new {side} period {index} "
                                "before applying the schedule"
                            )
                        period = {
                            "beginTime": begin,
                            "endTime": end,
                            "chargeLimit": limit,
                            "chargePower": power,
                        }
                        if weeks is not None:
                            period["weeks"] = deepcopy(weeks)
                    managed.append(period)
                proposed[list_key] = managed + deepcopy(original[2:])

        self._validate_periodic_periods(proposed, require_both_sides=True)
        return proposed, shifted

    @staticmethod
    def _validate_periodic_periods(proposed: dict[str, Any], *, require_both_sides: bool) -> None:
        """Validate periodic entries. Only the schedule POST requires nonempty lists."""
        for list_key in ("chargeTimeList", "dischargeTimeList"):
            periods = proposed[list_key]
            if require_both_sides and not periods:
                raise ScheduleWriteError(
                    "setTimeChargeBySn requires at least one charge period and one "
                    f"discharge period; {list_key} would be empty (it answers 6001 "
                    "for an empty list and 10001 for a missing one). To run one side "
                    "only, give the other side a period and turn its switch off. Add "
                    "a period to each side in the AlphaESS app, or stage both sides "
                    "with the schedule entities and apply them together"
                )
            for position, period in enumerate(periods, start=1):
                # Name the offending period: it may be one the app created and
                # this write merely round-trips, so "a period" alone reads as
                # the integration blaming the change the user just made.
                where = (
                    f"{list_key} period {position} "
                    f"({period.get('beginTime')}-{period.get('endTime')})"
                )
                # Preserve valid app times exactly, including overnight windows.
                # Only HA's own edits are rounded to quarter-hour boundaries.
                for key in ("beginTime", "endTime"):
                    clock = period.get(key)
                    if not isinstance(clock, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock):
                        raise ScheduleWriteError(f"{where} has an invalid {key}. Expected HH:mm")
                days = period.get("weeks")
                if proposed["executeCycleType"] == 1 and not days:
                    raise ScheduleWriteError(f"Weekly {where} has no weekdays")
                if days is not None and (
                    not isinstance(days, list) or not all(type(day) is int and 1 <= day <= 7 for day in days)
                ):
                    raise ScheduleWriteError(f"{where} has invalid weekdays. Expected a list of integers from 1 to 7")
                try:
                    limit = float(period["chargeLimit"])
                except (KeyError, TypeError, ValueError, OverflowError) as err:
                    raise ScheduleWriteError(
                        f"{where} has no valid chargeLimit; repair it in the "
                        "AlphaESS app or via the schedule entities"
                    ) from err
                if not PERIODIC_MIN_CHARGE_LIMIT <= limit <= PERIODIC_MAX_CHARGE_LIMIT:
                    raise ScheduleWriteError(
                        f"{where} has chargeLimit {limit}; the periodic "
                        "API accepts 10-100 and the value was not changed silently"
                    )
                try:
                    raw_power = period["chargePower"]
                    if isinstance(raw_power, bool):
                        raise TypeError
                    power = float(raw_power)
                except (KeyError, TypeError, ValueError, OverflowError) as err:
                    raise ScheduleWriteError(
                        f"{where} has no valid chargePower; sending it "
                        "would create an accepted but inert schedule. Set its "
                        "power in the AlphaESS app (or the Power entities for "
                        "periods 1-2) and retry"
                    ) from err
                if not math.isfinite(power) or power <= 0:
                    raise ScheduleWriteError(
                        f"{where} has non-positive chargePower {power}; sending it "
                        "would create an accepted but inert schedule. Set its "
                        "power in the AlphaESS app (or the Power entities for "
                        "periods 1-2) and retry"
                    )
                if not power.is_integer():
                    raise ScheduleWriteError(
                        f"{where} has non-integral chargePower {power}; "
                        "the periodic API accepts whole watts"
                    )
                # Home Assistant NumberEntity values arrive as floats. The
                # upstream contract requires a JSON integer for chargePower.
                period["chargePower"] = int(power)

    async def _safe_async_apply_schedule(
        self,
        serial: str,
        *,
        charge: dict[str, Any] | None = None,
        discharge: dict[str, Any] | None = None,
        clear_all: bool = False,
        window_start: datetime | None = None,
    ) -> None:
        """Apply an immediate action independently of any pending draft."""
        if charge is None and discharge is None:
            return
        lock = self._schedule_locks.setdefault(serial, asyncio.Lock())
        async with lock:
            try:
                await self._safe_async_apply_schedule_locked(
                    serial,
                    charge=charge,
                    discharge=discharge,
                    expected_periodic=None,
                    clear_all=clear_all,
                    window_start=window_start,
                )
            except (Exception, asyncio.CancelledError):
                # Even a rejected command can have read a changed schedule.
                if serial in self._unpublished_schedules:
                    self._publish_schedule_view(serial)
                raise
            # A queued Apply still needs this transaction's committed values.
            self._rebase_open_schedule_draft(serial)
            self._publish_schedule_view(serial)

    async def _safe_async_apply_schedule_locked(
        self,
        serial: str,
        *,
        charge: dict[str, Any] | None,
        discharge: dict[str, Any] | None,
        expected_periodic: dict[str, Any] | None,
        expected_legacy: dict[str, dict[str, Any]] | None = None,
        clear_all: bool = False,
        window_start: datetime | None = None,
    ) -> None:
        """Read, conflict-check and write the schedule while holding the lock."""
        profile = self._require_schedule_writes(serial)
        if expected_periodic is not None or expected_legacy is not None:
            self._check_draft_conflict(serial)
        periodic_current: dict[str, Any] | None = None
        periodic_error: Exception | None = None
        was_legacy_override = (
            self.get_periodic_read_state(serial) == PERIODIC_READ_EMPTY
            and self._should_read_legacy_schedule(serial)
        )
        if (
            serial not in self._periodic_write_denied
            and self._periodic_readable.get(serial) is not False
        ):
            try:
                periodic_current = await self._read_current_periodic_schedule(serial)
            except ScheduleWriteError as err:
                self._note_periodic_read_error(serial, err)
                periodic_error = err
            except Exception as err:
                periodic_error = err
            if was_legacy_override or isinstance(periodic_error, _EmptyPeriodicSchedule):
                self._publish_schedule_view(serial)

        if periodic_current is None:
            fresh_legacy_override = (
                isinstance(periodic_error, _EmptyPeriodicSchedule)
                and self._should_read_legacy_schedule(serial)
            )
            if fresh_legacy_override or (
                self._periodic_readable.get(serial) is False
                and self._should_read_legacy_schedule(serial)
            ):
                if expected_periodic is not None or serial in self._legacy_review_required or (
                    was_legacy_override and not fresh_legacy_override
                ):
                    raise ScheduleConflictError(
                        "The periodic schedule is no longer available for this "
                        "system. Discard any draft and review the legacy settings "
                        "after the next poll. Nothing was changed"
                    )
                await self._apply_legacy_backup_locked(
                    serial,
                    profile=profile,
                    charge=charge,
                    discharge=discharge,
                    expected_legacy=expected_legacy,
                )
                return
            if serial in self._periodic_write_denied:
                raise ScheduleWriteError(
                    "Schedule control requires the AlphaESS periodic schedule "
                    "API (setTimeChargeBySn), whose writes AlphaESS refuses "
                    "for this system (6017 No operation permissions); ask "
                    "AlphaESS to enable the timed charge/discharge "
                    "permission. Nothing was changed"
                )
            if isinstance(periodic_error, _EmptyPeriodicSchedule):
                raise periodic_error
            if expected_periodic is not None:
                raise ScheduleWriteError(
                    "The periodic schedule used to open this draft can no longer "
                    "be read; nothing was changed"
                ) from periodic_error
            detail = f": {periodic_error}" if periodic_error else ""
            raise ScheduleWriteError(
                f"The current periodic schedule could not be read safely{detail}; "
                "nothing was changed"
            ) from periodic_error

        if expected_legacy is not None or was_legacy_override:
            # The draft was opened against the backup stores, but the system
            # now answers on the periodic API. The base it was edited from
            # describes a different resource.
            raise ScheduleConflictError(
                "The periodic schedule API became available after the legacy "
                "schedule was selected. Discard any draft, review the fresh "
                "values, and try again"
            )
        if clear_all:
            raise ScheduleWriteError(
                "AlphaESS does not provide a verified way to clear the "
                "periodic schedule because both period lists must stay "
                "non-empty; nothing was changed"
            )

        if expected_periodic is not None and periodic_current != expected_periodic:
            raise ScheduleConflictError(
                "The AlphaESS periodic schedule changed after this draft was opened. "
                "Discard the draft, review the fresh values, and try again"
            )

        periodic_proposed, shifted = self._patch_periodic_schedule(
            serial, periodic_current, charge=charge, discharge=discharge,
            window_start=window_start,
        )

        enable = self._resolve_periodic_enable(serial, charge, discharge)
        if enable is None:
            raise ScheduleWriteError(
                "Home Assistant does not know whether scheduled charging and "
                "discharging should be enabled: getTimeChargeBySn reports 0 for "
                "both whatever the inverter is doing. Set the Scheduled Charging and "
                "Scheduled Discharging switches once so there is something "
                "truthful to send, or turn on 'Assume scheduled charging and "
                "discharging are enabled when unknown' in the integration "
                "options; nothing was written"
            )

        if (
            periodic_proposed == periodic_current
            and enable == self._periodic_enable_sent.get(serial)
        ):
            _LOGGER.debug(
                "Periodic schedule for %s already matches the requested values",
                serial,
            )
            return

        # Track dispatch inside the API queue. Cancellation or a cooldown
        # while waiting for the first attempt (or a 6053 retry) changes nothing.
        dispatched = False

        @wraps(self.api.setTimeChargeBySn, assigned=("__name__",), updated=())
        async def post(**payload: Any) -> Any:
            nonlocal dispatched
            dispatched = True
            try:
                return await self.api.setTimeChargeBySn(**payload)
            except AlphaESSApiError:
                dispatched = False  # The server explicitly refused this attempt.
                raise

        try:
            await self._call_cloud_api(
                post,
                expected_profile=profile,
                sysSn=serial,
                executeCycleType=periodic_proposed["executeCycleType"],
                chargeTimeList=periodic_proposed["chargeTimeList"],
                dischargeTimeList=periodic_proposed["dischargeTimeList"],
                **enable,
            )
        except AlphaESSApiError as err:
            if err.code == PERIODIC_NOT_ENTITLED:
                self._periodic_write_denied.add(serial)
                _LOGGER.info(
                    "%s is not entitled to periodic schedule writes: %s",
                    serial, describe_api_error(err),
                )
            elif err.code == PERIODIC_OVERLAP:
                _LOGGER.warning(
                    "AlphaESS returned generic set-failed for periodic schedule %s "
                    "(%s). Overlap is one possible cause. Charge %s, discharge %s",
                    serial, describe_api_error(err),
                    _format_periods(periodic_proposed["chargeTimeList"]),
                    _format_periods(periodic_proposed["dischargeTimeList"]),
                )
            else:
                _LOGGER.warning(
                    "Periodic schedule write for %s rejected with %s",
                    serial, describe_api_error(err),
                )
            self._publish_schedule_view(serial)
            raise ScheduleWriteError(
                f"The periodic schedule for {serial} was not updated: "
                f"{describe_api_error(err)}"
            ) from err
        except ScheduleConflictError:
            self._publish_schedule_view(serial)
            raise
        except asyncio.CancelledError:
            if dispatched:
                self._invalidate_uncertain_flags(serial, enable)
                self._publish_schedule_view(serial)
            raise
        except Exception as err:
            if not dispatched or isinstance(err, AlphaESSRateLimited) or (
                isinstance(err, aiohttp.ClientResponseError) and 400 <= err.status < 500
            ):
                raise ScheduleWriteError(f"The periodic schedule was not updated: {err}") from err
            # The POST may have been stored before the response was lost.
            self._invalidate_uncertain_flags(serial, enable)
            _LOGGER.warning("Periodic schedule write failed for %s: %s", serial, err)
            self._publish_schedule_view(serial)
            raise ScheduleWriteUnknownError(
                f"The periodic schedule write for {serial} has an unknown "
                f"outcome: {err}. Check the AlphaESS app before retrying"
            ) from err

        self._periodic_schedules[serial] = deepcopy(periodic_proposed)
        # Only advance from the exact state the draft was opened against.
        # Otherwise the fresh read includes an app edit that Apply must see.
        if self._schedule_draft_base_periodic.get(serial) == periodic_current:
            # An immediate service never consumes draft fields. Apply consumes
            # only the values submitted before the API calls started.
            submitted = {"charge": charge, "discharge": discharge} if expected_periodic is not None else {}
            for side, fields in shifted.items():
                dirty = self._schedule_draft_dirty[serial][side] & fields
                applied = submitted.get(side) or {}
                draft = self._schedule_drafts[serial][side]
                if any(key not in applied or draft[key] != applied[key] for key in dirty):
                    self._schedule_draft_conflicts[serial] = "draft_periods_changed"
                    break
            else:
                self._schedule_draft_base_periodic[serial] = deepcopy(periodic_proposed)
        self._periodic_enable_intent[serial] = dict(enable)
        self._periodic_enable_sent[serial] = dict(enable)
        self._reserve_veto.discard(serial)
        self._record_write_guard(serial, enable)
        _LOGGER.info(
            "Wrote periodic schedule for %s - enable %s, charge: %s, discharge: %s",
            serial,
            enable,
            periodic_proposed["chargeTimeList"],
            periodic_proposed["dischargeTimeList"],
        )

    async def _apply_legacy_backup_locked(
        self,
        serial: str,
        *,
        profile: str,
        charge: dict[str, Any] | None,
        discharge: dict[str, Any] | None,
        expected_legacy: dict[str, dict[str, Any]] | None,
    ) -> None:
        """Read-modify-write the legacy backup stores.

        An established 6017 backup can update a single independent store.
        For null overrides and after failed reads, refresh both together.
        Charge and discharge are two separate full-replacement stores here,
        so a two-sided change can partially fail; that surfaces as a
        SchedulePartialWriteError naming what already landed.
        """
        power_fields = {"chargePower1", "chargePower2"}
        if any(
            changes and power_fields.intersection(changes)
            for changes in (charge, discharge)
        ):
            raise ScheduleWriteError(
                "Per-period power exists only in the periodic schedule API, "
                "which AlphaESS has not enabled for this system; the legacy "
                "backup endpoints have no power field. Nothing was changed"
            )

        legacy_changes = {"charge": charge, "discharge": discharge}

        # Invalidate any poll snapshot that started before this transaction.
        self._mark_schedule_write(serial)
        legacy_current: dict[str, dict[str, Any]] = {}
        require_both = (
            self.get_periodic_read_state(serial) == PERIODIC_READ_EMPTY
            or serial in self._legacy_refresh_required
        )
        for side, method in (
            ("charge", self.api.getChargeConfigInfo),
            ("discharge", self.api.getDisChargeConfigInfo),
        ):
            if not require_both and not legacy_changes[side]:
                continue
            try:
                legacy_current[side] = self._normalise_legacy_side(
                    side, await self._call_cloud_api(method, serial)
                )
            except Exception as err:
                self._expire_legacy_override(serial)
                self._publish_schedule_view(serial)
                if isinstance(err, ScheduleWriteError):
                    raise
                raise ScheduleWriteError(
                    f"The full current legacy {side} configuration could not be "
                    f"read: {err}; nothing was changed"
                ) from err

        # Keep the draft's baseline separate from the freshly read view.
        # Discard must immediately expose these values even on a conflict.
        cached = self._legacy_schedules.setdefault(serial, {})
        if any(cached.get(side) != current for side, current in legacy_current.items()):
            self._unpublished_schedules.add(serial)
        cached.update(deepcopy(legacy_current))
        self._legacy_refresh_required.discard(serial)
        if expected_legacy is not None:
            for side, current in legacy_current.items():
                if legacy_changes[side] and current != expected_legacy.get(side):
                    raise ScheduleConflictError(
                        f"The AlphaESS legacy {side} schedule changed after this "
                        "draft was opened. Discard the draft, review the fresh "
                        "values, and try again"
                    )

        legacy_proposed = {
            side: self._normalise_legacy_side(
                side, {**legacy_current[side], **legacy_changes[side]},
            )
            for side in legacy_current if legacy_changes[side]
        }

        satisfied: set[str] = set()
        outcome_unknown: set[str] = set()
        errors: dict[str, Exception] = {}
        for side in ("charge", "discharge"):
            if side not in legacy_proposed:
                continue
            if legacy_proposed[side] == legacy_current[side]:
                satisfied.add(side)
                self._legacy_schedules.setdefault(serial, {})[side] = deepcopy(
                    legacy_current[side]
                )
                _LOGGER.debug(
                    "Legacy %s schedule for %s already matches the requested values",
                    side, serial,
                )
                continue
            try:
                self._mark_schedule_write(serial)
                if side == "charge":
                    await self._async_write_legacy_charge(serial, legacy_proposed[side], profile)
                else:
                    await self._async_write_legacy_discharge(serial, legacy_proposed[side], profile)
                satisfied.add(side)
                self._unpublished_schedules.add(serial)
                self._legacy_schedules.setdefault(serial, {})[side] = deepcopy(
                    legacy_proposed[side]
                )
                # Compare each independent store before advancing it, even
                # when the other side of this operation subsequently fails.
                base = self._schedule_draft_base_legacy.get(serial)
                if base is not None and base.get(side) == legacy_current[side]:
                    base[side] = deepcopy(legacy_proposed[side])
            except Exception as err:
                errors[side] = err
                if not isinstance(err, (AlphaESSApiError, ScheduleConflictError)):
                    outcome_unknown.add(side)

        if errors:
            self._publish_schedule_view(serial)
        if errors and satisfied:
            landed = ", ".join(sorted(satisfied))
            failed = "; ".join(f"{side}: {err}" for side, err in errors.items())
            error_type = (
                SchedulePartialWriteUnknownError
                if outcome_unknown
                else SchedulePartialWriteError
            )
            failure_state = (
                "had an unknown outcome" if outcome_unknown else "failed"
            )
            raise error_type(
                f"The legacy {landed} schedule for {serial} matches the "
                f"requested values, but the other write {failure_state} "
                f"({failed}). Check the AlphaESS app before retrying"
            ) from next(iter(errors.values()))
        if errors:
            error = next(iter(errors.values()))
            error_type = (
                ScheduleWriteUnknownError if outcome_unknown else ScheduleWriteError
            )
            outcome = (
                "No schedule store is known to have accepted the change"
                if outcome_unknown
                else "No AlphaESS schedule store accepted the change"
            )
            raise error_type(f"{outcome} for {serial}: {error}") from error

    def enable_staged_startup(self, *, discovery_error: Exception | None = None) -> None:
        """Publish live telemetry before gathering settings and accessories."""
        self.startup_pending = True
        self._discovery_error = discovery_error

    async def async_complete_startup(self) -> None:
        """Finish setup through Core's refresh lock, failure handling and listeners.

        A manual or scheduled refresh can consume the remaining work first.
        The entry owns the background task and cancels it on unload.
        """
        if self._startup_units is None or self._startup_task is not None:
            return
        self._startup_task = asyncio.current_task()
        try:
            # At most two publications per inverter, then one for settings.
            # Bound the loop even if Core is stopping and skips refreshes.
            for _ in range(2 * len(self._startup_readings) + 1):
                await self.async_refresh()
                if self._startup_units is None or not self.last_update_success:
                    break
        finally:
            self._startup_task = None

    def defers_currency(self, serial: str) -> bool:
        """Only a successful summary can establish the site's monetary unit."""
        data = self.data.get(serial, {})
        return not (data.get(AlphaESSNames.CurrencyCode) or data.get("Currency"))

    def _backed_off(self, serial: str) -> bool:
        """Retry on the first opportunity at or after this inverter's deadline."""
        return self._poll_tick_count < self._retry_poll_tick.get(serial, 0)

    def _record_connectivity(self, serial: str, connected: bool) -> None:
        """A healthy sibling must never make this inverter's readings look current."""
        self._cloud_by_serial[serial] = connected
        self._inverter_error_count[serial] = (
            0 if connected else self._inverter_error_count.get(serial, 0) + 1
        )
        if connected:
            self._retry_poll_tick.pop(serial, None)
        else:
            self._power_fresh[serial] = False
            if self._inverter_error_count[serial] >= self._ERROR_BACKOFF_THRESHOLD:
                # Provisional until every system in this poll has answered.
                self._retry_poll_tick[serial] = self._poll_tick_count + self._ERROR_BACKOFF_CYCLES

    def _mark_cloud_unavailable(self) -> None:
        """Invalidate every system without counting an account failure against each one."""
        self.cloud_available = False
        # Retry every inverter together on recovery, including those that were
        # already backed off. The separate server Retry-After deadline still applies.
        self._retry_poll_tick.clear()
        self._last_full_poll = None
        for serial in self.data:
            self._cloud_by_serial[serial] = self._power_fresh[serial] = False

    def _finish_telemetry_poll(self) -> dict[str, dict[str, Any]]:
        """Decide whether the entire account failed after all readings are in."""
        if not self.cloud_available:
            if self._transport_failure is not None or any(self.ip_address_map.values()):
                # The outer handler can reuse full-poll logger reads or fetch
                # fresh ones when a fast poll loses the cloud.
                raise self._transport_failure or UpdateFailed("No usable AlphaESS telemetry")
            self._mark_cloud_unavailable()
        return self._finalize_data()

    def _inverter_poll_failed(self, serial: str, unit: dict, error: Exception) -> None:
        """Keep the failed system identifiable while its siblings finish polling."""
        _LOGGER.warning("Error fetching data for %s: %s", serial, error)
        self._record_connectivity(serial, False)
        self.data[serial] = self.parser.parse_basic_info(unit)

    async def _read_channel(self, method, *args, on_error: Any = None) -> Any:
        """Isolate a timeout or malformed response to this endpoint."""
        try:
            return await self._read(method, *args, on_error=on_error)
        except (aiohttp.ClientError, OSError, ValueError) as err:
            # A gateway failure or unreadable HTTP body can affect every
            # channel. Only escalate it if no usable telemetry survives.
            if isinstance(err, (aiohttp.ClientError, OSError)) and not isinstance(err, AlphaESSRateLimited):
                self._transport_failure = err
            _LOGGER.debug("Failed to read %s: %s", self._endpoint_name(method), err)
            return on_error

    async def _fetch_power(self, serial: str, unit: dict, *, fast: bool = False) -> None:
        """Record freshness only for a new, usable sample."""
        sample_time = None
        if unit.get("minv") in LOWER_INVERTER_API_CALL_LIST:
            if fast:
                return
            samples = await self._read_channel(self.api.getOneDayPowerBySn, serial, query_date(self.entry, serial))
            unit["LimitedSOC"], sample_time = _latest_soc(samples, inverter_zone(self.entry, serial))
        else:
            power = await self._read_channel(self.api.getLastPowerData, serial)
            unit["LastPower"] = self.parser.parse_power_data(power) if isinstance(power, dict) and power else None

        self._power_fresh[serial] = self._has_power(unit)
        if self._power_fresh[serial]:
            # Poll scheduling uses receipt time. History samples have their own clock.
            self._last_power_update[serial] = dt_util.now(UTC)
            self._power_sample_time[serial] = sample_time

    def _validated_summary(self, serial: str, summary: dict, day: str, status: dict) -> dict:
        """Check the unit and day before accepting either income or a currency fallback."""
        currency = self._income_currency.get(serial)
        candidates = currency_candidates(summary.get("moneyType"))
        if len(candidates) == 1:
            status["Reported Income Currency"] = candidates[0]
        if currency and candidates == [currency]:
            self._currency_conflicts.discard(serial)
        elif currency and candidates and currency not in candidates:
            self._currency_conflicts.add(serial)

        if serial in self._currency_conflicts:
            # Missing currency or an ambiguous symbol cannot resolve a known
            # conflict. Keep generation and other non-monetary readings usable.
            status[SUMMARY_READ_ISSUE] = "currency_mismatch"
            summary = {**summary, "totalIncome": None, "todayIncome": None}
        elif (income := self.data_processor.measurement(summary, "todayIncome")) is not None:
            # A repeated nonzero amount may belong to yesterday. Save it before
            # withholding it so a restart cannot count it again.
            prior = self._last_income_sample.get(serial)
            carried = prior is not None and prior[0] != day and prior[1] == income != 0
            if carried and self.entry is not None:
                async_save_income(self.hass, self.entry, {serial: prior})
            if carried or day != query_date(self.entry, serial) or not async_accept_energy_day(
                self.hass, self.entry, serial, day, day, cycles_key=INCOME_CYCLES,
            ):
                summary = {**summary, "todayIncome": None}
                status[SUMMARY_READ_ISSUE] = "awaiting_summary"
            else:
                self._last_income_sample[serial] = day, income

        # On a fresh load prefer the last confirmed unit to HA's default,
        # but let a new explicit code or incompatible symbol select its own unit.
        saved = self.entry.data.get(INCOME_CURRENCIES, {}) if self.entry else {}
        previous = saved.get(serial)
        fallback = previous if not candidates or previous in candidates else None
        values = self.parser.parse_summary_data(summary, fallback_currency=currency or fallback or self.hass.config.currency)
        if currency:
            # Keep the sensor and any delayed discovery on the original unit.
            values[AlphaESSNames.CurrencyCode] = values["Currency"] = currency
        elif code := values[AlphaESSNames.CurrencyCode]:
            self._income_currency[serial] = code
        # Never persist an inferred fallback, ambiguous symbol or conflict.
        reported = status.get("Reported Income Currency")
        if self.entry and reported and reported != previous and serial not in self._currency_conflicts:
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, INCOME_CURRENCIES: {**saved, serial: reported}},
            )
        return values

    async def _fetch_totals(self, serial: str, unit: dict, *, fast: bool = False) -> None:
        """Choose the installation's day at the time of the energy request."""
        day = query_date(self.entry, serial)
        energy = await self._read_channel(self.api.getOneDateEnergyBySn, serial, day, on_error=_READ_FAILED)
        counters = self.parser.parse_energy_data(energy) if isinstance(energy, dict) else None
        # Keep outcomes with the poll that produced the readings. A returned
        # object with incomplete fields is different from a failed request.
        status = unit["EnergyReads"] = {
            DAILY_READ_ISSUE: "daily_request_failed" if energy is _READ_FAILED else None,
        }
        # A date and status alone must not advance the persisted Recorder cycle.
        unit["OneDateEnergy"] = None
        if self.data_processor.has_measurement(counters) and async_accept_energy_day(
            self.hass, self.entry, serial, day, energy.get("theDate")
        ):
            unit["OneDateEnergy"] = counters
            if counters[AlphaESSNames.DailyEnergyDate] is not None:
                self._last_daily_update[serial] = dt_util.now(UTC)
        elif counters and (source := counters[AlphaESSNames.DailyEnergyDate]) and source <= day and (
            self.entry is not None and reset_time(self.entry, serial, source) is not None
        ):
            # A real date without any usable measurements must not move the
            # Recorder cycle or be described as a missing date.
            status[DAILY_READ_ISSUE] = "missing_or_invalid_counter"

        # The summary has no date. Refresh it once on this site's first turn
        # after midnight, even if the separate daily counter is still lagging.
        summary_day = query_date(self.entry, serial)
        previous_day = self.data.get(serial, {}).get(SUMMARY_DAY)
        if not fast or (previous_day is not None and previous_day != summary_day):
            summary = await self._read_channel(self.api.getSumDataForCustomer, serial, on_error=_READ_FAILED)
            status[SUMMARY_DAY] = summary_day
            status[SUMMARY_READ_ISSUE] = "summary_request_failed" if summary is _READ_FAILED else None
            status["Reported Income Currency"] = None
            unit["SumData"] = (
                self._validated_summary(serial, summary, summary_day, status)
                if isinstance(summary, dict) and summary else None
            )
            if self.data_processor.has_measurement(unit["SumData"]):
                self._last_summary_update[serial] = dt_util.now(UTC)

    async def _async_startup_read(
        self, unit: dict, *, publish_power: bool, resume: bool = False,
    ) -> bool:
        """Return True if this system's totals still need a background read."""
        serial = unit["sysSn"]
        try:
            # Reuse an earlier live sample without moving its timestamp.
            if not resume or ("LastPower" not in unit and "LimitedSOC" not in unit):
                await self._fetch_power(serial, unit)
                if publish_power and "LastPower" in unit and self._power_fresh[serial]:
                    self.data[serial].update(unit["LastPower"])
                    self.data[serial][DAILY_READ_ISSUE] = self.data[serial][SUMMARY_READ_ISSUE] = "starting"
                    self._record_connectivity(serial, True)
                    return True
            # Missing power may still leave usable energy, or a working sibling.
            await self._fetch_totals(serial, unit)
            self.data[serial] = self._parse_inverter_data(unit)
            self._record_connectivity(serial, self._has_telemetry(unit))
        except ConfigEntryAuthFailed:
            raise
        except Exception as error:
            self._inverter_poll_failed(serial, unit, error)
        return False

    async def _async_startup_telemetry(self, units: list[dict]) -> None:
        """Prioritise a single inverter or a unique local logger on a shared account."""
        candidates = units if len(units) == 1 else [
            unit for unit in units if self.ip_address_map.get(unit["sysSn"])
        ]
        primary = candidates[0] if len(candidates) == 1 else None
        if primary is not None and primary.get("minv") not in LOWER_INVERTER_API_CALL_LIST:
            # Keep the discovery order for diagnostics and device registration.
            self.data = {u["sysSn"]: self.parser.parse_basic_info(u) for u in units}
            units = [primary, *(u for u in units if u is not primary)]
        else:
            primary = None

        for unit in units:
            if await self._async_startup_read(unit, publish_power=unit is primary):
                # Only the first unit can take this path. It still needs totals.
                self._startup_readings = units
                break
        self.cloud_available = any(self._cloud_by_serial.get(sn, False) for sn in self.data)

    @staticmethod
    def _has_power(unit: dict) -> bool:
        """A valid zero is data. An otherwise empty object is not."""
        if unit.get("minv") in LOWER_INVERTER_API_CALL_LIST:
            return unit.get("LimitedSOC") is not None
        return DataProcessor.has_measurement(unit.get("LastPower"))

    @staticmethod
    def _has_telemetry(unit: dict) -> bool:
        """Test primary readings independently of schedule and charger permissions."""
        return (
            AlphaESSDataUpdateCoordinator._has_power(unit)
            or DataProcessor.has_measurement(unit.get("OneDateEnergy"))
            or DataProcessor.has_measurement(unit.get("SumData"))
        )

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Share discovery, error handling and full polls across both poll modes."""
        self._transport_failure = None
        completing = self._startup_units is not None
        local: dict[str, dict] | None = None
        if not completing:
            # A manual refresh may have finished startup while the background
            # task waited on Core's refresh lock. Do not poll everything twice.
            if self._startup_task is not None and self._startup_task is asyncio.current_task():
                return self.data
            self._poll_tick_count += 1

        try:
            if self._auth_failed:
                raise ConfigEntryAuthFailed("AlphaESS credentials rejected")
            if error := self._discovery_error:
                self._discovery_error = None
                raise error
            if completing:
                if self._startup_readings:
                    # Publish each sibling's live sample before its totals, too.
                    # Only consume finished work so cancellation is resumable.
                    if not await self._async_startup_read(
                        self._startup_readings[0], publish_power=True, resume=True,
                    ):
                        self._startup_readings.pop(0)
                    self.cloud_available = any(self._cloud_by_serial.get(sn, False) for sn in self.data)
                    return self._finalize_data()
                units = self._startup_units
            elif (
                self.alt_polling_mode and self._last_full_poll is not None
                and time_mod.monotonic() - self._last_full_poll < self._full_poll_interval.total_seconds()
            ):
                return await self._async_poll_fast()
            else:
                units = await self._async_get_ess_list()
                if units is None and self.data:
                    # Refused, e.g. 6026 "network is busy". That is not an unbind: keep polling known systems.
                    units = [{"sysSn": serial, "minv": data.get("Model")} for serial, data in self.data.items()]
                if units is not None and (
                    not isinstance(units, list) or any(not isinstance(unit, dict) for unit in units)
                ):
                    raise TypeError("getESSList returned an invalid response shape")
                by_serial = systems_by_serial(units)
                if by_serial is None:
                    # A malformed answer is not an authoritative unbind. Never
                    # publish old measurements as a successful fresh reading.
                    if self.startup_pending or any(self.ip_address_map.values()):
                        raise UpdateFailed("No valid AlphaESS discovery data")
                    self._mark_cloud_unavailable()
                    return self._finalize_data()
                self._prune_unbound_systems(set(by_serial))
                units = list(by_serial.values())

            if self.startup_pending and not completing and units:
                self._last_poll_type = "startup"
                await self._async_startup_telemetry(units)
                if not self.cloud_available:
                    raise self._transport_failure or UpdateFailed("No usable AlphaESS telemetry")
                self._startup_units = units
                return self._finalize_data()

            self._last_poll_type = "full" if self.alt_polling_mode else "normal"
            # Each logger has an independent target and does not consume the
            # cloud quota. Only merge replies after both sets of reads finish.
            local = {unit["sysSn"]: {} for unit in units if self.ip_address_map.get(unit["sysSn"])}
            if local:
                try:
                    async with asyncio.TaskGroup() as tasks:
                        tasks.create_task(self._fetch_per_inverter_local_data(local))
                        await self._async_poll_full(units)
                except* ConfigEntryAuthFailed as errors:
                    raise errors.exceptions[0] from None
                for serial, values in local.items():
                    if serial in self.data:
                        self.data[serial].update(values)
            else:
                await self._async_poll_full(units)
            self._startup_units = None
            self.startup_pending = False
            return self._finish_telemetry_poll()
        except ConfigEntryAuthFailed:
            self._auth_failed = True
            self._mark_cloud_unavailable()
            self._update_diagnostics()
            raise
        except Exception as error:
            _LOGGER.debug("AlphaESS poll failed: %s", error)
            self._mark_cloud_unavailable()
            self.startup_pending = False
            self._startup_units = None
            self._startup_readings.clear()
            return await self._fallback_to_local_data(error, local=local)

    async def _async_poll_full(self, units: list[dict]) -> None:
        """Read instantaneous power last so slow settings probes cannot age it out."""
        active = []
        for unit in units:
            serial = unit["sysSn"]
            if not self._backed_off(serial):
                active.append(unit)
            elif serial in self.data:
                # A skipped inverter gets no new cloud projection. Start with
                # discovery data so an empty logger reply expires its old fields.
                self.data[serial] = self.parser.parse_basic_info(unit)
        await self._async_refresh_periodic_schedules(active)
        pending: list[tuple[str, dict, int]] = []
        for unit in active:
            serial = unit["sysSn"]
            try:
                revision = self._schedule_write_revisions.get(serial, 0)
                inverter = await self._fetch_inverter_data(serial, unit)
                pending.append((serial, inverter, revision))
            except ConfigEntryAuthFailed:
                raise
            except Exception as error:
                self._inverter_poll_failed(serial, unit, error)

        # On the slow lane, each intervening call adds ten seconds. Group
        # samples at the end, but never re-read or re-date staged startup data.
        offset = self._power_sweep_offset % len(pending) if pending else 0
        for serial, inverter, revision in pending[offset:] + pending[:offset]:
            try:
                if not self.startup_pending:
                    await self._fetch_power(serial, inverter)
                values = self._parse_inverter_data(inverter)
                if self._should_read_legacy_schedule(serial):
                    self._cache_legacy_state(serial, inverter.get("LegacySchedule"), expected_revision=revision)
                self._overlay_schedule_view(serial, values)
                self.data[serial] = values
                if not self.startup_pending:
                    self._record_connectivity(serial, self._has_telemetry(inverter))
            except ConfigEntryAuthFailed:
                raise
            except Exception as error:
                self._inverter_poll_failed(serial, inverter, error)

        # Even just the power reads can exceed the freshness window for a
        # throttled fleet. Rotate only then, so a system is never always first.
        if not self.startup_pending:
            cutoff = dt_util.now(UTC) - 2 * self._full_poll_interval
            aged_out = any(
                self._power_fresh.get(sn) and self._last_power_update[sn] < cutoff
                for sn, _, _ in pending
            )
            self._power_sweep_offset = offset + 1 if aged_out else 0

        self.cloud_available = not units or any(
            self._cloud_by_serial.get(unit["sysSn"], False) for unit in active
        )
        if self.cloud_available:
            self._last_full_poll_utc = dt_util.utcnow().isoformat(timespec="seconds")
            self._last_full_poll = time_mod.monotonic()
            for unit in active:
                if self._cloud_by_serial.get(unit["sysSn"]):
                    self._last_full_by_serial[unit["sysSn"]] = self._last_full_poll_utc

    async def _async_poll_fast(self) -> dict[str, dict[str, Any]]:
        """Refresh one inverter, clearing failed channels instead of retaining old readings."""
        self._last_poll_type = "fast"
        # Read back acknowledged limits under the normal refresh lock. Leave
        # the power rotation alone even if several requests were coalesced.
        for target in tuple(self._ev_current_reads):
            self._ev_current_reads.discard(target)
            if self.has_ev_chargers(target) and self.inverter_cloud_available(target):
                current = await self._read_channel(self.api.getEvChargerCurrentsBySn, target)
                self.data[target][AlphaESSNames.evcurrentsetting] = self.parser.ev_current(current)
        pending, self._ev_status_reads = self._ev_status_reads, {}
        serials = list(self.data)
        if not serials:
            return self._finalize_data()
        serial = serials[self._fast_poll_index % len(serials)]
        self._fast_poll_index += 1
        # The rotating inverter already gets a status read for every charger.
        for target, chargers in pending.items():
            if target != serial and target in self.data and self.inverter_cloud_available(target):
                await self._fetch_fast_ev(target, chargers)
        if self._backed_off(serial):
            return self._finalize_data()

        values = self.data[serial]
        unit = {"minv": values.get("Model")}
        await self._fetch_totals(serial, unit, fast=True)
        await self._fetch_fast_ev(serial)
        await self._fetch_power(serial, unit, fast=True)
        if unit["minv"] not in LOWER_INVERTER_API_CALL_LIST:
            for key in self.parser.parse_power_data({}):
                values.pop(key, None)
            for key in EV_CONNECTOR_POWER_KEYS:
                values.pop(key, None)
            if unit["LastPower"]:
                values.update(unit["LastPower"])
        for key in self.parser.parse_energy_data({}):
            values.pop(key, None)
        if unit["OneDateEnergy"]:
            values.update(unit["OneDateEnergy"])
        if "SumData" in unit:
            # Expire yesterday even if the rollover read failed. Retain
            # lifetime totals on a failed fast read until the next full poll.
            values.pop(AlphaESSNames.TodayIncome, None)
            values.pop(AlphaESSNames.TodayGeneration, None)
            values.update(unit["SumData"] or {})
        values.update(unit["EnergyReads"])

        self._record_connectivity(serial, self._has_telemetry(unit))
        self.cloud_available = any(self._cloud_by_serial.get(sn, True) for sn in serials)
        return self._finish_telemetry_poll()

    def _update_diagnostics(self) -> None:
        """Write poll diagnostic data into each inverter's data dict."""
        now = dt_util.now(UTC)
        max_sample_age = 2 * max(_STORION_SAMPLE_INTERVAL, self._full_poll_interval)
        for serial in self.data:
            values = self.data[serial]
            values[LAST_DAILY_UPDATE] = self._last_daily_update.get(serial)
            values[LAST_SUMMARY_UPDATE] = self._last_summary_update.get(serial)
            # A sibling can cross midnight before its next turn. Also cover a
            # full poll that started before midnight and finished afterwards.
            if (day := values.get(SUMMARY_DAY)) and day != query_date(self.entry, serial):
                values.pop(AlphaESSNames.TodayIncome, None)
                values.pop(AlphaESSNames.TodayGeneration, None)
                values[SUMMARY_READ_ISSUE] = "awaiting_summary"
            last_power = self._last_power_update.get(serial)
            sample_time = self._power_sample_time.get(serial)
            self.data[serial]["Last Successful Power Update"] = sample_time or last_power
            self.data[serial]["Telemetry Stale"] = (
                not self._power_fresh.get(serial, False) or last_power is None
                or now - last_power > 2 * self._full_poll_interval
                or (sample_time is not None and now - sample_time > max_sample_age)
            )
            self.data[serial]["Inverter Cloud Connectivity"] = self.inverter_cloud_available(serial)
            if self.startup_pending and serial not in self._cloud_by_serial:
                # The sibling has not been polled yet. Do not fire offline or
                # stale-data automations before the first real attempt.
                self.data[serial]["Telemetry Stale"] = None
                self.data[serial]["Inverter Cloud Connectivity"] = None
            self.data[serial][AlphaESSNames.PollMode] = "alt" if self.alt_polling_mode else "normal"
            self.data[serial][AlphaESSNames.LastPollType] = self._last_poll_type
            self.data[serial][AlphaESSNames.LastFullPoll] = self._last_full_by_serial.get(serial, "never")
            self.data[serial][AlphaESSNames.PollTickCount] = self._poll_tick_count
            self.data[serial][AlphaESSNames.PeriodicScheduleRead] = (
                self.get_periodic_read_state(serial)
            )

    def _schedule_control_status(self, serial: str) -> str:
        """Describe editing availability, without predicting a future Apply."""
        if serial in self._schedule_draft_conflicts:
            return self._schedule_draft_conflicts[serial]
        if serial in self._periodic_write_denied:
            return "write_permission_denied"
        if self.can_stage_schedule(serial):
            return "legacy_ready" if self.is_legacy_backup_active(serial) else "ready"
        if self._should_read_legacy_schedule(serial):
            return "legacy_settings_incomplete"
        if self.get_periodic_read_state(serial) == PERIODIC_READ_EMPTY:
            return "no_schedule_data"
        return "schedule_not_verified"

    def _reserve_control_status(self, serial: str) -> str:
        """Explain a missing reserve without treating a zero GET as confirmation."""
        if self.backup_reserve_value(serial) is not None:
            return "ready"
        reads = self._raw_responses.get(serial, {})
        if self.reserve_veto_active(serial) or any(
            isinstance(payload := reads.get(endpoint, {}).get("response"), dict)
            and payload.get(flag) == 1
            for endpoint, flag in (
                ("getTimeChargeBySn", "gridChargeCycle"),
                ("getTimeChargeBySn", "ctrDisCycle"),
                ("getChargeConfigInfo", "gridCharge"),
                ("getDisChargeConfigInfo", "ctrDis"),
            )
        ):
            return "timers_enabled_or_unconfirmed"
        return "reserve_not_verified"

    def control_diagnostics(self, serial: str, *, completing_poll: bool = False) -> dict[str, str | None]:
        """Stable attributes for the connectivity diagnostic, with no API calls."""
        profile = self.control_profile(serial)
        if profile not in CONTROL_PROFILES:
            profile = None
        if self.startup_pending:
            schedule = reserve = "starting"
        elif profile is None or serial not in self.data:
            schedule = reserve = "not_configured"
        elif not self.inverter_cloud_available(serial) or (not completing_poll and not self.last_update_success):
            schedule = reserve = "cloud_unavailable"
        elif profile in _TIMED_SCHEDULE_PROFILES:
            schedule = self._schedule_control_status(serial)
            reserve = "timed_schedule_profile"
        elif profile == PROFILE_SELF_CONSUMPTION_RESERVE:
            schedule = "reserve_only_profile"
            reserve = self._reserve_control_status(serial)
        else:
            schedule = reserve = "read_only_profile"
        return {"control_profile": profile, "schedule_status": schedule, "backup_reserve_status": reserve}

    def schedule_diagnostics(self, serial: str, *, completing_poll: bool = False) -> dict[str, Any]:
        """Return everything needed to explain a schedule state from a report.

        Every field here answers a question that has cost a round trip with a
        tester: which store governs, why controls are unavailable, what the two
        write-only enable flags were last set to, and what the stores actually
        held at the time. It must never raise - a diagnostics download is often
        the only thing a user can still produce.
        """
        draft = self._schedule_drafts.get(serial)
        dirty = self._schedule_draft_dirty.get(serial) or {}
        can_stage = self.can_stage_schedule(serial)
        now = time_mod.monotonic()

        def _cooldown(store: dict[str, float]) -> float | None:
            started = store.get(serial)
            return None if started is None else round(now - started, 1)

        if self.has_periodic_schedule_snapshot(serial):
            governing_store = "periodic"
        elif self.is_legacy_backup_active(serial):
            governing_store = (
                "legacy-override" if self.get_periodic_read_state(serial) == PERIODIC_READ_EMPTY
                else "legacy-backup"
            )
        else:
            governing_store = "none"

        return {
            "governing_store": governing_store,
            "periodic_read": self.get_periodic_read_state(serial),
            **self.control_diagnostics(serial, completing_poll=completing_poll),
            "periodic_write_denied": serial in self._periodic_write_denied,
            "capabilities": {
                "working_mode": "unavailable_through_openapi",
                "recorded_schedule_flags_enabled": (
                    self.recorded_schedule_flags_enabled(serial)
                ),
                "can_stage_schedule": can_stage,
                "can_modify_time_controls": can_stage,
                "can_reset_schedule": self.can_reset_schedule(serial),
                "assume_schedule_flags_enabled": self.assume_schedule_flags_enabled,
            },
            # Write-only on the periodic API: the read reports 0 for both
            # whatever the inverter is set to, so this record is the only
            # answer there is, and an absent one blocks every write.
            "enable_intent": self._periodic_enable_intent.get(serial),
            "enable_last_sent": self._periodic_enable_sent.get(serial),
            "reserve_veto": self.reserve_veto_active(serial),
            "periodic_snapshot": self._periodic_schedules.get(serial),
            "legacy_snapshot": self._legacy_schedules.get(serial),
            "draft": None if draft is None else {
                "dirty": {side: sorted(fields) for side, fields in dirty.items()},
                "revision": self._schedule_draft_revisions.get(serial, 0),
                "source_changed": self._schedule_draft_conflicts.get(serial) == "draft_source_changed",
                "periods_changed": self._schedule_draft_conflicts.get(serial) == "draft_periods_changed",
                "apply_in_progress": serial in self._schedule_apply_in_progress,
                "staged": draft,
            },
            "number_settings": self.number_settings.get(serial),
            "seconds_since_last_charge_write": _cooldown(self.last_charge_update),
            "seconds_since_last_discharge_write": _cooldown(self.last_discharge_update),
            "consecutive_poll_errors": self._inverter_error_count.get(serial, 0),
        }

    def api_diagnostics(self) -> dict[str, Any]:
        """Return how the client is currently pacing and answering."""
        return {
            "fast_api_lane": self._fast_api_lane,
            "call_interval_seconds": self._call_interval(),
            "shortened_read_waits": self._shortened_waits,
            "startup_power_timing": self._startup_power_timing,
            "read_wait_saved_seconds": round(self._read_wait_saved, 3),
            "min_read_gap_seconds": self._min_read_gap,
            "min_read_start_interval_seconds": self._min_read_interval,
            "throttle_multiplier": self.throttle_multiplier,
            "last_poll_type": self._last_poll_type,
            "last_full_poll": self._last_full_poll_utc or "never",
            "poll_tick_count": self._poll_tick_count,
        }

    def get_periodic_read_state(self, serial: str) -> str:
        """Return whether the periodic schedule can be read on this account.

        "readable" - getTimeChargeBySn returns a schedule. "unreadable" - it is
        rejected with 6017. "no_schedule_data" - the API returned null for
        all five schedule fields. "unknown" - no conclusive response yet.

        Five nulls can select legacy controls only through the per-inverter
        override and fresh, valid two-slot settings.
        """
        readable = self._periodic_readable.get(serial)
        if readable is None:
            if serial in self._periodic_readable:
                return PERIODIC_READ_EMPTY
            return PERIODIC_READ_UNKNOWN
        return PERIODIC_READ_OK if readable else PERIODIC_READ_UNAVAILABLE

    def _finalize_data(self) -> dict[str, dict[str, Any]]:
        """Write diagnostics and return a shallow per-serial copy of the data.

        Returning fresh dict objects each cycle ensures listeners comparing
        old/new data never see the same mutated reference.
        """
        # Only now does the published data reflect every inverter's new EV list.
        self._pending_ev_targets.clear()
        for serial in self._legacy_review_required.intersection(self.data):
            if len(self._legacy_schedules.get(serial, {})) == 2:
                self._legacy_review_required.discard(serial)
                self._unpublished_schedules.add(serial)
        # A command may also have refreshed a snapshot after this poll built
        # that inverter's data. Publish the latest view before allowing edits.
        for serial in self._unpublished_schedules.intersection(self.data):
            self._overlay_schedule_view(serial, self.data[serial])
        self._unpublished_schedules.clear()
        self._update_diagnostics()
        published = {serial: dict(values) for serial, values in self.data.items()}
        self._diagnostics_data_snapshot = deepcopy(published)
        self._diagnostics_api_snapshot = deepcopy(self.api_diagnostics())
        # Core updates last_update_success only after this successful poll returns.
        self._diagnostics_schedule_snapshot = {
            serial: deepcopy(self.schedule_diagnostics(serial, completing_poll=True))
            for serial in published
        }
        return published

    def diagnostics_data_snapshot(self) -> dict[str, dict[str, Any]]:
        """Return one complete published cycle for a diagnostics download."""
        return deepcopy(
            self.data
            if self._diagnostics_data_snapshot is None
            else self._diagnostics_data_snapshot
        )

    def diagnostics_api_snapshot(self) -> dict[str, Any]:
        """Return API pacing metadata from the same completed poll cycle."""
        if self._diagnostics_api_snapshot is None:
            return self.api_diagnostics()
        return deepcopy(self._diagnostics_api_snapshot)

    def diagnostics_schedule_snapshot(self) -> dict[str, dict[str, Any]]:
        """Return schedule diagnostics from the same completed poll cycle."""
        if self._diagnostics_schedule_snapshot is None:
            return {
                serial: deepcopy(self.schedule_diagnostics(serial))
                for serial in self.data
            }
        return deepcopy(self._diagnostics_schedule_snapshot)

    def _ev_targets(self, serial: str) -> set[str]:
        """Prefer the latest charger inventory while a full poll is in progress."""
        if serial in self._pending_ev_targets:
            return self._pending_ev_targets[serial]
        targets = set(self.extra_chargers.get(serial, {}))
        if primary := self.data.get(serial, {}).get(AlphaESSNames.evchargersn):
            targets.add(primary)
        return targets

    def has_ev_chargers(self, serial: str) -> bool:
        """Household controls require at least one unambiguous charger."""
        return any(self.has_ev_charger(serial, sn) for sn in self._ev_targets(serial))

    def has_ev_charger(self, serial: str, ev_serial: str) -> bool:
        """Require one owner across both published and in-flight charger lists."""
        if ev_serial not in self._ev_targets(serial):
            return False
        key = ev_serial.upper()
        return key not in self._ev_reserved_serials and not any(
            key in claims for other, claims in self._ev_claims.items() if other != serial
        )

    async def _read_ev_status(self, serial: str, ev_serial: str) -> Any:
        """A malformed envelope in the client must not hide a sibling charger."""
        try:
            return await self._read_channel(self.api.getEvChargerStatusBySn, serial, ev_serial)
        except (AttributeError, KeyError, TypeError):
            _LOGGER.debug("Invalid AlphaESS EV status response", exc_info=True)
            return None

    def _ev_configs(self, serial: str, payload: Any) -> dict[str, dict]:
        """Accept only unambiguous charger identities, preserving the API spelling."""
        known = self.charger_spellings.setdefault(serial, {})
        candidates: dict[str, dict] = {}
        ambiguous: set[str] = set()
        claims: set[str] = set()
        complete = True
        rows = payload if isinstance(payload, list) else [payload]
        for row in rows:
            sn = row.get("evchargerSn") if isinstance(row, dict) else None
            if not isinstance(sn, str) or not sn or any(c.isspace() for c in sn):
                complete = False
                # A padded identifier can establish a conflict, but must
                # never become a command target, even on the first poll.
                if isinstance(sn, str) and sn.strip():
                    claims.add(sn.strip().upper())
                continue
            key = sn.upper()
            if key in self._ev_reserved_serials:
                complete = False
                continue
            claims.add(key)
            if key in candidates and candidates[key]["evchargerSn"] != sn:
                ambiguous.add(key)
            candidates[key] = row

        # A partial response can add claims but cannot establish removals.
        # A complete inventory, including an empty list, replaces prior claims.
        if not complete:
            claims.update(self._ev_claims.get(serial, ()))
        self._ev_claims[serial] = claims
        chargers = {}
        for key, row in candidates.items():
            sn = row["evchargerSn"]
            # Conflicting rows must not pick a winner by response order or
            # permanently pin an unconfirmed spelling on the first poll.
            if key not in ambiguous and known.setdefault(key, sn) == sn:
                chargers[sn] = row
        return chargers

    async def _fetch_ev_data(self, serial: str, unit: dict) -> None:
        """Read each charger by identity. The current limit is per household."""
        # A full poll reads limits and statuses as part of charger discovery.
        self._ev_current_reads.discard(serial)
        self._ev_status_reads.pop(serial, None)
        for field in ("EVData", "EVStatus", "EVCurrent", "EVCount"):
            unit.pop(field, None)
        others: dict[str, dict] = {}
        try:
            payload = await self._read_channel(self.api.getEvChargerConfigList, serial)
            chargers = self._ev_configs(serial, payload)
            self._pending_ev_targets[serial] = set(chargers)
            if not chargers:
                return
            primary = self.primary_chargers.setdefault(serial, next(iter(chargers)))
            if len(chargers) > 1 and serial not in self._multi_ev_warned:
                self._multi_ev_warned.add(serial)
                _LOGGER.info("Discovered %d EV chargers sharing one household current limit", len(chargers))
            if primary in chargers:
                unit["EVData"] = [chargers[primary], *(v for k, v in chargers.items() if k != primary)]
            else:
                unit["EVCount"] = len(chargers)
            for sn, charger in chargers.items():
                status = await self._read_ev_status(serial, sn)
                if sn == primary:
                    unit["EVStatus"] = status
                else:
                    others[sn] = self.parser.parse_ev_data(charger, {"EVStatus": status})
            unit["EVCurrent"] = await self._read(self.api.getEvChargerCurrentsBySn, serial)
        except ConfigEntryAuthFailed:
            raise
        except Exception:
            _LOGGER.debug("Optional EV charger discovery failed", exc_info=True)
        finally:
            if others:
                self.extra_chargers[serial] = others
            else:
                self.extra_chargers.pop(serial, None)

    async def _fetch_fast_ev(self, serial: str, targets: set[str] | None = None) -> None:
        """Update status using the serial requested, regardless of list order."""
        for data in (self.data[serial], *self.extra_chargers.get(serial, {}).values()):
            ev_serial = data.get(AlphaESSNames.evchargersn)
            if not ev_serial or (targets is not None and ev_serial not in targets):
                continue
            payload = await self._read_ev_status(serial, ev_serial)
            status = self.parser.parse_ev_status(payload, ev_serial)
            data[AlphaESSNames.evchargerstatus] = status
            data[AlphaESSNames.evchargerstatusraw] = status

    async def _fetch_inverter_data(self, serial: str, unit: dict) -> dict[str, Any]:
        """Collect totals, settings and accessories before the live power sweep."""
        if not self.startup_pending:
            await self._fetch_totals(serial, unit)

        # Carry the complete pair through the power sweep. Only the final
        # revision check can decide whether this poll may replace the cache.
        unit["LegacySchedule"] = None
        legacy_schedule = self._should_read_legacy_schedule(serial)
        reserve = self.reserve_enabled(serial)
        if legacy_schedule or reserve:
            async with self._schedule_locks.setdefault(serial, asyncio.Lock()):
                self._backup_reserves.pop(serial, None)
                charge = await self._read_channel(self.api.getChargeConfigInfo, serial)
                discharge = await self._read_channel(self.api.getDisChargeConfigInfo, serial)
                if legacy_schedule:
                    try:
                        unit["LegacySchedule"] = {
                            "charge": self._normalise_legacy_side("charge", charge),
                            "discharge": self._normalise_legacy_side("discharge", discharge),
                        }
                    except ScheduleWriteError as err:
                        _LOGGER.debug("Incomplete legacy settings for %s: %s", serial, err)
                if reserve:
                    try:
                        config = self._reserve_discharge_config(charge, discharge)
                    except HomeAssistantError:
                        pass  # The number stays unavailable until a complete disabled configuration is read.
                    else:
                        self._backup_reserves[serial] = config["batUseCap"]

        await self._fetch_ev_data(serial, unit)
        return unit

    async def _fetch_per_inverter_local_data(self, data: dict[str, dict]) -> None:
        """Read independent loggers without mutating the shared client's address."""

        async def fetch(serial: str, ip: str) -> None:
            try:
                raw = await self.api.async_get_local_data(ip)
                self._record_local_raw(serial, ip, raw)
                if raw:
                    data[serial].update(self.parser.parse_local_ip_data({"ip": ip, **raw}))
            except Exception as err:
                _LOGGER.debug("Could not fetch local logger data for %s: %s", serial, err)

        await asyncio.gather(*(
            fetch(serial, ip) for serial, ip in self.ip_address_map.items()
            if ip and serial in data
        ))

    async def _fallback_to_local_data(
        self, original_error: Exception | None = None, *, local: dict[str, dict] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Keep only local logger fields, reusing any concurrent reads from this poll."""
        failure_type = _Unreachable if isinstance(
            original_error, (aiohttp.ClientConnectionError, OSError)
        ) else UpdateFailed
        retry_after = max(0.0, self._api_retry_at - time_mod.monotonic()) or None
        if not any(self.ip_address_map.values()):
            raise failure_type(
                f"Cloud API unavailable and no local IP configured: {original_error}", retry_after=retry_after,
            ) from original_error

        self.cloud_available = False
        for serial, subentry_id in self._inverter_subentry_map.items():
            if subentry := self.entry.subentries.get(subentry_id):
                self.data.setdefault(serial, {"Model": subentry.data.get(CONF_INVERTER_MODEL)})
        if local is None:
            local = {serial: {} for serial, ip in self.ip_address_map.items() if ip}
            await self._fetch_per_inverter_local_data(local)
        for serial in self.data.keys() | local.keys():
            self._cloud_by_serial[serial] = self._power_fresh[serial] = False
            model = self.data.get(serial, {}).get("Model")
            self.data[serial] = {"Model": model, **local.get(serial, {})}

        if not any(local.values()):
            raise failure_type(
                f"Cloud API unavailable and all local IP fetches failed: {original_error}", retry_after=retry_after,
            ) from original_error
        return self._finalize_data()

    def _parse_inverter_data(self, invertor: dict) -> dict[str, Any]:
        """Parse all data for a single inverter."""
        # Start with basic info
        data = self.parser.parse_basic_info(invertor)

        # Add EV data if available
        if ev_data := invertor.get("EVData"):
            data.update(self.parser.parse_ev_data(ev_data, invertor))
        elif count := invertor.get("EVCount"):
            # Keep the primary's per-device fields absent. Neither the count
            # nor the shared current depends on a particular charger.
            data[AlphaESSNames.evchargercount] = count
            data[AlphaESSNames.evcurrentsetting] = self.parser.ev_current(invertor.get("EVCurrent"))

        # Each channel is parsed once, before connectivity and freshness checks.
        for channel in ("SumData", "OneDateEnergy", "LastPower", "EnergyReads"):
            if readings := invertor.get(channel):
                data.update(readings)
        if invertor.get("minv") in LOWER_INVERTER_API_CALL_LIST and invertor.get("LimitedSOC") is not None:
            data[AlphaESSNames.StateOfCharge] = invertor["LimitedSOC"]
        return data
