"""Power direction, availability, schedule and EV diagnostics use cached data."""

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfPower

from custom_components.alphaess import telemetry
from custom_components.alphaess.const import (
    CONF_CONTROL_PROFILE,
    CONF_SERIAL_NUMBER,
    PROFILE_SELF_CONSUMPTION_PLUS,
    SUBENTRY_TYPE_INVERTER,
)
from custom_components.alphaess.diagnostics import async_get_config_entry_diagnostics
from custom_components.alphaess.enums import AlphaESSNames as N
from custom_components.alphaess.sensor import AlphaESSSensor
from custom_components.alphaess.sensorlist import FULL_SENSOR_DESCRIPTIONS

from .conftest import CHARGER_INFO, FakeEntry
from .test_coordinator_polling import _api_error, _configure_success_api

SERIAL = "TEST123"
EV = "EV01"
EXTRA = "EV02"
NOW = datetime(2026, 12, 15, 7, 10, tzinfo=UTC)


@pytest.fixture
def inverter_entry(make_coordinator):
    entry = FakeEntry(subentries={
        "one": SimpleNamespace(
            data={CONF_SERIAL_NUMBER: SERIAL, CONF_CONTROL_PROFILE: PROFILE_SELF_CONSUMPTION_PLUS},
            subentry_id="one", subentry_type=SUBENTRY_TYPE_INVERTER,
        )
    })
    entry.runtime_data = make_coordinator(entry=entry)
    return entry


@pytest.fixture
def account(inverter_entry):
    coordinator = inverter_entry.runtime_data
    coordinator._record_connectivity(SERIAL, True)
    coordinator.data[SERIAL] = {
        "Model": "SMILE5-INV", N.BatteryIO: 0, N.GridIOTotal: 0,
        N.evchargersn: EV, N.evchargerstatusraw: 3,
        "Inverter Cloud Connectivity": True, "Telemetry Stale": False, "Last Successful Power Update": NOW,
    }
    coordinator.extra_chargers[SERIAL] = {EXTRA: {N.evchargersn: EXTRA, N.evchargerstatusraw: 1}}
    return inverter_entry


@pytest.fixture
def polling_account(inverter_entry, mock_api, freezer):
    """A fresh coordinator with valid zeroes from both totals endpoints."""
    freezer.move_to(NOW)
    _configure_success_api(mock_api, serial=SERIAL)
    mock_api.getOneDateEnergyBySn.return_value = {
        "theDate": NOW.date().isoformat(), "epv": 0, "eOutput": 0, "eCharge": 0, "eGridCharge": 0,
    }
    mock_api.getSumDataForCustomer.return_value = {"todayIncome": 0, "moneyType": "USD"}
    return inverter_entry


def _entities(entry):
    coordinator = entry.runtime_data
    entities = [
        *telemetry.inverter_sensors(coordinator, entry, SERIAL, None),
        *telemetry.inverter_binary_sensors(coordinator, entry, SERIAL, None),
        *telemetry.ev_binary_sensors(coordinator, entry, SERIAL, CHARGER_INFO, EV),
    ]
    return {e._key: e for e in entities}


def test_telemetry_has_distinct_ids_and_expected_defaults(account, mock_api):
    legacy = _entities(account)
    assert len(legacy) == len({e.unique_id for e in legacy.values()}) == 22
    assert {key for key, entity in legacy.items() if entity.entity_registry_enabled_default} == {
        "grid_import_power", "grid_export_power", "battery_charging_power", "battery_discharging_power",
        "battery_operating_state", "estimated_stored_energy", "inverter_cloud_connectivity", "telemetry_stale",
        "ev_connected", "ev_charging", "ev_charger_fault",
    }
    for key, entity in legacy.items():
        platform = "binary_sensor" if isinstance(entity, BinarySensorEntity) else "sensor"
        assert entity.entity_id == f"{platform}.{SERIAL.lower()}_{key}"
        assert entity.translation_key == key
        if key.endswith("_power"):
            assert entity.device_class == SensorDeviceClass.POWER
            assert entity.state_class == SensorStateClass.MEASUREMENT
            assert entity.native_unit_of_measurement == UnitOfPower.WATT
        if key.startswith("last_successful_"):
            assert entity.device_class == SensorDeviceClass.TIMESTAMP
            assert entity.entity_category == EntityCategory.DIAGNOSTIC
        _ = entity.available
    assert not mock_api.mock_calls


def test_limited_inverter_omits_unsupported_power_and_battery_directions(account):
    account.runtime_data.data[SERIAL]["Model"] = "Storion-S5"
    names = _entities(account)
    assert not any(key.endswith("_power") or key.startswith("battery_") for key in names)
    assert names["last_successful_power_update"].native_value == NOW


async def test_limited_inverter_does_not_advertise_a_missing_solar_to_load_sensor(account, mock_hass):
    account.runtime_data.data[SERIAL].update({
        "Model": "Storion-S5", N.DailyEnergyDate: "2026-12-28", N.DailyPvGeneration: 5, N.DailyFeedIn: 0,
        N.DailyBatteryCharge: 2, N.DailyGridCharge: 1,
    })
    status = _entities(account)["inverter_cloud_connectivity"].extra_state_attributes
    assert status["solar_to_load_status"] == "unsupported_model"
    assert status["solar_to_battery_status"] == "available"
    report = await async_get_config_entry_diagnostics(mock_hass, account)
    assert report["daily_energy"]["inverter_1"]["solar_to_load_unavailable_reason"] == "unsupported_model"


@pytest.mark.parametrize(("model", "source", "soc", "capacity", "expected"), [
    ("SMILE5-INV", N.BatterySOC, 100, 9.09, 9.09),
    ("SMILE5-INV", N.BatterySOC, 0, 13.34, 0),
    ("SMILE-T10-HV-INV", N.BatterySOC, 10, 15.5648, 1.55648),
    ("SMILE-S6-HV-INV", N.BatterySOC, 12.4, 4.6816, 0.5805184),
    ("SMILE-G3-T20-INV", N.BatterySOC, 7.2, 37.208, 2.678976),
    ("Storion-S5", N.StateOfCharge, 50, 8, 4),
])
def test_estimate_uses_fresh_soc_and_current_capacity(account, mock_api, model, source, soc, capacity, expected):
    co = account.runtime_data
    data = co.data[SERIAL]
    data.update({"Model": model, source: soc, N.surplusCobat: capacity, N.usCapacity: 90})
    sensor = _entities(account)["estimated_stored_energy"]
    assert sensor.device_class == SensorDeviceClass.ENERGY_STORAGE
    assert sensor.native_unit_of_measurement == UnitOfEnergy.KILO_WATT_HOUR
    assert sensor.state_class == SensorStateClass.MEASUREMENT
    assert sensor.available and sensor.native_value == pytest.approx(expected)
    assert sensor.last_reset is None
    data["Telemetry Stale"] = True
    assert not sensor.available and sensor.native_value is None
    data["Telemetry Stale"] = False
    co._cloud_by_serial[SERIAL] = False
    assert not sensor.available and sensor.native_value is None
    assert not mock_api.mock_calls


@pytest.mark.parametrize(("soc", "capacity"), [
    (None, 10), (True, 10), ("30", 10), (-1, 10), (101, 10), (float("nan"), 10),
    (10, None), (10, False), (10, "15"), (10, -1), (10, 0), (10, float("inf")), (10, 10**400),
])
def test_estimate_never_falls_back_to_nameplate_capacity_or_zero(account, soc, capacity):
    account.runtime_data.data[SERIAL].update({N.BatterySOC: soc, N.surplusCobat: capacity, N.cobat: 15})
    sensor = _entities(account)["estimated_stored_energy"]
    assert sensor.native_value is None and not sensor.available


async def test_cloud_attributes_explain_individual_readings_and_controls(account, mock_hass, mock_api):
    co = account.runtime_data
    data = co.data[SERIAL]
    data.update(co.parser.parse_energy_data({
        "theDate": "2026-12-28", "eCharge": 0, "eGridCharge": 0.7, "epv": 1, "eOutput": 2,
    }))
    entities = _entities(account)
    cloud = entities["inverter_cloud_connectivity"]
    assert cloud.is_on
    status = cloud.extra_state_attributes
    assert status == {
        "control_profile": PROFILE_SELF_CONSUMPTION_PLUS,
        "schedule_status": "read_only_profile",
        "backup_reserve_status": "read_only_profile",
        "solar_to_battery_status": "grid_charge_exceeds_battery_charge",
        "solar_to_load_status": "feed_in_exceeds_generation",
        "today_income_status": "missing_or_invalid_income",
    }
    translations = json.loads((Path(telemetry.__file__).parent / "translations/en.json").read_text(encoding="utf-8"))
    labels = translations["entity"]["binary_sensor"][cloud.translation_key]["state_attributes"]
    assert all(labels[key]["state"][value] for key, value in status.items())
    report = await async_get_config_entry_diagnostics(mock_hass, account)
    for key in ("solar_to_battery", "solar_to_load", "today_income"):
        assert report["daily_energy"]["inverter_1"][f"{key}_unavailable_reason"] == status[f"{key}_status"]
    assert report["schedule_live"]["inverter_1"]["schedule_status"] == status["schedule_status"]
    assert entities["telemetry_stale"].extra_state_attributes is None
    assert not mock_api.mock_calls

    # Equal counters and zero income are valid. Power freshness is independent.
    data.update({N.DailyGridCharge: 0, N.DailyFeedIn: 1, N.TodayIncome: 0, "Telemetry Stale": True})
    for key in ("solar_to_battery", "solar_to_load", "today_income"):
        assert cloud.extra_state_attributes[f"{key}_status"] == "available"
    data.pop(N.DailyBatteryCharge)
    assert cloud.extra_state_attributes["solar_to_battery_status"] == "missing_or_invalid_counter"
    data.pop(N.DailyEnergyDate)
    assert cloud.extra_state_attributes["solar_to_load_status"] == "missing_or_invalid_source_date"
    assert cloud.extra_state_attributes["today_income_status"] == "available"
    co.last_update_success = False
    assert cloud.is_on is False
    assert all(v == "cloud_unavailable" for k, v in cloud.extra_state_attributes.items() if k.endswith("_status"))
    report = await async_get_config_entry_diagnostics(mock_hass, account)
    for key in ("solar_to_battery", "solar_to_load", "today_income"):
        assert report["daily_energy"]["inverter_1"][f"{key}_unavailable_reason"] == "cloud_unavailable"
    co.data.clear()
    assert cloud.extra_state_attributes is None


async def _assert_energy_status(entry, cloud, solar, income):
    """A working power channel stays online even when the other reads fail."""
    assert cloud.is_on
    attrs = cloud.extra_state_attributes
    report = await async_get_config_entry_diagnostics(entry.runtime_data.hass, entry)
    daily = report["daily_energy"]["inverter_1"]
    for key, expected in (("solar_to_battery", solar), ("solar_to_load", solar), ("today_income", income)):
        assert attrs[f"{key}_status"] == expected
        assert (daily[f"{key}_unavailable_reason"] or "available") == expected


async def test_first_power_waits_for_totals_before_reporting_missing_data(polling_account, mock_api, freezer):
    polling_account.state = ConfigEntryState.SETUP_IN_PROGRESS
    co = polling_account.runtime_data
    co.enable_staged_startup()
    await co.async_config_entry_first_refresh()
    entities = _entities(polling_account)
    cloud = entities["inverter_cloud_connectivity"]
    await _assert_energy_status(polling_account, cloud, "starting", "starting")
    daily = entities["last_successful_daily_energy_update"]
    summary = entities["last_successful_summary_update"]
    assert not daily.available and not summary.available
    mock_api.getOneDateEnergyBySn.assert_not_awaited()
    mock_api.getSumDataForCustomer.assert_not_awaited()

    freezer.tick(3)
    await co.async_refresh()
    assert co.startup_pending  # The schedule and charger reads are still pending.
    await _assert_energy_status(polling_account, cloud, "available", "available")
    assert daily.native_value == summary.native_value == datetime.now(UTC)
    freezer.tick(5)
    await co.async_refresh()
    assert not co.startup_pending
    assert daily.native_value == summary.native_value < datetime.now(UTC)
    mock_api.getOneDateEnergyBySn.assert_awaited_once()
    mock_api.getSumDataForCustomer.assert_awaited_once()


@pytest.mark.parametrize(("daily_fails", "summary_fails"), [(True, False), (False, True), (True, True)])
async def test_totals_timeouts_keep_independent_last_success_and_recover(
    polling_account, mock_api, freezer, daily_fails, summary_fails,
):
    co = polling_account.runtime_data
    await co.async_refresh()
    entities = _entities(polling_account)
    cloud = entities["inverter_cloud_connectivity"]
    daily = entities["last_successful_daily_energy_update"]
    summary = entities["last_successful_summary_update"]
    assert daily.native_value == summary.native_value == NOW
    healthy = cloud.extra_state_attributes

    freezer.tick(60)
    if daily_fails:
        mock_api.getOneDateEnergyBySn.side_effect = TimeoutError()
    if summary_fails:
        mock_api.getSumDataForCustomer.side_effect = TimeoutError()
    await co.async_refresh()
    await _assert_energy_status(
        polling_account, cloud,
        "daily_request_failed" if daily_fails else "available",
        "summary_request_failed" if summary_fails else "available",
    )
    assert daily.native_value == (NOW if daily_fails else datetime.now(UTC))
    assert summary.native_value == (NOW if summary_fails else datetime.now(UTC))

    mock_api.getOneDateEnergyBySn.side_effect = mock_api.getSumDataForCustomer.side_effect = None
    freezer.tick(60)
    await co.async_refresh()
    await _assert_energy_status(polling_account, cloud, "available", "available")
    assert daily.native_value == summary.native_value == datetime.now(UTC)
    assert cloud.extra_state_attributes == healthy  # Changing timestamps belong on separate entities.


async def test_successful_totals_replies_with_invalid_fields_are_not_request_failures(polling_account, mock_api):
    mock_api.getOneDateEnergyBySn.return_value = {"theDate": NOW.date().isoformat(), "eCharge": 1, "epv": 2}
    mock_api.getSumDataForCustomer.return_value = {"eload": 5, "todayIncome": "invalid"}
    await polling_account.runtime_data.async_refresh()
    cloud = _entities(polling_account)["inverter_cloud_connectivity"]
    await _assert_energy_status(polling_account, cloud, "missing_or_invalid_counter", "missing_or_invalid_income")


@pytest.mark.parametrize(("payload", "solar"), [
    (None, "missing_or_invalid_source_date"),
    ({"theDate": "2026-12-15", "eCharge": -1}, "missing_or_invalid_counter"),
    ({"theDate": "2027-01-01", "eCharge": 1}, "missing_or_invalid_source_date"),
])
async def test_empty_or_rejected_totals_keep_the_real_reason(polling_account, mock_api, payload, solar):
    co = polling_account.runtime_data
    mock_api.getOneDateEnergyBySn.return_value = payload
    mock_api.getSumDataForCustomer.return_value = None
    await co.async_refresh()
    entities = _entities(polling_account)
    cloud = entities["inverter_cloud_connectivity"]
    await _assert_energy_status(polling_account, cloud, solar, "missing_or_invalid_income")
    assert not entities["last_successful_daily_energy_update"].available
    assert not entities["last_successful_summary_update"].available
    co.hass.config_entries.async_update_entry.assert_not_called()

    mock_api.getOneDateEnergyBySn.side_effect = _api_error(6017)
    mock_api.getSumDataForCustomer.side_effect = _api_error(6017)
    await co.async_refresh()
    await _assert_energy_status(polling_account, cloud, "daily_request_failed", "summary_request_failed")


async def test_undated_energy_and_currency_alone_cannot_advance_last_success(polling_account, mock_api, freezer):
    co = polling_account.runtime_data
    await co.async_refresh()
    entities = _entities(polling_account)
    freezer.tick(60)
    mock_api.getOneDateEnergyBySn.return_value = {"eCharge": 7, "eGridCharge": 1}
    mock_api.getSumDataForCustomer.return_value = {"moneyType": "USD"}
    await co.async_refresh()
    await _assert_energy_status(
        polling_account, entities["inverter_cloud_connectivity"],
        "missing_or_invalid_source_date", "missing_or_invalid_income",
    )
    assert entities["last_successful_daily_energy_update"].native_value == NOW
    assert entities["last_successful_summary_update"].native_value == NOW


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


def test_energy_dashboard_sources_keep_signed_watts_and_separate_daily_totals(account):
    coordinator = account.runtime_data
    watts = {N.GridIOTotal: -150, N.BatteryIO: 400, N.Generation: 200}
    totals = {
        N.DailyGridConsumption: 1, N.DailyFeedIn: 2, N.DailyPvGeneration: 6,
        N.DailyBatteryCharge: 3, N.DailyBatteryDischarge: 4,
    }
    coordinator.data[SERIAL].update({**watts, **totals, N.DailyEnergyDate: "2026-12-28"})
    sources = {
        d.key: AlphaESSSensor(coordinator, account, SERIAL, d, "AUD")
        for d in FULL_SENSOR_DESCRIPTIONS if d.key in watts or d.key in totals
    }
    for key, value in watts.items():
        sensor = sources[key]
        assert sensor.available and sensor.native_value == value
        assert sensor.device_class == SensorDeviceClass.POWER
        assert sensor.native_unit_of_measurement == UnitOfPower.WATT
        assert sensor.state_class == SensorStateClass.MEASUREMENT
    for key, value in totals.items():
        sensor = sources[key]
        assert sensor.available and sensor.native_value == value
        assert sensor.device_class == SensorDeviceClass.ENERGY
        assert sensor.native_unit_of_measurement == UnitOfEnergy.KILO_WATT_HOUR
        assert sensor.state_class == SensorStateClass.TOTAL
    directions = _entities(account)
    assert directions["grid_export_power"].native_value == 150
    assert directions["battery_discharging_power"].native_value == 400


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
