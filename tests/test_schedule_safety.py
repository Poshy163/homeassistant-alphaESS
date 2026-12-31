"""Exercise schedule uncertainty, restore data and draft source changes."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.alphaess.button import AlphaESSBatteryButton
from custom_components.alphaess.coordinator import (
    PERIODIC_WRITE_GUARDS,
    ScheduleConflictError,
    ScheduleWriteError,
    ScheduleWriteUnknownError,
)
from custom_components.alphaess.diagnostics import async_get_config_entry_diagnostics
from custom_components.alphaess.enums import AlphaESSNames
from custom_components.alphaess.number import AlphaNumber
from custom_components.alphaess.sensorlist import CHARGE_DISCHARGE_SWITCHES
from custom_components.alphaess.services import _async_service_battery_discharge
from custom_components.alphaess.switch import (
    ATTR_CONFIRMED_SCHEDULE_STORE,
    ATTR_LAST_CONFIRMED_STATE,
    ATTR_RESERVE_VETO,
    AlphaSwitch,
)
from custom_components.alphaess.telemetry import inverter_binary_sensors

from .test_button_number import _button_description, _number_description
from .test_legacy_schedule_on_null import EMPTY_PERIODIC, SECOND_SERIAL, _assert_no_schedule_posts
from .test_legacy_schedule_on_null import system as system
from .test_periodic_schedule import (
    SERIAL,
    _api_error,
    _daily_schedule,
    _legacy_charge,
    _legacy_discharge,
    _period,
    _seed,
    _weekly_schedule,
)


@pytest.mark.parametrize("denied", [True, False], ids=["6017", "legacy_on_null"])
async def test_service_retry_waits_for_published_legacy_pair(system, mock_api, denied):
    """A rejected service must not target the backup stores on an immediate retry."""
    mock_api.getTimeChargeBySn.return_value = _daily_schedule()
    await system.async_refresh()
    system.entry.pref_disable_polling = True
    published = []
    system.async_add_listener(lambda: published.append((
        system.data[SERIAL][AlphaESSNames.PeriodicScheduleRead],
        system.data[SERIAL].get("charge_timeChaf1"), system.can_stage_schedule(SERIAL),
    )))
    if denied:
        mock_api.getTimeChargeBySn.side_effect = _api_error(6017)
    else:
        mock_api.getTimeChargeBySn.return_value = EMPTY_PERIODIC
    state = "unreadable" if denied else "no_schedule_data"
    call = SimpleNamespace(hass=system.hass, data={
        "serial": SERIAL, "enabled": True, "dischargecutoffsoc": 25,
        "dp1start": "18:00", "dp1end": "22:00", "dp2start": "00:00", "dp2end": "00:00",
    })
    for _ in range(2):
        with pytest.raises(ScheduleConflictError, match="after the next poll"):
            await _async_service_battery_discharge(call)
        assert published[-1] == (state, None, False)
    mock_api.getChargeConfigInfo.return_value = None
    await system.async_refresh()
    mock_api.getChargeConfigInfo.return_value = _legacy_charge(begin1="03:00")
    with pytest.raises(ScheduleConflictError, match="after the next poll"):
        await _async_service_battery_discharge(call)
    _assert_no_schedule_posts(mock_api)
    await system.async_refresh()
    assert published[-1] == (state, "03:00", True)
    await _async_service_battery_discharge(call)
    mock_api.updateDisChargeConfigInfo.assert_awaited_once()
    mock_api.updateChargeConfigInfo.assert_not_awaited()


@pytest.mark.parametrize(("key", "value"), [
    ("beginTime", True), ("beginTime", "25:00"), ("endTime", "10:60"), ("endTime", "9:00"),
    ("weeks", [0, 8]), ("weeks", [True]), ("weeks", ["1"]), ("weeks", "123"),
])
async def test_invalid_app_only_period_blocks_other_side_write(system, mock_api, key, value):
    """Replacing discharge also sends charge periods that HA cannot edit."""
    schedule = _weekly_schedule()
    schedule["chargeTimeList"][2][key] = value
    mock_api.getTimeChargeBySn.return_value = schedule
    system.set_periodic_enable_intent(SERIAL, grid_charge=1, ctr_dis=1)
    await system.async_refresh()
    system.stage_schedule_change(SERIAL, discharge={"batUseCap": 35})
    with pytest.raises(ScheduleWriteError, match="chargeTimeList period 3"):
        await system.async_apply_schedule_draft(SERIAL)
    _assert_no_schedule_posts(mock_api)


async def test_app_clock_and_weekday_order_round_trip(system, mock_api):
    schedule = _weekly_schedule()
    period = schedule["chargeTimeList"][2]
    period.update(beginTime="23:59", endTime="00:05", weeks=[7, 6])
    mock_api.getTimeChargeBySn.return_value = schedule
    system.set_periodic_enable_intent(SERIAL, grid_charge=1, ctr_dis=1)
    await system.async_refresh()
    await system.async_write_discharge_config(SERIAL, bat_use_cap=35)
    assert mock_api.setTimeChargeBySn.await_args.kwargs["chargeTimeList"][2] == period


@pytest.mark.parametrize("side", ["charge", "discharge"])
@pytest.mark.parametrize("during", ["poll", "command", "rejection"])
async def test_external_deletion_before_first_edit(system, mock_api, side, during):
    """A fresh GET must not silently change the slot behind a visible HA number."""
    periods = [
        _period("01:00", "02:00", power=1000), _period("03:00", "04:00", power=2000),
        _period("05:00", "06:00", power=3000),
    ]
    mock_api.getTimeChargeBySn.return_value = _daily_schedule(**{side: periods})
    system.set_periodic_enable_intent(SERIAL, grid_charge=1, ctr_dis=1)
    await system.async_refresh()
    key = AlphaESSNames.ChargePower2 if side == "charge" else AlphaESSNames.DischargePower2
    number = AlphaNumber(system, SERIAL, system.entry, _number_description(key))
    number.async_write_ha_state = MagicMock()
    number._handle_coordinator_update()
    system.entry.pref_disable_polling = True
    system.async_add_listener(number._handle_coordinator_update)
    assert number.native_value == 2000
    mock_api.getTimeChargeBySn.return_value = _daily_schedule(**{side: periods[1:]})

    if during == "rejection":
        call = SimpleNamespace(hass=system.hass, data={
            "serial": SERIAL, "enabled": False, "dischargecutoffsoc": 25,
            "dp1start": "00:00", "dp1end": "00:00", "dp2start": "00:00", "dp2end": "00:00",
        })
        with pytest.raises(ScheduleWriteError, match="would be empty"):
            await _async_service_battery_discharge(call)
        _assert_no_schedule_posts(mock_api)
    else:
        started, release = asyncio.Event(), asyncio.Event()

        async def pause(*args, **kwargs):
            started.set()
            await release.wait()
            return {"soc": 50}

        if during == "poll":
            mock_api.getLastPowerData.side_effect = pause
            work = system.async_refresh()
        else:
            mock_api.setTimeChargeBySn.side_effect = pause
            work = system.async_write_discharge_config(SERIAL, bat_use_cap=25)
        task = asyncio.create_task(work)
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert number.native_value == 2000
            with pytest.raises(ScheduleConflictError, match="updated periods"):
                await number.async_set_native_value(1500)
            assert not system.has_schedule_draft(SERIAL)
        finally:
            release.set()
            await task
        if during == "command":
            mock_api.getTimeChargeBySn.return_value = mock_api.setTimeChargeBySn.await_args.kwargs
            mock_api.setTimeChargeBySn.side_effect = None

    assert number.native_value == 3000
    await number.async_set_native_value(1600)
    await system.async_apply_schedule_draft(SERIAL)
    sent = mock_api.setTimeChargeBySn.await_args.kwargs[f"{side}TimeList"]
    assert [(p["beginTime"], p["chargePower"]) for p in sent] == [("03:00", 2000), ("05:00", 1600)]


@pytest.mark.parametrize("during", ["poll", "command"])
async def test_legacy_first_edit_waits_for_changed_view(system, mock_api, during):
    """A sibling's power read or a discharge POST can delay publishing a changed charge window."""
    mock_api.getESSList.return_value.append({"sysSn": SECOND_SERIAL, "minv": "SMILE5-INV"})
    await system.async_refresh()
    system.entry.pref_disable_polling = True
    published = []
    system.async_add_listener(lambda: published.append(system.data[SERIAL]["charge_timeChaf1"]))
    mock_api.getChargeConfigInfo.return_value = _legacy_charge(begin1="03:00")
    started, release = asyncio.Event(), asyncio.Event()

    async def pause(serial=None, **kwargs):
        if serial != SERIAL:
            started.set()
            await release.wait()
        return {"soc": 50}

    if during == "poll":
        mock_api.getLastPowerData.side_effect = pause
        work = system.async_refresh()
    else:
        mock_api.updateDisChargeConfigInfo.side_effect = pause
        work = system.async_write_discharge_config(SERIAL, bat_use_cap=25)
    task = asyncio.create_task(work)
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        assert "03:00" not in published
        with pytest.raises(ScheduleConflictError, match="updated periods"):
            system.stage_schedule_change(SERIAL, charge={"timeChae1": "04:00"})
        assert not system.has_schedule_draft(SERIAL)
    finally:
        release.set()
        await task
    assert published[-1] == "03:00"
    system.stage_schedule_change(SERIAL, charge={"timeChae1": "04:00"})
    await system.async_apply_schedule_draft(SERIAL)
    assert mock_api.updateChargeConfigInfo.await_args.kwargs["timeChaf1"] == "03:00"


@pytest.mark.parametrize("denied", [False, True], ids=["legacy_on_null", "6017"])
async def test_discard_legacy_conflict_uses_fresh_read_immediately(system, mock_api, denied):
    """A fresh edit can be applied without waiting for the next poll."""
    if denied:
        mock_api.getTimeChargeBySn.side_effect = _api_error(6017)
    await system._async_update_data()
    system.stage_schedule_change(SERIAL, charge={"timeChaf1": "02:00"})
    mock_api.getChargeConfigInfo.return_value = _legacy_charge(begin1="03:00")
    with pytest.raises(ScheduleConflictError, match="legacy charge schedule changed"):
        await system.async_apply_schedule_draft(SERIAL)
    _assert_no_schedule_posts(mock_api)
    system.discard_schedule_draft(SERIAL)
    assert system.data[SERIAL]["charge_timeChaf1"] == "03:00"
    system.stage_schedule_change(SERIAL, charge={"batHighCap": 80})
    await system.async_apply_schedule_draft(SERIAL)
    assert mock_api.updateChargeConfigInfo.await_args.kwargs["timeChaf1"] == "03:00"


@pytest.mark.parametrize("count", [2, 3])
@pytest.mark.parametrize("side", ["charge", "discharge"])
@pytest.mark.parametrize("during_apply", [False, True], ids=["immediate", "during_apply"])
async def test_period_deletion_blocks_retargeting_pending_power(system, mock_api, count, side, during_apply):
    """Never write a pending edit to a different period as the list compacts."""
    periods = [
        _period("01:00", "02:00", power=1000), _period("03:00", "04:00", power=2000),
        _period("05:00", "06:00", power=3000),
    ][:count]
    mock_api.getTimeChargeBySn.return_value = _daily_schedule(**{side: periods})
    system.set_periodic_enable_intent(SERIAL, grid_charge=1, ctr_dis=1)
    await system._async_update_data()
    prefix = "timeCha" if side == "charge" else "timeDis"
    delete = {f"{prefix}f1": "00:00", f"{prefix}e1": "00:00"}

    def edit_power(**_):
        system.stage_schedule_change(SERIAL, **{side: {"chargePower2": 1500}})

    if during_apply:
        system.stage_schedule_change(SERIAL, **{side: delete})
        mock_api.setTimeChargeBySn.side_effect = edit_power
        await system.async_apply_schedule_draft(SERIAL)
    else:
        edit_power()
        write = system.async_write_charge_config if side == "charge" else system.async_write_discharge_config
        await write(SERIAL, times=delete)
    sent = mock_api.setTimeChargeBySn.await_args.kwargs
    assert sent[f"{side}TimeList"] == periods[1:]
    mock_api.getTimeChargeBySn.return_value = sent
    assert system.control_diagnostics(SERIAL)["schedule_status"] == "draft_periods_changed"
    assert system.schedule_diagnostics(SERIAL)["draft"]["periods_changed"]
    with pytest.raises(ScheduleConflictError, match="periods changed. Discard"):
        await system.async_apply_schedule_draft(SERIAL)
    mock_api.setTimeChargeBySn.assert_awaited_once()
    system.discard_schedule_draft(SERIAL)
    power_key = AlphaESSNames.ChargePower1 if side == "charge" else AlphaESSNames.DischargePower1
    assert system.data[SERIAL][power_key] == 2000
    assert not system.has_schedule_draft(SERIAL)


async def test_deleting_second_period_keeps_pending_first_period_edit(system, mock_api):
    mock_api.getTimeChargeBySn.return_value = _daily_schedule(
        charge=[_period("01:00", "02:00"), _period("03:00", "04:00")]
    )
    system.set_periodic_enable_intent(SERIAL, grid_charge=1, ctr_dis=1)
    await system._async_update_data()
    system.stage_schedule_change(SERIAL, charge={"chargePower1": 1500})
    await system.async_write_charge_config(SERIAL, times={"timeChaf2": "00:00", "timeChae2": "00:00"})
    mock_api.getTimeChargeBySn.return_value = mock_api.setTimeChargeBySn.await_args.kwargs
    await system.async_apply_schedule_draft(SERIAL)
    assert mock_api.setTimeChargeBySn.await_args.kwargs["chargeTimeList"] == [
        _period("01:00", "02:00", power=1500)
    ]


@pytest.mark.parametrize("periodic", [True, False], ids=["periodic", "legacy"])
@pytest.mark.parametrize("same_side", [True, False], ids=["charge_limit", "discharge_limit"])
async def test_immediate_action_preserves_external_conflict(system, mock_api, periodic, same_side):
    """An unrelated service must not let Apply overwrite the app's new start time."""
    if periodic:
        mock_api.getTimeChargeBySn.return_value = _daily_schedule()
        system.set_periodic_enable_intent(SERIAL, grid_charge=1, ctr_dis=1)
    await system._async_update_data()
    system.stage_schedule_change(SERIAL, charge={"timeChaf1": "02:00"})
    if periodic:
        mock_api.getTimeChargeBySn.return_value["chargeTimeList"][0]["beginTime"] = "03:00"
    else:
        mock_api.getChargeConfigInfo.return_value = _legacy_charge(begin1="03:00")

    if same_side:
        await system.async_write_charge_config(SERIAL, bat_high_cap=80)
    else:
        await system.async_write_discharge_config(SERIAL, bat_use_cap=25)
    if periodic:
        sent = mock_api.setTimeChargeBySn.await_args.kwargs
        assert sent["chargeTimeList"][0]["beginTime"] == "03:00"
        mock_api.getTimeChargeBySn.return_value = sent
    elif same_side:
        mock_api.updateChargeConfigInfo.assert_awaited_once()
        mock_api.getChargeConfigInfo.return_value = _legacy_charge(begin1="03:00", limit=80)
    else:
        mock_api.updateDisChargeConfigInfo.assert_awaited_once()
        mock_api.getDisChargeConfigInfo.return_value = _legacy_discharge(limit=25)

    mock_api.reset_mock()
    with pytest.raises(ScheduleConflictError, match="changed after this draft"):
        await system.async_apply_schedule_draft(SERIAL)
    _assert_no_schedule_posts(mock_api)
    assert system.has_schedule_draft(SERIAL)
    system.discard_schedule_draft(SERIAL)
    assert system.data[SERIAL]["charge_timeChaf1"] == "03:00"


async def test_queued_apply_cannot_reuse_a_draft_after_unbinding(system, mock_api):
    """An unbind while waiting for the previous transaction invalidates the request."""
    await system._async_update_data()
    system.stage_schedule_change(SERIAL, charge={"timeChaf1": "02:00"})
    async with system._schedule_locks[SERIAL]:
        apply = asyncio.create_task(system.async_apply_schedule_draft(SERIAL))
        await asyncio.sleep(0)
        assert system.is_schedule_apply_in_progress(SERIAL)
        system._prune_unbound_systems(set())
    with pytest.raises(ScheduleConflictError, match="no longer available"):
        await apply
    assert not system.is_schedule_apply_in_progress(SERIAL)
    _assert_no_schedule_posts(mock_api)


@pytest.mark.parametrize("periodic", [True, False], ids=["periodic", "legacy"])
@pytest.mark.parametrize("edit_again", [False, True], ids=["same_side", "other_side_with_later_edit"])
async def test_apply_queued_behind_immediate_write_uses_its_result(system, mock_api, periodic, edit_again):
    """Publish the first result, apply only what was submitted, and keep later edits."""
    if periodic:
        mock_api.getTimeChargeBySn.return_value = _daily_schedule()
        system.set_periodic_enable_intent(SERIAL, grid_charge=1, ctr_dis=1)
    await system._async_update_data()
    if edit_again:
        system.stage_schedule_change(SERIAL, charge={"timeChaf1": "02:00"})
    else:
        system.stage_schedule_change(SERIAL, discharge={"timeDise1": "22:00"})
    started, release = asyncio.Event(), asyncio.Event()
    published = []
    system.entry.pref_disable_polling = True
    system.async_add_listener(lambda: published.append(system.data[SERIAL]["discharge_timeDisf1"]))

    async def finish_first_write(**payload):
        first_post.side_effect = None
        started.set()
        await release.wait()
        if periodic:
            mock_api.getTimeChargeBySn.return_value = payload
        else:
            mock_api.getDisChargeConfigInfo.return_value = _legacy_discharge(begin1="18:00")

    first_post = mock_api.setTimeChargeBySn if periodic else mock_api.updateDisChargeConfigInfo
    first_post.side_effect = finish_first_write
    immediate = asyncio.create_task(system.async_write_discharge_config(SERIAL, times={"timeDisf1": "18:00"}))
    await asyncio.wait_for(started.wait(), timeout=5)
    apply = asyncio.create_task(system.async_apply_schedule_draft(SERIAL))
    await asyncio.sleep(0)
    if edit_again:
        system.stage_schedule_change(SERIAL, charge={"timeChae1": "04:45"})
    published.clear()
    release.set()
    await asyncio.gather(immediate, apply)
    assert published[0] == "18:00"
    assert system.data[SERIAL]["discharge_timeDisf1"] == "18:00"
    if not edit_again:
        assert first_post.await_count == 2
        assert not system.has_schedule_draft(SERIAL)
        assert system.data[SERIAL]["discharge_timeDise1"] == "22:00"
        return
    assert system.is_schedule_field_staged(SERIAL, "charge_timeChae1")
    assert not system.is_schedule_field_staged(SERIAL, "charge_timeChaf1")
    if periodic:
        assert first_post.await_count == 2
        sent = first_post.await_args.kwargs
        assert sent["dischargeTimeList"][0]["beginTime"] == "18:00"
        assert sent["chargeTimeList"][0]["beginTime"] == "02:00"
        assert sent["chargeTimeList"][0]["endTime"] == "05:00"
    else:
        mock_api.updateChargeConfigInfo.assert_awaited_once()
        assert system._legacy_schedules[SERIAL]["charge"] == _legacy_charge(begin1="02:00")


def _http_error(status):
    return aiohttp.ClientResponseError(SimpleNamespace(real_url="https://example.org"), (), status=status)


def _confirmed_off(system, mock_api):
    schedule = _daily_schedule(grid_charge=0, discharge_enabled=0)
    mock_api.getTimeChargeBySn.return_value = schedule
    _seed(system, periodic=schedule)
    system._record_connectivity(SERIAL, True)


@pytest.mark.parametrize(("side", "key", "flag", "start_key"), [
    ("charge", "gridCharge", "gridChargeCycle", "charge_timeChaf1"),
    ("discharge", "ctrDis", "ctrDisCycle", "discharge_timeDisf1"),
])
async def test_quick_action_publishes_draft_switch_and_committed_time_together(
    system, mock_api, freezer, side, key, flag, start_key,
):
    """The staged switch must agree with the next Apply, even before another poll."""
    freezer.move_to("2026-12-31T09:01:00Z")
    system.entry.pref_disable_polling = False
    mock_api.getTimeChargeBySn.return_value = _daily_schedule()
    system.set_periodic_enable_intent(SERIAL, grid_charge=1, ctr_dis=1)
    await system.async_refresh()
    desc = next(d for d in CHARGE_DISCHARGE_SWITCHES if d.coordinator_key == key)
    switch = AlphaSwitch(system, SERIAL, system.entry, desc)
    observations = []
    system.async_add_listener(lambda: observations.append((
        switch.is_on, switch.extra_state_attributes[ATTR_LAST_CONFIRMED_STATE], system.data[SERIAL][start_key],
    )))
    system.hass.loop.call_at.reset_mock()
    system.stage_schedule_change(SERIAL, **{side: {key: 0}})
    assert switch.is_on is False
    observations.clear()
    action = system.update_charge if side == "charge" else system.update_discharge
    await action(SERIAL, 30)

    quick = mock_api.setTimeChargeBySn.await_args.kwargs
    assert quick[flag] == 1
    assert observations == [(False, "on", quick[f"{side}TimeList"][0]["beginTime"])]
    assert system.has_schedule_draft(SERIAL)
    mock_api.getTimeChargeBySn.return_value = quick
    await system.async_apply_schedule_draft(SERIAL)
    assert mock_api.setTimeChargeBySn.await_count == 2
    assert mock_api.setTimeChargeBySn.await_args.kwargs[flag] == 0
    assert not system.has_schedule_draft(SERIAL)
    assert switch.is_on is False
    assert switch.extra_state_attributes[ATTR_LAST_CONFIRMED_STATE] == "off"
    system.hass.loop.call_at.assert_not_called()


async def test_legacy_reset_preserves_both_staged_switches(system, mock_api):
    await system.async_refresh()
    system.stage_schedule_change(SERIAL, charge={"gridCharge": 0}, discharge={"ctrDis": 0})
    switches = [AlphaSwitch(system, SERIAL, system.entry, d) for d in CHARGE_DISCHARGE_SWITCHES]
    await system.reset_config(SERIAL)
    assert mock_api.updateChargeConfigInfo.await_args.kwargs["gridCharge"] == 1
    assert mock_api.updateDisChargeConfigInfo.await_args.kwargs["ctrDis"] == 1
    for switch in switches:
        assert switch.is_on is False
        assert switch.extra_state_attributes[ATTR_LAST_CONFIRMED_STATE] == "on"
    assert system.data[SERIAL]["charge_timeChaf1"] == system.data[SERIAL]["discharge_timeDisf1"] == "00:00"
    system.discard_schedule_draft(SERIAL)
    assert all(switch.is_on for switch in switches)


async def test_discard_during_outage_preserves_failure_and_scheduled_retry(system, mock_api):
    """Core's manual data setter would flag recovery and move the retry timer."""
    system.entry.pref_disable_polling = False
    await system.async_refresh()
    indicators = {s.translation_key: s for s in inverter_binary_sensors(system, system.entry, SERIAL, None)}
    cloud = indicators["inverter_cloud_connectivity"]
    stale = indicators["telemetry_stale"]
    system.stage_schedule_change(SERIAL, charge={"gridCharge": 0})
    listener = MagicMock()
    system.async_add_listener(listener)
    mock_api.getESSList.side_effect = OSError("offline")
    await system.async_refresh()
    assert not system.last_update_success and not cloud.is_on and stale.is_on
    listener.reset_mock()
    system.hass.loop.call_at.reset_mock()
    system.hass.loop.call_at.return_value.cancel.reset_mock()
    system.discard_schedule_draft(SERIAL)
    listener.assert_called_once_with()
    assert not system.has_schedule_draft(SERIAL)
    assert not system.last_update_success and not cloud.is_on and stale.is_on
    assert cloud.extra_state_attributes["solar_to_battery_status"] == "cloud_unavailable"
    system.hass.loop.call_at.assert_not_called()
    system.hass.loop.call_at.return_value.cancel.assert_not_called()
    _assert_no_schedule_posts(mock_api)
    mock_api.getESSList.side_effect = None
    await system.async_refresh()
    assert system.last_update_success and cloud.is_on and not stale.is_on


@pytest.mark.parametrize("reason", ["cooldown", "cancel", "rejected", "forbidden", "rate_limit", "retry_wait"])
async def test_unaccepted_enable_preserves_off_pair(system, mock_api, reason, monkeypatch):
    _confirmed_off(system, mock_api)
    post = mock_api.setTimeChargeBySn
    if reason in ("cooldown", "cancel"):
        failure = asyncio.CancelledError() if reason == "cancel" else aiohttp.ClientError("cooldown")
        monkeypatch.setattr(system, "_wait_for_request", AsyncMock(side_effect=[0.0, failure]))
    elif reason == "retry_wait":
        post.side_effect = _api_error(6053)
        system._fast_api_lane = True
        monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    else:
        post.side_effect = {
            "rejected": _api_error(6017), "forbidden": _http_error(403), "rate_limit": _http_error(429),
        }[reason]

    error = asyncio.CancelledError if reason in ("cancel", "retry_wait") else ScheduleWriteError
    with pytest.raises(error) as caught:
        await system.async_write_charge_config(SERIAL, grid_charge=1)
    assert not isinstance(caught.value, ScheduleWriteUnknownError)
    assert post.await_count == int(reason not in ("cancel", "cooldown"))
    assert system.recorded_schedule_flags_enabled(SERIAL) is False
    assert system.schedule_diagnostics(SERIAL)["enable_last_sent"] == {"gridChargeCycle": 0, "ctrDisCycle": 0}
    assert not system.reserve_veto_active(SERIAL)


@pytest.mark.parametrize("retry", [False, True])
async def test_cancelled_enable_keeps_only_the_unchanged_switch(system, mock_api, retry):
    _confirmed_off(system, mock_api)
    system._fast_api_lane = True
    post = mock_api.setTimeChargeBySn
    post.side_effect = ([_api_error(6053)] if retry else []) + [asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        await system.async_write_charge_config(SERIAL, grid_charge=1)
    assert post.await_count == 1 + retry
    assert system.recorded_schedule_flag(SERIAL, "gridCharge") is None
    assert system.recorded_schedule_flag(SERIAL, "ctrDis") == 0
    assert system.schedule_diagnostics(SERIAL)["enable_last_sent"] is None
    for desc in CHARGE_DISCHARGE_SWITCHES:
        saved = AlphaSwitch(system, SERIAL, system.entry, desc).extra_restore_state_data
        assert saved.as_dict()[ATTR_RESERVE_VETO]

    post.reset_mock(side_effect=True)
    await system.async_write_charge_config(SERIAL, grid_charge=0)
    post.assert_awaited_once()
    assert post.await_args.kwargs["ctrDisCycle"] == 0
    assert not system.reserve_veto_active(SERIAL)


async def test_uncertain_disable_of_both_timers_still_blocks_reserve(system, mock_api):
    mock_api.getTimeChargeBySn.return_value = _daily_schedule()
    _seed(system, periodic=_daily_schedule())
    system._record_connectivity(SERIAL, True)
    system.stage_schedule_change(SERIAL, charge={"gridCharge": 0}, discharge={"ctrDis": 0})
    mock_api.setTimeChargeBySn.side_effect = _http_error(502)
    with pytest.raises(ScheduleWriteUnknownError):
        await system.async_apply_schedule_draft(SERIAL)
    system.discard_schedule_draft(SERIAL)
    assert system.schedule_diagnostics(SERIAL)["enable_intent"] is None
    assert system.reserve_veto_active(SERIAL)


@pytest.mark.parametrize("attributes", [{}, {ATTR_LAST_CONFIRMED_STATE: "on"}])
async def test_untagged_on_is_only_a_reserve_veto(system, mock_api, attributes):
    mock_api.getTimeChargeBySn.return_value = _daily_schedule()
    system.entry.pref_disable_polling = True
    await system._async_update_data()
    switch = AlphaSwitch(system, SERIAL, system.entry, CHARGE_DISCHARGE_SWITCHES[0])
    switch.async_write_ha_state = MagicMock()
    switch.async_get_last_extra_data = AsyncMock(return_value=None)
    switch.async_get_last_state = AsyncMock(return_value=SimpleNamespace(state="on", attributes=attributes))
    await switch.async_added_to_hass()
    assert system.reserve_veto_active(SERIAL)
    assert system.recorded_schedule_flag(SERIAL, switch._coordinator_key) is None
    assert switch.extra_restore_state_data.as_dict() == {ATTR_RESERVE_VETO: True}


async def test_current_legacy_on_has_unambiguous_restore_data(system):
    system.entry.pref_disable_polling = True
    await system._async_update_data()
    switch = AlphaSwitch(system, SERIAL, system.entry, CHARGE_DISCHARGE_SWITCHES[0])
    saved = switch.extra_restore_state_data
    assert saved.as_dict()[ATTR_CONFIRMED_SCHEDULE_STORE] == "legacy"
    switch.async_write_ha_state = MagicMock()
    switch.async_get_last_extra_data = AsyncMock(return_value=saved)
    await switch.async_added_to_hass()
    assert not system.reserve_veto_active(SERIAL)


async def test_pending_off_restore_keeps_other_switch_veto_during_startup(system, mock_api, make_coordinator):
    """A second reload before the first poll must retain the uncertainty."""
    _confirmed_off(system, mock_api)
    mock_api.setTimeChargeBySn.side_effect = TimeoutError()
    with pytest.raises(ScheduleWriteUnknownError):
        await system.async_write_charge_config(SERIAL, grid_charge=1)
    desc = next(item for item in CHARGE_DISCHARGE_SWITCHES if item.coordinator_key == "ctrDis")
    saved = AlphaSwitch(system, SERIAL, system.entry, desc).extra_restore_state_data
    reloaded = make_coordinator()
    switch = AlphaSwitch(reloaded, SERIAL, system.entry, desc)
    switch.async_get_last_extra_data = AsyncMock(return_value=saved)
    await switch.async_added_to_hass()
    assert reloaded.reserve_veto_active(SERIAL)
    assert switch.extra_restore_state_data.as_dict() == saved.as_dict()


async def test_deferred_off_restore_cannot_reconfirm_a_lost_enable(system, mock_api):
    """The service's successful GET can be the first conclusive schedule read."""
    system.entry.pref_disable_polling = True
    system.data = {SERIAL: {"Model": "SMILE5-INV"}}
    system._record_connectivity(SERIAL, True)
    system.assume_schedule_flags_enabled = True
    switches = []
    for desc in CHARGE_DISCHARGE_SWITCHES:
        switch = AlphaSwitch(system, SERIAL, system.entry, desc)
        switch.async_write_ha_state = MagicMock()
        switch.async_get_last_state = AsyncMock(return_value=SimpleNamespace(attributes={
            ATTR_LAST_CONFIRMED_STATE: "off", ATTR_CONFIRMED_SCHEDULE_STORE: "periodic",
        }))
        await switch.async_added_to_hass()
        switches.append(switch)
    mock_api.getTimeChargeBySn.return_value = _daily_schedule()
    mock_api.setTimeChargeBySn.side_effect = TimeoutError()

    with pytest.raises(ScheduleWriteUnknownError):
        await system.async_write_charge_config(SERIAL, grid_charge=1)

    assert system.recorded_schedule_flags_enabled(SERIAL) is None
    for switch in switches:
        assert switch.extra_restore_state_data.as_dict() == {ATTR_RESERVE_VETO: True}


@pytest.mark.parametrize("lost", [True, False])
async def test_reserve_block_survives_disabled_switches(system, mock_api, make_coordinator, lost):
    """A service write must remain safe even if neither switch is restored."""
    _confirmed_off(system, mock_api)
    entry = system.entry
    entry.pref_disable_polling = True
    system.hass.config_entries.async_update_entry.side_effect = lambda entry, data: setattr(entry, "data", data)
    if lost:
        mock_api.setTimeChargeBySn.side_effect = TimeoutError()
        with pytest.raises(ScheduleWriteUnknownError):
            await system.async_write_charge_config(SERIAL, grid_charge=1)
        mock_api.setTimeChargeBySn.side_effect = None
    else:
        await system.async_write_charge_config(SERIAL, grid_charge=1)
    reloaded = entry.runtime_data = make_coordinator(entry=entry)
    assert reloaded.reserve_veto_active(SERIAL)
    assert reloaded.recorded_schedule_flags_enabled(SERIAL) is None
    diagnostics = await async_get_config_entry_diagnostics(system.hass, entry)
    assert diagnostics["entry"]["data"][PERIODIC_WRITE_GUARDS] == "**REDACTED**"

    await reloaded._async_update_data()
    reloaded.stage_schedule_change(SERIAL, charge={"gridCharge": 0}, discharge={"ctrDis": 0})
    await reloaded.async_apply_schedule_draft(SERIAL)
    assert mock_api.setTimeChargeBySn.await_count == 2
    again = entry.runtime_data = make_coordinator(entry=entry)
    await again._async_update_data()
    # Older entity state cannot override the newer explicit disable.
    switch = AlphaSwitch(again, SERIAL, entry, CHARGE_DISCHARGE_SWITCHES[0])
    switch.async_get_last_state = AsyncMock(return_value=SimpleNamespace(attributes={
        ATTR_LAST_CONFIRMED_STATE: "on", ATTR_CONFIRMED_SCHEDULE_STORE: "periodic",
    }))
    await switch.async_added_to_hass()
    assert not again.reserve_veto_active(SERIAL)
    assert again.recorded_schedule_flag(SERIAL, switch._coordinator_key) is None


@pytest.mark.parametrize("from_periodic", [False, True])
async def test_returning_to_original_source_requires_discard(system, mock_api, from_periodic):
    periodic = _daily_schedule()
    original, other = (periodic, EMPTY_PERIODIC) if from_periodic else (EMPTY_PERIODIC, periodic)
    mock_api.getTimeChargeBySn.return_value = original
    await system._async_update_data()
    system.stage_schedule_change(SERIAL, charge={"timeChaf1": "02:00"})
    apply = AlphaESSBatteryButton(system, system.entry, SERIAL, _button_description(AlphaESSNames.ButtonApplySchedule))
    discard = AlphaESSBatteryButton(system, system.entry, SERIAL, _button_description(AlphaESSNames.ButtonDiscardSchedule))
    power = AlphaNumber(system, SERIAL, system.entry, _number_description(AlphaESSNames.ChargePower1))
    assert apply.available and discard.available
    for source in (other, original):
        mock_api.getTimeChargeBySn.return_value = source
        await system._async_update_data()
        assert system.schedule_diagnostics(SERIAL)["draft"]["source_changed"]
        assert not system.is_schedule_field_staged(SERIAL, "charge_timeChaf1")
        assert system.data[SERIAL]["charge_timeChaf1"] != "02:00"
        assert not system.can_stage_schedule(SERIAL)
        assert not power.available and not apply.available and discard.available
        with pytest.raises(ScheduleConflictError, match="Discard"):
            await system.async_apply_schedule_draft(SERIAL)
        with pytest.raises(ScheduleConflictError, match="Discard"):
            system.stage_schedule_change(SERIAL, charge={"timeChaf1": "03:00"})
    _assert_no_schedule_posts(mock_api)
    system.discard_schedule_draft(SERIAL)
    assert power.available is from_periodic
    system.stage_schedule_change(SERIAL, charge={"timeChaf1": "03:00"})
    assert system.data[SERIAL]["charge_timeChaf1"] == "03:00"
