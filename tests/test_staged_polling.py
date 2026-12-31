"""Exercise staged Core refreshes using only mocked AlphaESS responses."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import ANY, call

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import update_coordinator as ha_coordinator
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.alphaess.const import CONF_INVERTER_MODEL, CONF_SERIAL_NUMBER, SUBENTRY_TYPE_INVERTER
from custom_components.alphaess.coordinator import ScheduleWriteError
from custom_components.alphaess.energy import INCOME_CURRENCIES, async_load_time_zones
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
from .test_site_energy import site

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
@pytest.mark.parametrize("logger", [None, "192.0.2.1"])
async def test_single_inverter_publishes_power_then_totals_then_settings(make_coordinator, mock_api, alt, logger):
    """A manual refresh may take each remaining stage before the entry task runs."""
    _configure_success_api(mock_api)
    mock_api.getTimeChargeBySn.return_value = _periodic_schedule()
    mock_api.async_get_local_data.return_value = {"status": {"devstatus": 1}}
    entry = _entry()
    coordinator = make_coordinator(entry=entry, alt=alt, ip_map={SERIAL: logger})
    coordinator.enable_staged_startup()
    coordinator.set_prefetched_ess_list(mock_api.getESSList.return_value)
    await coordinator.async_config_entry_first_refresh()

    first = coordinator.data[SERIAL]
    stamp = first[POWER_TIME]
    assert stamp.tzinfo is not None
    assert first[N.LastPollType] == "startup" and first[N.LastFullPoll] == "never"
    assert first[N.BatterySOC] == 50 and first[N.Load] == 100
    assert first[STALE] is False and first[CLOUD] is True
    assert N.SolarProduction not in first and N.CurrencyCode not in first
    assert coordinator.defers_currency(SERIAL)
    assert coordinator.startup_pending and not coordinator.can_stage_schedule(SERIAL)
    assert mock_api.method_calls == [call.getLastPowerData(SERIAL)]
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
    assert coordinator.startup_pending and not coordinator.can_stage_schedule(SERIAL)
    assert totals[N.LastFullPoll] == "never"
    assert totals[N.BatterySOC] == 50 and totals[POWER_TIME] == stamp
    assert totals[N.SolarProduction] == 10 and totals[N.TotalLoad] == 5
    assert totals[N.CurrencyCode] == "USD" and not coordinator.defers_currency(SERIAL)
    assert mock_api.method_calls == [
        call.getLastPowerData(SERIAL),
        call.getOneDateEnergyBySn(SERIAL, ANY),
        call.getSumDataForCustomer(SERIAL),
    ]

    await coordinator.async_refresh()
    assert not coordinator.startup_pending
    await coordinator.async_complete_startup()
    final = coordinator.data[SERIAL]
    assert coordinator.can_stage_schedule(SERIAL)
    assert final[N.LastFullPoll] != "never" and final[N.PollTickCount] == 1
    assert final[POWER_TIME] == stamp and final[CLOUD] and not final[STALE]
    assert final[N.SolarProduction] == 10 and final[N.CurrencyCode] == "USD"
    if logger:
        assert final[N.deviceStatus] == 1
        mock_api.async_get_local_data.assert_awaited_once_with(logger)
    else:
        assert N.deviceStatus not in final
        mock_api.async_get_local_data.assert_not_awaited()
    mock_api.getTimeChargeBySn.assert_awaited_once_with(SERIAL)
    mock_api.getEvChargerConfigList.assert_awaited_once_with(SERIAL)
    mock_api.getLastPowerData.assert_awaited_once()
    mock_api.getOneDateEnergyBySn.assert_awaited_once()
    mock_api.getSumDataForCustomer.assert_awaited_once()
    mock_api.getESSList.assert_not_awaited()
    mock_api.getOneDayPowerBySn.assert_not_awaited()


async def test_missing_live_power_still_loads_totals_immediately(make_coordinator, mock_api):
    _configure_success_api(mock_api)
    mock_api.getLastPowerData.return_value = {}
    coordinator = make_coordinator(entry=_entry())
    coordinator.enable_staged_startup()
    await coordinator.async_config_entry_first_refresh()
    first = coordinator.data[SERIAL]
    assert first[N.SolarProduction] == 10 and first[N.CurrencyCode] == "USD"
    assert first[CLOUD] and not coordinator.defers_currency(SERIAL)
    assert coordinator.startup_pending and not coordinator.can_stage_schedule(SERIAL)
    assert first[STALE] and first[POWER_TIME] is None
    mock_api.getTimeChargeBySn.assert_not_awaited()
    await coordinator.async_complete_startup()
    assert not coordinator.startup_pending
    mock_api.getOneDayPowerBySn.assert_not_awaited()
    mock_api.getLastPowerData.assert_awaited_once_with(SERIAL)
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
    coordinator.enable_staged_startup(discovery_error=TimeoutError())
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


async def test_unreachable_logger_does_not_hide_why_the_cloud_failed(make_coordinator):
    coordinator = make_coordinator(entry=_entry(), ip_map={SERIAL: "192.0.2.1"})
    coordinator.enable_staged_startup(discovery_error=_response_error(504))
    with pytest.raises(ConfigEntryNotReady) as exc:
        await coordinator.async_config_entry_first_refresh()
    assert "504" in str(exc.value.__cause__)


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


async def test_storion_reads_history_only_on_full_poll_and_uses_latest_valid_soc(make_coordinator, mock_api, freezer):
    freezer.move_to("2026-12-15T13:53:00Z")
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
    assert full[POWER_TIME].isoformat() == "2026-12-15T13:52:05+00:00"
    assert not full[STALE]
    fast = (await coordinator._async_update_data())[SERIAL]
    assert fast[POWER_TIME] == full[POWER_TIME]
    assert fast[N.StateOfCharge] == 0
    mock_api.getOneDayPowerBySn.assert_awaited_once()
    mock_api.getLastPowerData.assert_not_awaited()


@pytest.mark.parametrize(("scan_seconds", "limit_minutes"), [(60, 10), (600, 20)])
async def test_storion_age_uses_site_time_and_slower_cadence(
    make_coordinator, mock_api, freezer, scan_seconds, limit_minutes,
):
    entry = site("Australia/Adelaide")
    await async_load_time_zones(entry)
    coordinator = make_coordinator(entry=entry, scan_seconds=scan_seconds)
    _configure_success_api(mock_api, model="Storion-S5")
    mock_api.getOneDayPowerBySn.return_value = [
        {"cbat": 90, "uploadTime": "2026-12-16 15:00:00"},  # future
        {"cbat": 15, "uploadTime": "2026-12-16 12:00:00"},
    ]
    sample = datetime(2026, 12, 16, 1, 30, tzinfo=UTC)
    freezer.move_to(sample + timedelta(minutes=limit_minutes))
    fresh = (await coordinator._async_update_data())[SERIAL]
    assert fresh[POWER_TIME] == sample and not fresh[STALE]
    freezer.tick(1)
    stale = (await coordinator._async_update_data())[SERIAL]
    assert stale[POWER_TIME] == sample and stale[STALE]
    mock_api.getOneDayPowerBySn.return_value = None
    missing = (await coordinator._async_update_data())[SERIAL]
    assert missing[POWER_TIME] == sample and missing[STALE] and N.StateOfCharge not in missing
    mock_api.getOneDayPowerBySn.return_value = [{"cbat": 0}]
    undated = (await coordinator._async_update_data())[SERIAL]
    assert undated[POWER_TIME] == datetime.now(UTC) and undated[N.StateOfCharge] == 0 and not undated[STALE]


async def test_only_valid_readings_establish_connectivity_and_advance_counters(make_coordinator, mock_api, freezer):
    freezer.move_to("2026-12-16T01:41:00Z")
    coordinator = make_coordinator(entry=site("UTC"))
    _configure_success_api(mock_api)
    mock_api.getOneDateEnergyBySn.return_value = {"status": 0, "theDate": "2026-12-16", "eInput": -1}
    mock_api.getSumDataForCustomer.return_value = {"status": 1, "eload": False, "moneyType": "USD"}
    mock_api.getLastPowerData.return_value = {"status": 2, "soc": 101, "pbat": float("nan")}
    invalid = (await coordinator._async_update_data())[SERIAL]
    assert not invalid[CLOUD] and invalid[STALE]
    # The explicit currency is valid metadata. Neither counter has a reset.
    update = coordinator.hass.config_entries.async_update_entry
    updated = {**coordinator.entry.data, INCOME_CURRENCIES: {SERIAL: "USD"}}
    update.assert_called_once_with(coordinator.entry, data=updated)
    coordinator.entry.data = updated
    update.reset_mock()

    mock_api.getLastPowerData.return_value = {"pgridDetail": {"pmeterL1": -90, "pmeterL2": True}}
    valid = (await coordinator._async_update_data())[SERIAL]
    assert valid[CLOUD] and not valid[STALE]
    assert valid[N.GridIOL1] == -90 and valid[N.GridIOL2] is None
    coordinator.hass.config_entries.async_update_entry.assert_not_called()

    mock_api.getLastPowerData.return_value = None
    mock_api.getOneDateEnergyBySn.return_value["eInput"] = 0
    totals = (await coordinator._async_update_data())[SERIAL]
    assert totals[CLOUD] and totals[STALE] and totals[N.DailyGridConsumption] == 0
    coordinator.hass.config_entries.async_update_entry.assert_called_once()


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


@pytest.mark.parametrize("failure", [TimeoutError, ValueError])
async def test_charger_outage_preserves_live_inverter_measurements(make_coordinator, mock_api, failure):
    _configure_success_api(mock_api, with_ev=True)
    mock_api.getEvChargerStatusBySn.side_effect = failure
    coordinator = make_coordinator(alt=True)
    for _ in range(2):
        data = (await coordinator._async_update_data())[SERIAL]
        assert data[N.evchargerstatus] is None
        assert data[N.BatterySOC] == 50
        assert data[CLOUD] and not data[STALE]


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
