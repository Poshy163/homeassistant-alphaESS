"""Binary sensor platform for AlphaESS integration."""
import logging

from homeassistant.components.binary_sensor import ENTITY_ID_FORMAT, BinarySensorEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_SERIAL_NUMBER,
    INVERTER_SETTING_BLACKLIST,
    SUBENTRY_TYPE_INVERTER,
)
from .coordinator import AlphaESSDataUpdateCoordinator
from .device import build_inverter_device_info
from .discovery import charger_devices, discovery_platform
from .entity import configure_entity_identity
from .enums import AlphaESSNames
from .sensorlist import EV_CHARGER_BINARY_SENSORS, INVERTER_BINARY_SENSORS
from .telemetry import ev_binary_sensors, inverter_binary_sensors

_LOGGER = logging.getLogger(__name__)

# Read-only platform; the coordinator centralizes polling.
PARALLEL_UPDATES = 0


@discovery_platform
def async_setup_entry(hass, entry, async_add_entities) -> None:
    """Set up inverter, schedule and charger binary sensors."""
    coordinator: AlphaESSDataUpdateCoordinator = entry.runtime_data

    for subentry in entry.subentries.values():
        if subentry.subentry_type == SUBENTRY_TYPE_INVERTER:
            serial = subentry.data.get(CONF_SERIAL_NUMBER)
            if not serial or serial not in coordinator.data:
                continue

            data = coordinator.data[serial]
            entities: list[BinarySensorEntity] = []

            inverter_device_info = build_inverter_device_info(serial, data)
            entities.extend(inverter_binary_sensors(coordinator, entry, serial, inverter_device_info))
            if data.get("Model") not in INVERTER_SETTING_BLACKLIST:
                for description in INVERTER_BINARY_SENSORS:
                    entities.append(
                        AlphaScheduleControlBinarySensor(
                            coordinator,
                            serial,
                            entry,
                            description,
                            device_info=inverter_device_info,
                        )
                    )

            for ev_charger, ev_device_info, extra in charger_devices(coordinator, serial):
                entities.extend(ev_binary_sensors(coordinator, entry, serial, ev_device_info, ev_charger))
                for description in EV_CHARGER_BINARY_SENSORS:
                    entities.append(
                        AlphaEVReadinessBinarySensor(
                            coordinator,
                            serial,
                            entry,
                            description,
                            ev_serial=ev_charger, extra=extra,
                            device_info=ev_device_info,
                        )
                    )

            if entities:
                async_add_entities(entities, config_subentry_id=subentry.subentry_id)


class AlphaScheduleControlBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Whether either recorded schedule-enable flag is on.

    The OpenAPI has no inverter working-mode endpoint. This diagnostic reports
    only the last pair Home Assistant successfully sent/restored (or the legacy
    flags), and must never be interpreted as Time Based Control mode.
    """

    # Keep the original unique ID so an existing diagnostic entity is renamed
    # in place instead of leaving an orphan after this semantic correction.
    _LEGACY_UNIQUE_ID_NAME = "Time Based Control Active"

    def __init__(self, coordinator, serial, config, description, device_info=None):
        super().__init__(coordinator)
        self._coordinator = coordinator
        self._serial = serial
        self._config = config
        self._description = description
        self._name = description.name
        self._icon = description.icon
        self._entity_category = description.entity_category
        configure_entity_identity(self, config, serial, self._name, ENTITY_ID_FORMAT)

        if device_info is not None:
            self._attr_device_info = device_info

    @property
    def is_on(self) -> bool | None:
        value = self._coordinator.data.get(self._serial, {}).get(
            AlphaESSNames.ScheduleFlagsEnabled
        )
        return None if value is None else bool(value)

    @property
    def available(self) -> bool:
        if not self.coordinator.last_update_success:
            return False
        serial_data = self._coordinator.data.get(self._serial)
        if serial_data is None:
            return False
        return self._coordinator.inverter_cloud_available(self._serial) and serial_data.get(
            AlphaESSNames.ScheduleFlagsEnabled
        ) is not None

    @property
    def unique_id(self):
        return (
            f"{self._config.entry_id}_{self._serial} - "
            f"{self._LEGACY_UNIQUE_ID_NAME}"
        )

    @property
    def entity_category(self):
        return self._entity_category

    @property
    def icon(self):
        return self._icon


class AlphaEVReadinessBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Readiness sensor for EV charger start/stop commands."""

    def __init__(self, coordinator, serial, config, description, ev_serial=None, extra=False, device_info=None):
        super().__init__(coordinator)
        self._coordinator = coordinator
        self._serial = serial
        self._config = config
        self._description = description
        self._ev_serial = ev_serial
        self._name = description.name
        self._icon = description.icon
        self._entity_category = description.entity_category
        self._direction = description.direction
        self._extra = extra
        self._identity = f"{serial}_{ev_serial}" if extra else serial
        configure_entity_identity(self, config, self._identity, self._name, ENTITY_ID_FORMAT)

        if device_info is not None:
            self._attr_device_info = device_info

    @property
    def is_on(self) -> bool | None:
        """Return readiness to execute EV command."""
        if self._direction is None:
            return None

        if self._coordinator.get_ev_charger_status_raw(self._serial, self._ev_serial if self._extra else None) is None:
            return None

        return self._coordinator.can_control_ev(self._serial, self._direction, self._ev_serial if self._extra else None)

    @property
    def available(self) -> bool:
        """Readiness sensors require cloud EV data."""
        if not self.coordinator.last_update_success:
            return False
        if not self._coordinator.inverter_cloud_available(self._serial):
            return False
        if self._extra:
            return self._ev_serial in self._coordinator.extra_chargers.get(self._serial, {})
        serial_data = self._coordinator.data.get(self._serial, {})
        return serial_data.get("EV Charger S/N") is not None

    @property
    def unique_id(self):
        return f"{self._config.entry_id}_{self._identity} - {self._name}"

    @property
    def entity_category(self):
        return self._entity_category

    @property
    def icon(self):
        return self._icon
