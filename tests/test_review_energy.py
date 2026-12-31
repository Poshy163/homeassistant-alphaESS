"""Regression cases for PR 296. All AlphaESS calls use the existing mock client."""

from datetime import UTC

import pytest
from homeassistant.util import dt as dt_util

from custom_components.alphaess.coordinator import ScheduleWriteError
from custom_components.alphaess.energy import async_load_time_zones
from custom_components.alphaess.enums import AlphaESSNames as N
from custom_components.alphaess.sensor import AlphaESSSensor
from custom_components.alphaess.sensorlist import FULL_SENSOR_DESCRIPTIONS

from .test_coordinator_polling import SERIAL, _configure_success_api, _periodic_schedule
from .test_site_energy import site


async def _configured_site(make_coordinator, zone):
    entry = site(zone)
    await async_load_time_zones(entry)
    coordinator = entry.runtime_data = make_coordinator(entry=entry)
    coordinator.data = {SERIAL: {}}
    coordinator._record_connectivity(SERIAL, True)
    coordinator.set_periodic_enable_intent(SERIAL, grid_charge=1, ctr_dis=1)
    return coordinator


@pytest.mark.parametrize("side", ["charge", "discharge"])
async def test_duration_button_checks_weekday_of_rounded_start(
    make_coordinator, mock_api, freezer, monkeypatch, side,
):
    """The next quarter-hour starts on Friday, outside Thursday's period."""
    monkeypatch.setattr(dt_util, "DEFAULT_TIME_ZONE", UTC)
    freezer.move_to("2026-12-24T23:50:00Z")
    coordinator = await _configured_site(make_coordinator, "UTC")
    schedule = _periodic_schedule()
    schedule["executeCycleType"] = 1
    for key in ("chargeTimeList", "dischargeTimeList"):
        schedule[key][0]["weeks"] = [4]
    mock_api.getTimeChargeBySn.return_value = schedule

    with pytest.raises(ScheduleWriteError):
        await getattr(coordinator, f"update_{side}")(SERIAL, 30)
    mock_api.setTimeChargeBySn.assert_not_awaited()
    mock_api.updateChargeConfigInfo.assert_not_awaited()
    mock_api.updateDisChargeConfigInfo.assert_not_awaited()


@pytest.mark.parametrize("side", ["charge", "discharge"])
async def test_duration_button_uses_inverter_clock(
    make_coordinator, mock_api, freezer, monkeypatch, side,
):
    """HA is in UTC and the inverter is in Adelaide at 01:37 the next day."""
    monkeypatch.setattr(dt_util, "DEFAULT_TIME_ZONE", UTC)
    freezer.move_to("2026-12-24T15:07:00Z")
    coordinator = await _configured_site(make_coordinator, "Australia/Adelaide")
    schedule = _periodic_schedule()
    # Keep both the expected and the erroneous windows clear of the other period.
    schedule["chargeTimeList"][0].update(beginTime="05:00", endTime="06:00")
    mock_api.getTimeChargeBySn.return_value = schedule

    await getattr(coordinator, f"update_{side}")(SERIAL, 30)
    mock_api.setTimeChargeBySn.assert_awaited_once()
    slot = mock_api.setTimeChargeBySn.await_args.kwargs[f"{side}TimeList"][0]
    assert (slot["beginTime"], slot["endTime"]) == ("01:45", "02:15")


async def test_repeated_storion_sample_eventually_becomes_stale(make_coordinator, mock_api, freezer):
    """A successful history request cannot establish that the data is current."""
    freezer.move_to("2026-12-24T08:01:00Z")
    coordinator = await _configured_site(make_coordinator, "UTC")
    _configure_success_api(mock_api, model="Storion-S5")
    mock_api.getOneDayPowerBySn.return_value = [{"cbat": 73, "uploadTime": "2026-12-24 08:00:00"}]
    await coordinator.async_refresh()
    assert coordinator.data[SERIAL][N.StateOfCharge] == 73
    assert coordinator.data[SERIAL]["Telemetry Stale"] is False

    freezer.move_to("2026-12-24T12:00:00Z")
    await coordinator.async_refresh()
    assert mock_api.getOneDayPowerBySn.await_count == 2
    assert coordinator.data[SERIAL]["Telemetry Stale"] is True

    mock_api.getOneDayPowerBySn.return_value = [{"cbat": 0, "uploadTime": "2026-12-24 12:00:00"}]
    await coordinator.async_refresh()
    assert coordinator.data[SERIAL][N.StateOfCharge] == 0
    assert coordinator.data[SERIAL]["Telemetry Stale"] is False


async def test_storion_uses_chronological_order_across_dst_fallback(make_coordinator, mock_api, freezer):
    """02:10 standard time occurs 20 minutes after 02:50 daylight time."""
    freezer.move_to("2026-04-04T16:41:00Z")
    coordinator = await _configured_site(make_coordinator, "Australia/Adelaide")
    _configure_success_api(mock_api, model="Storion-S5")
    mock_api.getOneDayPowerBySn.return_value = [
        {"cbat": 45, "uploadTime": "2026-04-05T02:50:00+10:30"},
        {"cbat": 25, "uploadTime": "2026-04-05T02:10:00+09:30"},
    ]
    await coordinator.async_refresh()
    assert coordinator.data[SERIAL][N.StateOfCharge] == 25


@pytest.mark.parametrize("key", [N.SolarProduction, N.DailyPvGeneration, N.DailyBatteryCharge, N.BatteryIO])
async def test_malformed_measurements_unavailable_independently(make_coordinator, mock_api, freezer, key):
    """A single bad field should neither reach HA as a number nor hide valid peers."""
    freezer.move_to("2026-12-24T12:00:00Z")
    coordinator = await _configured_site(make_coordinator, "UTC")
    _configure_success_api(mock_api)
    mock_api.getOneDateEnergyBySn.return_value = {
        "theDate": "2026-12-24", "epv": "N/A", "eOutput": 2.0, "eCharge": -1,
    }
    mock_api.getLastPowerData.return_value = {"pload": 100, "pbat": "N/A"}
    await coordinator.async_refresh()

    def sensor(field):
        description = next(d for d in FULL_SENSOR_DESCRIPTIONS if d.key == field)
        return AlphaESSSensor(coordinator, coordinator.entry, SERIAL, description, "AUD")

    assert sensor(N.Load).state == 100
    assert sensor(N.DailyFeedIn).state == 2.0
    assert not sensor(key).available


async def test_numeric_metadata_alone_does_not_establish_connectivity(make_coordinator, mock_api, freezer):
    """A status code is not a power, energy or summary measurement."""
    freezer.move_to("2026-12-24T12:00:00Z")
    coordinator = await _configured_site(make_coordinator, "UTC")
    _configure_success_api(mock_api)
    mock_api.getLastPowerData.return_value = None
    mock_api.getSumDataForCustomer.return_value = None
    mock_api.getOneDateEnergyBySn.return_value = {"theDate": "2026-12-24", "status": 0}
    await coordinator.async_refresh()
    assert not coordinator.inverter_cloud_available(SERIAL)
