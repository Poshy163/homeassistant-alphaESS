"""Check native naming, profile changes and per-inverter control availability."""

import json
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.alphaess import number
from custom_components.alphaess.const import (
    CONF_CONTROL_PROFILE,
    CONF_SERIAL_NUMBER,
    CONF_USE_HA_ENTITY_IDS,
    DOMAIN,
    PROFILE_PRICE_BASED,
    PROFILE_SELF_CONSUMPTION_RESERVE,
    SUBENTRY_TYPE_INVERTER,
)
from custom_components.alphaess.enums import AlphaESSNames as N
from custom_components.alphaess.telemetry import TelemetryBinarySensor, TelemetrySensor

from .conftest import CHARGER_INFO, FakeAddEntities, FakeEntry
from .test_button_number import SERIAL, _seed_periodic_schedule

PLATFORMS = ("sensor", "binary_sensor", "button", "number", "switch", "time")


def _account(make_coordinator, profile=None):
    data = {CONF_SERIAL_NUMBER: SERIAL}
    if profile:
        data[CONF_CONTROL_PROFILE] = profile
    inverter = SimpleNamespace(
        data=data, subentry_type=SUBENTRY_TYPE_INVERTER, subentry_id="one",
    )
    entry = FakeEntry(subentries={"one": inverter})
    coordinator = make_coordinator(entry=entry)
    entry.runtime_data = coordinator
    coordinator.data = {SERIAL: {"Model": "SMILE5-INV"}}
    coordinator._record_connectivity(SERIAL, True)
    return entry, coordinator


@pytest.mark.parametrize("platform_name", PLATFORMS)
async def test_native_naming_keeps_registry_identity_and_uses_translations(
    mock_hass, make_coordinator, platform_name,
):
    platform = import_module(f"custom_components.alphaess.{platform_name}")
    entry, coordinator = _account(make_coordinator, PROFILE_SELF_CONSUMPTION_RESERVE)
    coordinator.data[SERIAL].update({
        N.evchargersn: "EV123", N.evchargermodel: "SMILE-EVCT11", N.localIP: "192.0.2.1",
        N.ElectricVehiclePowerOne: 0,
    })
    coordinator.charger_device_info = {SERIAL: CHARGER_INFO}
    legacy, native = FakeAddEntities(), FakeAddEntities()
    await platform.async_setup_entry(mock_hass, entry, legacy)
    entry.options[CONF_USE_HA_ENTITY_IDS] = True
    await platform.async_setup_entry(mock_hass, entry, native)
    assert native.entities
    assert [e.unique_id for e in native.entities] == [e.unique_id for e in legacy.entities]
    assert all(e.entity_id and e.entity_id.startswith(f"{platform_name}.{SERIAL.lower()}_") for e in legacy.entities)

    source = Path(number.__file__).parent / "translations" / "en.json"
    translations = json.loads(source.read_text(encoding="utf-8"))["entity"][platform_name]
    names = {f"component.alphaess.entity.{platform_name}.{key}.name": item["name"] for key, item in translations.items()}
    for entity in native.entities:
        assert entity.entity_id is None
        assert entity.has_entity_name
        assert entity.translation_key in translations
        entity.platform_data = SimpleNamespace(
            domain=platform_name, platform_name=DOMAIN,
            platform_translations=names, component_translations={},
            object_id_platform_translations=names, object_id_component_translations={},
        )
        assert entity.name == translations[entity.translation_key]["name"]
        assert entity.suggested_object_id == entity.name
        if isinstance(entity, (TelemetrySensor, TelemetryBinarySensor)):
            assert entity.name.casefold() == entity.entity_description.name.casefold()
        if entity.device_class == SensorDeviceClass.ENUM:
            assert set(translations[entity.translation_key]["state"]) == set(entity.options)


@pytest.mark.parametrize("registered", [False, True])
async def test_reserve_is_retained_only_for_previously_registered_inverters(
    mock_hass, make_coordinator, add_entities, mock_api, registered,
):
    entry, coordinator = _account(make_coordinator, PROFILE_PRICE_BASED)
    lookup = er.async_get(mock_hass).async_get_entity_id
    lookup.return_value = "number.custom_reserve" if registered else None
    await number.async_setup_entry(mock_hass, entry, add_entities)
    uid = f"{entry.entry_id}_{SERIAL} - Battery Backup Reserve"
    lookup.assert_called_once_with("number", DOMAIN, uid)
    reserve = [e for e in add_entities.entities if isinstance(e, number.AlphaBackupReserveNumber)]
    assert len(reserve) == int(registered)
    if registered:
        entity = reserve[0]
        assert entity.unique_id == uid
        assert not entity.available
        with pytest.raises(HomeAssistantError):
            await entity.async_set_native_value(25)
        mock_api.updateDisChargeConfigInfo.assert_not_awaited()


@pytest.mark.parametrize("platform_name", PLATFORMS[1:])
async def test_schedule_controls_require_their_own_inverter_to_be_online(
    mock_hass, make_coordinator, add_entities, platform_name,
):
    entry, coordinator = _account(make_coordinator)
    _seed_periodic_schedule(coordinator)
    coordinator.data[SERIAL][N.ScheduleFlagsEnabled] = True
    platform = import_module(f"custom_components.alphaess.{platform_name}")
    await platform.async_setup_entry(mock_hass, entry, add_entities)
    controls = [e for e in add_entities.entities if not isinstance(e, TelemetryBinarySensor)]
    assert any(e.available for e in controls)
    coordinator._cloud_by_serial[SERIAL] = False
    assert coordinator.cloud_available
    assert not any(e.available for e in controls)
