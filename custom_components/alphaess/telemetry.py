"""Read-only measurements and diagnostics derived from coordinator data."""

from __future__ import annotations

from datetime import datetime
from math import isfinite
from sys import float_info
from typing import Any

from homeassistant.components.binary_sensor import (
    ENTITY_ID_FORMAT as BINARY_ID,
)
from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.components.sensor import (
    ENTITY_ID_FORMAT as SENSOR_ID,
)
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfPower
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONTROL_PROFILES, EV_CHARGER_STATE_KEYS, LOWER_INVERTER_API_CALL_LIST
from .coordinator import PERIODIC_READ_UNKNOWN, AlphaESSDataUpdateCoordinator
from .energy import LAST_DAILY_UPDATE, LAST_SUMMARY_UPDATE, daily_energy_issues
from .entity import configure_entity_identity
from .enums import AlphaESSNames as N


def _diagnostic(
    key: str, device_class: SensorDeviceClass | None = None, *, options: list[str] | None = None,
) -> SensorEntityDescription:
    """Build an optional inverter diagnostic using its existing display name."""
    return SensorEntityDescription(
        key=key, name=key.replace("_", " ").title(), device_class=device_class, options=options,
        entity_category=EntityCategory.DIAGNOSTIC, entity_registry_enabled_default=False,
    )


# Grid power is positive on import. Battery power is positive on discharge.
_DIRECTIONS = {
    "grid_import_power": (N.GridIOTotal, 1),
    "grid_export_power": (N.GridIOTotal, -1),
    "battery_charging_power": (N.BatteryIO, -1),
    "battery_discharging_power": (N.BatteryIO, 1),
}
_POWER_SENSORS = (
    *(
        SensorEntityDescription(
            key=key, name=key.replace("_", " ").title(),
            device_class=SensorDeviceClass.POWER, state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfPower.WATT,
        )
        for key in _DIRECTIONS
    ),
    SensorEntityDescription(
        key="battery_operating_state", name="Battery Operating State",
        device_class=SensorDeviceClass.ENUM, options=["charging", "discharging", "idle"],
    ),
)
_STORED_ENERGY = SensorEntityDescription(
    key="estimated_stored_energy", name="Estimated Stored Energy",
    device_class=SensorDeviceClass.ENERGY_STORAGE, state_class=SensorStateClass.MEASUREMENT,
    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR, suggested_display_precision=2,
)
_UPDATE_TIMES = {
    "last_successful_power_update": "Last Successful Power Update",
    "last_successful_daily_energy_update": LAST_DAILY_UPDATE,
    "last_successful_summary_update": LAST_SUMMARY_UPDATE,
}
_DIAGNOSTIC_SENSORS = (
    *(_diagnostic(key, SensorDeviceClass.TIMESTAMP) for key in _UPDATE_TIMES),
    _diagnostic("configured_battery_control_profile", SensorDeviceClass.ENUM, options=CONTROL_PROFILES),
    _diagnostic(
        "schedule_data_source", SensorDeviceClass.ENUM,
        options=["periodic", "legacy_backup", "legacy_override", "none"],
    ),
    _diagnostic("schedule_cycle_type", SensorDeviceClass.ENUM, options=["daily", "weekly"]),
    _diagnostic("charge_period_count"),
    _diagnostic("discharge_period_count"),
)
_BATTERY_BINARY = (
    BinarySensorEntityDescription(
        key="battery_charging", name="Battery Charging", device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        entity_registry_enabled_default=False,
    ),
    BinarySensorEntityDescription(
        key="battery_discharging", name="Battery Discharging", entity_registry_enabled_default=False,
    ),
)
_DIAGNOSTIC_BINARY = (
    BinarySensorEntityDescription(
        key="inverter_cloud_connectivity", name="Inverter Cloud Connectivity",
        device_class=BinarySensorDeviceClass.CONNECTIVITY, entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BinarySensorEntityDescription(
        key="telemetry_stale", name="Telemetry Stale",
        device_class=BinarySensorDeviceClass.PROBLEM, entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BinarySensorEntityDescription(
        key="pending_schedule_changes", name="Pending Schedule Changes",
        entity_category=EntityCategory.DIAGNOSTIC, entity_registry_enabled_default=False,
    ),
)
_EV_BINARY = (
    BinarySensorEntityDescription(key="ev_connected", name="EV Connected", device_class=BinarySensorDeviceClass.PLUG),
    BinarySensorEntityDescription(
        key="ev_charging", name="EV Charging", device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
    ),
    BinarySensorEntityDescription(
        key="ev_charger_fault", name="EV Charger Fault", device_class=BinarySensorDeviceClass.PROBLEM,
    ),
)


def _power(data: dict, source: N) -> float | None:
    """Keep missing, stale and non-numeric readings distinct from zero."""
    value = data.get(source)
    if data.get("Telemetry Stale") or type(value) not in (float, int) or not isfinite(value):
        return None
    return value


def _stored_energy(data: dict) -> float | None:
    """Estimate stored kWh from the site's usable capacity and fresh battery level."""
    capacity = data.get(N.surplusCobat)
    level = N.StateOfCharge if data.get("Model") in LOWER_INVERTER_API_CALL_LIST else N.BatterySOC
    soc = data.get(level)
    if (
        data.get("Telemetry Stale") is not False
        or type(capacity) not in (float, int) or not 0 < capacity <= float_info.max
        or type(soc) not in (float, int) or not 0 <= soc <= 100
    ):
        return None
    # The reported capacity already includes AlphaESS's usable percentage.
    return capacity * (soc / 100)


def _schedule_value(coordinator: AlphaESSDataUpdateCoordinator, serial: str, key: str) -> int | str | None:
    """Read the committed periodic resource, including periods beyond the two editable slots."""
    diagnostics = coordinator.schedule_diagnostics(serial)
    source = diagnostics["governing_store"]
    if key == "schedule_data_source":
        if source == "none" and diagnostics["periodic_read"] == PERIODIC_READ_UNKNOWN:
            return None
        return source.replace("-", "_")
    schedule = diagnostics["periodic_snapshot"]
    if source != "periodic" or not schedule:
        return None
    if key == "schedule_cycle_type":
        cycle = schedule.get("executeCycleType")
        return ("daily", "weekly")[cycle] if type(cycle) is int and cycle in (0, 1) else None
    periods = schedule.get("chargeTimeList" if key == "charge_period_count" else "dischargeTimeList")
    return len(periods) if isinstance(periods, list) else None


class _TelemetryEntity(CoordinatorEntity[AlphaESSDataUpdateCoordinator]):
    """Stable identity independent of display name, list order and naming preference."""

    def __init__(
        self, coordinator: AlphaESSDataUpdateCoordinator, entry: ConfigEntry, serial: str,
        device_info: Any, description: SensorEntityDescription | BinarySensorEntityDescription,
        ev_serial: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._key = description.key
        self._name = description.name
        self._serial = serial
        self._entry = entry
        self._ev_serial = ev_serial
        self._attr_device_info = device_info
        identity = f"{serial}_{ev_serial}" if ev_serial else serial
        primary = coordinator.data[serial].get(N.evchargersn)
        prefix = serial if ev_serial == primary else identity
        entity_id_format = BINARY_ID if isinstance(self, BinarySensorEntity) else SENSOR_ID
        # Translate enum states even when using compatibility IDs.
        self._attr_translation_key = self._key
        configure_entity_identity(self, entry, prefix, self._name, entity_id_format)
        self._attr_unique_id = f"{entry.entry_id}_{identity}_{self._key}"

    @property
    def available(self) -> bool:
        """Avoid publishing stale zeroes or disconnected states on an API failure."""
        return self._read_value() is not None

    def _read_value(self) -> str | float | datetime | bool | None:
        coordinator = self.coordinator
        serial = self._serial
        data = coordinator.data.get(serial)
        if data is None:
            return None
        key = self._key
        if key == "inverter_cloud_connectivity":
            return coordinator.last_update_success and data.get("Inverter Cloud Connectivity")
        if key == "telemetry_stale":
            return not coordinator.last_update_success or data.get("Telemetry Stale")
        if key in _UPDATE_TIMES:
            timestamp = data.get(_UPDATE_TIMES[key])
            return timestamp if isinstance(timestamp, datetime) and timestamp.tzinfo is not None else None
        if key == "configured_battery_control_profile":
            profile = coordinator.control_profile(serial)
            return profile if profile in CONTROL_PROFILES else None
        if key == "pending_schedule_changes":
            return coordinator.has_schedule_draft(serial)

        if not coordinator.last_update_success or not coordinator.inverter_cloud_available(serial):
            return None
        if self._ev_serial is not None:
            if data.get(N.evchargersn) != self._ev_serial:
                data = coordinator.extra_chargers.get(serial, {}).get(self._ev_serial, {})
            code = data.get(N.evchargerstatusraw)
            if type(code) is not int or code not in EV_CHARGER_STATE_KEYS:
                return None
            if key == "ev_connected":
                # Neither finishing nor a fault establishes cable presence.
                return None if code in (6, 9) else code != 1
            if key == "ev_charging":
                return code == 3
            return code == 9
        if key == "estimated_stored_energy":
            return _stored_energy(data)
        if key in _DIRECTIONS:
            source, sign = _DIRECTIONS[key]
            watts = _power(data, source)
            return max(0, watts * sign) if watts is not None else None
        if key.startswith("battery_"):
            watts = _power(data, N.BatteryIO)
            if watts is None:
                return None
            if key == "battery_charging":
                return watts < 0
            if key == "battery_discharging":
                return watts > 0
            return "charging" if watts < 0 else "discharging" if watts > 0 else "idle"
        return _schedule_value(coordinator, serial, key)


class TelemetrySensor(_TelemetryEntity, SensorEntity):
    """An inverter measurement or diagnostic."""

    @property
    def native_value(self) -> float | str | datetime | None:
        return self._read_value()


class TelemetryBinarySensor(_TelemetryEntity, BinarySensorEntity):
    """A binary measurement with an explicit unknown state."""

    @property
    def is_on(self) -> bool | None:
        return self._read_value()

    @property
    def extra_state_attributes(self) -> dict[str, str | None] | None:
        """Keep explanations visible even when HA omits an unavailable entity's attributes."""
        if self._key != "inverter_cloud_connectivity" or self._serial not in self.coordinator.data:
            return None
        issues = daily_energy_issues(
            self._entry, self._serial, self.coordinator.data[self._serial], online=self.is_on is True,
        )
        return {
            **self.coordinator.control_diagnostics(self._serial),
            **{f"{key}_status": reason or "available" for key, reason in issues.items()},
        }


def inverter_sensors(coordinator, entry, serial, device_info) -> list[TelemetrySensor]:
    """Build the sensors supported by this model."""
    limited = coordinator.data[serial].get("Model") in LOWER_INVERTER_API_CALL_LIST
    descriptions = (() if limited else _POWER_SENSORS) + (_STORED_ENERGY,) + _DIAGNOSTIC_SENSORS
    return [TelemetrySensor(coordinator, entry, serial, device_info, d) for d in descriptions]


def inverter_binary_sensors(coordinator, entry, serial, device_info) -> list[TelemetryBinarySensor]:
    """Build the inverter's diagnostic and battery state entities."""
    limited = coordinator.data[serial].get("Model") in LOWER_INVERTER_API_CALL_LIST
    descriptions = _DIAGNOSTIC_BINARY if limited else _BATTERY_BINARY + _DIAGNOSTIC_BINARY
    return [TelemetryBinarySensor(coordinator, entry, serial, device_info, d) for d in descriptions]


def ev_binary_sensors(coordinator, entry, serial, device_info, ev_serial) -> list[TelemetryBinarySensor]:
    """Create a separate set for each physical charger."""
    return [TelemetryBinarySensor(coordinator, entry, serial, device_info, d, ev_serial) for d in _EV_BINARY]
