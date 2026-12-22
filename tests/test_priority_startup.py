"""Prioritise the local inverter without skipping account data or control gates."""

import asyncio
from unittest.mock import MagicMock

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed

from custom_components.alphaess.const import CONF_CONTROL_PROFILE, PROFILE_PRICE_BASED
from custom_components.alphaess.enums import AlphaESSNames as N

from .test_coordinator_polling import (
    SERIAL,
    SERIAL2,
    _api_error,
    _configure_success_api,
    _periodic_schedule,
)
from .test_periodic_schedule import _legacy_charge, _legacy_discharge
from .test_staged_polling import CLOUD, POWER_TIME, STALE, _entry


def _account(make_coordinator, mock_api, *, local_model="SMILE5-INV", alt=False):
    _configure_success_api(mock_api)
    mock_api.getESSList.return_value = [
        {"sysSn": SERIAL2, "minv": "SMILE5-INV"},
        {"sysSn": SERIAL, "minv": local_model},
    ]
    mock_api.getTimeChargeBySn.return_value = _periodic_schedule()
    entry = _entry(local_model)
    entry.async_start_reauth_if_available = MagicMock()
    co = make_coordinator(entry=entry, ip_map={SERIAL: "192.0.2.1", SERIAL2: None}, alt=alt)
    co.enable_staged_startup()
    co.set_prefetched_ess_list(mock_api.getESSList.return_value)
    return co


@pytest.mark.parametrize("alt", [False, True])
async def test_local_power_first_then_its_totals_then_sibling_and_settings(make_coordinator, mock_api, alt):
    co = _account(make_coordinator, mock_api, alt=alt)
    mock_api.getLastPowerData.side_effect = [{"soc": 0, "pbat": 0}, {"soc": 25}]
    mock_api.getSumDataForCustomer.side_effect = [
        {"moneyType": "AUD", "eload": 12}, {"moneyType": "EUR", "eload": 24},
    ]
    await co.async_config_entry_first_refresh()
    assert list(co.data) == [SERIAL2, SERIAL]
    mock_api.getLastPowerData.assert_awaited_once_with(SERIAL)
    assert co.data[SERIAL][N.BatterySOC] == 0
    assert co.data[SERIAL][N.BatteryIO] == 0
    stamp = co.data[SERIAL][POWER_TIME]
    assert co.data[SERIAL2][CLOUD] is None and co.data[SERIAL2][STALE] is None
    assert co.defers_currency(SERIAL) and co.defers_currency(SERIAL2)
    assert not co.inverter_cloud_available(SERIAL2)
    assert SERIAL2 not in co._inverter_error_count

    # A manual refresh may take the next batch before the entry task starts.
    await co.async_refresh()
    assert co.data[SERIAL][N.TotalLoad] == 12
    assert co.data[SERIAL][N.CurrencyCode] == "AUD"
    assert not co.defers_currency(SERIAL) and co.defers_currency(SERIAL2)
    assert co.data[SERIAL2][CLOUD] is None
    assert co.data[SERIAL][POWER_TIME] == stamp
    assert co.startup_pending and not co.can_stage_schedule(SERIAL)

    await co.async_refresh()
    assert co.data[SERIAL2][N.BatterySOC] == 25
    assert co.data[SERIAL2][CLOUD] and not co.data[SERIAL2][STALE]
    assert N.TotalLoad not in co.data[SERIAL2] and co.defers_currency(SERIAL2)
    sibling_stamp = co.data[SERIAL2][POWER_TIME]
    mock_api.getOneDateEnergyBySn.assert_awaited_once()
    await co.async_refresh()
    assert co.data[SERIAL2][POWER_TIME] == sibling_stamp
    assert co.data[SERIAL2][N.CurrencyCode] == "EUR"
    assert co.data[SERIAL2][N.TotalLoad] == 24
    assert co.data[SERIAL][N.LastFullPoll] == "never"
    assert co.startup_pending and not co.can_stage_schedule(SERIAL)
    assert not co.defers_currency(SERIAL2)
    mock_api.getTimeChargeBySn.assert_not_awaited()
    await co.async_complete_startup()
    assert co.data[SERIAL][POWER_TIME] == stamp
    assert not co.startup_pending and co.can_stage_schedule(SERIAL)
    assert co.data[SERIAL][N.LastFullPoll] != "never"
    assert list(co.diagnostics_data_snapshot()) == [SERIAL2, SERIAL]
    assert co.raw_responses()["account"]["getESSList"]["response"] == mock_api.getESSList.return_value
    assert all(set(unit) == {"sysSn", "minv"} for unit in mock_api.getESSList.return_value)
    for endpoint in (mock_api.getLastPowerData, mock_api.getSumDataForCustomer, mock_api.getOneDateEnergyBySn):
        assert [call.args[0] for call in endpoint.await_args_list] == [SERIAL, SERIAL2]
    mock_api.getESSList.assert_not_awaited()
    mock_api.async_get_local_data.assert_awaited_once_with("192.0.2.1")
    assert mock_api.getTimeChargeBySn.await_count == mock_api.getEvChargerConfigList.await_count == 2


@pytest.mark.parametrize("power_error", [None, {}, _api_error(6042), TimeoutError(), RuntimeError("bad data")])
async def test_unusable_primary_continues_to_healthy_sibling(make_coordinator, mock_api, power_error):
    co = _account(make_coordinator, mock_api)
    mock_api.getLastPowerData.side_effect = [power_error, {"soc": 17}]
    mock_api.getOneDateEnergyBySn.return_value = mock_api.getSumDataForCustomer.return_value = None
    await co.async_config_entry_first_refresh()
    assert co.data[SERIAL2][N.BatterySOC] == 17
    assert not co.inverter_cloud_available(SERIAL) and co.inverter_cloud_available(SERIAL2)
    assert co.data[SERIAL][STALE] and co.data[SERIAL][POWER_TIME] is None
    await co.async_complete_startup()
    assert co.cloud_available and not co.startup_pending
    assert mock_api.getLastPowerData.await_count == 2


async def test_inaccessible_sibling_does_not_clear_primary(make_coordinator, mock_api):
    co = _account(make_coordinator, mock_api)
    for endpoint in (mock_api.getLastPowerData, mock_api.getOneDateEnergyBySn, mock_api.getSumDataForCustomer):
        endpoint.side_effect = [endpoint.return_value, TimeoutError()]
    await co.async_config_entry_first_refresh()
    await co.async_complete_startup()
    assert co.cloud_available and co.inverter_cloud_available(SERIAL)
    assert not co.inverter_cloud_available(SERIAL2)
    assert co._inverter_error_count[SERIAL2] == 1
    assert co.data[SERIAL2][N.LastFullPoll] == "never"
    assert co.defers_currency(SERIAL2)
    assert co.data[SERIAL][N.BatterySOC] == 50


async def test_priority_does_not_use_live_power_for_storion(make_coordinator, mock_api):
    co = _account(make_coordinator, mock_api, local_model="Storion-S5")
    await co.async_config_entry_first_refresh()
    assert co.data[SERIAL][N.StateOfCharge] == 55
    assert co.data[SERIAL2][N.BatterySOC] == 50
    mock_api.getLastPowerData.assert_awaited_once_with(SERIAL2)
    mock_api.getOneDayPowerBySn.assert_awaited_once()
    assert mock_api.getSumDataForCustomer.await_count == 2


async def test_priority_auth_failure_does_not_open_controls(make_coordinator, mock_api):
    co = _account(make_coordinator, mock_api)
    mock_api.getLastPowerData.side_effect = _api_error(6007)
    with pytest.raises(ConfigEntryAuthFailed):
        await co.async_config_entry_first_refresh()
    assert not co.can_stage_schedule(SERIAL)
    mock_api.getTimeChargeBySn.assert_not_awaited()


async def test_deferred_auth_failure_stops_later_batches(make_coordinator, mock_api):
    co = _account(make_coordinator, mock_api)
    await co.async_config_entry_first_refresh()
    mock_api.getOneDateEnergyBySn.side_effect = _api_error(6007)
    await co.async_complete_startup()
    assert not co.last_update_success and co.startup_pending
    mock_api.getOneDateEnergyBySn.assert_awaited_once()
    mock_api.getTimeChargeBySn.assert_not_awaited()
    assert not co.can_stage_schedule(SERIAL)


@pytest.mark.parametrize("phase", ["totals", "settings"])
async def test_cancelled_startup_resumes_without_publishing_partial_settings(make_coordinator, mock_api, phase):
    co = _account(make_coordinator, mock_api)
    await co.async_config_entry_first_refresh()
    entered = asyncio.Event()

    async def blocked(*args):
        entered.set()
        await asyncio.Event().wait()

    endpoint = mock_api.getOneDateEnergyBySn if phase == "totals" else mock_api.getTimeChargeBySn
    endpoint.side_effect = blocked
    task = asyncio.create_task(co.async_complete_startup())
    await asyncio.wait_for(entered.wait(), timeout=3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert co.startup_pending
    assert co.diagnostics_data_snapshot()[SERIAL][N.LastPollType] == "startup"
    assert co.data[SERIAL][N.BatterySOC] == 50
    mock_api.getEvChargerConfigList.assert_not_awaited()
    if phase == "totals":
        assert co.defers_currency(SERIAL)
        mock_api.getTimeChargeBySn.assert_not_awaited()
    endpoint.side_effect = None
    await co.async_complete_startup()
    assert co.data[SERIAL][N.SolarProduction] == 10
    assert mock_api.getLastPowerData.await_count == 2
    assert not co.startup_pending


async def test_manual_refresh_finishing_first_does_not_repeat_discovery(make_coordinator, mock_api):
    co = _account(make_coordinator, mock_api)
    await co.async_config_entry_first_refresh()
    await co.async_refresh()  # primary totals
    await co.async_refresh()  # sibling power
    await co.async_refresh()  # sibling totals
    entered = asyncio.Event()
    release = asyncio.Event()

    async def schedule(_serial):
        entered.set()
        await release.wait()
        return _periodic_schedule()

    mock_api.getTimeChargeBySn.side_effect = schedule
    manual = asyncio.create_task(co.async_refresh())
    await asyncio.wait_for(entered.wait(), timeout=3)
    task = asyncio.create_task(co.async_complete_startup())
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    await asyncio.wait_for(asyncio.gather(task, manual), timeout=3)
    assert not co.startup_pending
    assert co.data[SERIAL][N.PollTickCount] == 1
    mock_api.getESSList.assert_not_awaited()
    assert mock_api.getLastPowerData.await_count == 2
    await co.async_refresh()
    mock_api.getESSList.assert_awaited_once()


async def test_energy_request_uses_day_when_deferred_read_runs(make_coordinator, mock_api, freezer):
    freezer.move_to("2026-12-14T23:59:55Z")
    co = _account(make_coordinator, mock_api)
    await co.async_config_entry_first_refresh()
    freezer.move_to("2026-12-15T00:00:03Z")
    await co.async_refresh()
    mock_api.getOneDateEnergyBySn.assert_awaited_once_with(SERIAL, "2026-12-15")


@pytest.mark.parametrize("model", ["SMILE-T10-HV-INV", "SMILE-S6-HV-INV", "SMILE-G3-T20-INV"])
async def test_power_first_preserves_chargers_and_weekly_schedule(make_coordinator, mock_api, model):
    """Do not treat idle EV power as proof of absence or drop weekly periods."""
    weekly = model == "SMILE-G3-T20-INV"
    _configure_success_api(mock_api, model=model, with_ev=not weekly)
    mock_api.getLastPowerData.return_value = {"soc": 0, "pload": 0, "pev": 0}
    if weekly:
        schedule = _periodic_schedule()
        schedule["executeCycleType"] = 1
        for key in ("chargeTimeList", "dischargeTimeList"):
            schedule[key] = [dict(schedule[key][0], weeks=days) for days in ([1, 3], [2, 4, 5], [6, 7])]
        mock_api.getTimeChargeBySn.return_value = schedule
    else:
        mock_api.getTimeChargeBySn.side_effect = _api_error(6017)
        mock_api.getChargeConfigInfo.return_value = _legacy_charge()
        mock_api.getDisChargeConfigInfo.return_value = _legacy_discharge()
        mock_api.getEvChargerCurrentsBySn.return_value = {"currentsetting": 32}
    entry = _entry(model)
    entry.subentries["one"].data[CONF_CONTROL_PROFILE] = PROFILE_PRICE_BASED
    co = make_coordinator(entry=entry)
    co.enable_staged_startup()
    await co.async_config_entry_first_refresh()
    assert co.data[SERIAL][N.Load] == 0 and co.data[SERIAL][CLOUD]
    assert N.TotalLoad not in co.data[SERIAL] and co.defers_currency(SERIAL)
    assert not co.can_stage_schedule(SERIAL)
    mock_api.getEvChargerConfigList.assert_not_awaited()
    mock_api.getTimeChargeBySn.assert_not_awaited()
    await co.async_complete_startup()
    assert co.data[SERIAL][N.TotalLoad] == 5
    assert not co.startup_pending and not co.can_stage_schedule(SERIAL)
    mock_api.getTimeChargeBySn.assert_awaited_once_with(SERIAL)
    mock_api.getEvChargerConfigList.assert_awaited_once_with(SERIAL)
    mock_api.getLastPowerData.assert_awaited_once_with(SERIAL)
    mock_api.getESSList.assert_awaited_once()
    details = co.schedule_diagnostics(SERIAL)
    if weekly:
        assert details["governing_store"] == "periodic"
        assert details["periodic_snapshot"] == co._normalise_periodic_schedule(schedule)
        mock_api.getChargeConfigInfo.assert_not_awaited()
        mock_api.getDisChargeConfigInfo.assert_not_awaited()
        mock_api.getEvChargerStatusBySn.assert_not_awaited()
    else:
        assert details["governing_store"] == "legacy-backup"
        mock_api.getChargeConfigInfo.assert_awaited_once_with(SERIAL)
        mock_api.getDisChargeConfigInfo.assert_awaited_once_with(SERIAL)
        mock_api.getEvChargerStatusBySn.assert_awaited_once_with(SERIAL, "EV123")
        assert co.data[SERIAL][N.evchargerstatusraw] == 2
        assert co.data[SERIAL][N.evcurrentsetting] == 32
    mock_api.setTimeChargeBySn.assert_not_awaited()
    mock_api.remoteControlEvCharger.assert_not_awaited()
