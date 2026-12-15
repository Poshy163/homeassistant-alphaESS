"""Read-only measurements and diagnostics derived from coordinator data."""

from __future__ import annotations

from datetime import datetime
from math import isfinite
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
from homeassistant.const import EntityCategory, UnitOfPower
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_USE_HA_ENTITY_IDS,
    EV_CHARGER_STATE_KEYS,
    LOWER_INVERTER_API_CALL_LIST,
    PROFILE_AUTOMATIC,
    PROFILE_LEGACY_SCHEDULE_ON_NULL,
    PROFILE_PRICE_BASED,
    PROFILE_SELF_CONSUMPTION_PLUS,
    PROFILE_SELF_CONSUMPTION_RESERVE,
)
from .coordinator import PERIODIC_READ_UNKNOWN, AlphaESSDataUpdateCoordinator
from .entity import configure_entity_identity
from .enums import AlphaESSNames as N

_PROFILES = [
    PROFILE_AUTOMATIC, PROFILE_PRICE_BASED, PROFILE_SELF_CONSUMPTION_PLUS,
    PROFILE_SELF_CONSUMPTION_RESERVE, PROFILE_LEGACY_SCHEDULE_ON_NULL,
]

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
_DIAGNOSTIC_SENSORS = (
    SensorEntityDescription(
        key="last_successful_power_update", name="Last Successful Power Update",
        device_class=SensorDeviceClass.TIMESTAMP, entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    SensorEntityDescription(
        key="configured_battery_control_profile", name="Configured Battery Control Profile",
        device_class=SensorDeviceClass.ENUM, options=_PROFILES,
        entity_category=EntityCategory.DIAGNOSTIC, entity_registry_enabled_default=False,
    ),
    SensorEntityDescription(
        key="schedule_data_source", name="Schedule Data Source",
        device_class=SensorDeviceClass.ENUM, options=["periodic", "legacy_backup", "legacy_override", "none"],
        entity_category=EntityCategory.DIAGNOSTIC, entity_registry_enabled_default=False,
    ),
    SensorEntityDescription(
        key="schedule_cycle_type", name="Schedule Cycle Type",
        device_class=SensorDeviceClass.ENUM, options=["daily", "weekly"],
        entity_category=EntityCategory.DIAGNOSTIC, entity_registry_enabled_default=False,
    ),
    SensorEntityDescription(
        key="charge_period_count", name="Charge Period Count",
        entity_category=EntityCategory.DIAGNOSTIC, entity_registry_enabled_default=False,
    ),
    SensorEntityDescription(
        key="discharge_period_count", name="Discharge Period Count",
        entity_category=EntityCategory.DIAGNOSTIC, entity_registry_enabled_default=False,
    ),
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
        self._ev_serial = ev_serial
        self._attr_device_info = device_info
        identity = f"{serial}_{ev_serial}" if ev_serial else serial
        self._attr_unique_id = f"{entry.entry_id}_{identity}_{self._key}"
        primary = coordinator.data[serial].get(N.evchargersn)
        prefix = serial if ev_serial == primary else identity
        entity_id_format = BINARY_ID if isinstance(self, BinarySensorEntity) else SENSOR_ID
        configure_entity_identity(self, entry, prefix, self._name, entity_id_format)
        if not entry.options.get(CONF_USE_HA_ENTITY_IDS):
            # The compatibility ID does not prevent translating enum states.
            self._attr_translation_key = self._key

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
        if key == "last_successful_power_update":
            timestamp = data.get("Last Successful Power Update")
            return timestamp if isinstance(timestamp, datetime) and timestamp.tzinfo is not None else None
        if key == "configured_battery_control_profile":
            profile = coordinator.control_profile(serial)
            return profile if profile in _PROFILES else None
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


def inverter_sensors(coordinator, entry, serial, device_info) -> list[TelemetrySensor]:
    """Build the sensors supported by this model."""
    limited = coordinator.data[serial].get("Model") in LOWER_INVERTER_API_CALL_LIST
    descriptions = _DIAGNOSTIC_SENSORS if limited else _POWER_SENSORS + _DIAGNOSTIC_SENSORS
    return [TelemetrySensor(coordinator, entry, serial, device_info, d) for d in descriptions]


def inverter_binary_sensors(coordinator, entry, serial, device_info) -> list[TelemetryBinarySensor]:
    """Build the inverter's diagnostic and battery state entities."""
    limited = coordinator.data[serial].get("Model") in LOWER_INVERTER_API_CALL_LIST
    descriptions = _DIAGNOSTIC_BINARY if limited else _BATTERY_BINARY + _DIAGNOSTIC_BINARY
    return [TelemetryBinarySensor(coordinator, entry, serial, device_info, d) for d in descriptions]


def ev_binary_sensors(coordinator, entry, serial, device_info, ev_serial) -> list[TelemetryBinarySensor]:
    """Create a separate set for each physical charger."""
    return [TelemetryBinarySensor(coordinator, entry, serial, device_info, d, ev_serial) for d in _EV_BINARY]
