"""Exercise staged Core refreshes using only mocked AlphaESS responses."""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import update_coordinator as ha_coordinator
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.alphaess import coordinator as module
from custom_components.alphaess.const import CONF_INVERTER_MODEL, CONF_SERIAL_NUMBER, SUBENTRY_TYPE_INVERTER
from custom_components.alphaess.coordinator import ScheduleWriteError
from custom_components.alphaess.enums import AlphaESSNames as N
from custom_components.alphaess.snapshot import build_raw_snapshot

from .conftest import FakeEntry
from .test_coordinator_polling import (
    SERIAL,
    SERIAL2,
    _api_error,
    _configure_success_api,
    _periodic_schedule,
    _response_error,
)

POWER_TIME = "Last Successful Power Update"
STALE = "Telemetry Stale"
CLOUD = "Inverter Cloud Connectivity"


def _entry(model="SMILE5-INV"):
    subentry = SimpleNamespace(
        subentry_type=SUBENTRY_TYPE_INVERTER, unique_id="test",
        data={CONF_SERIAL_NUMBER: SERIAL, CONF_INVERTER_MODEL: model},
    )
    entry = FakeEntry(subentries={"one": subentry})
    entry.state = ConfigEntryState.SETUP_IN_PROGRESS
    entry.pref_disable_polling = False
    return entry


@pytest.mark.parametrize("alt", [False, True])
@pytest.mark.parametrize(("count", "with_logger"), [(1, False), (1, True), (2, True)])
@pytest.mark.parametrize("timed", [False, True])
async def test_startup_publishes_telemetry_then_uses_the_same_discovery(
    make_coordinator, mock_api, monkeypatch, alt, count, with_logger, timed,
):
    """There should be exactly one delay between requests including setup."""
    delays = []

    async def sleep(seconds):
        delays.append(seconds)

    monkeypatch.setattr(module, "time_mod", SimpleNamespace(monotonic=lambda: sum(delays)))
    monkeypatch.setattr(module, "asyncio", SimpleNamespace(
        sleep=sleep, Lock=asyncio.Lock, CancelledError=asyncio.CancelledError,
        TaskGroup=asyncio.TaskGroup, gather=asyncio.gather, current_task=asyncio.current_task,
    ))
    _configure_success_api(mock_api)
    mock_api.getTimeChargeBySn.return_value = _periodic_schedule()
    mock_api.async_get_local_data.return_value = {"status": {"devstatus": 1}}
    units = [{"sysSn": sn, "minv": "SMILE5-INV"} for sn in (SERIAL, SERIAL2)[:count]]
    entry = _entry()
    ip_map = {SERIAL: "192.0.2.1"} if with_logger else {}
    coordinator = make_coordinator(entry=entry, alt=alt, ip_map=ip_map)
    coordinator.throttle_multiplier = 10
    coordinator.enable_staged_startup()
    # Discovery took 400 ms. Only the first gap may be shortened and
    # only if the setup request actually supplied its timings.
    timing = {"started_at": -0.4, "completed_at": 0.0} if timed else {}
    first_gap = 0.25 if timed else 1.0
    coordinator.set_prefetched_ess_list(units, **timing)
    await coordinator.async_config_entry_first_refresh()

    assert coordinator.startup_pending
    assert len(coordinator.data) == count
    first = coordinator.data[SERIAL]
    assert first[N.LastPollType] == "startup"
    assert first[N.LastFullPoll] == "never"
    assert first[N.BatterySOC] == 50
    assert first[N.Load] == 100
    assert N.SolarProduction not in first and N.CurrencyCode not in first
    assert coordinator.defers_currency(SERIAL)
    if count > 1:
        assert coordinator.data[SERIAL2][CLOUD] is None
        assert coordinator.data[SERIAL2][STALE] is None
        assert not coordinator.inverter_cloud_available(SERIAL2)
        assert SERIAL2 not in coordinator._inverter_error_count
    stamp = first[POWER_TIME]
    assert stamp.tzinfo is not None
    assert first[STALE] is False and first[CLOUD] is True
    assert not coordinator.can_stage_schedule(SERIAL)
    assert delays == [first_gap]
    startup_timing = coordinator.api_diagnostics()["startup_power_timing"]
    if timed:
        assert startup_timing == pytest.approx({
            "discovery_seconds": 0.4, "gap_seconds": 0.25,
            "start_interval_seconds": 0.65, "wait_saved_seconds": 0.35,
        })
    else:
        assert startup_timing is None
    mock_api.getLastPowerData.assert_awaited_once_with(SERIAL)
    mock_api.getOneDateEnergyBySn.assert_not_awaited()
    mock_api.getSumDataForCustomer.assert_not_awaited()
    mock_api.async_get_local_data.assert_not_awaited()
    mock_api.getTimeChargeBySn.assert_not_awaited()
    mock_api.getEvChargerConfigList.assert_not_awaited()
    mock_api.getOneDayPowerBySn.assert_not_awaited()
    assert coordinator.raw_responses()["account"]["getESSList"]["response"] == units
    json.dumps(build_raw_snapshot(entry, coordinator, version="test"))

    for operation in (
        coordinator.async_write_charge_config(SERIAL, grid_charge=1),
        coordinator.async_set_backup_reserve(SERIAL, 50),
        coordinator.set_ev_charger_current(SERIAL, 8),
        coordinator.control_ev(SERIAL, "charger", 0),
    ):
        with pytest.raises(ScheduleWriteError, match="finish loading"):
            await operation

    await coordinator.async_refresh()
    totals = coordinator.data[SERIAL]
    assert delays == [first_gap, 1, 1]
    assert coordinator.startup_pending and not coordinator.can_stage_schedule(SERIAL)
    assert totals[N.LastFullPoll] == "never"
    assert totals[N.BatterySOC] == 50 and totals[POWER_TIME] == stamp
    assert totals[N.SolarProduction] == 10 and totals[N.TotalLoad] == 5
    assert totals[N.CurrencyCode] == "USD" and not coordinator.defers_currency(SERIAL)
    mock_api.getLastPowerData.assert_awaited_once_with(SERIAL)
    mock_api.getOneDateEnergyBySn.assert_awaited_once()
    mock_api.getSumDataForCustomer.assert_awaited_once_with(SERIAL)
    mock_api.getTimeChargeBySn.assert_not_awaited()
    mock_api.getEvChargerConfigList.assert_not_awaited()
    mock_api.async_get_local_data.assert_not_awaited()

    if count == 1:
        # With no sibling to poll, the next refresh must finish setup.
        await coordinator.async_refresh()
        assert not coordinator.startup_pending
    else:
        await coordinator.async_complete_startup()
    await coordinator.async_complete_startup()
    final = coordinator.data[SERIAL]
    assert not coordinator.startup_pending
    assert coordinator.can_stage_schedule(SERIAL)
    assert final[N.LastFullPoll] != "never"
    assert final[N.PollTickCount] == 1
    assert final[POWER_TIME] == stamp
    if with_logger:
        assert final[N.deviceStatus] == 1
        mock_api.async_get_local_data.assert_awaited_once_with(ip_map[SERIAL])
    else:
        assert N.deviceStatus not in final
        mock_api.async_get_local_data.assert_not_awaited()
    for unit in units:
        completed = coordinator.data[unit["sysSn"]]
        assert completed[N.SolarProduction] == 10
        assert completed[N.CurrencyCode] == "USD"
        assert completed[CLOUD] and not completed[STALE]
    assert delays == [first_gap] + [1] * (5 * count - 1)
    assert coordinator.api_diagnostics()["startup_power_timing"] == startup_timing
    assert all(set(unit) == {"sysSn", "minv"} for unit in units)
    mock_api.getESSList.assert_not_awaited()
    mock_api.getOneDayPowerBySn.assert_not_awaited()
    for method in (
        mock_api.getLastPowerData, mock_api.getOneDateEnergyBySn,
        mock_api.getSumDataForCustomer, mock_api.getTimeChargeBySn, mock_api.getEvChargerConfigList,
    ):
        assert [call.args[0] for call in method.await_args_list] == [unit["sysSn"] for unit in units]


@pytest.mark.parametrize("model", ["SMILE5-INV", "Storion-S5"])
async def test_single_inverter_without_live_power_still_loads_totals_immediately(
    make_coordinator, mock_api, model,
):
    """A failed live reading or a history-only model needs the original first batch."""
    _configure_success_api(mock_api, model=model)
    mock_api.getLastPowerData.return_value = {}
    coordinator = make_coordinator(entry=_entry(model))
    coordinator.enable_staged_startup()
    await coordinator.async_config_entry_first_refresh()
    first = coordinator.data[SERIAL]
    assert first[N.SolarProduction] == 10 and first[N.CurrencyCode] == "USD"
    assert first[CLOUD] and not coordinator.defers_currency(SERIAL)
    assert coordinator.startup_pending and not coordinator.can_stage_schedule(SERIAL)
    if model == "Storion-S5":
        assert first[N.StateOfCharge] == 55 and not first[STALE]
    else:
        assert first[STALE] and first[POWER_TIME] is None
    mock_api.getTimeChargeBySn.assert_not_awaited()
    await coordinator.async_complete_startup()
    assert not coordinator.startup_pending
    assert mock_api.getOneDayPowerBySn.await_count == int(model == "Storion-S5")
    assert mock_api.getLastPowerData.await_count == int(model != "Storion-S5")
    mock_api.getOneDateEnergyBySn.assert_awaited_once()
    mock_api.getSumDataForCustomer.assert_awaited_once_with(SERIAL)


@pytest.mark.parametrize("alt", [False, True])
@pytest.mark.parametrize("failure", ["invalid", "offline", "timeout"])
async def test_no_usable_cloud_or_local_source_retries_setup(make_coordinator, mock_api, alt, failure):
    coordinator = make_coordinator(entry=_entry(), alt=alt)
    coordinator.enable_staged_startup()
    coordinator.set_prefetched_ess_list(
        [{"minv": "missing-serial"}] if failure == "invalid" else [{"sysSn": SERIAL}]
    )
    if failure == "timeout":
        mock_api.getLastPowerData.side_effect = TimeoutError
    if failure == "offline":
        for method in (mock_api.getLastPowerData, mock_api.getOneDateEnergyBySn, mock_api.getSumDataForCustomer):
            method.side_effect = _api_error(6042)
    with pytest.raises(ConfigEntryNotReady) as exc:
        await coordinator.async_config_entry_first_refresh()
    if failure == "timeout":
        assert isinstance(exc.value.__cause__, getattr(ha_coordinator, "UpdateFailedUnreachable", UpdateFailed))
    assert not coordinator.last_update_success
    assert not coordinator.cloud_available
    assert not coordinator.startup_pending


@pytest.mark.parametrize("alt", [False, True])
async def test_logger_only_startup_recovers_on_next_full_poll(make_coordinator, mock_api, alt):
    coordinator = make_coordinator(entry=_entry(), ip_map={SERIAL: "192.0.2.1"}, alt=alt)
    coordinator.enable_staged_startup(discovery_failed=True)
    mock_api.async_get_local_data.return_value = {"status": {"devstatus": 1}}
    await coordinator.async_config_entry_first_refresh()
    first = coordinator.data[SERIAL]
    assert first["Model"] == "SMILE5-INV"
    assert first[N.deviceStatus] == 1
    assert not first[CLOUD] and first[STALE]
    assert first[POWER_TIME] is None
    assert not coordinator.startup_pending
    mock_api.getESSList.assert_not_awaited()
    _configure_success_api(mock_api)
    await coordinator.async_refresh()
    assert coordinator.data[SERIAL][N.BatterySOC] == 50
    assert coordinator.data[SERIAL][CLOUD]
    assert not coordinator.data[SERIAL][STALE]


async def test_failed_sibling_has_no_stale_power_and_can_recover(make_coordinator, mock_api):
    _configure_success_api(mock_api)
    mock_api.getESSList.return_value.append({"sysSn": SERIAL2, "minv": "SMILE5-INV"})
    for method in (mock_api.getLastPowerData, mock_api.getOneDateEnergyBySn, mock_api.getSumDataForCustomer):
        method.side_effect = [method.return_value, _api_error(6042), method.return_value, method.return_value]
    coordinator = make_coordinator(entry=_entry())
    coordinator.enable_staged_startup()
    await coordinator.async_config_entry_first_refresh()
    assert coordinator.data[SERIAL][N.SolarProduction] == 10
    assert coordinator.data[SERIAL2][CLOUD] is False
    assert mock_api.getLastPowerData.await_count == 2
    await coordinator.async_complete_startup()
    assert coordinator.data[SERIAL][CLOUD] and not coordinator.data[SERIAL2][CLOUD]
    assert coordinator.data[SERIAL2]["Model"] == "SMILE5-INV"
    assert coordinator.data[SERIAL2][N.LastFullPoll] == "never"
    assert coordinator.data[SERIAL][N.LastFullPoll] != "never"
    assert coordinator.data[SERIAL2][STALE]
    assert not coordinator.schedule_writes_allowed(SERIAL2)
    assert N.BatterySOC not in coordinator.data[SERIAL2]
    await coordinator.async_refresh()
    assert coordinator.data[SERIAL2][CLOUD]
    assert coordinator.data[SERIAL2][N.BatterySOC] == 50
    assert not coordinator.data[SERIAL2][STALE]


@pytest.mark.parametrize("alt", [False, True])
async def test_channel_failure_expires_only_failed_measurements(make_coordinator, mock_api, alt):
    _configure_success_api(mock_api)
    mock_api.getLastPowerData.return_value["pevDetail"] = {"ev1Power": 70}
    coordinator = make_coordinator(alt=alt)
    before = (await coordinator._async_update_data())[SERIAL]
    mock_api.getLastPowerData.side_effect = TimeoutError()
    after = (await coordinator._async_update_data())[SERIAL]
    assert after[STALE] and after[CLOUD]
    assert N.BatterySOC not in after
    assert N.ElectricVehiclePowerOne not in after
    assert after[N.SolarProduction] == 10
    assert after[POWER_TIME] == before[POWER_TIME]
    mock_api.getLastPowerData.side_effect = None
    mock_api.getLastPowerData.return_value = {"soc": 0}
    mock_api.getOneDateEnergyBySn.side_effect = _api_error(6017)
    recovered = (await coordinator._async_update_data())[SERIAL]
    assert recovered[N.BatterySOC] == 0
    assert not recovered[STALE]
    assert N.SolarProduction not in recovered
    coordinator._last_power_update[SERIAL] -= timedelta(minutes=10)
    assert coordinator._finalize_data()[SERIAL][STALE]


async def test_storion_reads_history_only_on_full_poll_and_uses_latest_valid_soc(make_coordinator, mock_api):
    _configure_success_api(mock_api, model="Storion-S5")
    mock_api.getOneDayPowerBySn.return_value = [
        None, {"cbat": True}, {"cbat": 101}, {"cbat": 2, "uploadTime": 333},
        {"cbat": 5, "uploadTime": "bad"}, {"cbat": 44},
        {"cbat": 29, "uploadTime": "2026-12-15 12:00:01"},
        {"cbat": 0, "uploadTime": "2026-12-15 13:52:05"},
        {"cbat": 50, "uploadTime": "2026-12-15 12:30:31"},
    ]
    coordinator = make_coordinator(alt=True)
    full = (await coordinator._async_update_data())[SERIAL]
    assert full[N.StateOfCharge] == 0
    assert not full[STALE]
    fast = (await coordinator._async_update_data())[SERIAL]
    assert fast[POWER_TIME] == full[POWER_TIME]
    assert fast[N.StateOfCharge] == 0
    mock_api.getOneDayPowerBySn.assert_awaited_once()
    mock_api.getLastPowerData.assert_not_awaited()


async def test_cancel_background_discovery_without_a_partial_setting_publish(make_coordinator, mock_api):
    _configure_success_api(mock_api)
    coordinator = make_coordinator(entry=_entry())
    coordinator.enable_staged_startup()
    await coordinator.async_config_entry_first_refresh()
    entered = asyncio.Event()

    async def read_schedule(_serial):
        entered.set()
        await asyncio.Event().wait()

    mock_api.getTimeChargeBySn.side_effect = read_schedule
    task = asyncio.create_task(coordinator.async_complete_startup())
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert coordinator.startup_pending
    assert coordinator.diagnostics_data_snapshot()[SERIAL][N.LastPollType] == "startup"
    mock_api.getEvChargerConfigList.assert_not_awaited()


async def test_schedule_http_401_propagates_but_optional_server_error_does_not(make_coordinator, mock_api):
    _configure_success_api(mock_api)
    coordinator = make_coordinator()
    mock_api.getTimeChargeBySn.side_effect = _response_error(503)
    assert (await coordinator._async_update_data())[SERIAL][CLOUD]
    mock_api.getTimeChargeBySn.side_effect = _response_error(401)
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


@pytest.mark.parametrize("alt", [False, True])
async def test_runtime_transport_outage_uses_the_local_logger_and_clears_cloud_values(
    make_coordinator, mock_api, alt,
):
    _configure_success_api(mock_api)
    coordinator = make_coordinator(alt=alt, ip_map={SERIAL: "192.0.2.1"})
    first = (await coordinator._async_update_data())[SERIAL]
    mock_api.async_get_local_data.return_value = {"status": {"devstatus": 1}}
    for method in (mock_api.getLastPowerData, mock_api.getOneDateEnergyBySn, mock_api.getSumDataForCustomer):
        method.side_effect = TimeoutError()
    failed = (await coordinator._async_update_data())[SERIAL]
    assert failed[N.deviceStatus] == 1
    assert failed[STALE] and not failed[CLOUD]
    assert failed[POWER_TIME] == first[POWER_TIME]
    assert failed[N.LastFullPoll] == first[N.LastFullPoll]
    assert N.BatterySOC not in failed
    assert coordinator._last_full_poll is None


async def test_unexpected_error_in_one_inverter_does_not_suppress_healthy_sibling(make_coordinator, mock_api):
    _configure_success_api(mock_api)
    mock_api.getESSList.return_value.append({"sysSn": SERIAL2, "minv": "SMILE5-INV"})
    mock_api.getLastPowerData.side_effect = [RuntimeError("read failed"), {"soc": 40}]
    coordinator = make_coordinator()
    data = await coordinator._async_update_data()
    assert not data[SERIAL][CLOUD] and data[SERIAL][STALE]
    assert data[SERIAL2][CLOUD] and data[SERIAL2][N.BatterySOC] == 40


async def test_charger_timeout_does_not_affect_live_inverter_measurements(make_coordinator, mock_api):
    _configure_success_api(mock_api, with_ev=True)
    mock_api.getEvChargerStatusBySn.side_effect = TimeoutError()
    coordinator = make_coordinator(alt=True)
    for _ in range(2):
        data = (await coordinator._async_update_data())[SERIAL]
        assert data[N.evchargerstatus] is None
        assert data[N.BatterySOC] == 50
        assert data[CLOUD] and not data[STALE]


async def test_rate_limit_fallback_carries_across_startup_phases(make_coordinator, mock_api):
    _configure_success_api(mock_api, with_ev=True)
    coordinator = make_coordinator(entry=_entry())
    coordinator.enable_staged_startup()
    mock_api.getLastPowerData.side_effect = [_api_error(6053), {"soc": 65}]
    await coordinator.async_config_entry_first_refresh()
    assert coordinator.data[SERIAL][N.BatterySOC] == 65
    assert not coordinator.api_diagnostics()["fast_api_lane"]
    mock_api.getEvChargerConfigList.assert_not_awaited()
    await coordinator.async_complete_startup()
    assert mock_api.getLastPowerData.await_count == 2
    assert not coordinator.api_diagnostics()["fast_api_lane"]
    assert coordinator.data[SERIAL][N.evchargerstatus] == 2
    assert coordinator.data[SERIAL][N.evcurrentsetting] == 16
    mock_api.getEvChargerConfigList.assert_awaited_once_with(SERIAL)
    mock_api.getEvChargerStatusBySn.assert_awaited_once_with(SERIAL, "EV123")
    mock_api.getEvChargerCurrentsBySn.assert_awaited_once_with(SERIAL)


async def test_distinct_loggers_overlap_cloud_work_without_crossing_inverters(make_coordinator, mock_api):
    _configure_success_api(mock_api)
    mock_api.getESSList.return_value.append({"sysSn": SERIAL2, "minv": "SMILE5-INV"})
    addresses = {SERIAL: "192.0.2.1", SERIAL2: "192.0.2.2"}
    coordinator = make_coordinator(entry=_entry(), ip_map=addresses)
    coordinator.enable_staged_startup()
    await coordinator.async_config_entry_first_refresh()
    for serial in addresses:
        assert coordinator.data[serial][N.BatterySOC] == 50
        assert coordinator.data[serial][N.SolarProduction] == 10
        assert coordinator.data[serial][N.CurrencyCode] == "USD"
    cloud_started = asyncio.Event()
    both_loggers_started = asyncio.Event()
    seen = set()

    async def schedule(_serial):
        cloud_started.set()
        await both_loggers_started.wait()
        return _periodic_schedule()

    async def local(ip):
        seen.add(ip)
        if len(seen) == 2:
            both_loggers_started.set()
        await cloud_started.wait()
        await both_loggers_started.wait()
        return {"status": {"devstatus": 1, "wifiip": ip}}

    mock_api.getTimeChargeBySn.side_effect = schedule
    mock_api.async_get_local_data.side_effect = local
    await asyncio.wait_for(coordinator.async_complete_startup(), timeout=5)
    assert mock_api.ipaddress is None
    assert mock_api.async_get_local_data.await_count == 2
    for serial, address in addresses.items():
        assert coordinator.data[serial][N.wifiIP] == address


async def test_reauthentication_escapes_parallel_logger_work(make_coordinator, mock_api):
    _configure_success_api(mock_api)
    coordinator = make_coordinator(ip_map={SERIAL: "192.0.2.1"})
    mock_api.getTimeChargeBySn.side_effect = _api_error(6007)
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()
