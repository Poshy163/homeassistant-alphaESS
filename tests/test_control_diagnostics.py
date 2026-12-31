"""Battery-control explanations stay visible without authorising any writes."""

import pytest

from custom_components.alphaess.const import (
    CONF_CONTROL_PROFILE,
    PROFILE_AUTOMATIC,
    PROFILE_PRICE_BASED,
    PROFILE_SELF_CONSUMPTION_PLUS,
    PROFILE_SELF_CONSUMPTION_RESERVE,
)

from .test_legacy_schedule_on_null import EMPTY_PERIODIC, _assert_no_schedule_posts
from .test_legacy_schedule_on_null import system as system
from .test_periodic_schedule import SERIAL, _api_error, _daily_schedule, _legacy_charge, _legacy_discharge


@pytest.mark.parametrize("profile", [PROFILE_PRICE_BASED, PROFILE_SELF_CONSUMPTION_PLUS])
async def test_read_only_profiles_are_explicit_even_on_a_readable_schedule(system, mock_api, profile):
    system.entry.subentries[SERIAL].data[CONF_CONTROL_PROFILE] = profile
    mock_api.getTimeChargeBySn.return_value = _daily_schedule()
    await system.async_refresh()
    mock_api.reset_mock()

    fields = system.control_diagnostics(SERIAL)
    assert fields == {
        "control_profile": profile,
        "schedule_status": "read_only_profile",
        "backup_reserve_status": "read_only_profile",
    }
    assert not system.can_stage_schedule(SERIAL)
    assert not system.reserve_enabled(SERIAL)
    snapshot = system.diagnostics_schedule_snapshot()[SERIAL]
    assert fields.items() <= snapshot.items()
    assert not mock_api.mock_calls


async def test_control_diagnostics_distinguish_startup_outages_and_removed_profiles(system, mock_api):
    system.startup_pending = True
    assert system.control_diagnostics(SERIAL)["schedule_status"] == "starting"
    system.startup_pending = False
    await system.async_refresh()
    system.last_update_success = False
    assert system.control_diagnostics(SERIAL)["schedule_status"] == "cloud_unavailable"
    await system.async_refresh()
    assert system.diagnostics_schedule_snapshot()[SERIAL]["schedule_status"] == "legacy_ready"
    system._record_connectivity(SERIAL, False)
    assert system.control_diagnostics(SERIAL)["backup_reserve_status"] == "cloud_unavailable"
    del system.entry.subentries[SERIAL]
    assert system.control_diagnostics(SERIAL)["schedule_status"] == "not_configured"
    _assert_no_schedule_posts(mock_api)


async def test_empty_periodic_data_and_incomplete_legacy_reads_are_distinct(system, mock_api):
    system.entry.subentries[SERIAL].data[CONF_CONTROL_PROFILE] = PROFILE_AUTOMATIC
    mock_api.getTimeChargeBySn.return_value = None
    await system.async_refresh()
    assert system.control_diagnostics(SERIAL)["schedule_status"] == "schedule_not_verified"
    mock_api.getTimeChargeBySn.return_value = EMPTY_PERIODIC
    await system.async_refresh()
    assert system.control_diagnostics(SERIAL)["schedule_status"] == "no_schedule_data"

    # A 6017 GET can use legacy schedules, but only after both have arrived.
    mock_api.getTimeChargeBySn.side_effect = _api_error(6017)
    mock_api.getDisChargeConfigInfo.return_value = None
    await system.async_refresh()
    assert system.control_diagnostics(SERIAL)["schedule_status"] == "legacy_settings_incomplete"
    mock_api.getDisChargeConfigInfo.return_value = _legacy_discharge()
    await system.async_refresh()
    assert system.control_diagnostics(SERIAL)["schedule_status"] == "legacy_ready"
    assert system.can_stage_schedule(SERIAL)
    _assert_no_schedule_posts(mock_api)


async def test_draft_conflict_persists_until_discard_then_reports_write_denial(system, mock_api):
    await system.async_refresh()
    system.stage_schedule_change(SERIAL, charge={"timeChaf1": "02:00"})
    mock_api.getTimeChargeBySn.return_value = _daily_schedule()
    await system.async_refresh()
    assert system.control_diagnostics(SERIAL)["schedule_status"] == "draft_source_changed"
    assert not system.can_stage_schedule(SERIAL)
    system.discard_schedule_draft(SERIAL)
    assert system.control_diagnostics(SERIAL)["schedule_status"] == "ready"
    system._periodic_write_denied.add(SERIAL)
    assert system.control_diagnostics(SERIAL)["schedule_status"] == "write_permission_denied"
    assert system.control_diagnostics(SERIAL)["backup_reserve_status"] == "timed_schedule_profile"
    _assert_no_schedule_posts(mock_api)


async def test_reserve_requires_disabled_timers_and_verified_readback(system, mock_api):
    system.entry.subentries[SERIAL].data[CONF_CONTROL_PROFILE] = PROFILE_SELF_CONSUMPTION_RESERVE
    mock_api.getChargeConfigInfo.return_value = _legacy_charge(enabled=0)
    mock_api.getDisChargeConfigInfo.return_value = None
    await system.async_refresh()
    assert system.control_diagnostics(SERIAL)["backup_reserve_status"] == "reserve_not_verified"
    mock_api.getDisChargeConfigInfo.return_value = _legacy_discharge(enabled=1)
    await system.async_refresh()
    assert system.control_diagnostics(SERIAL)["backup_reserve_status"] == "timers_enabled_or_unconfirmed"
    mock_api.getDisChargeConfigInfo.return_value = _legacy_discharge(enabled=0)
    mock_api.getTimeChargeBySn.return_value = _daily_schedule()
    await system.async_refresh()
    assert system.control_diagnostics(SERIAL)["backup_reserve_status"] == "timers_enabled_or_unconfirmed"
    mock_api.getTimeChargeBySn.return_value = EMPTY_PERIODIC
    await system.async_refresh()
    assert system.control_diagnostics(SERIAL) == {
        "control_profile": PROFILE_SELF_CONSUMPTION_RESERVE,
        "schedule_status": "reserve_only_profile",
        "backup_reserve_status": "ready",
    }
    system.remember_reserve_veto(SERIAL)
    assert system.control_diagnostics(SERIAL)["backup_reserve_status"] == "timers_enabled_or_unconfirmed"
    _assert_no_schedule_posts(mock_api)


@pytest.mark.parametrize("field", ["chargePower", "chargeLimit"])
async def test_invalid_reserve_data_cannot_break_a_telemetry_update(system, mock_api, field):
    system.entry.subentries[SERIAL].data[CONF_CONTROL_PROFILE] = PROFILE_SELF_CONSUMPTION_RESERVE
    schedule = _daily_schedule(grid_charge=0, discharge_enabled=0)
    schedule["chargeTimeList"][0][field] = 10**400
    mock_api.getTimeChargeBySn.return_value = schedule
    mock_api.getChargeConfigInfo.return_value = _legacy_charge(enabled=0)
    mock_api.getDisChargeConfigInfo.return_value = _legacy_discharge(enabled=0)
    await system.async_refresh()
    assert system.last_update_success
    assert system.backup_reserve_value(SERIAL) is None
    assert system.diagnostics_schedule_snapshot()[SERIAL]["backup_reserve_status"] == "reserve_not_verified"
    _assert_no_schedule_posts(mock_api)
