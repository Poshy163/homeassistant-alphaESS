"""Regression tests for delayed cloud replies and per-system recovery."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ConfigEntryAuthFailed

from custom_components.alphaess import coordinator as module
from custom_components.alphaess.enums import AlphaESSNames as N

from .test_api_spacing import _with_clock
from .test_coordinator_polling import (
    SERIAL,
    SERIAL2,
    _api_error,
    _configure_success_api,
    _periodic_schedule,
    _response_error,
)
from .test_staged_polling import CLOUD, POWER_TIME, STALE, _entry


def _clock_for(coordinator, monkeypatch):
    """Advance the freshness clock along with request and retry waits."""
    _, clock = _with_clock(coordinator, monkeypatch)
    epoch = datetime(2026, 12, 16, tzinfo=UTC)
    monkeypatch.setattr(module.dt_util, "utcnow", lambda: epoch + timedelta(seconds=clock.now))
    monkeypatch.setattr(module.dt_util, "now", lambda zone=None: module.dt_util.utcnow().astimezone(zone or UTC))
    return clock


async def test_retry_does_not_require_round_robin_and_backoff_ticks_to_coincide(make_coordinator, mock_api, monkeypatch):
    """System A is scheduled at ticks 1, 2 and 4 of every five, never tick 5."""
    _configure_success_api(mock_api)
    mock_api.getESSList.return_value.append({"sysSn": SERIAL2, "minv": "SMILE5-INV"})
    mock_api.getTimeChargeBySn.return_value = _periodic_schedule()
    co = make_coordinator(entry=_entry(), alt=True, scan_seconds=300, fast_seconds=60)
    clock = _clock_for(co, monkeypatch)
    attempts = []

    def reply(serial, *args):
        clock.now += 0.25
        if serial == SERIAL and clock.now < 240:
            raise _api_error(6042)
        return {"soc": 41, "epv": 5, "eload": 8}

    for method in (mock_api.getLastPowerData, mock_api.getOneDateEnergyBySn, mock_api.getSumDataForCustomer):
        method.side_effect = reply
    co.enable_staged_startup()
    await co.async_config_entry_first_refresh()
    await co.async_complete_startup()
    assert not co.inverter_cloud_available(SERIAL)
    for tick in range(2, 13):
        clock.now += 60
        before = mock_api.getLastPowerData.await_count
        await co.async_refresh()
        if any(call.args[0] == SERIAL for call in mock_api.getLastPowerData.await_args_list[before:]):
            attempts.append(tick)
        assert co.inverter_cloud_available(SERIAL2)
    # Failure three occurred at tick 4. The first opportunity after the
    # five-tick delay is tick 9. Later full and fast polls both include A.
    assert attempts == [2, 4, 9, 11, 12]
    assert co.data[SERIAL][N.BatterySOC] == 41 and not co.data[SERIAL][STALE]
    assert SERIAL not in co._retry_poll_tick


@pytest.mark.parametrize("alt", [False, True])
@pytest.mark.parametrize("list_refused", [False, True])
async def test_outage_ends_at_the_first_poll_that_works(make_coordinator, mock_api, alt, list_refused):
    """Backing off is for one faulty system. With none answering it only prolongs the gap (#299)."""
    _configure_success_api(mock_api)
    co = make_coordinator(alt=alt)
    await co._async_update_data()
    methods = [mock_api.getLastPowerData, mock_api.getOneDateEnergyBySn, mock_api.getSumDataForCustomer]
    if list_refused:
        methods.append(mock_api.getESSList)
    for method in methods:
        method.side_effect = _api_error(6026)
    for _ in range(4):
        await co._async_update_data()
        assert not co.inverter_cloud_available(SERIAL)
    for method in methods:
        method.side_effect = None
    await co._async_update_data()
    assert co.inverter_cloud_available(SERIAL)


@pytest.mark.parametrize("alt", [False, True])
async def test_slow_account_publishes_fresh_power_without_repeating_startup_reads(
    make_coordinator, mock_api, monkeypatch, alt,
):
    _configure_success_api(mock_api)
    serials = [SERIAL, SERIAL2, "SITE3", "SITE4", "SITE5"]
    mock_api.getESSList.return_value = [{"sysSn": sn, "minv": "SMILE5-INV"} for sn in serials]
    mock_api.getTimeChargeBySn.return_value = _periodic_schedule()
    mock_api.async_get_local_data.return_value = {"status": {"devstatus": 1}}
    co = make_coordinator(entry=_entry(), alt=alt, ip_map={SERIAL: "192.0.2.1"})
    clock = _clock_for(co, monkeypatch)
    mock_api.getLastPowerData.side_effect = [_api_error(6053), *([{"soc": 52}] * 15)]
    co.enable_staged_startup()
    await co.async_config_entry_first_refresh()
    stamp = co.data[SERIAL][POWER_TIME]
    assert not co.data[SERIAL][STALE]
    await co.async_complete_startup()
    assert co.data[SERIAL][POWER_TIME] == stamp
    assert co.data[SERIAL][STALE]  # The original sample really has aged out.
    assert mock_api.getLastPowerData.await_count == 6  # Five systems plus one 6053 retry.

    for cycle in (2, 3):
        clock.now += 60
        await co.async_refresh()
        assert co.data[SERIAL][N.deviceStatus] == 1
        assert mock_api.getLastPowerData.await_count == 5 * cycle + 1
        for index, serial in enumerate(serials):
            data = co.data[serial]
            assert data[CLOUD] and not data[STALE] and data[N.BatterySOC] == 52
            assert module.dt_util.utcnow() - data[POWER_TIME] == timedelta(seconds=10 * (4 - index))


async def test_power_order_rotates_only_when_the_sweep_itself_exceeds_freshness(make_coordinator, mock_api, monkeypatch):
    """With five systems, the 10s API gap alone exceeds two 10s scan intervals."""
    _configure_success_api(mock_api)
    serials = [SERIAL, SERIAL2, "SITE3", "SITE4", "SITE5"]
    mock_api.getESSList.return_value = [{"sysSn": sn, "minv": "SMILE5-INV"} for sn in serials]
    mock_api.getTimeChargeBySn.return_value = _periodic_schedule()
    co = make_coordinator(entry=_entry(), scan_seconds=10)
    clock = _clock_for(co, monkeypatch)
    mock_api.getLastPowerData.side_effect = clock.replies(0.25, _api_error(6053), *([{"soc": 44}] * 25))
    fresh = set()
    for _ in serials:
        clock.now += 10
        await co.async_refresh()
        assert list(co.data) == serials
        for sn, values in co.data.items():
            age = module.dt_util.utcnow() - values[POWER_TIME]
            assert values[STALE] == (age > timedelta(seconds=20))
            if not values[STALE]:
                fresh.add(sn)
    assert fresh == set(serials)
    assert mock_api.getLastPowerData.await_count == 26


async def test_fast_poll_finishes_with_power_after_throttled_ev_reads(make_coordinator, mock_api, monkeypatch):
    _configure_success_api(mock_api, with_ev=True)
    mock_api.getEvChargerConfigList.return_value = [{"evchargerSn": sn} for sn in ("EV1", "EV2")]
    mock_api.getTimeChargeBySn.return_value = _periodic_schedule()
    co = make_coordinator(entry=_entry(), alt=True, scan_seconds=15, fast_seconds=10)
    clock = _clock_for(co, monkeypatch)
    await co.async_config_entry_first_refresh()
    clock.now += 10
    mock_api.getOneDateEnergyBySn.side_effect = [_api_error(6053), {"epv": 9}]
    mock_api.getEvChargerStatusBySn.side_effect = [{"evchargerStatus": 3}, {"evchargerStatus": 4}]
    await co.async_refresh()
    data = co.data[SERIAL]
    assert data[N.LastPollType] == "fast" and data[N.SolarProduction] == 9
    assert data[N.evchargerstatusraw] == 3 and co.extra_chargers[SERIAL]["EV2"][N.evchargerstatusraw] == 4
    assert data[POWER_TIME] == module.dt_util.utcnow() and not data[STALE]
    assert mock_api.getLastPowerData.await_count == 2


@pytest.mark.parametrize("failure", [_api_error(6007), _response_error(401)])
async def test_runtime_auth_failure_invalidates_every_system_until_reload(make_coordinator, mock_api, failure):
    _configure_success_api(mock_api)
    mock_api.getESSList.return_value.append({"sysSn": SERIAL2, "minv": "SMILE5-INV"})
    mock_api.getTimeChargeBySn.return_value = _periodic_schedule()
    entry = _entry()
    entry.async_start_reauth_if_available = MagicMock()
    co = make_coordinator(entry=entry)
    await co.async_config_entry_first_refresh()
    entry.state = ConfigEntryState.LOADED
    assert co.can_stage_schedule(SERIAL)
    mock_api.getLastPowerData.side_effect = [{"soc": 60}, failure]
    await co.async_refresh()
    entry.async_start_reauth_if_available.assert_called_once()
    assert not co.last_update_success and not co.cloud_available
    for serial in (SERIAL, SERIAL2):
        assert not co.data[serial][CLOUD] and co.data[serial][STALE]
        assert not co.inverter_cloud_available(serial)
        assert not co.can_stage_schedule(serial)
    mock_api.getESSList.reset_mock()
    with pytest.raises(ConfigEntryAuthFailed):
        await co._async_update_data()
    mock_api.getESSList.assert_not_awaited()


async def test_unexpected_totals_failure_does_not_block_other_systems(make_coordinator, mock_api):
    _configure_success_api(mock_api)
    mock_api.getESSList.return_value.append({"sysSn": SERIAL2, "minv": "SMILE5-INV"})
    mock_api.getSumDataForCustomer.side_effect = [RuntimeError("bad payload"), {"eload": 8}]
    data = await make_coordinator()._async_update_data()
    assert data[SERIAL][STALE] and not data[SERIAL][CLOUD]
    assert data[SERIAL2][N.BatterySOC] == 50 and data[SERIAL2][CLOUD]


@pytest.mark.parametrize("outage", ["discovery", "last_sibling"])
async def test_outage_clears_an_existing_sibling_retry_deadline(make_coordinator, mock_api, outage):
    """An inverter already skipped at the start of the outage must also recover."""
    _configure_success_api(mock_api)
    mock_api.getESSList.return_value.append({"sysSn": SERIAL2, "minv": "SMILE5-INV"})
    mock_api.getTimeChargeBySn.return_value = _periodic_schedule()
    mock_api.async_get_local_data.return_value = {"status": {"devstatus": 1}}
    co = make_coordinator(ip_map={SERIAL: "192.0.2.1"})
    await co.async_refresh()
    methods = (mock_api.getLastPowerData, mock_api.getOneDateEnergyBySn, mock_api.getSumDataForCustomer)
    for method in methods:
        method.side_effect = [_api_error(6042), method.return_value] * 3
    for _ in range(3):
        await co.async_refresh()
    assert co._backed_off(SERIAL) and co.inverter_cloud_available(SERIAL2)

    if outage == "discovery":
        mock_api.getESSList.side_effect = _response_error(503)
    else:
        for method in methods:
            method.side_effect = _api_error(6026)
    mock_api.async_get_local_data.reset_mock()
    await co.async_refresh()
    assert not co.cloud_available and co.data[SERIAL][N.deviceStatus] == 1
    mock_api.async_get_local_data.assert_awaited_once()
    assert not co._retry_poll_tick

    mock_api.getESSList.side_effect = None
    for method in methods:
        method.side_effect = None
    mock_api.getLastPowerData.reset_mock()
    await co.async_refresh()
    assert {call.args[0] for call in mock_api.getLastPowerData.await_args_list} == {SERIAL, SERIAL2}
    assert all(co.inverter_cloud_available(sn) for sn in (SERIAL, SERIAL2))


@pytest.mark.parametrize("failure", [_api_error(6026), _response_error(503)])
async def test_fast_outage_retries_full_poll_on_next_tick(make_coordinator, mock_api, failure):
    """Recover cloud settings on the next tick even with an hourly full interval."""
    _configure_success_api(mock_api)
    mock_api.getTimeChargeBySn.return_value = _periodic_schedule()
    co = make_coordinator(alt=True, scan_seconds=3600, ip_map={SERIAL: "192.0.2.1"})
    mock_api.async_get_local_data.return_value = {"status": {"devstatus": 1}}
    await co.async_refresh()
    mock_api.getLastPowerData.side_effect = failure
    await co.async_refresh()
    assert co.inverter_cloud_available(SERIAL) and co.data[SERIAL][STALE]
    mock_api.async_get_local_data.assert_awaited_once()

    mock_api.getOneDateEnergyBySn.side_effect = failure
    mock_api.async_get_local_data.return_value = {"device_info": {"sw": "new"}}
    await co.async_refresh()
    assert not co.cloud_available and co._last_full_poll is None
    assert co.data[SERIAL][N.softwareVersion] == "new" and co.data[SERIAL].get(N.deviceStatus) is None
    assert mock_api.async_get_local_data.await_count == 2

    mock_api.getLastPowerData.side_effect = mock_api.getOneDateEnergyBySn.side_effect = None
    await co.async_refresh()
    assert co.inverter_cloud_available(SERIAL) and not co.data[SERIAL][STALE]
    assert co.data[SERIAL][N.LastPollType] == "full" and co.data[SERIAL][N.TotalLoad] == 5
    assert mock_api.getESSList.await_count == 2
