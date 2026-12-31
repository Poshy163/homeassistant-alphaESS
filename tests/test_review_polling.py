"""Regression cases for PR #296. Run from the repository's tests package."""

import aiohttp
import pytest

from custom_components.alphaess.enums import AlphaESSNames as N

from .test_coordinator_polling import (
    SERIAL,
    SERIAL2,
    _api_error,
    _configure_success_api,
    _periodic_schedule,
    _response_error,
)


def _two_systems(api, failing):
    """Refuse telemetry only for the serials currently in the mutable set."""
    _configure_success_api(api)
    api.getESSList.return_value.append({"sysSn": SERIAL2, "minv": "SMILE5-INV"})
    api.getTimeChargeBySn.return_value = _periodic_schedule()

    def response_for(value):
        def reply(serial, *_args):
            if serial in failing:
                raise _api_error(6026)
            return value

        return reply

    for method in (api.getLastPowerData, api.getOneDateEnergyBySn, api.getSumDataForCustomer):
        method.side_effect = response_for(method.return_value)


async def test_padded_serial_does_not_retire_system_or_erase_draft(make_coordinator, mock_api):
    _two_systems(mock_api, set())
    co = make_coordinator()
    await co.async_refresh()
    co.stage_schedule_change(SERIAL, charge={"timeChaf1": "03:00"})

    mock_api.getESSList.return_value = [{"sysSn": SERIAL2}, {"sysSn": f" {SERIAL} "}]
    mock_api.getLastPowerData.reset_mock()
    await co.async_refresh()
    assert not co.cloud_available
    mock_api.getLastPowerData.assert_not_awaited()
    assert set(co.data) == {SERIAL, SERIAL2}
    assert co.has_schedule_draft(SERIAL)

    _two_systems(mock_api, set())
    await co.async_refresh()
    assert co.inverter_cloud_available(SERIAL)
    assert co.data[SERIAL]["charge_timeChaf1"] == "03:00"


async def test_all_sites_retry_immediately_after_whole_account_outage(make_coordinator, mock_api):
    """The last healthy site drops out as its sibling reaches the backoff threshold."""
    failing = set()
    _two_systems(mock_api, failing)
    co = make_coordinator()
    await co.async_refresh()
    assert co.inverter_cloud_available(SERIAL) and co.inverter_cloud_available(SERIAL2)

    failing.add(SERIAL)
    for _ in range(2):
        await co.async_refresh()
        assert not co.inverter_cloud_available(SERIAL) and co.inverter_cloud_available(SERIAL2)

    failing.add(SERIAL2)
    await co.async_refresh()
    assert not co.cloud_available

    failing.clear()
    mock_api.getLastPowerData.reset_mock()
    await co.async_refresh()
    assert {call.args[0] for call in mock_api.getLastPowerData.await_args_list} == {SERIAL, SERIAL2}
    assert co.inverter_cloud_available(SERIAL) and co.inverter_cloud_available(SERIAL2)


async def test_backed_off_inverter_expires_failed_local_logger_read(make_coordinator, mock_api):
    """A failed logger read must expire its old state even if cloud reads are skipped."""
    failing = {SERIAL}
    _two_systems(mock_api, failing)
    co = make_coordinator(ip_map={SERIAL: "192.0.2.1"})
    mock_api.async_get_local_data.return_value = {"status": {"devstatus": 1}}
    # Establish a healthy sibling before the third consecutive failure.
    for _ in range(3):
        await co.async_refresh()
    assert co.inverter_cloud_available(SERIAL2) and not co.inverter_cloud_available(SERIAL)
    assert co.data[SERIAL][N.deviceStatus] == 1

    mock_api.async_get_local_data.reset_mock()
    mock_api.async_get_local_data.return_value = {"status": None, "device_info": None}
    mock_api.getLastPowerData.reset_mock()
    await co.async_refresh()
    mock_api.getLastPowerData.assert_awaited_once_with(SERIAL2)
    mock_api.async_get_local_data.assert_awaited_once_with("192.0.2.1")
    assert co.data[SERIAL].get(N.deviceStatus) is None


@pytest.mark.parametrize("status", [502, 503, 504, None], ids=["502", "503", "504", "unreadable"])
async def test_fast_poll_cloud_outage_refreshes_local_diagnostics(make_coordinator, mock_api, status):
    """A gateway or unreadable reply should reach the same logger fallback as a timeout."""
    _configure_success_api(mock_api)
    mock_api.getTimeChargeBySn.return_value = _periodic_schedule()
    co = make_coordinator(alt=True, scan_seconds=3600, fast_seconds=15, ip_map={SERIAL: "192.0.2.1"})
    mock_api.async_get_local_data.return_value = {"status": {"devstatus": 1}}
    await co.async_refresh()
    assert co.inverter_cloud_available(SERIAL)
    assert co.data[SERIAL][N.deviceStatus] == 1

    mock_api.async_get_local_data.return_value = {"status": {"devstatus": 0}}
    for method in (mock_api.getLastPowerData, mock_api.getOneDateEnergyBySn):
        method.side_effect = _response_error(status) if status else aiohttp.ClientError("unreadable reply (ValueError)")
    await co.async_refresh()
    mock_api.getESSList.assert_awaited_once()  # Only the initial full poll needs discovery.
    assert not co.inverter_cloud_available(SERIAL) and co.data[SERIAL]["Telemetry Stale"]
    assert co.data[SERIAL].get(N.deviceStatus) == 0
    assert N.BatterySOC not in co.data[SERIAL]
