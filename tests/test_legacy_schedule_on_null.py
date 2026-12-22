"""Exercise per-inverter legacy scheduling from full polls through HA writes."""

import asyncio
from types import SimpleNamespace
from unittest.mock import call

import aiohttp
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError

from custom_components.alphaess.const import (
    CONF_CONTROL_PROFILE,
    CONF_SERIAL_NUMBER,
    PROFILE_LEGACY_SCHEDULE_ON_NULL,
    PROFILE_PRICE_BASED,
    PROFILE_SELF_CONSUMPTION_PLUS,
    SUBENTRY_TYPE_INVERTER,
)
from custom_components.alphaess.coordinator import ScheduleConflictError, ScheduleWriteError
from custom_components.alphaess.enums import AlphaESSNames
from custom_components.alphaess.sensorlist import CHARGE_DISCHARGE_TIMES
from custom_components.alphaess.services import _async_service_battery_charge
from custom_components.alphaess.time import AlphaTime

from .conftest import FakeEntry
from .test_coordinator_polling import _configure_success_api
from .test_periodic_schedule import SERIAL, _api_error, _daily_schedule, _legacy_charge, _legacy_discharge

SECOND_SERIAL = "ALP654321"
PRICE_BASED_SERIAL = "ALP223344"
EMPTY_PERIODIC = dict.fromkeys(_daily_schedule())


@pytest.fixture
def system(make_coordinator, mock_api):
    """Normal HA polling with a bound inverter and populated older endpoints."""
    subentries = {}
    for serial, settings in (
        (SERIAL, {CONF_CONTROL_PROFILE: PROFILE_LEGACY_SCHEDULE_ON_NULL}),
        (SECOND_SERIAL, {}),
        (PRICE_BASED_SERIAL, {CONF_CONTROL_PROFILE: PROFILE_PRICE_BASED}),
    ):
        subentries[serial] = SimpleNamespace(
            subentry_type=SUBENTRY_TYPE_INVERTER, data={CONF_SERIAL_NUMBER: serial, **settings}
        )
    entry = FakeEntry(subentries=subentries)
    coordinator = make_coordinator(entry=entry)
    entry.runtime_data = coordinator
    coordinator.hass.config_entries.async_entries.return_value = [entry]
    _configure_success_api(mock_api, serial=SERIAL)
    mock_api.getTimeChargeBySn.return_value = EMPTY_PERIODIC
    mock_api.getChargeConfigInfo.return_value = _legacy_charge()
    mock_api.getDisChargeConfigInfo.return_value = _legacy_discharge()
    return coordinator


def _time_control(system, serial):
    return AlphaTime(system, serial, FakeEntry(), CHARGE_DISCHARGE_TIMES[0])


def _assert_no_schedule_posts(api):
    api.updateChargeConfigInfo.assert_not_awaited()
    api.updateDisChargeConfigInfo.assert_not_awaited()
    api.setTimeChargeBySn.assert_not_awaited()


@pytest.mark.parametrize("reload", [True, False])
async def test_removed_subentry_stays_read_only_after_reload(system, mock_api, make_coordinator, reload):
    del system.entry.subentries[SERIAL]
    if reload:
        system = make_coordinator(entry=system.entry)
        system.entry.runtime_data = system
    await system._async_update_data()
    assert system.control_profile(SERIAL) is None
    assert not system.schedule_writes_allowed(SERIAL)
    with pytest.raises(ScheduleWriteError):
        await system.async_write_charge_config(SERIAL, grid_charge=1)
    _assert_no_schedule_posts(mock_api)


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("change", ["removed", "offline", "unloaded", "replaced", "serial_changed"])
async def test_battery_write_rechecks_target_at_dispatch(system, mock_api, retry, change):
    await system._async_update_data()

    def invalidate(*args, **kwargs):
        if change == "removed":
            system._prune_unbound_systems(set())
        elif change == "offline":
            system._cloud_by_serial.pop(SERIAL)
        elif change == "unloaded":
            system.entry.state = ConfigEntryState.NOT_LOADED
        elif change == "replaced":
            system.entry.runtime_data = None
        else:
            system.entry.subentries[SERIAL].data[CONF_SERIAL_NUMBER] = SECOND_SERIAL
        if retry:
            raise _api_error(6053)
        return _legacy_discharge()

    command = mock_api.updateChargeConfigInfo
    (command if retry else mock_api.getDisChargeConfigInfo).side_effect = invalidate
    with pytest.raises(ScheduleWriteError, match="inverter"):
        await system.async_write_charge_config(SERIAL, bat_high_cap=80)
    assert command.await_count == int(retry)


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("current", [False, True])
async def test_ev_target_checked_after_wait_and_on_retry(system, mock_api, current, retry):
    await system._async_update_data()
    system.data[SERIAL][AlphaESSNames.evchargersn] = "EV123"
    command = mock_api.setEvChargerCurrentsBySn if current else mock_api.remoteControlEvCharger

    def remove(**kwargs):
        system.data[SERIAL].pop(AlphaESSNames.evchargersn)
        if retry:
            raise _api_error(6053)

    command.side_effect = remove
    async with system._api_request_lock:
        task = asyncio.create_task(
            system.set_ev_charger_current(SERIAL, 16) if current else system.control_ev(SERIAL, "EV123", 1)
        )
        await asyncio.sleep(0)
        if not retry:
            remove()
    with pytest.raises(ScheduleConflictError, match="EV charger"):
        await task
    assert command.await_count == int(retry)


@pytest.mark.parametrize("auth_error", [
    _api_error(6007),
    aiohttp.ClientResponseError(request_info=SimpleNamespace(real_url="https://example.invalid"), history=(), status=401),
])
async def test_auth_failure_immediately_blocks_both_control_types(system, mock_api, auth_error):
    await system._async_update_data()
    system.data[SERIAL][AlphaESSNames.evchargersn] = "EV123"
    mock_api.getESSList.side_effect = [_api_error(6053), auth_error]
    with pytest.raises(ConfigEntryAuthFailed):
        await system._read(mock_api.getESSList)
    with pytest.raises(ScheduleWriteError):
        await system.control_ev(SERIAL, "EV123", 0)
    with pytest.raises(ScheduleWriteError):
        await system.async_write_charge_config(SERIAL, bat_high_cap=80)
    mock_api.remoteControlEvCharger.assert_not_awaited()
    _assert_no_schedule_posts(mock_api)


@pytest.mark.parametrize("rate_limited", [False, True])
@pytest.mark.parametrize("read_only_profile", [PROFILE_PRICE_BASED, PROFILE_SELF_CONSUMPTION_PLUS])
async def test_reconfigure_to_read_only_cancels_queued_write_and_retry(system, mock_api, rate_limited, read_only_profile):
    schedule = _daily_schedule()
    mock_api.getTimeChargeBySn.return_value = schedule
    await system._async_update_data()
    system.set_periodic_enable_intent(SERIAL, grid_charge=1, ctr_dis=1)

    def change_profile(*args, **kwargs):
        system.entry.subentries[SERIAL].data[CONF_CONTROL_PROFILE] = read_only_profile
        if rate_limited:
            raise _api_error(6053)
        return schedule

    if rate_limited:
        mock_api.setTimeChargeBySn.side_effect = change_profile
    else:
        mock_api.getTimeChargeBySn.side_effect = change_profile
    with pytest.raises(ScheduleConflictError, match="Battery controls changed"):
        await system.async_write_charge_config(SERIAL, bat_high_cap=80)
    assert mock_api.setTimeChargeBySn.await_count == int(rate_limited)
    mock_api.updateChargeConfigInfo.assert_not_awaited()
    mock_api.updateDisChargeConfigInfo.assert_not_awaited()


async def test_user_selection_is_per_inverter_and_charge_service_uses_legacy(system, mock_api):
    """Only the opted-in inverter is writable, even with identical API answers."""
    mock_api.getESSList.return_value.extend(
        {"sysSn": serial, "minv": "SMILE5-INV"} for serial in (SECOND_SERIAL, PRICE_BASED_SERIAL)
    )
    await system._async_update_data()

    assert system.get_periodic_read_state(SERIAL) == "no_schedule_data"
    assert _time_control(system, SERIAL).available
    assert system.schedule_diagnostics(SERIAL)["governing_store"] == "legacy-override"

    for serial in (SECOND_SERIAL, PRICE_BASED_SERIAL):
        assert not _time_control(system, serial).available
        with pytest.raises(ScheduleWriteError):
            await system.async_write_charge_config(serial, bat_high_cap=80)
    _assert_no_schedule_posts(mock_api)

    mock_api.reset_mock()
    await _async_service_battery_charge(SimpleNamespace(hass=system.hass, data={
        "serial": SERIAL, "chargestopsoc": 80, "enabled": True,
        "cp1start": "01:00", "cp1end": "05:00", "cp2start": "00:00", "cp2end": "00:00",
    }))
    mock_api.getTimeChargeBySn.assert_awaited_once_with(SERIAL)
    mock_api.getChargeConfigInfo.assert_awaited_once_with(SERIAL)
    mock_api.getDisChargeConfigInfo.assert_awaited_once_with(SERIAL)
    mock_api.updateChargeConfigInfo.assert_awaited_once_with(sysSn=SERIAL, **_legacy_charge(limit=80))
    mock_api.updateDisChargeConfigInfo.assert_not_awaited()
    mock_api.setTimeChargeBySn.assert_not_awaited()


async def test_discharge_draft_preserves_latest_other_settings(system, mock_api):
    await system._async_update_data()
    system.stage_schedule_change(SERIAL, discharge={"timeDisf1": "18:00"})
    _assert_no_schedule_posts(mock_api)

    # A charge-side edit made in the app is independent of the pending discharge change.
    mock_api.getChargeConfigInfo.return_value = _legacy_charge(limit=80)
    await system.async_apply_schedule_draft(SERIAL)

    mock_api.updateDisChargeConfigInfo.assert_awaited_once_with(
        sysSn=SERIAL, **_legacy_discharge(begin1="18:00")
    )
    mock_api.updateChargeConfigInfo.assert_not_awaited()
    mock_api.setTimeChargeBySn.assert_not_awaited()


@pytest.mark.parametrize("periodic_read", ["readable", "no_schedule_data", "unreadable"])
@pytest.mark.parametrize("read_only_profile", [PROFILE_PRICE_BASED, PROFILE_SELF_CONSUMPTION_PLUS])
async def test_read_only_profile_preserves_monitoring_and_protects_battery_settings(
    system, mock_api, periodic_read, read_only_profile,
):
    system.entry.subentries[SERIAL].data[CONF_CONTROL_PROFILE] = read_only_profile
    if periodic_read == "readable":
        mock_api.getTimeChargeBySn.return_value = _daily_schedule()
    elif periodic_read == "unreadable":
        mock_api.getTimeChargeBySn.side_effect = _api_error(6017)
    data = await system._async_update_data()
    assert data[SERIAL][AlphaESSNames.BatterySOC] == 50
    assert data[SERIAL][AlphaESSNames.PeriodicScheduleRead] == periodic_read
    diagnostics = system.diagnostics_schedule_snapshot()[SERIAL]
    assert diagnostics["control_profile"] == read_only_profile
    assert diagnostics["periodic_read"] == periodic_read
    assert (diagnostics["periodic_snapshot"] is not None) == (periodic_read == "readable")
    assert not diagnostics["capabilities"]["can_stage_schedule"]
    assert not _time_control(system, SERIAL).available
    assert not system.can_reset_schedule(SERIAL)
    assert not system.is_periodic_schedule_readable(SERIAL)
    with pytest.raises(ScheduleWriteError, match="disables timed schedule"):
        system.stage_schedule_change(SERIAL, charge={"gridCharge": 1})
    with pytest.raises(ScheduleWriteError):
        await system.reset_config(SERIAL)
    with pytest.raises(ScheduleWriteError):
        await system.async_write_discharge_config(SERIAL, bat_use_cap=20)
    with pytest.raises(HomeAssistantError, match="Self-Consumption"):
        await system.async_set_backup_reserve(SERIAL, 20)
    _assert_no_schedule_posts(mock_api)


@pytest.mark.parametrize("incomplete", [
    None, {"gridCharge": 1}, {**_legacy_charge(), "batHighCap": None},
    {**_legacy_charge(), "timeChaf1": "invalid"}, {**_legacy_charge(), "gridCharge": 2},
])
@pytest.mark.parametrize("denied", [False, True])
async def test_incomplete_legacy_poll_disables_controls_after_a_good_read(system, mock_api, incomplete, denied):
    if denied:
        mock_api.getTimeChargeBySn.side_effect = _api_error(6017)
    await system._async_update_data()
    assert _time_control(system, SERIAL).available

    mock_api.getChargeConfigInfo.return_value = incomplete
    await system._async_update_data()
    assert not _time_control(system, SERIAL).available
    assert not system.can_reset_schedule(SERIAL)
    assert "charge_timeChaf1" not in system.data[SERIAL]
    assert "discharge_timeDisf1" not in system.data[SERIAL]
    assert system.schedule_diagnostics(SERIAL)["legacy_snapshot"] is None
    with pytest.raises(ScheduleWriteError):
        await system.async_write_discharge_config(SERIAL, times={"timeDisf1": "18:00"})
    _assert_no_schedule_posts(mock_api)

    mock_api.getChargeConfigInfo.return_value = _legacy_charge()
    await system._async_update_data()
    assert _time_control(system, SERIAL).available


async def test_established_6017_validates_untouched_fields_before_replacement(system, mock_api):
    mock_api.getTimeChargeBySn.side_effect = _api_error(6017)
    await system._async_update_data()
    mock_api.reset_mock()
    mock_api.getChargeConfigInfo.return_value = {**_legacy_charge(), "timeChaf2": "29:17"}
    with pytest.raises(ScheduleWriteError, match="timeChaf2"):
        await system.async_write_charge_config(SERIAL, bat_high_cap=80)
    mock_api.getDisChargeConfigInfo.assert_not_awaited()
    _assert_no_schedule_posts(mock_api)
    assert not system.can_reset_schedule(SERIAL)

    # Recover only after confirming both sides. The POST still changes charge alone.
    mock_api.getChargeConfigInfo.return_value = _legacy_charge()
    await system.async_write_charge_config(SERIAL, bat_high_cap=80)
    mock_api.getDisChargeConfigInfo.assert_awaited_once_with(SERIAL)
    mock_api.updateChargeConfigInfo.assert_awaited_once_with(sysSn=SERIAL, **_legacy_charge(limit=80))
    mock_api.updateDisChargeConfigInfo.assert_not_awaited()


@pytest.mark.parametrize("reply", [{"batUseCap": 10}, OSError("timed out")])
async def test_incomplete_discharge_reread_blocks_charge_and_invalidates_controls(system, mock_api, reply):
    await system._async_update_data()
    mock_api.getDisChargeConfigInfo.side_effect = [reply]

    with pytest.raises(ScheduleWriteError):
        await system.async_write_charge_config(SERIAL, bat_high_cap=80)
    assert not _time_control(system, SERIAL).available
    _assert_no_schedule_posts(mock_api)


@pytest.mark.parametrize("reply", [
    None, {}, {"executeCycleType": None}, {**EMPTY_PERIODIC, "ctrDisCycle": 0}, OSError("timed out"),
])
async def test_only_an_all_null_periodic_reread_allows_legacy_write(system, mock_api, reply):
    await system._async_update_data()
    mock_api.getTimeChargeBySn.side_effect = [reply]

    with pytest.raises(ScheduleWriteError):
        await system.async_write_charge_config(SERIAL, bat_high_cap=80)
    _assert_no_schedule_posts(mock_api)


async def test_immediate_charge_update_requires_review_when_store_changes(system, mock_api):
    await system._async_update_data()
    mock_api.getTimeChargeBySn.return_value = _daily_schedule()
    # The periodic write would otherwise be possible with the recorded flags.
    system.set_periodic_enable_intent(SERIAL, grid_charge=1, ctr_dis=1)

    with pytest.raises(ScheduleConflictError):
        await system.async_write_charge_config(SERIAL, bat_high_cap=80)
    _assert_no_schedule_posts(mock_api)

    assert system.schedule_diagnostics(SERIAL)["governing_store"] == "periodic"
    await system.async_write_charge_config(SERIAL, bat_high_cap=80)
    mock_api.setTimeChargeBySn.assert_awaited_once()
    mock_api.updateChargeConfigInfo.assert_not_awaited()
    mock_api.updateDisChargeConfigInfo.assert_not_awaited()


@pytest.mark.parametrize("initial, reply", [
    (_daily_schedule(), EMPTY_PERIODIC),
    (_daily_schedule(), _api_error(6017)),
    (EMPTY_PERIODIC, _api_error(6017)),
])
async def test_immediate_charge_cannot_move_between_schedule_modes(system, mock_api, initial, reply):
    mock_api.getTimeChargeBySn.return_value = initial
    await system._async_update_data()
    mock_api.getTimeChargeBySn.side_effect = [reply]
    with pytest.raises(ScheduleConflictError):
        await system.async_write_charge_config(SERIAL, bat_high_cap=80)
    _assert_no_schedule_posts(mock_api)


@pytest.mark.parametrize("poll_before_apply", [False, True])
async def test_legacy_draft_cannot_move_into_populated_periodic_store(system, mock_api, poll_before_apply):
    await system._async_update_data()
    system.stage_schedule_change(SERIAL, charge={"timeChaf1": "02:00"})
    mock_api.getTimeChargeBySn.return_value = _daily_schedule()
    if poll_before_apply:
        await system._async_update_data()

    with pytest.raises(ScheduleConflictError):
        await system.async_apply_schedule_draft(SERIAL)
    _assert_no_schedule_posts(mock_api)
    assert mock_api.getTimeChargeBySn.await_args_list.count(call(SERIAL)) >= 2


async def test_periodic_draft_cannot_move_into_legacy_store(system, mock_api):
    mock_api.getTimeChargeBySn.return_value = _daily_schedule()
    await system._async_update_data()
    system.stage_schedule_change(SERIAL, charge={"timeChaf1": "02:00"})
    mock_api.getTimeChargeBySn.return_value = EMPTY_PERIODIC
    await system._async_update_data()

    with pytest.raises(ScheduleWriteError):
        await system.async_apply_schedule_draft(SERIAL)
    _assert_no_schedule_posts(mock_api)


@pytest.mark.parametrize("from_periodic", [True, False])
async def test_unrelated_immediate_command_cannot_move_draft_between_stores(system, mock_api, from_periodic):
    """An intervening service must not make a draft valid on another store."""
    periodic = _daily_schedule()
    mock_api.getTimeChargeBySn.return_value = periodic if from_periodic else EMPTY_PERIODIC
    await system._async_update_data()
    system.stage_schedule_change(SERIAL, charge={"timeChaf1": "02:00"})

    mock_api.getTimeChargeBySn.return_value = EMPTY_PERIODIC if from_periodic else periodic
    await system._async_update_data()
    if not from_periodic:
        system.set_periodic_enable_intent(SERIAL, grid_charge=1, ctr_dis=1)
    await system.async_write_discharge_config(SERIAL, bat_use_cap=25)
    if from_periodic:
        mock_api.getDisChargeConfigInfo.return_value = _legacy_discharge(limit=25)
    else:
        periodic["dischargeTimeList"][0]["chargeLimit"] = 25
    mock_api.reset_mock()

    with pytest.raises(ScheduleConflictError):
        await system.async_apply_schedule_draft(SERIAL)
    assert system.has_schedule_draft(SERIAL)
    _assert_no_schedule_posts(mock_api)
