"""Switch platform for AlphaESS integration."""
import logging
from typing import Any

from homeassistant.components.switch import ENTITY_ID_FORMAT, SwitchEntity
from homeassistant.core import callback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_SERIAL_NUMBER,
    INVERTER_SETTING_BLACKLIST,
    SUBENTRY_TYPE_INVERTER,
)
from .coordinator import PERIODIC_READ_UNKNOWN, AlphaESSDataUpdateCoordinator
from .device import build_inverter_device_info
from .discovery import discovery_platform
from .entity import configure_entity_identity
from .sensorlist import CHARGE_DISCHARGE_SWITCHES

_LOGGER = logging.getLogger(__name__)

# Serialize switch writes; the AlphaESS API rate-limits config writes.
PARALLEL_UPDATES = 1

ATTR_LAST_CONFIRMED_STATE = "last_confirmed_state"
ATTR_CONFIRMED_SCHEDULE_STORE = "confirmed_schedule_store"
ATTR_RESERVE_VETO = "reserve_veto"


@discovery_platform
def async_setup_entry(hass, entry, async_add_entities) -> None:
    """Set up AlphaESS switch entities."""
    coordinator: AlphaESSDataUpdateCoordinator = entry.runtime_data

    for subentry in entry.subentries.values():
        if subentry.subentry_type != SUBENTRY_TYPE_INVERTER:
            continue

        serial = subentry.data.get(CONF_SERIAL_NUMBER)
        if not serial or serial not in coordinator.data:
            continue

        data = coordinator.data[serial]
        model = data.get("Model")
        inverter_device_info = build_inverter_device_info(serial, data)

        switch_entities: list[SwitchEntity] = []

        if model not in INVERTER_SETTING_BLACKLIST:
            for description in CHARGE_DISCHARGE_SWITCHES:
                switch_entities.append(
                    AlphaSwitch(
                        coordinator, serial, entry, description,
                        device_info=inverter_device_info,
                    )
                )

        async_add_entities(
            switch_entities,
            config_subentry_id=subentry.subentry_id,
        )


class AlphaSwitch(CoordinatorEntity, RestoreEntity, SwitchEntity):
    """Switch entity for grid charge / discharge time control.

    On the periodic store these switches retain write intent because
    getTimeChargeBySn cannot report it reliably. A separate confirmed-state
    attribute is restored so an unapplied draft cannot become committed merely
    because Home Assistant restarted.
    """

    def __init__(self, coordinator, serial, config, description, device_info=None):
        super().__init__(coordinator)
        self.entity_description = description
        self._coordinator = coordinator
        self._serial = serial
        self._coordinator_key = description.coordinator_key
        self._optimistic_state: bool | None = None
        self._pending_restore: int | None = None
        self._attr_device_info = device_info
        configure_entity_identity(self, config, serial, description.name, ENTITY_ID_FORMAT)

    @property
    def is_on(self) -> bool | None:
        """Return True if the switch is on."""
        if self._optimistic_state is not None:
            return self._optimistic_state
        data = self._coordinator.data.get(self._serial, {})
        value = data.get(self._coordinator_key)
        if value is None:
            return None
        return int(value) == 1

    def _handle_coordinator_update(self) -> None:
        """Clear optimistic state when coordinator provides fresh data."""
        self._optimistic_state = None
        self._restore_periodic_flag()
        super()._handle_coordinator_update()

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        """Persist confirmed intent separately from the displayed draft."""
        value = self._coordinator.recorded_schedule_flag(
            self._serial, self._coordinator_key
        )
        state = "unknown" if value is None else ("on" if value else "off")
        attributes = {ATTR_LAST_CONFIRMED_STATE: state}
        if value is not None and self._coordinator.has_periodic_schedule_snapshot(self._serial):
            attributes[ATTR_CONFIRMED_SCHEDULE_STORE] = "periodic"
        return attributes

    @property
    def extra_restore_state_data(self) -> RestoredExtraData | None:
        """Keep confirmed intent even when Core omits unavailable state attributes."""
        if self._pending_restore is not None:
            attributes = {
                ATTR_LAST_CONFIRMED_STATE: "on" if self._pending_restore else "off",
                ATTR_CONFIRMED_SCHEDULE_STORE: "periodic",
            }
        else:
            attributes = self.extra_state_attributes
        if ATTR_CONFIRMED_SCHEDULE_STORE not in attributes:
            if self._coordinator.reserve_veto_active(self._serial):
                return RestoredExtraData({ATTR_RESERVE_VETO: True})
            if attributes[ATTR_LAST_CONFIRMED_STATE] == "on":
                # Distinguish a current legacy ON from ambiguous upgrade data.
                return RestoredExtraData({**attributes, ATTR_CONFIRMED_SCHEDULE_STORE: "legacy"})
            return None
        if (
            attributes[ATTR_LAST_CONFIRMED_STATE] == "off"
            and self._coordinator.reserve_veto_active(self._serial)
        ):
            # The other switch may be disabled in HA.
            return RestoredExtraData({**attributes, ATTR_RESERVE_VETO: True})
        return RestoredExtraData(attributes)

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep recorded intent and pending edits when renamed on Core 2026.11+."""
        super().async_entity_id_changed(old_entity_id)

    async def async_added_to_hass(self) -> None:
        """Hand the last published state back as the recorded answer."""
        await super().async_added_to_hass()
        last_state = None
        if extra := await self.async_get_last_extra_data():
            attributes = extra.as_dict()
        else:
            last_state = await self.async_get_last_state()
            attributes = getattr(last_state, "attributes", {}) or {}
        # Earlier versions saved an identical state for both schedule stores.
        # An untagged ON can block reserve changes but cannot supply a flag.
        source = attributes.get(ATTR_CONFIRMED_SCHEDULE_STORE)
        restored = attributes.get(ATTR_LAST_CONFIRMED_STATE)
        if self._coordinator.periodic_write_guard(self._serial) is None and (
            attributes.get(ATTR_RESERVE_VETO) is True
            or (source is None and restored == "on")
            or (ATTR_LAST_CONFIRMED_STATE not in attributes and getattr(last_state, "state", None) == "on")
        ):
            self._coordinator.remember_reserve_veto(self._serial)
        if source != "periodic":
            return
        if restored not in ("on", "off"):
            return
        self._pending_restore = int(restored == "on")
        if self._pending_restore and self._coordinator.periodic_write_guard(self._serial) is None:
            self._coordinator.remember_reserve_veto(self._serial)
        self._restore_periodic_flag()

    @callback
    def _restore_periodic_flag(self) -> None:
        """Wait for the first conclusive schedule read before trusting saved intent."""
        coordinator = self._coordinator
        if self._pending_restore is None or coordinator.get_periodic_read_state(self._serial) == PERIODIC_READ_UNKNOWN:
            return
        value, self._pending_restore = self._pending_restore, None
        guard = coordinator.periodic_write_guard(self._serial)
        if (
            not coordinator.has_periodic_schedule_snapshot(self._serial)
            or (guard is not None and guard.get(f"{self._coordinator_key}Cycle") != value)
            or coordinator.recorded_schedule_flag(self._serial, self._coordinator_key) is not None
            or self._serial not in coordinator.data
        ):
            return
        if self._coordinator_key == "gridCharge":
            coordinator.set_periodic_enable_intent(self._serial, grid_charge=value)
        else:
            coordinator.set_periodic_enable_intent(self._serial, ctr_dis=value)
        coordinator._overlay_schedule_view(self._serial, coordinator.data[self._serial])
        if coordinator.recorded_schedule_flags_enabled(self._serial) is not None:
            # The diagnostic binary sensor may already have processed this poll.
            # Notify after both switches restore, outside the current listener loop.
            coordinator.hass.loop.call_soon(coordinator.async_update_listeners)
        _LOGGER.debug(
            "Restored periodic schedule flag %s=%s for %s",
            self._coordinator_key, value, self._serial,
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on (enable) the setting."""
        await self._set_value(1)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off (disable) the setting."""
        await self._set_value(0)

    async def _set_value(self, value: int) -> None:
        """Stage the updated flag for the atomic Apply Schedule action."""
        previous_state = self._optimistic_state
        self._optimistic_state = bool(value)
        self.async_write_ha_state()

        try:
            if self._coordinator_key == "gridCharge":
                self._coordinator.stage_schedule_change(
                    self._serial, charge={"gridCharge": value},
                )
            elif self._coordinator_key == "ctrDis":
                self._coordinator.stage_schedule_change(
                    self._serial, discharge={"ctrDis": value},
                )
        except Exception:
            # Nothing was written, so don't leave the UI claiming otherwise.
            _LOGGER.exception("Failed to update %s for %s, reverting",
                              self._coordinator_key, self._serial)
            self._optimistic_state = previous_state
            self.async_write_ha_state()
            raise

        # The coordinator overlays the draft on subsequent polls so the value
        # stays visible until it is applied or discarded.

    @property
    def available(self) -> bool:
        """Switch controls require the cloud API and a usable schedule store."""
        if (
            not self.coordinator.last_update_success
            or self._serial not in self._coordinator.data
        ):
            return False
        return (
            self._coordinator.inverter_cloud_available(self._serial)
            and self._coordinator.can_modify_time_controls(self._serial)
        )
