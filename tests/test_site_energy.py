"""Calendar and Recorder regression tests."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.components.sensor import SensorStateClass
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.exceptions import ConfigEntryError

from custom_components.alphaess.energy import (
    ENERGY_CYCLES,
    INCOME_CURRENCIES,
    INCOME_CYCLES,
    INCOME_RESET_AFTER,
    LAST_SUMMARY_UPDATE,
    RESET_AFTER,
    SUMMARY_READ_ISSUE,
    async_load_time_zones,
    async_prepare_resets,
    energy_difference,
    query_date,
    reset_time,
)
from custom_components.alphaess.enums import AlphaESSNames as N
from custom_components.alphaess.sensor import DATED_TOTALS, AlphaESSSensor
from custom_components.alphaess.sensorlist import FULL_SENSOR_DESCRIPTIONS, LOCAL_IP_SYSTEM_SENSORS
from custom_components.alphaess.telemetry import inverter_binary_sensors

from .conftest import FakeEntry
from .test_coordinator_polling import SERIAL, SERIAL2, _configure_success_api


def site(zone):
    sub = SimpleNamespace(subentry_type="inverter", data={"serial_number": SERIAL, "time_zone": zone})
    return FakeEntry(subentries={"sub": sub})


async def test_income_rollover_supplies_correct_recorder_metadata(make_coordinator, mock_hass, mock_api, freezer):
    """Upgrade, rollover and signed corrections use HA's TOTAL and last_reset contract."""
    freezer.move_to("2026-12-31T13:29:00Z")
    entry = site("Australia/Adelaide")
    await async_load_time_zones(entry)
    entry.data[RESET_AFTER] = 1
    mock_hass.config_entries.async_update_entry.side_effect = lambda entry, data: setattr(entry, "data", data)
    async_prepare_resets(mock_hass, entry)
    assert entry.data[RESET_AFTER] == 1
    cutoff = entry.data[INCOME_RESET_AFTER]
    _configure_success_api(mock_api)
    mock_api.getOneDateEnergyBySn.return_value = {"theDate": "2026-12-31", "epv": 12}
    co = make_coordinator(entry=entry)
    desc = next(d for d in FULL_SENSOR_DESCRIPTIONS if d.key == N.TodayIncome)
    sensor = AlphaESSSensor(co, entry, SERIAL, desc, "AUD")
    assert sensor.state_class == SensorStateClass.TOTAL

    async def poll(value, reset):
        mock_api.getSumDataForCustomer.return_value = {"todayIncome": value}
        await co.async_refresh()
        assert sensor.available and sensor.native_value == value
        assert sensor.last_reset == reset
        assert (sensor.state_attributes or {}).get("last_reset") == (reset.isoformat() if reset else None)

    await poll(5, None)  # Mid-cycle upgrade must not count those five dollars again.
    midnight = datetime(2026, 12, 31, 13, 30, tzinfo=UTC)
    freezer.move_to(midnight)
    await poll(0, midnight)
    assert entry.data[ENERGY_CYCLES][SERIAL]["day"] == "2026-12-31"  # Independent, lagging daily API.
    assert entry.data[INCOME_CYCLES][SERIAL]["day"] == "2027-01-01"
    freezer.tick(300)
    await poll(2, midnight)
    freezer.tick(300)
    await poll(-1, midnight)  # Signed, same-day adjustment, not another reset.
    async_prepare_resets(mock_hass, entry)
    assert entry.data[INCOME_RESET_AFTER] == cutoff


async def test_income_rollover_rejects_carried_amount_and_keeps_cycle_across_reload(
    make_coordinator, mock_hass, mock_api, freezer,
):
    """A failed read, unchanged prior-day summary or timezone edit cannot create another reset."""
    freezer.move_to("2026-12-31T13:29:00Z")
    mock_hass.config_entries.async_update_entry.side_effect = lambda entry, data: setattr(entry, "data", data)
    _configure_success_api(mock_api)
    desc = next(d for d in FULL_SENSOR_DESCRIPTIONS if d.key == N.TodayIncome)

    async def load(entry):
        await async_load_time_zones(entry)
        return AlphaESSSensor(make_coordinator(entry=entry), entry, SERIAL, desc, "AUD")

    entry = site("Australia/Adelaide")
    sensor = await load(entry)

    async def poll(value):
        mock_api.getSumDataForCustomer.return_value = {"todayIncome": value, "totalIncome": 20}
        await sensor.coordinator.async_refresh()
        assert sensor.coordinator.data[SERIAL][N.Income] == 20

    await poll(5)
    assert sensor.available
    freezer.move_to("2026-12-31T13:30:00Z")
    for value in (None, 5, 5):
        await poll(value)
        assert not sensor.available and sensor.last_reset is None
        assert entry.data[INCOME_CYCLES][SERIAL]["day"] == "2026-12-31"
    assert sensor.coordinator.data[SERIAL][SUMMARY_READ_ISSUE] == "awaiting_summary"
    await poll(0.5)
    midnight = datetime(2026, 12, 31, 13, 30, tzinfo=UTC)
    assert sensor.last_reset == midnight
    restored = site("Europe/Berlin")
    restored.data = dict(entry.data)
    sensor = await load(restored)
    await poll(1)
    assert not sensor.available and sensor.last_reset is None  # Still Dec 31 in Berlin.
    freezer.move_to("2026-12-31T23:05:00Z")
    await poll(1)
    assert sensor.available and sensor.last_reset == midnight
    assert mock_hass.config_entries.async_update_entry.call_count == 3


@pytest.mark.parametrize("restart", ["reload", "stop", "pending"])
async def test_income_rollover_survives_restart(
    make_coordinator, mock_hass, mock_api, freezer, restart,
):
    """The old day's final amount must not be counted again on a fresh coordinator."""
    freezer.move_to("2026-12-31T13:28:00Z")
    entry = site("Australia/Adelaide")
    await async_load_time_zones(entry)
    mock_hass.config_entries.async_update_entry.side_effect = lambda entry, data: setattr(entry, "data", data)
    _configure_success_api(mock_api)
    mock_api.getOneDateEnergyBySn.return_value = None
    co = make_coordinator(entry=entry)

    async def poll(value):
        mock_api.getSumDataForCustomer.return_value = {"todayIncome": value}
        await co.async_refresh()
        return co.data[SERIAL]

    await poll(1)
    freezer.tick(60)
    last = (await poll(5))[LAST_SUMMARY_UPDATE]
    assert last is not None
    mock_hass.config_entries.async_update_entry.assert_called_once()
    stop_event, save = mock_hass.bus.async_listen_once.call_args.args
    assert stop_event == EVENT_HOMEASSISTANT_STOP
    entry.async_on_unload.assert_any_call(save)
    entry.async_on_unload.assert_any_call(mock_hass.bus.async_listen_once.return_value)
    if restart == "reload":
        save()
    elif restart == "stop":
        save(object())
    freezer.tick(60)
    if restart == "pending":
        # Even if shutdown doesn't complete, the pending amount is already saved.
        for _ in range(2):
            values = await poll(5)
            assert values[N.TodayIncome] is None
            assert values[LAST_SUMMARY_UPDATE] == last

    restored = site("Australia/Adelaide")
    restored.data = dict(entry.data)
    co = make_coordinator(entry=restored)
    for value in (None, 5, 5):
        values = await poll(value)
        assert values[N.TodayIncome] is None
        assert values[LAST_SUMMARY_UPDATE] is None
        assert co.defers_currency(SERIAL)
        assert restored.data[INCOME_CYCLES][SERIAL]["day"] == "2026-12-31"
    assert mock_hass.config_entries.async_update_entry.call_count == 2
    assert (await poll(0))[N.TodayIncome] == 0
    assert co.data[SERIAL][N.CurrencyCode] == mock_hass.config.currency
    assert restored.data[INCOME_CYCLES][SERIAL]["day"] == "2027-01-01"
    assert (await poll(5))[N.TodayIncome] == 5  # Same value, once a new day is confirmed.
    assert (await poll(-2))[N.TodayIncome] == -2
    assert "amount" not in restored.data[INCOME_CYCLES][SERIAL]
    assert mock_hass.config_entries.async_update_entry.call_count == 3
    _, save = mock_hass.bus.async_listen_once.call_args.args
    save()
    save()
    assert restored.data[INCOME_CYCLES][SERIAL]["amount"] == -2
    assert mock_hass.config_entries.async_update_entry.call_count == 4


@pytest.mark.parametrize("before_midnight", [True, False])
async def test_missing_site_does_not_erase_income_guard(make_coordinator, mock_hass, mock_api, freezer, before_midnight):
    """A sibling-only inventory cannot turn a carried amount into a second payment."""
    freezer.move_to("2026-12-31T23:59:00Z")
    entry = site("UTC")
    await async_load_time_zones(entry)
    mock_hass.config_entries.async_update_entry.side_effect = lambda entry, data: setattr(entry, "data", data)
    _configure_success_api(mock_api)
    co = make_coordinator(entry=entry)

    async def poll(serials, amount=5):
        mock_api.getESSList.return_value = [{"sysSn": sn, "minv": "SMILE5-INV"} for sn in serials]
        mock_api.getSumDataForCustomer.side_effect = lambda sn: {"todayIncome": amount if sn == SERIAL else 0}
        await co.async_refresh()
        assert co.last_update_success and co.data[SERIAL2][N.TodayIncome] == 0

    await poll([SERIAL, SERIAL2])
    assert co.data[SERIAL][N.TodayIncome] == 5
    if not before_midnight:
        freezer.tick(60)
        await poll([SERIAL, SERIAL2])
        assert co.data[SERIAL][N.TodayIncome] is None
    await poll([SERIAL2])
    assert SERIAL not in co.data
    freezer.tick(60)
    await poll([SERIAL2, SERIAL])
    assert co.data[SERIAL][N.TodayIncome] is None
    assert co.data[SERIAL][SUMMARY_READ_ISSUE] == "awaiting_summary"
    assert entry.data[INCOME_CYCLES][SERIAL]["day"] == "2026-12-31"
    await poll([SERIAL2, SERIAL], amount=0)
    assert co.data[SERIAL][N.TodayIncome] == 0
    assert entry.data[INCOME_CYCLES][SERIAL]["day"] == "2027-01-01"


@pytest.mark.parametrize(("confirmed", "on_reload"), [("EUR", None), ("€", "NaN"), ("CAD", "$")])
async def test_currency_after_reload_uses_prior_confirmation(make_coordinator, mock_hass, mock_api, confirmed, on_reload):
    """A lifetime-only site has no daily income cycle in which to store its unit."""
    mock_hass.config.currency = "AUD"
    mock_hass.config_entries.async_update_entry.side_effect = lambda entry, data: setattr(entry, "data", data)
    _configure_success_api(mock_api)
    entry = site(None)
    expected = "CAD" if confirmed == "CAD" else "EUR"
    co = make_coordinator(entry=entry)
    mock_api.getSumDataForCustomer.return_value = {"moneyType": confirmed, "totalIncome": 25}
    await co.async_refresh()
    await co.async_refresh()
    assert entry.data[INCOME_CURRENCIES] == {SERIAL: expected}
    assert INCOME_CYCLES not in entry.data
    mock_hass.config_entries.async_update_entry.assert_called_once()

    restored = site(None)
    restored.data = dict(entry.data)
    co = make_coordinator(entry=restored)
    co.enable_staged_startup()
    mock_api.getSumDataForCustomer.return_value = {"moneyType": on_reload, "totalIncome": 26, "todayIncome": 1}
    await co.async_refresh()
    await co.async_complete_startup()
    assert co.data[SERIAL][N.CurrencyCode] == expected
    assert co.data[SERIAL][N.TodayIncome] == 1 and co.data[SERIAL][N.Income] == 26
    mock_api.getSumDataForCustomer.return_value = {"moneyType": expected, "totalIncome": 27}
    await co.async_refresh()
    assert co.data[SERIAL][N.Income] == 27

    mock_api.getSumDataForCustomer.return_value = {"moneyType": "GBP", "totalIncome": 30}
    await co.async_refresh()
    assert co.data[SERIAL][SUMMARY_READ_ISSUE] == "currency_mismatch"
    assert restored.data[INCOME_CURRENCIES][SERIAL] == expected
    reloaded = make_coordinator(entry=restored)
    await reloaded.async_refresh()
    assert reloaded.data[SERIAL][N.CurrencyCode] == "GBP"
    assert reloaded.data[SERIAL][N.Income] == 30
    assert restored.data[INCOME_CURRENCIES][SERIAL] == "GBP"


async def test_both_rollovers_follow_the_inverter_calendar(make_coordinator, freezer):
    entry = site("Australia/Adelaide")
    await async_load_time_zones(entry)
    coordinator = make_coordinator(entry=entry)
    coordinator._record_connectivity(SERIAL, True)
    freezer.move_to("2026-12-14T13:29:59Z")
    assert query_date(entry, SERIAL) == "2026-12-14"
    freezer.move_to("2026-12-14T13:30:00Z")
    assert query_date(entry, SERIAL) == "2026-12-15"
    sensors = {
        d.key: AlphaESSSensor(coordinator, entry, SERIAL, d, "AUD")
        for d in FULL_SENSOR_DESCRIPTIONS
    }
    assert sensors[N.BatterySOC].last_reset is None
    assert all(d.key != N.registerKey for d in LOCAL_IP_SYSTEM_SENSORS)
    for day, value in [(13, 33.6), (14, 48.6), (15, 0)]:
        date = f"2026-12-{day}"
        coordinator.data = {SERIAL: {N.DailyEnergyDate: date, **dict.fromkeys(DATED_TOTALS, value)}}
        for key in DATED_TOTALS:
            assert sensors[key].state_class == SensorStateClass.TOTAL
            assert sensors[key].available
            assert sensors[key].native_value == value
            assert sensors[key].last_reset == datetime(2026, 12, day - 1, 13, 30, tzinfo=UTC)
    entry.data[RESET_AFTER] = datetime(2026, 12, 15, 3, tzinfo=UTC).timestamp()
    assert sensors[N.DailyPvGeneration].last_reset is None and sensors[N.DailyPvGeneration].available
    coordinator.data[SERIAL][N.DailyEnergyDate] = "2026-12-16"
    assert sensors[N.DailyPvGeneration].last_reset == datetime(2026, 12, 15, 13, 30, tzinfo=UTC)
    coordinator.cloud_available = False
    assert not sensors[N.DailyPvGeneration].available
    coordinator.cloud_available = True
    coordinator.data[SERIAL][N.DailyEnergyDate] = "bad-date"
    assert not sensors[N.DailyPvGeneration].available
    assert reset_time(entry, SERIAL, None) is None
    coordinator.data[SERIAL] = coordinator.parser.parse_energy_data(
        {"eGridCharge": 0.7, "eCharge": 0, "epv": 0, "eOutput": 2, "theDate": "2026-12-15"}
    )
    assert not sensors[N.SolarToBattery].available and not sensors[N.SolarToLoad].available
    assert sensors[N.DailyGridCharge].native_value == 0.7
    assert energy_difference(0.3, 0.2) == 0.1


async def test_calendar_dst_and_invalid_zone():
    entry = site("Australia/Adelaide")
    await async_load_time_zones(entry)
    assert reset_time(entry, SERIAL, "2026-10-05") - reset_time(entry, SERIAL, "2026-10-04") == timedelta(hours=23)
    with pytest.raises(ConfigEntryError):
        await async_load_time_zones(site("../not-a-zone"))


async def test_one_reset_per_source_day_across_reloads_and_late_samples(
    make_coordinator, mock_hass, mock_api, freezer,
):
    """Use actual polling and sensor state, including a same-day zone edit."""
    freezer.move_to("2026-12-16T09:00:00Z")
    entry = site("Australia/Adelaide")
    entry.data[RESET_AFTER] = datetime(2026, 12, 15, tzinfo=UTC).timestamp()
    mock_hass.config_entries.async_update_entry.side_effect = lambda entry, data: setattr(entry, "data", data)
    mock_api.getESSList.return_value = [{"sysSn": SERIAL, "minv": "SMILE5-INV"}]
    mock_api.getLastPowerData.return_value = {"soc": 25}
    desc = next(d for d in FULL_SENSOR_DESCRIPTIONS if d.key == N.DailyPvGeneration)

    async def load(entry):
        await async_load_time_zones(entry)
        coordinator = make_coordinator(entry=entry, alt=True)
        return AlphaESSSensor(coordinator, entry, SERIAL, desc, "AUD")

    async def poll(day, value):
        mock_api.getOneDateEnergyBySn.return_value = {"theDate": day, "epv": value}
        await sensor.coordinator.async_refresh()
        assert sensor.coordinator.last_update_success
        assert sensor.coordinator.data[SERIAL][N.BatterySOC] == 25

    sensor = await load(entry)
    await poll("2026-12-16", 12)
    original = sensor.last_reset
    assert original == datetime(2026, 12, 15, 13, 30, tzinfo=UTC)
    restored = site("Europe/Berlin")
    restored.data = dict(entry.data)
    sensor = await load(restored)
    await poll("2026-12-16", 12)
    assert sensor.last_reset == original and sensor.native_value == 12
    await poll("2026-12-16", 11.9)
    assert sensor.last_reset == original and sensor.native_value == 11.9
    mock_hass.config_entries.async_update_entry.assert_called_once()

    freezer.move_to("2026-12-16T23:01:00Z")
    await poll("2026-12-17", 0.2)
    midnight = datetime(2026, 12, 16, 23, tzinfo=UTC)
    assert sensor.available and sensor.last_reset == midnight
    for day in ("2026-12-16", "2026-12-18", "bad-date"):
        await poll(day, 12)
        assert not sensor.available and sensor.last_reset is None
    await poll("2026-12-17", 0.3)
    assert sensor.available and sensor.last_reset == midnight and sensor.native_value == 0.3
    assert mock_hass.config_entries.async_update_entry.call_count == 2
    assert restored.data[ENERGY_CYCLES][SERIAL]["day"] == "2026-12-17"


@pytest.mark.parametrize("timeout", [False, True])
async def test_fast_poll_refreshes_summary_once_at_site_midnight(make_coordinator, mock_hass, mock_api, freezer, timeout):
    """A failed midnight read must neither leak yesterday's values nor retry every fast tick."""
    freezer.move_to("2026-12-31T13:29:45Z")
    entry = site("Australia/Adelaide")
    await async_load_time_zones(entry)
    mock_hass.config_entries.async_update_entry.side_effect = lambda entry, data: setattr(entry, "data", data)
    _configure_success_api(mock_api)
    mock_api.getOneDateEnergyBySn.return_value = {"theDate": "2026-12-31", "epv": 15}
    mock_api.getSumDataForCustomer.return_value = {"todayIncome": 5, "epvtoday": 15, "totalIncome": 300}
    co = make_coordinator(entry=entry, alt=True, scan_seconds=3600)
    await co.async_refresh()
    sensors = {
        d.key: AlphaESSSensor(co, entry, SERIAL, d, "AUD")
        for d in FULL_SENSOR_DESCRIPTIONS if d.key in {N.TodayIncome, N.TodayGeneration, N.DailyPvGeneration}
    }
    cloud = next(e for e in inverter_binary_sensors(co, entry, SERIAL, None) if e._key == "inverter_cloud_connectivity")
    assert sensors[N.TodayIncome].native_value == 5 and sensors[N.TodayGeneration].native_value == 15

    freezer.move_to("2026-12-31T13:30:00Z")
    mock_api.getOneDateEnergyBySn.return_value = {"theDate": "2027-01-01", "epv": 0}
    mock_api.getSumDataForCustomer.return_value = {"todayIncome": 0, "epvtoday": 0, "totalIncome": 300}
    if timeout:
        mock_api.getSumDataForCustomer.side_effect = TimeoutError
    await co.async_refresh()
    assert co.last_update_success and co.data[SERIAL][N.LastPollType] == "fast" and cloud.is_on
    assert sensors[N.DailyPvGeneration].available and sensors[N.DailyPvGeneration].native_value == 0
    assert co.data[SERIAL][N.Income] == 300
    for key in (N.TodayIncome, N.TodayGeneration):
        assert sensors[key].available is (not timeout)
        assert sensors[key].native_value == (None if timeout else 0)
    assert cloud.extra_state_attributes["today_income_status"] == ("summary_request_failed" if timeout else "available")

    mock_api.getSumDataForCustomer.side_effect = None
    freezer.move_to("2026-12-31T13:30:15Z")
    await co.async_refresh()
    assert mock_api.getSumDataForCustomer.await_count == 2
    assert sensors[N.TodayIncome].available is (not timeout)
    freezer.move_to("2026-12-31T14:30:00Z")
    await co.async_refresh()
    assert co.data[SERIAL][N.LastPollType] == "full"
    assert mock_api.getSumDataForCustomer.await_count == 3
    assert sensors[N.TodayIncome].available and sensors[N.TodayIncome].native_value == 0
    assert cloud.extra_state_attributes["today_income_status"] == "available"


async def test_fast_poll_expires_only_the_sibling_whose_local_day_changed(make_coordinator, mock_api, freezer):
    """Stale daily counters must not decide whether an undated summary belongs to today."""
    freezer.move_to("2026-12-31T13:29:45Z")
    entry = site("Australia/Adelaide")
    entry.subentries["other"] = SimpleNamespace(
        subentry_type="inverter", data={"serial_number": SERIAL2, "time_zone": "Europe/Berlin"},
    )
    await async_load_time_zones(entry)
    _configure_success_api(mock_api)
    mock_api.getESSList.return_value.insert(0, {"sysSn": SERIAL2, "minv": "SMILE5-INV"})
    mock_api.getOneDateEnergyBySn.return_value = {"theDate": "2026-12-31", "epv": 15}
    mock_api.getSumDataForCustomer.return_value = {"todayIncome": 5, "epvtoday": 15}
    co = make_coordinator(entry=entry, alt=True, scan_seconds=3600)
    await co.async_refresh()
    cloud = next(e for e in inverter_binary_sensors(co, entry, SERIAL, None) if e._key == "inverter_cloud_connectivity")
    mock_api.getSumDataForCustomer.reset_mock()

    # Berlin polls first. Adelaide has already crossed midnight but is waiting its turn.
    freezer.move_to("2026-12-31T13:30:00Z")
    await co.async_refresh()
    mock_api.getOneDateEnergyBySn.assert_awaited_with(SERIAL2, "2026-12-31")
    mock_api.getSumDataForCustomer.assert_not_awaited()
    assert co.data[SERIAL].get(N.TodayIncome) is None and co.data[SERIAL].get(N.TodayGeneration) is None
    assert cloud.extra_state_attributes["today_income_status"] == "awaiting_summary"
    assert co.data[SERIAL2][N.TodayIncome] == 5 and co.data[SERIAL2][N.TodayGeneration] == 15

    freezer.move_to("2026-12-31T13:30:15Z")
    mock_api.getSumDataForCustomer.return_value = {"todayIncome": 0, "epvtoday": 0}
    await co.async_refresh()
    mock_api.getOneDateEnergyBySn.assert_awaited_with(SERIAL, "2027-01-01")
    assert co.data[SERIAL][N.DailyEnergyDate] == "2026-12-31"
    mock_api.getSumDataForCustomer.assert_awaited_once_with(SERIAL)
    assert co.data[SERIAL][N.TodayIncome] == 0 and co.data[SERIAL][N.TodayGeneration] == 0
    assert cloud.extra_state_attributes["today_income_status"] == "available"
    assert co.data[SERIAL2][N.TodayIncome] == 5 and co.data[SERIAL2][N.TodayGeneration] == 15


@pytest.mark.parametrize("value", [None, True, -1, float("inf"), float("nan"), "1"])
def test_invalid_energy_never_becomes_a_reading(value):
    assert energy_difference(value, 0) is None
    assert energy_difference(0, value) is None
