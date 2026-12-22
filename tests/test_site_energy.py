"""Calendar and Recorder regression tests."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.components.sensor import SensorStateClass
from homeassistant.exceptions import ConfigEntryError

from custom_components.alphaess.energy import (
    ENERGY_CYCLES,
    RESET_AFTER,
    async_load_time_zones,
    energy_difference,
    query_date,
    reset_time,
)
from custom_components.alphaess.enums import AlphaESSNames as N
from custom_components.alphaess.sensor import DATED_TOTALS, AlphaESSSensor
from custom_components.alphaess.sensorlist import FULL_SENSOR_DESCRIPTIONS, LOCAL_IP_SYSTEM_SENSORS

from .conftest import FakeEntry
from .test_coordinator_polling import SERIAL


def site(zone):
    sub = SimpleNamespace(subentry_type="inverter", data={"serial_number": SERIAL, "time_zone": zone})
    return FakeEntry(subentries={"sub": sub})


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


@pytest.mark.parametrize("value", [None, True, -1, float("inf"), float("nan"), "1"])
def test_invalid_energy_never_becomes_a_reading(value):
    assert energy_difference(value, 0) is None
    assert energy_difference(0, value) is None
