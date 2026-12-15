"""The AlphaEss integration."""
from __future__ import annotations

import ipaddress
import logging
from datetime import timedelta
from time import monotonic

import aiohttp
import homeassistant.helpers.config_validation as cv
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from alphaess.alphaess import AlphaESSApiError

# All six platforms are mandatory and their Core dependencies are already
# imported by entity.py. Import the small platform modules in Core's initial
# import executor job to avoid queuing a second job at peak startup. Core
# still owns platform setup, entity registration and unload.
from . import binary_sensor, button, number, sensor, switch, time  # noqa: F401
from .client import AlphaESSClient, AlphaESSRateLimited
from .const import (
    AUTH_FAILURE_CODES,
    CONF_ALT_POLLING_MODE,
    CONF_ASSUME_SCHEDULE_FLAGS,
    CONF_DISABLE_NOTIFICATIONS,
    CONF_FAST_SCAN_INTERVAL_SECONDS,
    CONF_INVERTER_MODEL,
    CONF_IP_ADDRESS,
    CONF_SCAN_INTERVAL_SECONDS,
    CONF_SERIAL_NUMBER,
    DATA_RETRY_DEADLINES,
    DEFAULT_FAST_SCAN_INTERVAL_SECONDS,
    DEFAULT_SCAN_INTERVAL_SECONDS,
    DOMAIN,
    MAX_FAST_SCAN_INTERVAL_SECONDS,
    MAX_SCAN_INTERVAL_SECONDS,
    MIN_API_CALL_INTERVAL_SECONDS,
    MIN_FAST_SCAN_INTERVAL_SECONDS,
    MIN_SCAN_INTERVAL_SECONDS,
    PLATFORMS,
    RATE_LIMIT_CODE,
    SUBENTRY_TYPE_EV_CHARGER,
    SUBENTRY_TYPE_INVERTER,
)
from .coordinator import AlphaESSDataUpdateCoordinator
from .device import async_migrate_charger_devices
from .discovery import async_watch_topology, restore_charger_order
from .energy import async_load_time_zones, async_prepare_resets
from .entity import default_object_id
from .enums import AlphaESSNames
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

type AlphaESSConfigEntry = ConfigEntry[AlphaESSDataUpdateCoordinator]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register actions once, independently of account availability."""
    async_setup_services(hass)
    return True


def _build_ip_address_map(entry: ConfigEntry) -> dict[str, str | None]:
    """Build a mapping of serial number to IP address from subentries."""
    ip_map: dict[str, str | None] = {}
    for subentry in entry.subentries.values():
        if subentry.subentry_type == SUBENTRY_TYPE_INVERTER:
            serial = subentry.data.get(CONF_SERIAL_NUMBER)
            ip_addr = subentry.data.get(CONF_IP_ADDRESS, "")
            if serial:
                # Validate IP address
                if ip_addr and ip_addr != "0" and ip_addr.strip():
                    try:
                        ipaddress.ip_address(ip_addr)
                        ip_map[serial] = ip_addr
                    except ValueError:
                        ip_map[serial] = None
                else:
                    ip_map[serial] = None
    return ip_map


def _build_inverter_model_list(entry: ConfigEntry) -> list[str]:
    """Build a list of inverter models from subentries."""
    models = []
    for subentry in entry.subentries.values():
        if subentry.subentry_type == SUBENTRY_TYPE_INVERTER:
            model = subentry.data.get(CONF_INVERTER_MODEL, "")
            if model:
                models.append(model)
    return models


def _has_inverter_subentries(entry: ConfigEntry) -> bool:
    """Check if entry has any inverter subentries."""
    return any(
        subentry.subentry_type == SUBENTRY_TYPE_INVERTER
        for subentry in entry.subentries.values()
    )


# Display names that changed in 0.9.0. unique_ids embed the name, so
# renamed entities migrate their registry entry instead of orphaning it —
# entity_ids, history and automations all survive the rename.
_RENAMED_ENTITY_NAMES = {
    "Grid Charge Enabled": "Scheduled Charging",
    "Discharge Time Control Enabled": "Scheduled Discharging",
    "batHighCap": "Charge Cut-Off SOC",
    "batUseCap": "Discharge To SOC",
}


def _migrate_renamed_unique_ids(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Migrate legacy names and retire the logger credential in place."""
    ent_reg = er.async_get(hass)
    prefix = f"{entry.entry_id}_"
    for entity_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        uid = entity_entry.unique_id
        if not uid or not uid.startswith(prefix) or " - " not in uid:
            continue
        serial, name = uid[len(prefix):].split(" - ", 1)
        # Keep the retired credential's registry ID and history, but prevent
        # Core restoring a permanent unavailable state after every restart.
        if name == AlphaESSNames.registerKey.value and entity_entry.domain == "sensor":
            if entity_entry.disabled_by is None:
                ent_reg.async_update_entity(
                    entity_entry.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION,
                )
            continue
        new_name = _RENAMED_ENTITY_NAMES.get(name)
        if new_name is None:
            continue
        new_uid = f"{prefix}{serial} - {new_name}"
        if ent_reg.async_get_entity_id(entity_entry.domain, DOMAIN, new_uid):
            _LOGGER.debug(
                "Skipping unique_id migration for %s: %s already exists",
                entity_entry.entity_id, new_uid,
            )
            continue
        _LOGGER.debug(
            "Migrating unique_id %s -> %s for %s",
            uid, new_uid, entity_entry.entity_id,
        )
        ent_reg.async_update_entity(entity_entry.entity_id, new_unique_id=new_uid)


def _migrate_entity_ids(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Rename entity IDs to include inverter serial prefix.

    Parses unique_id format '{entry_id}_{serial} - {name}' to compute the
    entity_id new entities are given, '{domain}.{serial_lower}_{slugified_name}'.
    Skips if entity already has the correct ID or if target ID is taken.
    """
    ent_reg = er.async_get(hass)
    entities = er.async_entries_for_config_entry(ent_reg, entry.entry_id)
    prefix = f"{entry.entry_id}_"

    for entity_entry in entities:
        uid = entity_entry.unique_id
        if not uid or not uid.startswith(prefix):
            continue

        remainder = uid[len(prefix):]
        # Expected format: '{serial} - {name}'
        if " - " not in remainder:
            continue

        serial, name = remainder.split(" - ", 1)
        desired_id = f"{entity_entry.domain}.{default_object_id(serial, name)}"

        if entity_entry.entity_id == desired_id:
            continue

        # Don't rename if target is already taken by a different entity
        if ent_reg.async_get(desired_id) is not None:
            _LOGGER.debug(
                "Skipping entity_id rename for %s: target %s already exists",
                entity_entry.entity_id,
                desired_id,
            )
            continue

        _LOGGER.debug(
            "Renaming entity %s -> %s",
            entity_entry.entity_id,
            desired_id,
        )
        ent_reg.async_update_entity(entity_entry.entity_id, new_entity_id=desired_id)


def _cleanup_stale_ev_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: AlphaESSDataUpdateCoordinator,
) -> None:
    """Remove stale EV entities that are no longer supported for each inverter.

    This is a one-time migration helper to remove old EV entities from the
    registry when the latest coordinator data indicates they should not exist.
    """
    ent_reg = er.async_get(hass)
    entities = er.async_entries_for_config_entry(ent_reg, entry.entry_id)
    prefix = f"{entry.entry_id}_"

    connector_name_to_key = {
        AlphaESSNames.ElectricVehiclePowerOne.value: AlphaESSNames.ElectricVehiclePowerOne,
        AlphaESSNames.ElectricVehiclePowerTwo.value: AlphaESSNames.ElectricVehiclePowerTwo,
        AlphaESSNames.ElectricVehiclePowerThree.value: AlphaESSNames.ElectricVehiclePowerThree,
        AlphaESSNames.ElectricVehiclePowerFour.value: AlphaESSNames.ElectricVehiclePowerFour,
    }

    for entity_entry in entities:
        uid = entity_entry.unique_id
        if not uid or not uid.startswith(prefix) or " - " not in uid:
            continue

        remainder = uid[len(prefix):]
        serial, entity_name = remainder.split(" - ", 1)
        serial_data = coordinator.data.get(serial)
        if not serial_data:
            continue

        ev_present = serial_data.get(AlphaESSNames.evchargersn) is not None
        has_power = serial_data.get(AlphaESSNames.pev) is not None or any(
            serial_data.get(key) is not None for key in connector_name_to_key.values()
        )

        should_remove = False
        if entity_name == AlphaESSNames.pev.value:
            should_remove = (not ev_present) or (not has_power)
        elif entity_name in connector_name_to_key:
            connector_key = connector_name_to_key[entity_name]
            should_remove = (not ev_present) or (serial_data.get(connector_key) is None)

        if should_remove:
            _LOGGER.info("Removing stale EV entity %s", entity_entry.entity_id)
            ent_reg.async_remove(entity_entry.entity_id)


def _migrate_devices_to_subentries(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Move legacy devices and their entities without recreating registry entries."""
    subentries_by_serial: dict[str, set[str]] = {}
    for subentry in entry.subentries.values():
        if subentry.subentry_type not in (
            SUBENTRY_TYPE_INVERTER, SUBENTRY_TYPE_EV_CHARGER,
        ):
            continue
        serial = subentry.data.get(CONF_SERIAL_NUMBER)
        if serial:
            subentries_by_serial.setdefault(serial.upper(), set()).add(subentry.subentry_id)

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    complete = True
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        matching_subentries = {
            subentry_id
            for domain, serial in device.identifiers
            if domain == DOMAIN
            for subentry_id in subentries_by_serial.get(serial.upper(), ())
        }
        if len(matching_subentries) != 1:
            # Cloud discovery can be incomplete. Keep the device and retry the
            # migration on the next setup, rather than discarding user metadata.
            complete = False
            _LOGGER.warning(
                "Deferring subentry migration for device %s: no unambiguous matching subentry",
                device.id,
            )
            continue

        subentry_id = next(iter(matching_subentries))
        # A device subentry move removes entities still assigned to its previous
        # subentry. Move our entity records first, preserving IDs and overrides.
        for entity in er.async_entries_for_device(
            ent_reg, device.id, include_disabled_entities=True,
        ):
            if (
                entity.config_entry_id == entry.entry_id
                and entity.config_subentry_id != subentry_id
            ):
                ent_reg.async_update_entity(
                    entity.entity_id, config_subentry_id=subentry_id,
                )
        if device.config_subentry_id != subentry_id:
            dev_reg.async_update_device(device.id, new_config_subentry_id=subentry_id)
    return complete


async def async_setup_entry(hass: HomeAssistant, entry: AlphaESSConfigEntry) -> bool:
    """Set up Alpha ESS from a config entry."""

    verify_ssl = entry.options.get(
        "Verify SSL Certificate",
        entry.data.get("Verify SSL Certificate", True)
    )

    # Build per-inverter IP address mapping from subentries
    ip_address_map = _build_ip_address_map(entry)

    # Don't set a single IP on the client - the coordinator handles per-inverter IPs.
    # Use HA's shared aiohttp session; the library applies verify_ssl per request.
    # raise_on_error surfaces the API's own return code instead of collapsing
    # every failure to None. That is the only way to tell an accepted schedule
    # write from a rejected one, since those endpoints answer with data: null
    # either way. Reads stay tolerant of it — see AlphaESSDataUpdateCoordinator._read.
    await async_load_time_zones(entry)
    client = AlphaESSClient(
        entry.data["AppID"],
        entry.data["AppSecret"],
        session=async_get_clientsession(hass),
        verify_ssl=verify_ssl,
        raise_on_error=True,
    )

    # Core can retry setup early during startup. Never repeat discovery
    # before a previous setup or coordinator's server-requested deadline.
    deadlines = hass.data.setdefault(DATA_RETRY_DEADLINES, {})
    if entry.entry_id in deadlines:
        remaining = deadlines[entry.entry_id] - monotonic()
        if remaining > 0:
            raise ConfigEntryNotReady("AlphaESS rate limit", retry_after=remaining)
        del deadlines[entry.entry_id]

    # Distinguish a transport outage from an authoritative, empty account.
    try:
        discovery_started = monotonic()
        ess_list = await client.getESSList()
        discovery_completed = monotonic()
        if not isinstance(ess_list, list) or not all(isinstance(row, dict) for row in ess_list):
            raise ConfigEntryNotReady("Invalid AlphaESS discovery response")
    except AlphaESSApiError as err:
        # The API answered and refused. Bad credentials show up here as a
        # return code rather than an HTTP 401.
        if err.code in AUTH_FAILURE_CODES:
            raise ConfigEntryAuthFailed(
                f"AlphaESS credentials rejected: {err}") from err
        if err.code == RATE_LIMIT_CODE:
            deadlines[entry.entry_id] = monotonic() + MIN_API_CALL_INTERVAL_SECONDS
            raise ConfigEntryNotReady("AlphaESS rate limit", retry_after=MIN_API_CALL_INTERVAL_SECONDS) from err
        raise ConfigEntryNotReady(f"AlphaESS cloud API refused the request: {err}") from err
    except aiohttp.ClientResponseError as err:
        if err.status == 401:
            raise ConfigEntryAuthFailed("AlphaESS credentials rejected") from err
        if err.status == 429:
            delay = max(MIN_API_CALL_INTERVAL_SECONDS, AlphaESSRateLimited(err).retry_after)
            deadlines[entry.entry_id] = monotonic() + delay
            raise ConfigEntryNotReady("AlphaESS HTTP 429 rate limit", retry_after=delay) from None
        raise ConfigEntryNotReady(f"AlphaESS cloud API not reachable: {err}") from err
    except (aiohttp.ClientError, TimeoutError) as err:
        if not any(ip_address_map.values()):
            raise ConfigEntryNotReady(f"AlphaESS cloud API not reachable: {err}") from err
        ess_list = None

    # If no subentries exist (e.g. after migration from v1), auto-create them
    if not _has_inverter_subentries(entry) and ess_list:
        migrated_ip = entry.options.get("_migrated_ip", "")
        # Migrate entry-level notification setting to each subentry
        migrated_disable_notif = entry.options.get(
            "Disable Notifications On Charge/Discharge Confirmation",
            entry.data.get("Disable Notifications On Charge/Discharge Confirmation", True),
        )

        for idx, unit in enumerate(ess_list):
            serial = unit.get("sysSn")
            if not serial:
                continue

            model = unit.get("minv", "Unknown")
            # Assign migrated IP to the first inverter only
            ip_for_inverter = migrated_ip if idx == 0 and migrated_ip else ""

            subentry = ConfigSubentry(
                data={
                    CONF_SERIAL_NUMBER: serial,
                    CONF_INVERTER_MODEL: model,
                    CONF_IP_ADDRESS: ip_for_inverter,
                    CONF_DISABLE_NOTIFICATIONS: migrated_disable_notif,
                },
                subentry_type=SUBENTRY_TYPE_INVERTER,
                title=f"{model} ({serial})",
                unique_id=f"{SUBENTRY_TYPE_INVERTER}_{serial}",
            )
            hass.config_entries.async_add_subentry(entry, subentry)

        # Clear the temporary migrated IP from options (keep cleanup flag)
        if migrated_ip:
            remaining_options = {
                k: v for k, v in entry.options.items()
                if k != "_migrated_ip"
            }
            hass.config_entries.async_update_entry(entry, options=remaining_options)

        # Rebuild IP map now that subentries exist
        ip_address_map = _build_ip_address_map(entry)

    inverter_models = _build_inverter_model_list(entry)

    scan_interval_seconds = entry.options.get(
        CONF_SCAN_INTERVAL_SECONDS,
        DEFAULT_SCAN_INTERVAL_SECONDS,
    )
    try:
        scan_interval_seconds = int(scan_interval_seconds)
    except (TypeError, ValueError):
        scan_interval_seconds = DEFAULT_SCAN_INTERVAL_SECONDS

    scan_interval_seconds = max(
        MIN_SCAN_INTERVAL_SECONDS,
        min(MAX_SCAN_INTERVAL_SECONDS, scan_interval_seconds),
    )

    # Alt polling mode settings
    alt_polling_mode = entry.options.get(CONF_ALT_POLLING_MODE, False)
    fast_scan_interval_seconds = entry.options.get(
        CONF_FAST_SCAN_INTERVAL_SECONDS,
        DEFAULT_FAST_SCAN_INTERVAL_SECONDS,
    )
    try:
        fast_scan_interval_seconds = int(fast_scan_interval_seconds)
    except (TypeError, ValueError):
        fast_scan_interval_seconds = DEFAULT_FAST_SCAN_INTERVAL_SECONDS

    fast_scan_interval_seconds = max(
        MIN_FAST_SCAN_INTERVAL_SECONDS,
        min(MAX_FAST_SCAN_INTERVAL_SECONDS, fast_scan_interval_seconds),
    )

    _coordinator = AlphaESSDataUpdateCoordinator(
        hass,
        client=client,
        ip_address_map=ip_address_map,
        inverter_models=inverter_models,
        entry=entry,
        scan_interval=timedelta(seconds=scan_interval_seconds),
        alt_polling_mode=alt_polling_mode,
        fast_scan_interval=timedelta(seconds=fast_scan_interval_seconds),
        assume_schedule_flags_enabled=bool(
            entry.options.get(CONF_ASSUME_SCHEDULE_FLAGS, False)
        ),
    )
    # Reuse discovery for the first refresh. Repeating getESSList immediately
    # can trigger AlphaESS 6053 and leave setup with no entities.
    _coordinator.enable_staged_startup(discovery_failed=ess_list is None)
    restore_charger_order(hass, entry, _coordinator)
    if ess_list is not None:
        _coordinator.set_prefetched_ess_list(
            ess_list, started_at=discovery_started, completed_at=discovery_completed,
        )
    await _coordinator.async_config_entry_first_refresh()

    entry.runtime_data = _coordinator
    async_prepare_resets(hass, entry)

    # One-time cleanup: remove stale EV entities no longer supported by data.
    # Only run when cloud data is available; in local-fallback mode EV keys are
    # intentionally absent and we must not remove valid entities.
    cloud_available = getattr(_coordinator, "cloud_available", True)
    if cloud_available and not _coordinator.startup_pending and not entry.options.get("_ev_entity_cleanup_done", False):
        _cleanup_stale_ev_entities(hass, entry, _coordinator)
        new_options = {**entry.options, "_ev_entity_cleanup_done": True}
        hass.config_entries.async_update_entry(entry, options=new_options)

    # Attach legacy devices to their subentries while retaining device IDs,
    # entity registry entries, user names, areas and disabled preferences.
    if entry.options.get("_needs_device_cleanup") and _migrate_devices_to_subentries(hass, entry):
        # Clear the flag so this only runs once
        new_options = {
            k: v for k, v in entry.options.items()
            if k != "_needs_device_cleanup"
        }
        hass.config_entries.async_update_entry(entry, options=new_options)

    # Chargers share the inverter subentry so the integration page can nest
    # their device rows. Registry conversion retains existing device/entity IDs.
    _coordinator.charger_device_info = async_migrate_charger_devices(
        hass, entry, _coordinator.data,
    )

    # Preserve IDs and user preferences when migrating or retiring entities.
    _migrate_renamed_unique_ids(hass, entry)

    async_watch_topology(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if _coordinator.startup_pending:
        entry.async_create_background_task(
            hass, _coordinator.async_complete_startup(), "Alpha ESS deferred discovery"
        )

    # One-time migration: rename entity IDs to serial-prefixed format.
    # Only runs once (when flag is set during config entry migration).
    if entry.options.get("_needs_entity_id_migration"):
        _migrate_entity_ids(hass, entry)
        new_options = {
            k: v for k, v in entry.options.items()
            if k != "_needs_entity_id_migration"
        }
        hass.config_entries.async_update_entry(entry, options=new_options)

    # No update listener: the options flow inherits OptionsFlowWithReload,
    # so HA reloads the entry automatically when options change.

    return True


async def async_unload_entry(hass: HomeAssistant, entry: AlphaESSConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate old entry from version 1 to version 2."""
    _LOGGER.debug(
        "Migrating configuration from version %s",
        config_entry.version,
    )

    if config_entry.version > 2:
        return False

    if config_entry.version == 1:
        # Get old IP address from data or options
        old_ip = config_entry.options.get(
            "IPAddress",
            config_entry.data.get("IPAddress", "")
        )

        # Clean up entry data - remove IPAddress, keep credentials
        new_data = {
            "AppID": config_entry.data["AppID"],
            "AppSecret": config_entry.data["AppSecret"],
            "Verify SSL Certificate": config_entry.options.get(
                "Verify SSL Certificate",
                config_entry.data.get("Verify SSL Certificate", True)
            ),
        }

        # Store the old IP temporarily so async_setup_entry can assign it
        # to the first inverter when it auto-creates subentries.
        # Also flag that old devices need cleanup (pre-subentry associations).
        new_options = {
            "_needs_device_cleanup": True,
            "_needs_entity_id_migration": True,
        }
        if old_ip and old_ip != "0":
            new_options["_migrated_ip"] = old_ip

        hass.config_entries.async_update_entry(
            config_entry,
            data=new_data,
            options=new_options,
            version=2,
        )

        _LOGGER.info("Migration to version 2 successful")

    return True
