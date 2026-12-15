"""Alpha ESS Sensor definitions."""
import logging
from functools import partial

from homeassistant.components.sensor import ENTITY_ID_FORMAT, SensorDeviceClass, SensorEntity
from homeassistant.const import CURRENCY_DOLLAR
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_SERIAL_NUMBER,
    ETHERNET_STATUS_KEYS,
    EV_CHARGER_STATE_KEYS,
    FOUR_G_STATUS_KEYS,
    LIMITED_INVERTER_SENSOR_LIST,
    SUBENTRY_TYPE_INVERTER,
    TCP_STATUS_KEYS,
    WIFI_STATUS_KEYS,
)
from .coordinator import AlphaESSDataUpdateCoordinator
from .currency import normalize_currency_unit
from .device import build_inverter_device_info
from .discovery import charger_devices, discovery_platform
from .energy import RESET_AFTER, reset_time
from .entity import configure_entity_identity
from .enums import AlphaESSNames
from .sensorlist import (
    EV_CHARGING_DETAILS,
    FULL_SENSOR_DESCRIPTIONS,
    LIMITED_SENSOR_DESCRIPTIONS,
    LOCAL_IP_SYSTEM_SENSORS,
)
from .telemetry import inverter_sensors

_LOGGER = logging.getLogger(__name__)

# Read-only platform; the coordinator centralizes polling.
PARALLEL_UPDATES = 0
LOCAL_SENSOR_KEYS = frozenset(description.key for description in LOCAL_IP_SYSTEM_SENSORS)


DATED_TOTALS = {
    AlphaESSNames.DailyPvGeneration, AlphaESSNames.DailyGridConsumption, AlphaESSNames.DailyFeedIn,
    AlphaESSNames.DailyGridCharge, AlphaESSNames.DailyBatteryCharge, AlphaESSNames.DailyBatteryDischarge,
    AlphaESSNames.DailyEvChargingEnergy, AlphaESSNames.SolarToBattery, AlphaESSNames.SolarToLoad,
}
POWER_KEYS = {
    AlphaESSNames.Generation, AlphaESSNames.Load, AlphaESSNames.BatterySOC, AlphaESSNames.BatteryIO,
    AlphaESSNames.GridIOTotal, AlphaESSNames.GridIOL1, AlphaESSNames.GridIOL2, AlphaESSNames.GridIOL3,
    AlphaESSNames.PPV1, AlphaESSNames.PPV2, AlphaESSNames.PPV3, AlphaESSNames.PPV4, AlphaESSNames.pmeterDc,
    AlphaESSNames.PrealL1, AlphaESSNames.PrealL2, AlphaESSNames.PrealL3, AlphaESSNames.StateOfCharge, AlphaESSNames.pev,
}

EV_RELATED_KEYS = {
    AlphaESSNames.evchargersn,
    AlphaESSNames.evchargermodel,
    AlphaESSNames.evchargerstatus,
    AlphaESSNames.evchargerstatusraw,
    AlphaESSNames.pev,
    AlphaESSNames.ElectricVehiclePowerOne,
    AlphaESSNames.ElectricVehiclePowerTwo,
    AlphaESSNames.ElectricVehiclePowerThree,
    AlphaESSNames.ElectricVehiclePowerFour,
}

EV_CONNECTOR_POWER_KEYS = {
    AlphaESSNames.ElectricVehiclePowerOne,
    AlphaESSNames.ElectricVehiclePowerTwo,
    AlphaESSNames.ElectricVehiclePowerThree,
    AlphaESSNames.ElectricVehiclePowerFour,
}


# Sensors whose values are sourced from the cloud summary endpoint
# (getSumDataForCustomer -> parse_summary_data).
#
# Following the Australian server migration this endpoint intermittently returns
# ``null`` for individual fields (e.g. epvtotal, todayIncome, eselfConsumption,
# treeNum...). When that happens the coordinator stores the key with a ``None``
# value, so the entity would otherwise stay "available" while publishing a
# misleading Unknown/0 reading.
#
# For these keys we instead treat a ``None`` value as "data temporarily
# missing": the entity is reported unavailable, so it can be removed from HA and
# re-appears automatically once the data flows again. Regions where the data
# still flows are unaffected - a present value keeps the entity available
# exactly as before.
#
# Note: the daily energy endpoint (getOneDateEnergyBySn -> parse_energy_data)
# is NOT affected - it always returns populated values - so Charge, Discharge,
# Solar Production, Solar to Battery, etc. are intentionally left out here.
AU_MIGRATION_NULLABLE_KEYS = {
    AlphaESSNames.TotalLoad,
    AlphaESSNames.Income,
    AlphaESSNames.Total_Generation,
    AlphaESSNames.treePlanted,
    AlphaESSNames.carbonReduction,
    AlphaESSNames.TodayGeneration,
    AlphaESSNames.TodayIncome,
    AlphaESSNames.SelfConsumption,
    AlphaESSNames.SelfSufficiency,
}


def _currency(hass, data):
    """Resolve the site's currency, falling back only after its summary was attempted."""
    return normalize_currency_unit(
        data.get(AlphaESSNames.CurrencyCode) or data.get("Currency"), hass.config.currency,
    )


def _descriptions(model):
    """Choose the same descriptions for initial and deferred registration."""
    return LIMITED_SENSOR_DESCRIPTIONS if model in LIMITED_INVERTER_SENSOR_LIST else FULL_SENSOR_DESCRIPTIONS


def _add_income_sensors(hass, entry, async_add_entities, ready: set[str]) -> None:
    """Add only the monetary sensors for each newly resolved site."""
    coordinator = entry.runtime_data
    for subentry in entry.subentries.values():
        serial = subentry.data.get(CONF_SERIAL_NUMBER)
        if subentry.subentry_type != SUBENTRY_TYPE_INVERTER or serial not in ready:
            continue
        data = coordinator.data[serial]
        currency = _currency(hass, data)
        device_info = build_inverter_device_info(serial, data)
        async_add_entities(
            [
                AlphaESSSensor(coordinator, entry, serial, description, currency, device_info=device_info)
                for description in _descriptions(data.get("Model"))
                if description.device_class == SensorDeviceClass.MONETARY
            ],
            config_subentry_id=subentry.subentry_id,
        )


@partial(discovery_platform, on_currency_ready=_add_income_sensors)
def async_setup_entry(hass, entry, async_add_entities) -> None:
    """Set up sensor entities for each subentry."""

    coordinator: AlphaESSDataUpdateCoordinator = entry.runtime_data

    # Create entities per inverter subentry
    for subentry in entry.subentries.values():
        if subentry.subentry_type == SUBENTRY_TYPE_INVERTER:
            serial = subentry.data.get(CONF_SERIAL_NUMBER)
            if not serial or serial not in coordinator.data:
                continue

            data = coordinator.data[serial]
            model = data.get("Model")
            defer_currency = coordinator.defers_currency(serial)
            currency = None if defer_currency else _currency(hass, data)

            _LOGGER.debug("Discovering sensors for model %s", model)

            inverter_device_info = build_inverter_device_info(serial, data)

            inverter_entities: list[SensorEntity] = []

            for description in _descriptions(model):
                # Core stores the monetary unit at registration. Wait for this
                # inverter's summary before choosing its currency or the fallback.
                if defer_currency and description.device_class == SensorDeviceClass.MONETARY:
                    continue
                if (
                    description.key == AlphaESSNames.pev
                    and data.get(AlphaESSNames.evchargersn) is None
                    and not any(data.get(key) is not None for key in EV_CONNECTOR_POWER_KEYS)
                ):
                    continue
                if description.key in EV_CONNECTOR_POWER_KEYS and data.get(description.key) is None:
                    continue
                inverter_entities.append(
                    AlphaESSSensor(coordinator, entry, serial, description, currency, device_info=inverter_device_info)
                )

            if coordinator.ip_address_map.get(serial) or data.get(AlphaESSNames.localIP) not in (None, "", "0"):
                inverter_entities.extend(
                    AlphaESSSensor(coordinator, entry, serial, description, currency, device_info=inverter_device_info)
                    for description in LOCAL_IP_SYSTEM_SENSORS
                )

            for sn, ev_device_info, extra in charger_devices(coordinator, serial):
                inverter_entities.extend(
                    AlphaESSSensor(
                        coordinator, entry, serial, description,
                        currency, device_info=ev_device_info, extra_serial=sn if extra else None,
                    )
                    for description in EV_CHARGING_DETAILS
                    if not extra or description.key != AlphaESSNames.evchargercount
                )

            inverter_entities.extend(inverter_sensors(coordinator, entry, serial, inverter_device_info))
            async_add_entities(
                inverter_entities,
                config_subentry_id=subentry.subentry_id,
            )


class AlphaESSSensor(CoordinatorEntity, SensorEntity):
    """Alpha ESS Base Sensor."""

    def __init__(self, coordinator, config, serial, key_supported_states, currency, device_info=None, extra_serial=None):
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._config = config
        self._key = key_supported_states.key
        self._name = key_supported_states.name
        self._entity_category = key_supported_states.entity_category
        self._icon = key_supported_states.icon
        self._attr_entity_registry_enabled_default = key_supported_states.entity_registry_enabled_default
        self._device_class = key_supported_states.device_class
        self._state_class = key_supported_states.state_class
        self._serial = serial
        self._coordinator = coordinator
        self._extra_serial = extra_serial
        self._identity = f"{serial}_{extra_serial}" if extra_serial else serial
        configure_entity_identity(self, config, self._identity, self._name, ENTITY_ID_FORMAT)

        if key_supported_states.native_unit_of_measurement == CURRENCY_DOLLAR:
            self._native_unit_of_measurement = currency
        else:
            self._native_unit_of_measurement = key_supported_states.native_unit_of_measurement

        if device_info is not None:
            self._attr_device_info = device_info

    @property
    def unique_id(self):
        """Return a unique ID to use for this entity."""
        return f"{self._config.entry_id}_{self._identity} - {self._name}"

    @property
    def _values(self):
        if self._extra_serial:
            return self._coordinator.extra_chargers.get(self._serial, {}).get(self._extra_serial, {})
        return self._coordinator.data.get(self._serial, {})

    @property
    def last_reset(self):
        """Reset daily totals only when their source date changes."""
        if self._key not in DATED_TOTALS:
            return None
        reset = reset_time(self._config, self._serial, self._values.get(AlphaESSNames.DailyEnergyDate))
        if reset is not None and reset.timestamp() > self._config.data.get(RESET_AFTER, 0):
            return reset
        return None

    @property
    def available(self) -> bool:
        """Return if entity is available based on whether its key exists in the data."""
        if not self.coordinator.last_update_success:
            return False
        if self._coordinator.data is None:
            return False
        serial_data = self._values
        if not serial_data:
            return False

        if (
            self._key not in LOCAL_SENSOR_KEYS
            and self._key not in {AlphaESSNames.PollMode, AlphaESSNames.LastPollType,
                                  AlphaESSNames.LastFullPoll, AlphaESSNames.PollTickCount}
            and not self._coordinator.inverter_cloud_available(self._serial)
        ):
            return False
        if self._key in EV_RELATED_KEYS and serial_data.get(AlphaESSNames.evchargersn) is None:
            return False

        if self._key in DATED_TOTALS:
            return serial_data.get(self._key) is not None and reset_time(
                self._config, self._serial, serial_data.get(AlphaESSNames.DailyEnergyDate)
            ) is not None
        if self._key in POWER_KEYS or self._key in EV_CONNECTOR_POWER_KEYS:
            return not serial_data.get("Telemetry Stale", False) and serial_data.get(self._key) is not None

        if self._key in LOCAL_SENSOR_KEYS:
            return serial_data.get(self._key) is not None

        # Summary sensors from the getSumDataForCustomer endpoint affected by
        # the AU server migration: a null value means the data is temporarily
        # missing, so report unavailable rather than a misleading Unknown/0.
        # Where the data still flows (other regions) a present value keeps it
        # available.
        if self._key in AU_MIGRATION_NULLABLE_KEYS:
            return serial_data.get(self._key) is not None

        return self._key in serial_data

    @property
    def native_value(self) -> StateType:
        """Return the value of the sensor."""
        if self._coordinator.data is None:
            return None

        # Handle EV charger status enum
        if self._key == AlphaESSNames.evchargerstatus:
            raw_state = self._values.get(self._key)
            if raw_state is None:
                return None
            try:
                return EV_CHARGER_STATE_KEYS.get(int(raw_state), "unknown")
            except (TypeError, ValueError):
                return "unknown"

        # Handle integer-mapped status sensors
        _STATUS_LOOKUPS = {
            AlphaESSNames.cloudConnectionStatus: (TCP_STATUS_KEYS, "connect_fail"),
            AlphaESSNames.ethernetModule: (ETHERNET_STATUS_KEYS, "link_down"),
            AlphaESSNames.fourGModule: (FOUR_G_STATUS_KEYS, "unknown_error"),
            AlphaESSNames.wifiStatus: (WIFI_STATUS_KEYS, "unknown_error"),
        }

        if self._key in _STATUS_LOOKUPS:
            raw_state = self._values.get(self._key)
            if raw_state is None:
                return None
            lookup, default = _STATUS_LOOKUPS[self._key]
            try:
                return lookup.get(int(raw_state), default)
            except (ValueError, TypeError):
                return default

        return self._values.get(self._key)

    @property
    def native_unit_of_measurement(self):
        """Return the native unit of measurement of the sensor."""
        return self._native_unit_of_measurement

    @property
    def device_class(self):
        """Return the device_class of the sensor."""
        return self._device_class

    @property
    def options(self) -> list[str] | None:
        """Return the list of possible options for enum sensors."""
        if self._key == AlphaESSNames.evchargerstatus:
            return ["available", "preparing", "charging", "suspended_evse",
                    "suspended_ev", "finishing", "faulted", "unknown"]

        if self._key == AlphaESSNames.cloudConnectionStatus:
            return ["connected_ok", "initialization", "not_connected_router", "dns_lookup_error",
                    "connect_fail", "signal_too_weak", "failed_register_base_station",
                    "sim_card_not_inserted", "not_bound_plant", "key_error", "sn_error",
                    "communication_timeout", "communication_abort_server", "server_address_error"]

        if self._key == AlphaESSNames.ethernetModule:
            return ["link_up", "link_down"]

        if self._key == AlphaESSNames.fourGModule:
            return ["ok", "initialization", "connected_fail", "connected_lost", "unknown_error"]

        if self._key == AlphaESSNames.wifiStatus:
            return ["connection_idle", "connecting", "password_error", "ap_not_found",
                    "connect_fail", "connected_ok", "unknown_error"]

        return None

    @property
    def translation_key(self) -> str | None:
        """Return the translation key."""
        if self._key == AlphaESSNames.evchargerstatus and self._device_class == SensorDeviceClass.ENUM:
            return "ev_charger_status"
        if self._key == AlphaESSNames.cloudConnectionStatus and self._device_class == SensorDeviceClass.ENUM:
            return "tcp_status"
        if self._key == AlphaESSNames.ethernetModule and self._device_class == SensorDeviceClass.ENUM:
            return "ethernet_status"
        if self._key == AlphaESSNames.fourGModule and self._device_class == SensorDeviceClass.ENUM:
            return "four_g_status"
        if self._key == AlphaESSNames.wifiStatus and self._device_class == SensorDeviceClass.ENUM:
            return "wifi_status"
        return super().translation_key

    @property
    def state_class(self):
        """Return the state_class of the sensor."""
        return self._state_class

    @property
    def entity_category(self):
        """Return the entity_category of the sensor."""
        return self._entity_category

    @property
    def icon(self):
        """Return the entity_category of the sensor."""
        return self._icon
