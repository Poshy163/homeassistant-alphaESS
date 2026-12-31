"""Preserve charger targets and household readings across discovery and reloads."""

import json

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.alphaess import binary_sensor, button, number, sensor
from custom_components.alphaess.const import DOMAIN
from custom_components.alphaess.coordinator import ScheduleConflictError
from custom_components.alphaess.device import build_inverter_device_info
from custom_components.alphaess.discovery import async_watch_topology, restore_charger_order
from custom_components.alphaess.enums import AlphaESSNames as N
from custom_components.alphaess.snapshot import build_raw_snapshot

from .conftest import FakeAddEntities
from .test_charger_topology import OTHER_SERIAL, SERIAL, _entry, _inverter, _register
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


@pytest.mark.parametrize("invalid", [(" Ev_A ",), ("EV_A",), ("Ev_A", "ev_a")])
async def test_malformed_or_aliased_primary_cannot_be_retargeted(account, make_coordinator, mock_api, invalid):
    co, entities = await _load(account, make_coordinator)
    await _poll(co, mock_api, "Ev_A", "EV_B")
    starts = {e._ev_serial: e for e in entities if getattr(e, "_key", None) == N.startcharging}
    mock_api.getEvChargerStatusBySn.reset_mock()
    await _poll(co, mock_api, *invalid, "EV_B")
    assert co.primary_chargers[SERIAL] == "Ev_A"
    assert not starts["Ev_A"].available and starts["EV_B"].available
    assert co.data[SERIAL][N.evchargercount] == 1
    mock_api.getEvChargerStatusBySn.assert_awaited_once_with(SERIAL, "EV_B")
    for sn in ("Ev_A", *invalid):
        with pytest.raises(ScheduleConflictError, match="EV charger"):
            await co.control_ev(SERIAL, sn, 1)
    mock_api.remoteControlEvCharger.assert_not_called()

    await _poll(co, mock_api, "EV_B", "Ev_A", "Ev_A")
    assert starts["Ev_A"].available and co.data[SERIAL][N.evchargercount] == 2
    assert len([e for e in entities if getattr(e, "_key", None) == N.startcharging]) == 2
    assert len(dr.async_get(account[0]).child_devices) == 2
    await co.control_ev(SERIAL, "Ev_A", 1)
    mock_api.remoteControlEvCharger.assert_awaited_once_with(sysSn=SERIAL, evchargerSn="Ev_A", controlMode=1)
    await account[0].async_block_till_done()


@pytest.mark.parametrize("configured", [True, False])
async def test_sibling_inverter_never_becomes_an_ev_target(native_registry, make_coordinator, mock_api, configured):
    hass, entries = native_registry
    subs = [_inverter(), _inverter(OTHER_SERIAL, "other")] if configured else [_inverter()]
    entry = _entry("account", subs)
    entries[entry.entry_id] = entry
    co, _ = await _load((hass, entry, None), make_coordinator)
    # A configured inverter can be absent from the list and a newly discovered
    # one may have no subentry or published data yet.
    inventory = [SERIAL] if configured else [SERIAL, OTHER_SERIAL]
    mock_api.getESSList.return_value = [{"sysSn": sn, "minv": "SMILE5-INV"} for sn in inventory]
    mock_api.getLastPowerData.return_value = {"pev": 2500}
    mock_api.getEvChargerConfigList.side_effect = lambda sn: (
        [{"evchargerSn": OTHER_SERIAL.lower()}, {"evchargerSn": "EV_A"}] if sn == SERIAL else []
    )
    await co.async_refresh()
    assert co.data[SERIAL][N.evchargersn] == "EV_A" and co.data[SERIAL][N.evchargercount] == 1
    mock_api.getEvChargerStatusBySn.assert_awaited_once_with(SERIAL, "EV_A")
    with pytest.raises(ScheduleConflictError, match="EV charger"):
        await co.control_ev(SERIAL, OTHER_SERIAL.lower(), 1)
    mock_api.remoteControlEvCharger.assert_not_awaited()
    await hass.async_block_till_done()


@pytest.mark.parametrize("secondary", [False, True])
async def test_ambiguous_owner_blocks_existing_controls_until_recovery(
    native_registry, make_coordinator, mock_api, secondary,
):
    """A previously registered button must not bypass a later ownership conflict."""
    hass, entries = native_registry
    entry = _entry("account", [_inverter(), _inverter(OTHER_SERIAL, "other")])
    entries[entry.entry_id] = entry
    co, entities = await _load((hass, entry, None), make_coordinator)
    readiness = FakeAddEntities()
    await binary_sensor.async_setup_entry(hass, entry, readiness)
    mock_api.getESSList.return_value = [{"sysSn": sn, "minv": "SMILE5-INV"} for sn in (SERIAL, OTHER_SERIAL)]
    mock_api.getLastPowerData.return_value = {"pev": 2500}
    configs = {SERIAL: ["EV_A", "EV_B"] if secondary else ["EV_B"], OTHER_SERIAL: []}
    mock_api.getEvChargerConfigList.side_effect = lambda sn: [{"evchargerSn": ev} for ev in configs[sn]]
    await co.async_refresh()
    starts = {e._ev_serial: e for e in entities if getattr(e, "_key", None) == N.startcharging}
    start = starts["EV_B"]
    start.hass = hass
    ready = next(
        e for e in readiness.entities
        if isinstance(e, binary_sensor.AlphaEVReadinessBinarySensor) and e._ev_serial == "EV_B"
    )
    assert start.available and ready.available
    configs[OTHER_SERIAL] = ["ev_b" if secondary else "EV_B"]
    # A sibling response can arrive well before the next entity update.
    await co._fetch_ev_data(OTHER_SERIAL, {})
    assert not start.available and not ready.available
    with pytest.raises(ScheduleConflictError, match="EV charger"):
        await start.async_press()
    await co.async_refresh()
    assert not start.available and not ready.available
    for owner in (SERIAL, OTHER_SERIAL):
        with pytest.raises(ScheduleConflictError, match="EV charger"):
            await co.control_ev(owner, configs[owner][-1], 0)
    if secondary:
        assert starts["EV_A"].available and co.has_ev_chargers(SERIAL)
    else:
        with pytest.raises(ScheduleConflictError, match="EV charger"):
            await co.set_ev_charger_current(SERIAL, 16)
        mock_api.setEvChargerCurrentsBySn.assert_not_awaited()
    mock_api.remoteControlEvCharger.assert_not_awaited()
    # A rejected alias and an unreadable list are both inconclusive.
    configs[OTHER_SERIAL] = [configs[OTHER_SERIAL][0].swapcase()]
    await co.async_refresh()
    assert not start.available
    inventory = mock_api.getEvChargerConfigList.side_effect
    mock_api.getEvChargerConfigList.side_effect = lambda sn: inventory(sn) if sn == SERIAL else None
    await co.async_refresh()
    assert not start.available
    mock_api.getEvChargerConfigList.side_effect = inventory
    configs[OTHER_SERIAL].clear()
    await co.async_refresh()
    assert start.available and ready.available
    await start.async_press()
    mock_api.remoteControlEvCharger.assert_awaited_once_with(sysSn=SERIAL, evchargerSn="EV_B", controlMode=1)
    await hass.async_block_till_done()


@pytest.mark.parametrize("partial", [" ev_b ", None, 42])
async def test_partial_sibling_list_cannot_release_an_ev_claim(
    native_registry, make_coordinator, mock_api, partial,
):
    hass, entries = native_registry
    entry = _entry("account", [_inverter(), _inverter(OTHER_SERIAL, "other")])
    entries[entry.entry_id] = entry
    co, entities = await _load((hass, entry, None), make_coordinator)
    mock_api.getESSList.return_value = [{"sysSn": sn, "minv": "SMILE5-INV"} for sn in (SERIAL, OTHER_SERIAL)]
    mock_api.getLastPowerData.return_value = {"pev": 2500}
    configs = {SERIAL: ["EV_B"], OTHER_SERIAL: ["EV_C"]}
    mock_api.getEvChargerConfigList.side_effect = lambda sn: [{"evchargerSn": ev} for ev in configs[sn]]
    await co.async_refresh()
    starts = {e._ev_serial: e for e in entities if getattr(e, "_key", None) == N.startcharging}
    start = starts["EV_B"]
    start.hass = hass
    # A padded row must block even before the first well-formed duplicate.
    for row in (" EV_B ", "EV_B", partial):
        configs[OTHER_SERIAL] = [row, "EV_C"]
        await co.async_refresh()
        assert not start.available and starts["EV_C"].available
        with pytest.raises(ScheduleConflictError, match="EV charger"):
            await start.async_press()
    mock_api.remoteControlEvCharger.assert_not_awaited()
    configs[OTHER_SERIAL] = ["EV_C"]
    await co.async_refresh()
    assert start.available
    await start.async_press()
    mock_api.remoteControlEvCharger.assert_awaited_once_with(sysSn=SERIAL, evchargerSn="EV_B", controlMode=1)
    await hass.async_block_till_done()


async def test_conflicting_primary_keeps_household_entities_on_inverter(
    native_registry, make_coordinator, mock_api,
):
    hass, entries = native_registry
    entry = _entry("account", [_inverter(), _inverter(OTHER_SERIAL, "other")])
    entries[entry.entry_id] = entry
    account = (hass, entry, None)
    co, entities = await _load(account, make_coordinator)
    mock_api.getESSList.return_value = [{"sysSn": sn, "minv": "SMILE5-INV"} for sn in (SERIAL, OTHER_SERIAL)]
    mock_api.getLastPowerData.return_value = {"pev": 2500}
    mock_api.getEvChargerCurrentsBySn.return_value = {"currentsetting": 18}
    configs = {SERIAL: ["EV_A", "EV_B"], OTHER_SERIAL: ["EV_A"]}
    mock_api.getEvChargerConfigList.side_effect = lambda sn: [{"evchargerSn": ev} for ev in configs[sn]]

    def household(entities):
        current, = [e for e in entities if isinstance(e, number.AlphaEVNumber)]
        count, = [e for e in entities if getattr(e, "_key", None) == N.evchargercount]
        assert current.available and current.native_value == 18
        assert count.available and count.native_value == 2
        return current, count

    await co.async_refresh()
    current, count = household(entities)
    for platform, entity in (("number", current), ("sensor", count)):
        device = _register(hass, entry, "inverter", entity.device_info)
        assert device.identifiers == {(DOMAIN, SERIAL)}
        er.async_get(hass).async_get_or_create(
            platform, DOMAIN, entity.unique_id, config_entry=entry,
            config_subentry_id="inverter", device_id=device.id,
        )
    await current.async_set_native_value(16)
    mock_api.setEvChargerCurrentsBySn.assert_awaited_once_with(sysSn=SERIAL, currentsetting=16)
    assert not co.has_ev_charger(SERIAL, "EV_A") and co.has_ev_charger(SERIAL, "EV_B")
    before = [(e.unique_id, e.entity_id) for e in (current, count)]
    co, entities = await _load(account, make_coordinator)
    await co.async_refresh()
    assert [(e.unique_id, e.entity_id) for e in household(entities)] == before
    configs[OTHER_SERIAL].clear()
    await co.async_refresh()
    assert co.has_ev_charger(SERIAL, "EV_A")
    assert [(e.unique_id, e.entity_id) for e in household(entities)] == before
    await hass.async_block_till_done()


async def test_conflicting_first_poll_does_not_pin_a_charger(account, make_coordinator, mock_api):
    co, _ = await _load(account, make_coordinator)
    await _poll(co, mock_api, "EV_A", "ev_a", "EV_A", " Ev_B ", "EV C", "", 42, None)
    assert SERIAL not in co.primary_chargers and not co.has_ev_chargers(SERIAL)
    assert not dr.async_get(account[0]).child_devices
    mock_api.getEvChargerStatusBySn.assert_not_called()
    await _poll(co, mock_api, "Ev_A", "Ev_A", " Ev_A ")
    assert co.primary_chargers[SERIAL] == "Ev_A" and co.data[SERIAL][N.evchargercount] == 1
    mock_api.getEvChargerStatusBySn.assert_awaited_once_with(SERIAL, "Ev_A")
    await account[0].async_block_till_done()


async def test_secondary_aliases_cannot_duplicate_controls_after_reload(account, make_coordinator, mock_api):
    _legacy_entity(account, "button", N.startcharging, "EV_A")
    co, _ = await _load(account, make_coordinator)
    await _poll(co, mock_api, "EV_A", "Ev_B")
    co, entities = await _load(account, make_coordinator)
    await _poll(co, mock_api, "EV_A", "EV_B")
    assert not co.extra_chargers and not co.has_ev_charger(SERIAL, "EV_B")
    await _poll(co, mock_api, "Ev_B", "EV_A")
    starts = [e._ev_serial for e in entities if getattr(e, "_key", None) == N.startcharging]
    assert starts == ["EV_A", "Ev_B"]
    await account[0].async_block_till_done()


@pytest.mark.parametrize("registered", [("EV_A", "ev_a"), (" EV_A ",)])
async def test_conflicting_registered_spellings_do_not_authorize_a_target(account, make_coordinator, mock_api, registered):
    _legacy_entity(account, "button", N.startcharging, registered[0])
    if len(registered) == 2:
        _legacy_entity(account, "sensor", N.evchargersn, registered[1])
    co, _ = await _load(account, make_coordinator)
    await _poll(co, mock_api, "EV_A", "EV_B")
    assert not co.has_ev_charger(SERIAL, "EV_A") and co.has_ev_charger(SERIAL, "EV_B")
    mock_api.getEvChargerStatusBySn.assert_awaited_once_with(SERIAL, "EV_B")
    assert len(dr.async_get(account[0]).child_devices) == len(registered) + 1
    await account[0].async_block_till_done()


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
