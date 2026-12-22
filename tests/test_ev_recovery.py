"""Preserve charger targets and household readings across discovery and reloads."""

import json

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.alphaess import button, number, sensor
from custom_components.alphaess.const import DOMAIN
from custom_components.alphaess.coordinator import ScheduleConflictError
from custom_components.alphaess.device import build_inverter_device_info
from custom_components.alphaess.discovery import async_watch_topology, restore_charger_order
from custom_components.alphaess.enums import AlphaESSNames as N
from custom_components.alphaess.snapshot import build_raw_snapshot

from .conftest import FakeAddEntities
from .test_charger_topology import SERIAL, _entry, _inverter, _register
from .test_charger_topology import native_registry as native_registry


@pytest.fixture
def account(native_registry):
    hass, entries = native_registry
    entry = _entry("account", [_inverter()])
    entries[entry.entry_id] = entry
    parent = _register(hass, entry, "inverter", build_inverter_device_info(SERIAL, {"Model": "SMILE5-INV"}))
    return hass, entry, parent


def _legacy_entity(account, platform, name, charger):
    hass, entry, parent = account
    child = dr.async_get(hass).async_get_or_create_child(
        config_entry_id=entry.entry_id, config_subentry_id="inverter",
        identifiers={(DOMAIN, charger)}, parent_device_id=parent.id,
    ) if charger else None
    return er.async_get(hass).async_get_or_create(
        platform, DOMAIN, f"{entry.entry_id}_{SERIAL} - {name.value}", config_entry=entry,
        config_subentry_id="inverter", device_id=child.id if child else None,
    )


async def _load(account, make_coordinator):
    hass, entry, _ = account
    co = entry.runtime_data = make_coordinator(entry=entry)
    co.data = {SERIAL: {"Model": "SMILE5-INV"}}
    restore_charger_order(hass, entry, co)
    async_watch_topology(hass, entry)
    added = FakeAddEntities()
    for platform in (button, number, sensor):
        await platform.async_setup_entry(hass, entry, added)
    return co, added.entities


async def _poll(co, mock_api, *chargers):
    mock_api.getESSList.return_value = [{"sysSn": SERIAL, "minv": "SMILE5-INV"}]
    mock_api.getLastPowerData.return_value = {"pev": 2500}
    mock_api.getEvChargerConfigList.return_value = [{"evchargerSn": sn} for sn in chargers]
    mock_api.getEvChargerCurrentsBySn.return_value = {"currentsetting": 18}
    await co.async_refresh()
    assert co.last_update_success and co.inverter_cloud_available(SERIAL)


@pytest.mark.parametrize("evidence", ["button_only", "conflict", "unlinked"])
async def test_reordered_chargers_never_retarget_an_existing_button(account, make_coordinator, mock_api, evidence):
    old = _legacy_entity(account, "button", N.startcharging, None if evidence == "unlinked" else "EV_A")
    if evidence == "conflict":
        _legacy_entity(account, "sensor", N.evchargersn, "EV_B")
    co, entities = await _load(account, make_coordinator)
    await _poll(co, mock_api, "EV_B", "EV_A")
    starts = [e for e in entities if getattr(e, "_key", None) == N.startcharging]
    assert len(starts) == 2
    if evidence == "button_only":
        original = next(e for e in starts if e.unique_id == old.unique_id)
        original.hass = account[0]
        await original.async_press()
        mock_api.remoteControlEvCharger.assert_awaited_once_with(sysSn=SERIAL, evchargerSn="EV_A", controlMode=1)
    else:
        assert all(e.unique_id != old.unique_id and e._extra for e in starts)
        assert co.primary_chargers[SERIAL] is None
        mock_api.remoteControlEvCharger.assert_not_called()
    await account[0].async_block_till_done()


async def test_household_entities_survive_primary_removal_and_reload(account, make_coordinator, mock_api):
    _legacy_entity(account, "button", N.startcharging, "EV_A")
    co, entities = await _load(account, make_coordinator)
    await _poll(co, mock_api, "EV_A", "EV_B")

    def household(entities, expected_count):
        current, = [e for e in entities if isinstance(e, number.AlphaEVNumber)]
        count, = [e for e in entities if getattr(e, "_key", None) == N.evchargercount]
        power, = [e for e in entities if getattr(e, "_key", None) == N.pev]
        assert current.available and current.native_value == 18
        assert count.available and count.native_value == expected_count
        assert power.available and power.native_value == 2500
        return [(e.unique_id, e.entity_id) for e in (current, count, power)]

    before = household(entities, 2)
    await _poll(co, mock_api, "EV_B")
    assert household(entities, 1) == before
    starts = {e._ev_serial: e for e in entities if getattr(e, "_key", None) == N.startcharging}
    assert not starts["EV_A"].available and starts["EV_B"].available
    co, entities = await _load(account, make_coordinator)
    await _poll(co, mock_api, "EV_B")
    assert household(entities, 1) == before
    await co.set_ev_charger_current(SERIAL, 16)
    mock_api.setEvChargerCurrentsBySn.assert_awaited_once_with(sysSn=SERIAL, currentsetting=16)
    await _poll(co, mock_api, "EV_B", "EV_A")
    assert household(entities, 2) == before
    await _poll(co, mock_api)
    assert not next(e for e in entities if isinstance(e, number.AlphaEVNumber)).available
    await account[0].async_block_till_done()


@pytest.mark.parametrize("error", [ValueError("bad JSON"), KeyError("data")])
async def test_partial_charger_reply_does_not_suppress_other_devices(account, make_coordinator, mock_api, error):
    co, entities = await _load(account, make_coordinator)
    mock_api.getEvChargerConfigList.return_value = [{"evchargerSn": "EV_A"}, {"evchargerSn": "EV_B", "evchargerModel": 7}]
    mock_api.getEvChargerStatusBySn.side_effect = [error, {"evchargerStatus": 3}]
    mock_api.getEvChargerCurrentsBySn.return_value = {"currentsetting": 18}
    unit = {"sysSn": SERIAL, "minv": "SMILE5-INV"}
    await co._fetch_ev_data(SERIAL, unit)
    co.data[SERIAL] = co._parse_inverter_data(unit)
    co.async_update_listeners()
    assert co.data[SERIAL][N.evchargerstatus] is None
    assert co.data[SERIAL][N.evcurrentsetting] == 18
    assert co.extra_chargers[SERIAL]["EV_B"][N.evchargermodel] is None
    assert co.extra_chargers[SERIAL]["EV_B"][N.evchargerstatus] == 3
    assert len([e for e in entities if getattr(e, "_key", None) == N.startcharging]) == 2
    await account[0].async_block_till_done()


async def test_failed_current_read_does_not_erase_charger_status(account, make_coordinator, mock_api):
    co, _ = await _load(account, make_coordinator)
    mock_api.getEvChargerStatusBySn.return_value = {"evchargerStatus": 3}
    mock_api.getEvChargerCurrentsBySn.side_effect = TimeoutError
    await _poll(co, mock_api, "EV_A", "EV_B")
    assert co.data[SERIAL][N.evcurrentsetting] is None
    assert co.data[SERIAL][N.evchargerstatus] == co.extra_chargers[SERIAL]["EV_B"][N.evchargerstatus] == 3
    await account[0].async_block_till_done()


async def test_command_membership_updates_before_status_requests_finish(account, make_coordinator, mock_api):
    co, _ = await _load(account, make_coordinator)
    await _poll(co, mock_api, "EV_A", "EV_B")
    observed = []

    async def status(*args):
        observed.append((co.has_ev_chargers(SERIAL), co.has_ev_charger(SERIAL, "EV_A"), co.has_ev_charger(SERIAL, "EV_B")))

    mock_api.getEvChargerStatusBySn.side_effect = status
    mock_api.getEvChargerConfigList.return_value = [{"evchargerSn": "EV_B"}]
    unit = {"sysSn": SERIAL, "minv": "SMILE5-INV"}
    await co._fetch_ev_data(SERIAL, unit)
    assert observed == [(True, False, True)]
    # A full poll can spend several more calls fetching live power before
    # publishing the new data. The old charger cannot become eligible again.
    assert co.data[SERIAL][N.evchargersn] == "EV_A"
    assert not co.has_ev_charger(SERIAL, "EV_A") and co.has_ev_charger(SERIAL, "EV_B")
    with pytest.raises(ScheduleConflictError, match="EV charger"):
        await co.control_ev(SERIAL, "EV_A", 1)
    mock_api.remoteControlEvCharger.assert_not_called()
    co.data[SERIAL] = co._parse_inverter_data(unit)
    co._finalize_data()
    assert not co.has_ev_charger(SERIAL, "EV_A") and co.has_ev_charger(SERIAL, "EV_B")
    await account[0].async_block_till_done()


async def test_last_status_request_stays_anonymous_when_config_disappears(account, make_coordinator, mock_api):
    co, _ = await _load(account, make_coordinator)
    mock_api.getEvChargerStatusBySn.return_value = {"evchargerStatus": 3}
    await _poll(co, mock_api, "EV_A", "EV_B")
    await _poll(co, mock_api)
    snapshot = build_raw_snapshot(account[1], co, version="test")
    assert "EV_B" not in json.dumps(snapshot)
    raw = snapshot["inverters"]["inverter_1"]["raw"]
    assert raw["getEvChargerStatusBySn"]["request"]["args"][1] == "ev_charger_1"
    await account[0].async_block_till_done()


async def test_logger_status_recovery_preserves_known_versions(account, make_coordinator):
    hass, _, parent = account
    co, _ = await _load(account, make_coordinator)
    data = co.data[SERIAL]
    data.update({N.localIP: "192.0.2.1", N.hardwareVersion: "revA", N.softwareVersion: "1.0"})
    co.async_update_listeners()
    data[N.deviceStatus] = 0
    co.async_update_listeners()
    assert dr.async_get(hass).async_get(parent.id).sw_version == "1.0"
    data.update({N.softwareVersion: None, N.hardwareVersion: None})
    co.async_update_listeners()
    device = dr.async_get(hass).async_get(parent.id)
    assert (device.sw_version, device.hw_version) == ("1.0", "revA")
    await hass.async_block_till_done()
