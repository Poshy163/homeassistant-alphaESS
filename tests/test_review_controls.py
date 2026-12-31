"""Regression cases for AlphaESS PR 296. All cloud operations use the repo's mock API."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.alphaess.const import CONF_CONTROL_PROFILE, PROFILE_SELF_CONSUMPTION_RESERVE
from custom_components.alphaess.coordinator import ScheduleWriteError, ScheduleWriteUnknownError
from custom_components.alphaess.sensorlist import CHARGE_DISCHARGE_SWITCHES
from custom_components.alphaess.switch import AlphaSwitch

from .test_legacy_schedule_on_null import EMPTY_PERIODIC, _assert_no_schedule_posts
from .test_legacy_schedule_on_null import system as system
from .test_periodic_schedule import SERIAL, _daily_schedule, _legacy_charge, _legacy_discharge


async def _lose_enable_reply(system, mock_api):
    """Accept an explicit OFF/OFF, then lose the reply to an enable-only POST."""
    mock_api.getTimeChargeBySn.return_value = _daily_schedule(grid_charge=0, discharge_enabled=0)
    await system._async_update_data()
    system.stage_schedule_change(SERIAL, charge={"gridCharge": 0}, discharge={"ctrDis": 0})
    await system.async_apply_schedule_draft(SERIAL)
    assert mock_api.setTimeChargeBySn.await_count == 1
    mock_api.setTimeChargeBySn.side_effect = TimeoutError("reply lost")
    with pytest.raises(ScheduleWriteUnknownError):
        await system.async_write_charge_config(SERIAL, grid_charge=1)
    assert mock_api.setTimeChargeBySn.await_args.kwargs["gridChargeCycle"] == 1
    mock_api.setTimeChargeBySn.side_effect = None
    mock_api.setTimeChargeBySn.reset_mock()


async def test_explicit_off_after_lost_enable_reply_reaches_inverter(system, mock_api):
    """A GET reporting 0/0 cannot confirm the previous write-only flag values."""
    await _lose_enable_reply(system, mock_api)
    system.stage_schedule_change(SERIAL, charge={"gridCharge": 0}, discharge={"ctrDis": 0})
    await system.async_apply_schedule_draft(SERIAL)
    mock_api.setTimeChargeBySn.assert_awaited_once()
    sent = mock_api.setTimeChargeBySn.await_args.kwargs
    assert sent["gridChargeCycle"] == sent["ctrDisCycle"] == 0
    assert not system.reserve_veto_active(SERIAL)


async def test_lost_enable_reply_blocks_reserve_across_profile_reload(system, mock_api, make_coordinator):
    """A timer that may have been enabled must block reserve writes after reload."""
    await _lose_enable_reply(system, mock_api)
    entry = system.entry
    saved = [
        AlphaSwitch(system, SERIAL, entry, desc).extra_restore_state_data
        for desc in CHARGE_DISCHARGE_SWITCHES
    ]
    entry.subentries[SERIAL].data[CONF_CONTROL_PROFILE] = PROFILE_SELF_CONSUMPTION_RESERVE
    entry.pref_disable_polling = True
    reloaded = entry.runtime_data = make_coordinator(entry=entry)
    reloaded.data = {SERIAL: {"Model": "SMILE5-INV"}}
    reloaded._record_connectivity(SERIAL, True)
    for desc, extra in zip(CHARGE_DISCHARGE_SWITCHES, saved, strict=True):
        switch = AlphaSwitch(reloaded, SERIAL, entry, desc)
        switch.async_write_ha_state = MagicMock()
        switch.async_get_last_extra_data = AsyncMock(return_value=extra)
        switch.async_get_last_state = AsyncMock(return_value=None)
        await switch.async_added_to_hass()

    mock_api.getTimeChargeBySn.return_value = EMPTY_PERIODIC
    mock_api.getChargeConfigInfo.return_value = _legacy_charge(enabled=0)
    mock_api.getDisChargeConfigInfo.side_effect = [
        _legacy_discharge(enabled=0, limit=10),
        _legacy_discharge(enabled=0, limit=30),
    ]
    with pytest.raises(HomeAssistantError):
        await reloaded.async_set_backup_reserve(SERIAL, 30)
    mock_api.updateDisChargeConfigInfo.assert_not_awaited()


@pytest.mark.parametrize("from_periodic", [False, True])
async def test_changed_store_rejects_edits_into_hidden_draft(system, mock_api, from_periodic):
    """A new edit must never silently attach to a draft from a different store."""
    periodic = _daily_schedule()
    periodic["chargeTimeList"][0]["beginTime"] = "04:15"
    original, replacement = (periodic, EMPTY_PERIODIC) if from_periodic else (EMPTY_PERIODIC, periodic)
    mock_api.getTimeChargeBySn.return_value = original
    await system._async_update_data()
    system.stage_schedule_change(SERIAL, charge={"timeChaf1": "02:00"})

    mock_api.getTimeChargeBySn.return_value = replacement
    await system._async_update_data()
    assert system.data[SERIAL]["charge_timeChaf1"] == ("01:00" if from_periodic else "04:15")
    assert system.has_schedule_draft(SERIAL)
    with pytest.raises(ScheduleWriteError):
        system.stage_schedule_change(SERIAL, charge={"timeChae1": "06:45"})

    mock_api.getTimeChargeBySn.return_value = original
    await system._async_update_data()
    assert system.data[SERIAL]["charge_timeChae1"] != "06:45"
    _assert_no_schedule_posts(mock_api)
    system.discard_schedule_draft(SERIAL)
    assert not system.has_schedule_draft(SERIAL)
