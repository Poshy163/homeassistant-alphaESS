"""Add devices and entities when a later poll supplies missing capabilities."""
from __future__ import annotations

import logging
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import CONF_SERIAL_NUMBER, DOMAIN, SUBENTRY_TYPE_INVERTER
from .device import async_migrate_charger_devices, logger_metadata
from .enums import EV_CONNECTOR_POWER_KEYS
from .enums import AlphaESSNames as N

if TYPE_CHECKING:
    from . import AlphaESSConfigEntry
    from .coordinator import AlphaESSDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)
_PRIMARY_ENTITIES = {
    "button": (N.startcharging, N.stopcharging),
    "binary_sensor": (N.canstartcharging, N.canstopcharging),
    "sensor": (N.evchargersn, N.evchargermodel, N.evchargerstatus, N.evchargerstatusraw, N.evchargercount),
    "number": (N.EVChargerCurrentSetting,),
}


@callback
def restore_charger_order(hass: HomeAssistant, entry: AlphaESSConfigEntry, coordinator: AlphaESSDataUpdateCoordinator) -> None:
    """Pin the historical, inverter-scoped IDs to their actual charger."""
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    children = dr.async_child_entries_for_config_entry(devices, entry.entry_id)
    for sub in entry.subentries.values():
        if sub.subentry_type != SUBENTRY_TYPE_INVERTER or not (serial := sub.data.get(CONF_SERIAL_NUMBER)):
            continue
        candidates: set[str] = set()
        registered = False
        for platform, names in _PRIMARY_ENTITIES.items():
            for name in names:
                uid = f"{entry.entry_id}_{serial} - {name.value}"
                if not (entity_id := registry.async_get_entity_id(platform, DOMAIN, uid)):
                    continue
                registered = True
                entity = registry.async_get(entity_id)
                if entity and entity.device_id and (device := devices.async_get(entity.device_id)):
                    candidates.update(
                        charger for domain, charger in device.identifiers
                        if domain == DOMAIN and charger.upper() != serial.upper()
                    )
        if registered:
            # An unresolved historical ID must never follow the first API row.
            # Serial-specific controls can still be discovered independently.
            coordinator.primary_chargers[serial] = next(iter(candidates)) if len(candidates) == 1 else None

        # Secondary entity IDs include the original serial. Match older
        # padded identifiers without redirecting their controls to a new ID.
        candidates.update(
            sn for child in children if child.config_subentry_id == sub.subentry_id
            for domain, sn in child.identifiers if domain == DOMAIN
        )
        if candidates:
            known = coordinator.charger_spellings.setdefault(serial, {})
            for sn in candidates:
                key = sn.strip().upper()
                if known.setdefault(key, sn) != sn:
                    known[key] = None


def topology(coordinator: AlphaESSDataUpdateCoordinator) -> tuple:
    """Only re-run platform discovery if a capability appears or disappears."""
    return tuple(
        (serial, data.get("Model"), data.get(N.evchargersn), data.get(N.evchargermodel),
         tuple((sn, values.get(N.evchargermodel)) for sn, values in coordinator.extra_chargers.get(serial, {}).items()),
         tuple(data.get(k) is not None for k in EV_CONNECTOR_POWER_KEYS), data.get(N.localIP), data.get(N.softwareVersion),
         data.get(N.hardwareVersion), data.get(N.deviceStatus) is not None)
        for serial, data in coordinator.data.items()
    )


@callback
def async_watch_topology(hass: HomeAssistant, entry: AlphaESSConfigEntry) -> None:
    """Synchronise the device registry before any entity listener uses it."""
    coordinator = entry.runtime_data
    previous = topology(coordinator)
    pending = {serial for serial in coordinator.data if coordinator.defers_currency(serial)}

    @callback
    def discover() -> None:
        nonlocal previous, pending
        current = topology(coordinator)
        if previous == current:
            # Only income sensors need a unit from the first summary. Do not
            # rebuild every platform or touch charger devices as each site loads.
            if pending and (ready := {sn for sn in pending if not coordinator.defers_currency(sn)}):
                for _, currency_ready in coordinator.discovery_callbacks:
                    if currency_ready is not None:
                        currency_ready(ready)
                pending.difference_update(ready)
            return
        coordinator.charger_device_info = async_migrate_charger_devices(
            hass, entry, coordinator.data, extra=coordinator.extra_chargers,
        )
        # Local logger metadata may arrive only after the inverter was added.
        registry = dr.async_get(hass)
        for serial, data in coordinator.data.items():
            try:
                if metadata := logger_metadata(data):
                    device = registry.async_get_device_by_identifier((DOMAIN, serial.upper()), entry.entry_id)
                    if device:
                        registry.async_update_device(device.id, **metadata)
            except (ValueError, HomeAssistantError) as err:
                _LOGGER.warning("Could not update AlphaESS logger metadata: %s", err)
        for discover_platform, _ in coordinator.discovery_callbacks:
            discover_platform()
        previous = current
        pending = {serial for serial in coordinator.data if coordinator.defers_currency(serial)}

    entry.async_on_unload(coordinator.async_add_listener(discover))


def charger_devices(coordinator, serial):
    """Yield charger serial, child device and whether it uses a serial-specific ID."""
    if (info := coordinator.charger_device_info.get(serial)) is not None:
        yield coordinator.data[serial][N.evchargersn], info, False
    for sn in coordinator.extra_chargers.get(serial, {}):
        if info := coordinator.charger_device_info.get((serial, sn)):
            yield sn, info, True


def household_on_inverter(coordinator, serial: str) -> bool:
    """Keep household entities when only serial-specific chargers can be nested."""
    return serial not in coordinator.charger_device_info and any(
        (serial, sn) in coordinator.charger_device_info for sn in coordinator.extra_chargers.get(serial, {})
    )


def discovery_platform(build: Callable, *, on_currency_ready: Callable | None = None) -> Callable:
    """Register each unique ID once across setup, late discovery and recovery."""
    async def async_setup_entry(hass, entry, async_add_entities) -> None:
        known: set[str] = set()

        @callback
        def add(entities, **kwargs) -> None:
            new = [entity for entity in entities if entity.unique_id not in known]
            if new:
                async_add_entities(new, **kwargs)
                known.update(entity.unique_id for entity in new)

        discover = partial(build, hass, entry, add)
        currency_ready = partial(on_currency_ready, hass, entry, add) if on_currency_ready else None
        discover()
        entry.runtime_data.discovery_callbacks.append((discover, currency_ready))

    return async_setup_entry
