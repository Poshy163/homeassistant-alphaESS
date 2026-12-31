"""PR 296 review cases for cloud replies, the device registry and EV feedback."""

from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from homeassistant.helpers import device_registry as dr

from custom_components.alphaess import config_flow
from custom_components.alphaess.const import DOMAIN
from custom_components.alphaess.device import build_inverter_device_info
from custom_components.alphaess.discovery import async_watch_topology
from custom_components.alphaess.enums import AlphaESSNames as N

from .conftest import FakeEntry
from .test_charger_topology import SERIAL as SITE
from .test_charger_topology import _entry, _inverter, _register
from .test_charger_topology import native_registry as native_registry
from .test_client import _response
from .test_client import client as client
from .test_config_flow import _make_flow
from .test_coordinator_polling import SERIAL, _configure_success_api, _periodic_schedule


async def test_http_204_is_treated_as_an_unreadable_reply(client):
    """A 204 has no JSON envelope and should reach the existing outage handling."""
    client.session.get.return_value = _response(None, status=204)
    with pytest.raises(aiohttp.ClientError):
        await client.getESSList()


@pytest.mark.parametrize("data", [None, {"error": "temporarily busy"}, ["bad row"]])
async def test_reconfigure_does_not_commit_secret_on_unusable_discovery(mock_hass, monkeypatch, data):
    """Keep the previous credentials if setup would reject the validation response."""
    api = MagicMock()
    api.getESSList = AsyncMock(return_value=data)
    monkeypatch.setattr(config_flow, "async_get_clientsession", MagicMock())
    monkeypatch.setattr(config_flow, "AlphaESSClient", MagicMock(return_value=api))
    flow = _make_flow(mock_hass)
    flow._get_reconfigure_entry = MagicMock(return_value=FakeEntry())
    flow.async_update_reload_and_abort = MagicMock(return_value={"type": "abort"})
    result = await flow.async_step_reconfigure({"AppSecret": "candidate"})
    flow.async_update_reload_and_abort.assert_not_called()
    assert result["errors"]["base"] == "cannot_connect"


async def test_ipv6_logger_does_not_interrupt_late_discovery(native_registry, make_coordinator):
    """A supported IPv6 literal must also be valid in the registry URL."""
    hass, entries = native_registry
    entry = _entry("account", [_inverter()])
    entries[entry.entry_id] = entry
    co = entry.runtime_data = make_coordinator(entry=entry)
    co.data = {SITE: {"Model": "SMILE5-INV"}}
    _register(hass, entry, "inverter", build_inverter_device_info(SITE, co.data[SITE]))
    added = MagicMock()
    co.discovery_callbacks.append((added, None))
    co.async_add_listener = MagicMock()
    async_watch_topology(hass, entry)
    co.data[SITE].update({N.localIP: "2001:db8::1", N.deviceStatus: 1, N.evchargersn: "EV1"})
    co.async_add_listener.call_args.args[0]()
    added.assert_called_once()
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, SITE), entry.entry_id)
    assert str(device.configuration_url).rstrip("/") == "http://[2001:db8::1]"
    await hass.async_block_till_done()


async def test_current_setting_after_ev_command_in_split_mode(make_coordinator, mock_api):
    """Do not keep displaying the old household amperage after a successful write and refresh."""
    _configure_success_api(mock_api, with_ev=True)
    mock_api.getTimeChargeBySn.return_value = _periodic_schedule()
    co = make_coordinator(alt=True, scan_seconds=3600, fast_seconds=15)
    await co.async_refresh()
    assert co.data[SERIAL][N.evcurrentsetting] == 16
    # Give the refresh request an immediate turn, without debounce.
    co.async_request_refresh.side_effect = co.async_refresh
    mock_api.getEvChargerCurrentsBySn.return_value = {"currentsetting": 10}
    await co.set_ev_charger_current(SERIAL, 10)
    mock_api.setEvChargerCurrentsBySn.assert_awaited_once_with(sysSn=SERIAL, currentsetting=10)
    assert co.data[SERIAL][N.evcurrentsetting] == 10
