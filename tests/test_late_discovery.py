"""Exercise deferred accessory setup against actual Core child registries."""
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.alphaess import binary_sensor, button, discovery, number, sensor
from custom_components.alphaess.const import DOMAIN
from custom_components.alphaess.device import build_inverter_device_info
from custom_components.alphaess.diagnostics import async_get_config_entry_diagnostics
from custom_components.alphaess.discovery import async_watch_topology, restore_charger_order
from custom_components.alphaess.energy import INCOME_CYCLES, LAST_SUMMARY_UPDATE, SUMMARY_READ_ISSUE
from custom_components.alphaess.enums import AlphaESSNames as N

from .conftest import FakeAddEntities
from .test_charger_topology import OTHER_SERIAL, SERIAL, _charger, _entry, _inverter, _register
from .test_charger_topology import native_registry as native_registry


@pytest.mark.parametrize("second_currency", ["GBP", None])
async def test_income_waits_for_each_inverter_summary(native_registry, make_coordinator, mock_api, second_currency):
    """Register the right monetary units even with no other topology changes."""
    hass, entries = native_registry
    hass.config.currency = "AUD"
    entry = _entry("account", [_inverter(), _inverter(OTHER_SERIAL, "other")])
    entries[entry.entry_id] = entry
    co = make_coordinator(entry=entry, ip_map={SERIAL: "192.0.2.1"})
    co.hass.config.currency = hass.config.currency
    entry.runtime_data = co
    mock_api.getLastPowerData.return_value = {"soc": 50}
    mock_api.getOneDayPowerBySn.return_value = [{"cbat": 25}]
    mock_api.getSumDataForCustomer.side_effect = [
        {"moneyType": "EUR", "totalIncome": 12, "todayIncome": 0},
        {"moneyType": second_currency, "totalIncome": 8, "todayIncome": 1},
    ]
    co.enable_staged_startup()
    co.set_prefetched_ess_list([
        {"sysSn": OTHER_SERIAL, "minv": "Storion-S5"},
        {"sysSn": SERIAL, "minv": "SMILE5-INV"},
    ])
    await co.async_refresh()
    async_watch_topology(hass, entry)
    added = FakeAddEntities()
    await sensor.async_setup_entry(hass, entry, added)
    await button.async_setup_entry(hass, entry, FakeAddEntities())
    income_keys = {N.Income, N.TodayIncome}
    assert not any(entity._key in income_keys for entity in added.entities)
    assert {entity._serial for entity in added.entities if entity._key == N.CurrencyCode} == set(co.data)

    for serial, currency, subentry_id in ((SERIAL, "EUR", "inverter"), (OTHER_SERIAL, second_currency, "other")):
        # A valid summary without a currency uses the HA fallback.
        with (
            patch.object(discovery, "async_migrate_charger_devices") as migrate,
            patch.object(button, "build_inverter_device_info") as build_buttons,
            patch.object(sensor, "inverter_sensors") as build_telemetry,
            patch.object(sensor, "AlphaESSSensor", wraps=sensor.AlphaESSSensor) as build_sensor,
        ):
            await co.async_refresh()
            co.async_update_listeners()
            migrate.assert_not_called()
            build_buttons.assert_not_called()
            build_telemetry.assert_not_called()
            assert build_sensor.call_count == 2
        batch, kwargs = added.calls[-1]
        assert kwargs["config_subentry_id"] == subentry_id
        assert len(batch) == 2 and {entity._key for entity in batch} == income_keys
        for entity in batch:
            assert entity._serial == serial
            assert entity.native_unit_of_measurement == (currency or "AUD")
            assert entity.available

    # Rediscovering an unrelated capability must not add the same entities again.
    co.data[SERIAL][N.softwareVersion] = "1"
    co.async_update_listeners()
    co.async_update_listeners()
    normal = FakeAddEntities()
    await sensor.async_setup_entry(hass, entry, normal)
    assert sorted((e.unique_id, e.entity_id) for e in added.entities) == sorted(
        (e.unique_id, e.entity_id) for e in normal.entities
    )
    assert len({e.unique_id for e in added.entities}) == len(added.entities)
    await hass.async_block_till_done()


@pytest.mark.parametrize("failure", [
    TimeoutError(), None, {}, {"totalIncome": None, "todayIncome": None},
    {"status": 200, "moneyType": "?", "todayIncome": "invalid"},
    {"moneyType": "NaN", "todayIncome": None},
])
async def test_failed_summary_retries_before_registering_income(native_registry, make_coordinator, mock_api, failure):
    """An inconclusive initial response must not fix a foreign site's unit to AUD."""
    hass, entries = native_registry
    entry = _entry("account", [_inverter()])
    entries[entry.entry_id] = entry
    coordinator = make_coordinator(entry=entry)
    coordinator.hass.config.currency = hass.config.currency = "AUD"
    entry.runtime_data = coordinator
    mock_api.getESSList.return_value = [{"sysSn": SERIAL, "minv": "SMILE5-INV"}]
    mock_api.getLastPowerData.return_value = {"soc": 50}
    mock_api.getSumDataForCustomer.side_effect = [failure, {"moneyType": "EUR", "totalIncome": 123}]
    coordinator.enable_staged_startup()
    await coordinator.async_refresh()
    async_watch_topology(hass, entry)
    added = FakeAddEntities()
    await sensor.async_setup_entry(hass, entry, added)
    await coordinator.async_complete_startup()
    assert coordinator.defers_currency(SERIAL)
    assert not any(entity._key in {N.Income, N.TodayIncome} for entity in added.entities)

    await coordinator.async_refresh()
    coordinator.async_update_listeners()
    income, = [entity for entity in added.entities if entity._key == N.Income]
    assert income.available and income.native_value == 123
    assert income.native_unit_of_measurement == "EUR"
    today, = [entity for entity in added.entities if entity._key == N.TodayIncome]
    assert today.native_unit_of_measurement == "EUR"
    await hass.async_block_till_done()


async def test_carried_income_alone_does_not_select_the_fallback_currency(
    native_registry, make_coordinator, mock_api,
):
    """A saved nonzero carryover must be rejected before unit discovery."""
    hass, entries = native_registry
    entry = _entry("account", [_inverter()])
    entries[entry.entry_id] = entry
    object.__setattr__(entry, "data", {INCOME_CYCLES: {SERIAL: {"day": "2020-01-01", "reset": 1, "amount": 5}}})
    co = entry.runtime_data = make_coordinator(entry=entry)
    co.hass.config.currency = hass.config.currency = "AUD"
    mock_api.getESSList.return_value = [{"sysSn": SERIAL, "minv": "SMILE5-INV"}]
    mock_api.getLastPowerData.return_value = {"soc": 50}
    mock_api.getSumDataForCustomer.side_effect = [
        {"todayIncome": 5}, {"moneyType": "EUR", "todayIncome": 0, "totalIncome": 15},
    ]
    await co.async_refresh()
    async_watch_topology(hass, entry)
    added = FakeAddEntities()
    await sensor.async_setup_entry(hass, entry, added)
    assert co.data[SERIAL][SUMMARY_READ_ISSUE] == "awaiting_summary"
    assert not any(entity._key in {N.Income, N.TodayIncome} for entity in added.entities)
    await co.async_refresh()
    incomes = [e for e in added.entities if e._key in {N.Income, N.TodayIncome}]
    assert {e.native_value for e in incomes} == {0, 15}
    assert all(e.native_unit_of_measurement == "EUR" for e in incomes)
    await hass.async_block_till_done()


@pytest.mark.parametrize(("first", "unit", "recovery"), [
    ({"moneyType": "EUR"}, "EUR", "€"),
    ({"todayIncome": 0}, "AUD", "AUD"),
])
async def test_registered_income_currency_survives_missing_and_conflicting_units(
    native_registry, make_coordinator, mock_api, first, unit, recovery,
):
    """Never publish another currency as the unit HA registered at discovery."""
    hass, entries = native_registry
    entry = _entry("account", [_inverter()])
    entries[entry.entry_id] = entry
    co = entry.runtime_data = make_coordinator(entry=entry)
    co.hass.config.currency = hass.config.currency = "AUD"
    mock_api.getESSList.return_value = [{"sysSn": SERIAL, "minv": "SMILE5-INV"}]
    mock_api.getLastPowerData.return_value = {"soc": 50}

    async def poll(summary):
        mock_api.getSumDataForCustomer.return_value = summary
        await co.async_refresh()
        return co.data[SERIAL]

    await poll(first)
    async_watch_topology(hass, entry)
    added = FakeAddEntities()
    await sensor.async_setup_entry(hass, entry, added)
    total, = [e for e in added.entities if e._key == N.Income]
    today, = [e for e in added.entities if e._key == N.TodayIncome]
    data = await poll({"todayIncome": 1, "totalIncome": 10})
    assert total.native_unit_of_measurement == today.native_unit_of_measurement == data[N.CurrencyCode] == unit
    assert total.native_value == 10 and today.native_value == 1
    last = data[LAST_SUMMARY_UPDATE]
    for code in ("USD", None, "NaN", "$"):
        data = await poll({"moneyType": code, "todayIncome": 2, "totalIncome": 11})
        assert data[SUMMARY_READ_ISSUE] == "currency_mismatch"
        assert data[N.CurrencyCode] == data["Currency"] == unit
        assert data["Reported Income Currency"] == ("USD" if code == "USD" else None)
        assert data[LAST_SUMMARY_UPDATE] == last
        assert not today.available and not total.available
        if code == "USD":
            late = FakeAddEntities()
            await sensor.async_setup_entry(hass, entry, late)
            deferred = [e for e in late.entities if e._key in {N.Income, N.TodayIncome}]
            assert len(deferred) == 2 and all(e.native_unit_of_measurement == unit for e in deferred)
    data = await poll({"eload": 3, "todayIncome": 2})
    assert data[N.TotalLoad] == 3 and not today.available
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["daily_energy"]["inverter_1"]["today_income_unavailable_reason"] == "currency_mismatch"
    data = await poll({"moneyType": recovery, "todayIncome": -1, "totalIncome": 9})
    assert data[SUMMARY_READ_ISSUE] is None
    assert today.available and today.native_value == -1 and total.available and total.native_value == 9
    assert len([e for e in added.entities if e._key in {N.Income, N.TodayIncome}]) == 2
    await hass.async_block_till_done()


async def test_currency_and_topology_change_together_use_one_full_discovery(native_registry, make_coordinator):
    """A connector and currency can appear in the same update during recovery."""
    hass, entries = native_registry
    entry = _entry("account", [_inverter()])
    entries[entry.entry_id] = entry
    co = make_coordinator(entry=entry)
    entry.runtime_data = co
    co.data = {SERIAL: {"Model": "SMILE5-INV"}}
    co.defers_currency = MagicMock(return_value=True)
    async_watch_topology(hass, entry)
    added = FakeAddEntities()
    await sensor.async_setup_entry(hass, entry, added)
    co.data[SERIAL].update({N.CurrencyCode: "GBP", N.ElectricVehiclePowerOne: 0})
    co.defers_currency.return_value = False
    with patch.object(discovery, "async_migrate_charger_devices", return_value={}) as migrate:
        co.async_update_listeners()
        migrate.assert_called_once()
    assert len(added.calls) == 2
    batch, _ = added.calls[-1]
    assert {entity._key for entity in batch} == {N.Income, N.TodayIncome, N.ElectricVehiclePowerOne, N.pev}
    assert all(entity.native_unit_of_measurement == "GBP" for entity in batch if entity._key in {N.Income, N.TodayIncome})
    with patch.object(sensor, "AlphaESSSensor") as build_sensor:
        co.async_update_listeners()
        build_sensor.assert_not_called()
    await hass.async_block_till_done()


async def test_logger_registry_error_does_not_block_new_entities(native_registry, make_coordinator, caplog):
    hass, entries = native_registry
    entry = _entry("account", [_inverter()])
    entries[entry.entry_id] = entry
    co = entry.runtime_data = make_coordinator(entry=entry)
    co.data = {SERIAL: {"Model": "SMILE5-INV"}}
    _register(hass, entry, "inverter", build_inverter_device_info(SERIAL, co.data[SERIAL]))
    async_watch_topology(hass, entry)
    added = MagicMock()
    co.discovery_callbacks.append((added, None))
    co.data[SERIAL].update({N.localIP: "192.0.2.1", N.deviceStatus: 1})
    with patch.object(dr.DeviceRegistry, "async_update_device", side_effect=ValueError("invalid metadata")):
        co.async_update_listeners()
    added.assert_called_once()
    assert "Could not update AlphaESS logger metadata" in caplog.text
    await hass.async_block_till_done()


async def test_multiple_chargers_discovered_after_first_refresh(native_registry, make_coordinator, mock_api):
    hass, entries = native_registry
    entry = _entry("account", [_inverter()])
    entries[entry.entry_id] = entry
    co = make_coordinator(entry=entry)
    co.data = {SERIAL: {"Model": "SMILE5-INV"}}
    co._record_connectivity(SERIAL, True)
    entry.runtime_data = co
    _register(hass, entry, "inverter", build_inverter_device_info(SERIAL, co.data[SERIAL]))
    co.async_add_listener = MagicMock()
    async_watch_topology(hass, entry)
    notify = co.async_add_listener.call_args.args[0]
    platforms = {}
    for module in (sensor, binary_sensor, button, number):
        platforms[module] = FakeAddEntities()
        await module.async_setup_entry(hass, entry, platforms[module])
    notify()
    assert len(dr.async_get(hass).child_devices) == 0
    mock_api.getEvChargerConfigList.return_value = [
        {"evchargerSn": "EV1", "evchargerModel": "FIRST"},
        {"evchargerSn": "EV2", "evchargerModel": "SECOND"},
    ]
    mock_api.getEvChargerStatusBySn.side_effect = [{"evchargerStatus": 1}, {"evchargerStatus": 3}]
    mock_api.getEvChargerCurrentsBySn.return_value = {"currentsetting": 16}
    unit = {"minv": "SMILE5-INV"}
    await co._fetch_ev_data(SERIAL, unit)
    co.data[SERIAL] = co._parse_inverter_data(unit)
    co.data[SERIAL].update({N.localIP: "192.0.2.1", N.deviceStatus: 1, N.hardwareVersion: "1", N.softwareVersion: "2"})
    notify()
    notify()
    assert len(dr.async_get(hass).child_devices) == 2
    assert dr.async_get(hass).async_get_device_by_identifier((DOMAIN, SERIAL), entry.entry_id).sw_version == "2"
    all_entities = [entity for platform in platforms.values() for entity in platform.entities]
    ids = [entity.entity_id for entity in all_entities]
    assert len(ids) == len(set(ids))
    assert sum(id.endswith("ev_charger_current_setting") for id in ids) == 1
    first, second = [
        entity for entity in platforms[sensor].entities
        if entity._key == N.evchargerstatus
    ]
    assert first.native_value == "available" and second.native_value == "charging" and second.available
    extra = [entity for entity in all_entities if getattr(entity, "_extra", False)]
    assert len(extra) == 4
    assert all(entity.available for entity in extra)
    assert sum(entity.is_on for entity in extra if isinstance(entity, binary_sensor.AlphaEVReadinessBinarySensor)) == 1
    action = next(entity for entity in extra if isinstance(entity, button.AlphaESSBatteryButton) and entity._key == N.stopcharging)
    action.hass = hass
    await action.async_press()
    mock_api.remoteControlEvCharger.assert_awaited_once_with(sysSn=SERIAL, evchargerSn="EV2", controlMode=0)
    uid = f"{entry.entry_id}_{SERIAL} - {N.evchargersn.value}"
    child = next(d for d in dr.async_get(hass).child_devices if (DOMAIN, "EV1") in d.identifiers)
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, uid, config_entry=entry, config_subentry_id="inverter", device_id=child.id,
    )
    co.primary_chargers.clear()
    restore_charger_order(hass, entry, co)
    assert co.primary_chargers == {SERIAL: "EV1"}
    mock_api.getEvChargerConfigList.return_value.reverse()
    mock_api.getEvChargerStatusBySn.side_effect = [TimeoutError, {"evchargerStatus": 2}]
    unit = {"minv": "SMILE5-INV"}
    await co._fetch_ev_data(SERIAL, unit)
    co.data[SERIAL] = co._parse_inverter_data(unit)
    notify()
    assert first.native_value == "preparing" and second.native_value is None
    mock_api.getEvChargerStatusBySn.side_effect = [{"evchargerStatus": 3}, {"evchargerStatus": 5}]
    await co._fetch_fast_ev(SERIAL)
    assert second.native_value == "suspended_ev"
    co.extra_chargers.clear()
    notify()
    assert not second.available and not action.available
    assert len(platforms[sensor].entities) == sum(isinstance(e, sensor.SensorEntity) for e in all_entities)
    await hass.async_block_till_done()


async def test_legacy_charger_not_treated_as_inverter(native_registry, make_coordinator):
    hass, _ = native_registry
    co = make_coordinator()
    restore_charger_order(hass, _entry("old", [_charger()]), co)
    assert not co.primary_chargers
