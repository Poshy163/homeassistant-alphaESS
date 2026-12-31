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
from custom_components.alphaess.switch import (
    ATTR_CONFIRMED_SCHEDULE_STORE,
    ATTR_LAST_CONFIRMED_STATE,
    ATTR_RESERVE_VETO,
    AlphaSwitch,
)
from custom_components.alphaess.telemetry import inverter_binary_sensors

from .test_button_number import _button_description, _number_description
from .test_legacy_schedule_on_null import EMPTY_PERIODIC, _assert_no_schedule_posts
from .test_legacy_schedule_on_null import system as system
from .test_periodic_schedule import SERIAL, _api_error, _daily_schedule, _legacy_charge, _legacy_discharge, _seed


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
