"""Power direction, availability, schedule and EV diagnostics use cached data."""

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import UnitOfPower

from custom_components.alphaess import telemetry
from custom_components.alphaess.const import (
    CONF_CONTROL_PROFILE,
    CONF_SERIAL_NUMBER,
    CONF_USE_HA_ENTITY_IDS,
    PROFILE_SELF_CONSUMPTION_PLUS,
    SUBENTRY_TYPE_INVERTER,
)
from custom_components.alphaess.enums import AlphaESSNames as N

from .conftest import CHARGER_INFO, FakeEntry

SERIAL = "TEST123"
EV = "EV01"
EXTRA = "EV02"
NOW = datetime(2026, 12, 15, 7, 10, tzinfo=UTC)


@pytest.fixture
def account(make_coordinator):
    entry = FakeEntry(subentries={
        "one": SimpleNamespace(
            data={CONF_SERIAL_NUMBER: SERIAL, CONF_CONTROL_PROFILE: PROFILE_SELF_CONSUMPTION_PLUS},
            subentry_id="one", subentry_type=SUBENTRY_TYPE_INVERTER,
        )
    })
    coordinator = make_coordinator(entry=entry)
    entry.runtime_data = coordinator
    coordinator.data[SERIAL] = {
        "Model": "SMILE5-INV", N.BatteryIO: 0, N.GridIOTotal: 0,
        N.evchargersn: EV, N.evchargerstatusraw: 3,
        "Inverter Cloud Connectivity": True, "Telemetry Stale": False, "Last Successful Power Update": NOW,
    }
    coordinator.extra_chargers[SERIAL] = {EXTRA: {N.evchargersn: EXTRA, N.evchargerstatusraw: 1}}
    return entry


def _entities(entry):
    coordinator = entry.runtime_data
    entities = [
        *telemetry.inverter_sensors(coordinator, entry, SERIAL, None),
        *telemetry.inverter_binary_sensors(coordinator, entry, SERIAL, None),
        *telemetry.ev_binary_sensors(coordinator, entry, SERIAL, CHARGER_INFO, EV),
    ]
    return {e._key: e for e in entities}


def test_the_nineteen_entities_have_stable_ids_defaults_and_translations(account, mock_api):
    legacy = _entities(account)
    assert len(legacy) == len({e.unique_id for e in legacy.values()}) == 19
    assert {key for key, entity in legacy.items() if entity.entity_registry_enabled_default} == {
        "grid_import_power", "grid_export_power", "battery_charging_power", "battery_discharging_power",
        "battery_operating_state", "inverter_cloud_connectivity", "telemetry_stale",
        "ev_connected", "ev_charging", "ev_charger_fault",
    }
    account.options[CONF_USE_HA_ENTITY_IDS] = True
    native = _entities(account)
    translations = json.loads(
        (Path(telemetry.__file__).parent / "translations" / "en.json").read_text(encoding="utf8")
    )["entity"]
    for key, entity in legacy.items():
        platform = "binary_sensor" if isinstance(entity, BinarySensorEntity) else "sensor"
        assert entity.entity_id == f"{platform}.{SERIAL.lower()}_{key}"
        assert native[key].entity_id is None
        assert native[key].unique_id == entity.unique_id
        assert native[key].has_entity_name
        translated = translations[platform][native[key].translation_key]
        assert translated["name"].lower() == entity._name.lower()
        if entity.device_class == SensorDeviceClass.ENUM:
            assert set(translated["state"]) == set(entity.options)
        if key.endswith("_power"):
            assert entity.device_class == SensorDeviceClass.POWER
            assert entity.state_class == SensorStateClass.MEASUREMENT
            assert entity.native_unit_of_measurement == UnitOfPower.WATT
        _ = entity.available
    assert not mock_api.mock_calls


def test_limited_inverter_omits_unsupported_power_and_battery_directions(account):
    account.runtime_data.data[SERIAL]["Model"] = "Storion-S5"
    names = _entities(account)
    assert not any(key.endswith("_power") or key.startswith("battery_") for key in names)
    assert names["last_successful_power_update"].native_value == NOW


@pytest.mark.parametrize(
    ("watts", "state", "positive", "negative"),
    [(467, "discharging", 467, 0), (-22.25, "charging", 0, 22.25), (0, "idle", 0, 0)],
)
def test_directions_and_real_zero(account, watts, state, positive, negative):
    entities = _entities(account)
    account.runtime_data.data[SERIAL].update({N.GridIOTotal: watts, N.BatteryIO: watts})
    assert entities["battery_operating_state"].native_value == state
    assert entities["grid_import_power"].native_value == positive
    assert entities["grid_export_power"].native_value == negative
    assert entities["battery_charging_power"].native_value == negative
    assert entities["battery_discharging_power"].native_value == positive
    assert entities["battery_charging"].is_on is (watts < 0)
    assert entities["battery_discharging"].is_on is (watts > 0)


@pytest.mark.parametrize("invalid", [None, True, "100", float("nan"), float("inf")])
def test_invalid_readings_do_not_look_like_idle_or_zero(account, invalid):
    entities = _entities(account)
    account.runtime_data.data[SERIAL][N.BatteryIO] = invalid
    assert entities["battery_operating_state"].native_value is None
    assert not entities["battery_charging"].available
    assert entities["battery_charging_power"].native_value is None
    assert entities["grid_import_power"].available


def test_offline_and_stale_are_distinct_from_unbound(account):
    entities = _entities(account)
    coordinator = account.runtime_data
    assert entities["inverter_cloud_connectivity"].is_on is True
    assert entities["telemetry_stale"].is_on is False
    coordinator.data[SERIAL]["Telemetry Stale"] = True
    assert not entities["grid_export_power"].available
    assert entities["telemetry_stale"].is_on is True
    coordinator._cloud_by_serial[SERIAL] = False
    assert not entities["ev_connected"].available
    assert entities["configured_battery_control_profile"].native_value == PROFILE_SELF_CONSUMPTION_PLUS
    assert entities["pending_schedule_changes"].is_on is False
    coordinator.last_update_success = False
    assert entities["inverter_cloud_connectivity"].is_on is False
    assert entities["last_successful_power_update"].native_value == NOW
    assert entities["last_successful_power_update"].device_class == SensorDeviceClass.TIMESTAMP
    coordinator.data[SERIAL]["Last Successful Power Update"] = datetime(2026, 1, 1)
    assert not entities["last_successful_power_update"].available
    coordinator.data.clear()
    assert not any(entity.available for entity in entities.values())


def test_periodic_schedule_diagnostics_reflect_the_read_store_and_local_draft(account):
    entities = _entities(account)
    coordinator = account.runtime_data
    assert not entities["schedule_data_source"].available
    coordinator._periodic_readable[SERIAL] = None
    assert entities["schedule_data_source"].native_value == "none"
    coordinator._periodic_readable[SERIAL] = False
    assert entities["schedule_data_source"].native_value == "legacy_backup"
    assert not entities["charge_period_count"].available
    coordinator._periodic_readable[SERIAL] = True
    schedule = coordinator._periodic_schedules[SERIAL] = {
        "executeCycleType": 1,
        "chargeTimeList": [{"beginTime": "01:00", "endTime": "02:00"}] * 4,
        "dischargeTimeList": [],
    }
    assert entities["schedule_data_source"].native_value == "periodic"
    assert entities["schedule_cycle_type"].native_value == "weekly"
    assert entities["charge_period_count"].native_value == 4
    assert entities["discharge_period_count"].native_value == 0
    schedule["executeCycleType"] = 0
    assert entities["schedule_cycle_type"].native_value == "daily"
    schedule["executeCycleType"] = True
    assert not entities["schedule_cycle_type"].available
    coordinator._schedule_drafts[SERIAL] = {"charge": {}}
    assert entities["pending_schedule_changes"].is_on is True


@pytest.mark.parametrize(
    ("code", "connected", "charging", "fault"),
    [
        (1, False, False, False), (2, True, False, False), (3, True, True, False),
        (4, True, False, False), (5, True, False, False), (6, None, False, False),
        (9, None, False, True), (999, None, None, None), (None, None, None, None), (True, None, None, None),
    ],
)
def test_ev_status_never_guesses_cable_presence(account, code, connected, charging, fault):
    entities = _entities(account)
    account.runtime_data.data[SERIAL][N.evchargerstatusraw] = code
    assert entities["ev_connected"].is_on is connected
    assert entities["ev_charging"].is_on is charging
    assert entities["ev_charger_fault"].is_on is fault


def test_multiple_chargers_remain_independent_during_disappearance_and_rediscovery(account):
    coordinator = account.runtime_data
    primary = _entities(account)["ev_charging"]
    extra = telemetry.ev_binary_sensors(coordinator, account, SERIAL, CHARGER_INFO, EXTRA)
    secondary = next(e for e in extra if e._key == "ev_charging")
    assert primary.unique_id != secondary.unique_id
    assert secondary.entity_id == "binary_sensor.test123_ev02_ev_charging"
    assert secondary.device_info == CHARGER_INFO
    assert primary.is_on is True and secondary.is_on is False
    coordinator.extra_chargers.clear()
    assert not secondary.available
    coordinator.data[SERIAL].update({N.evchargersn: EXTRA, N.evchargerstatusraw: 3})
    assert not primary.available and secondary.is_on is True
    recreated = telemetry.ev_binary_sensors(coordinator, account, SERIAL, CHARGER_INFO, EXTRA)
    assert [e.unique_id for e in recreated] == [e.unique_id for e in extra]
