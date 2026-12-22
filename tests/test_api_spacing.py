"""Check actual cloud request start times without making network calls or sleeping."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import aiohttp
import pytest
from homeassistant.exceptions import ConfigEntryNotReady

from custom_components.alphaess import coordinator as module
from custom_components.alphaess.const import STARTUP_READ_GAP_SECONDS, STARTUP_READ_INTERVAL_SECONDS
from custom_components.alphaess.enums import AlphaESSNames as N

from .test_coordinator_polling import SERIAL, SERIAL2, _api_error, _configure_success_api, _periodic_schedule
from .test_staged_polling import CLOUD, STALE, _entry


class _Clock:
    """Advance a monotonic clock separately for network latency and gate waits."""

    def __init__(self):
        self.now = 0.0
        self.starts = []
        self.waits = []

    def monotonic(self):
        return self.now

    async def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds

    def replies(self, duration, *outcomes):
        responses = iter(outcomes)

        async def request(*args, **kwargs):
            self.starts.append(self.now)
            # Let a queued caller contend for the lock while this call is in flight.
            await asyncio.sleep(0)
            self.now += duration
            result = next(responses)
            if isinstance(result, BaseException):
                raise result
            return result

        return request


def _with_clock(coordinator, monkeypatch):
    coordinator.throttle_multiplier = 10.0
    clock = _Clock()
    monkeypatch.setattr(module, "time_mod", clock)
    # Patch only the integration's sleep so asyncio still schedules real tasks.
    local_asyncio = SimpleNamespace(**vars(asyncio))
    local_asyncio.sleep = clock.sleep
    monkeypatch.setattr(module, "asyncio", local_asyncio)
    return coordinator, clock


@pytest.fixture
def paced(make_coordinator, monkeypatch):
    coordinator = make_coordinator()
    coordinator.data = {SERIAL: {N.evchargersn: "EV123"}}
    return _with_clock(coordinator, monkeypatch)


def _staged(make_coordinator, monkeypatch, *, latency=0.25, idle=0, model="SMILE5-INV"):
    coordinator, clock = _with_clock(make_coordinator(entry=_entry(model)), monkeypatch)
    coordinator.enable_staged_startup()
    clock.now = latency + idle
    coordinator.set_prefetched_ess_list(
        [{"sysSn": SERIAL, "minv": model}], started_at=0.0, completed_at=latency,
    )
    return coordinator, clock


@pytest.mark.parametrize(
    ("latency", "idle", "wait"),
    [(0.125, 0, 0.475), (0.25, 0.125, 0.225), (0.625, 0, 0.25), (0.75, 0, 0.25), (1.0, 0.125, 0.125), (0.5, 0.5, 0)],
)
async def test_only_first_staged_power_can_use_a_shorter_start_interval(
    make_coordinator, monkeypatch, mock_api, latency, idle, wait,
):
    coordinator, clock = _staged(make_coordinator, monkeypatch, latency=latency, idle=idle)
    mock_api.getLastPowerData.side_effect = clock.replies(0.25, {"soc": 0})
    mock_api.getOneDateEnergyBySn.side_effect = clock.replies(0.75, {"epv": 2})
    mock_api.getSumDataForCustomer.side_effect = clock.replies(0.25, {"eload": 3})
    await coordinator.async_config_entry_first_refresh()

    first = max(STARTUP_READ_INTERVAL_SECONDS, latency + STARTUP_READ_GAP_SECONDS, latency + idle)
    assert clock.starts == pytest.approx([first])
    assert clock.waits == pytest.approx([wait] if wait else [])
    assert coordinator.data[SERIAL][N.BatterySOC] == 0
    mock_api.getESSList.assert_not_awaited()
    mock_api.getOneDateEnergyBySn.assert_not_awaited()
    timing = coordinator.api_diagnostics()["startup_power_timing"]
    assert timing == pytest.approx({
        "discovery_seconds": latency,
        "gap_seconds": first - latency,
        "start_interval_seconds": first,
        # Both paths now have the same 250 ms post-response floor.
        "wait_saved_seconds": max(0, 1.0 - first),
    })

    await coordinator.async_refresh()
    assert clock.starts == pytest.approx([first, first + 1, first + 2])
    assert coordinator.data[SERIAL][N.SolarProduction] == 2
    assert coordinator.api_diagnostics()["startup_power_timing"] == timing
    mock_api.getLastPowerData.assert_awaited_once_with(SERIAL)


@pytest.mark.parametrize("prefetch", [False, True])
async def test_startup_requires_timed_setup_discovery(make_coordinator, monkeypatch, mock_api, prefetch):
    coordinator, clock = _with_clock(make_coordinator(entry=_entry()), monkeypatch)
    coordinator.enable_staged_startup()
    units = [{"sysSn": SERIAL, "minv": "SMILE5-INV"}]
    if prefetch:
        clock.now = 0.25
        coordinator.set_prefetched_ess_list(units)
    else:
        mock_api.getESSList.side_effect = clock.replies(0.25, units)
    mock_api.getLastPowerData.side_effect = clock.replies(0.25, {"soc": 50})
    await coordinator.async_config_entry_first_refresh()
    assert clock.starts == ([1.25] if prefetch else [0, 1])
    assert coordinator.api_diagnostics()["startup_power_timing"] is None


@pytest.mark.parametrize("timed", [False, True])
async def test_two_inverters_shorten_only_the_initial_power_gap(make_coordinator, monkeypatch, mock_api, timed):
    _configure_success_api(mock_api)
    mock_api.getTimeChargeBySn.return_value = _periodic_schedule()
    units = [{"sysSn": sn, "minv": "SMILE5-INV"} for sn in (SERIAL, SERIAL2)]
    coordinator = make_coordinator(entry=_entry(), ip_map={SERIAL: "192.0.2.1"})
    coordinator, clock = _with_clock(coordinator, monkeypatch)
    coordinator.enable_staged_startup()
    timing = {"started_at": -0.4, "completed_at": 0.0} if timed else {}
    coordinator.set_prefetched_ess_list(units, **timing)
    await coordinator.async_config_entry_first_refresh()
    await coordinator.async_complete_startup()
    # All mock replies are instantaneous. Each unit has five cloud reads.
    assert clock.waits == [STARTUP_READ_GAP_SECONDS if timed else 1] + [1] * 9
    assert not coordinator.startup_pending
    assert all(unit[CLOUD] and not unit[STALE] for unit in coordinator.data.values())


@pytest.mark.parametrize("control", [False, True])
async def test_intervening_request_cannot_use_or_preserve_startup_credit(
    make_coordinator, monkeypatch, mock_api, control,
):
    coordinator, clock = _staged(make_coordinator, monkeypatch)
    if control:
        mock_api.getVerificationCode.side_effect = clock.replies(0.25, None)
        await coordinator.async_request_verification_code(SERIAL, "mock-code")
    else:
        mock_api.getSumDataForCustomer.side_effect = clock.replies(0.25, {"eload": 3})
        await coordinator._read(mock_api.getSumDataForCustomer, SERIAL)
    mock_api.getLastPowerData.side_effect = clock.replies(0.25, {"soc": 50})
    await coordinator.async_config_entry_first_refresh()
    assert clock.starts == ([1.25, 2.5] if control else [1, 2])
    assert coordinator.api_diagnostics()["startup_power_timing"] is None


async def test_staged_power_cannot_bypass_the_slow_lane(make_coordinator, monkeypatch, mock_api):
    coordinator, clock = _staged(make_coordinator, monkeypatch)
    coordinator._fast_api_lane = False
    mock_api.getLastPowerData.side_effect = clock.replies(0.25, {"soc": 50})
    await coordinator.async_config_entry_first_refresh()
    assert clock.starts == [10.25]
    assert coordinator.api_diagnostics()["startup_power_timing"] is None


async def test_6053_during_expedited_power_keeps_the_retry_and_totals_on_slow_pacing(
    make_coordinator, monkeypatch, mock_api,
):
    coordinator, clock = _staged(make_coordinator, monkeypatch)
    _configure_success_api(mock_api, with_ev=True)
    mock_api.getLastPowerData.side_effect = clock.replies(0.25, _api_error(6053), {"soc": 50})
    mock_api.getOneDateEnergyBySn.side_effect = clock.replies(0.25, {"epv": 2})
    mock_api.getSumDataForCustomer.side_effect = clock.replies(0.25, {"eload": 3})
    await coordinator.async_config_entry_first_refresh()
    assert not coordinator.api_diagnostics()["fast_api_lane"]
    assert coordinator.data[SERIAL][N.BatterySOC] == 50
    mock_api.getEvChargerConfigList.assert_not_awaited()
    await coordinator.async_refresh()
    assert clock.starts == pytest.approx([STARTUP_READ_INTERVAL_SECONDS + 10.25 * i for i in range(4)])
    assert mock_api.getLastPowerData.await_count == 2
    await coordinator.async_complete_startup()
    assert not coordinator.api_diagnostics()["fast_api_lane"]
    assert coordinator.data[SERIAL][N.evchargerstatus] == 2
    assert coordinator.data[SERIAL][N.evcurrentsetting] == 16
    mock_api.getEvChargerConfigList.assert_awaited_once_with(SERIAL)
    mock_api.getEvChargerStatusBySn.assert_awaited_once_with(SERIAL, "EV123")
    mock_api.getEvChargerCurrentsBySn.assert_awaited_once_with(SERIAL)


async def test_staged_history_only_model_keeps_normal_read_intervals(make_coordinator, monkeypatch, mock_api):
    coordinator, clock = _staged(make_coordinator, monkeypatch, model="Storion-S5")
    mock_api.getOneDayPowerBySn.side_effect = clock.replies(0.25, [{"cbat": 55}])
    mock_api.getOneDateEnergyBySn.side_effect = clock.replies(0.25, {"epv": 2})
    mock_api.getSumDataForCustomer.side_effect = clock.replies(0.25, {"eload": 3})
    await coordinator.async_config_entry_first_refresh()
    assert clock.starts == [1, 2, 3]
    first = coordinator.data[SERIAL]
    assert first[N.StateOfCharge] == 55 and first[CLOUD] and not first[STALE]
    assert first[N.SolarProduction] == 2 and first[N.CurrencyCode] == "USD"
    assert coordinator.startup_pending and not coordinator.defers_currency(SERIAL)
    assert not coordinator.can_stage_schedule(SERIAL)
    mock_api.getTimeChargeBySn.assert_not_awaited()
    assert coordinator.api_diagnostics()["startup_power_timing"] is None
    await coordinator.async_complete_startup()
    assert not coordinator.startup_pending
    mock_api.getOneDayPowerBySn.assert_awaited_once()
    mock_api.getOneDateEnergyBySn.assert_awaited_once()
    mock_api.getSumDataForCustomer.assert_awaited_once_with(SERIAL)
    mock_api.getLastPowerData.assert_not_awaited()


@pytest.mark.parametrize(
    ("latency", "idle", "wait"),
    [
        (0, 0, 1),
        (0.2, 0, 0.8),
        (0.625, 0, 0.375),
        (0.75, 0, 0.25),  # The start interval and post-response floor coincide.
        (0.875, 0.125, 0.125),
        (1.4, 0, 0.25),
        (0.25, 0.5, 0.25),
        (0.75, 1, 0),
    ],
)
async def test_distinct_reads_credit_network_and_idle_time(paced, mock_api, latency, idle, wait):
    coordinator, clock = paced
    mock_api.getLastPowerData.side_effect = clock.replies(latency, {"soc": 50})
    mock_api.getSumDataForCustomer.side_effect = clock.replies(0.25, {"eload": 3})
    await coordinator._read(mock_api.getLastPowerData, SERIAL)
    clock.now += idle
    await coordinator._read(mock_api.getSumDataForCustomer, SERIAL)

    assert clock.starts == pytest.approx([0, latency + idle + wait])
    assert clock.waits == pytest.approx([wait] if wait else [])
    diagnostics = coordinator.api_diagnostics()
    gap = idle + wait
    assert diagnostics["min_read_gap_seconds"] == pytest.approx(gap)
    assert diagnostics["min_read_start_interval_seconds"] == pytest.approx(latency + gap)
    assert diagnostics["shortened_read_waits"] == int(gap < 1)
    assert diagnostics["read_wait_saved_seconds"] == pytest.approx(max(0, 1 - gap))


@pytest.mark.parametrize(
    ("throttle", "starts", "waits"),
    [(10, [100, 101, 102], [0.75, 0.75]), (0, [100, 100.25, 100.5], [])],
)
async def test_network_time_excludes_the_previous_request_wait(paced, mock_api, throttle, starts, waits):
    """Each start timestamp must be taken after its own pacing delay."""
    coordinator, clock = paced
    coordinator.throttle_multiplier = throttle
    clock.now = 100.0
    mock_api.getESSList.side_effect = clock.replies(0.25, [{"sysSn": SERIAL}])
    mock_api.getLastPowerData.side_effect = clock.replies(0.25, {"soc": 50})
    mock_api.getSumDataForCustomer.side_effect = clock.replies(0.25, {"eload": 3})
    await coordinator._read(mock_api.getESSList)
    await coordinator._read(mock_api.getLastPowerData, SERIAL)
    await coordinator._read(mock_api.getSumDataForCustomer, SERIAL)
    assert clock.starts == starts
    assert clock.waits == waits


@pytest.mark.parametrize(
    ("latency", "timed", "first_power"),
    [(0.25, True, 1.0), (1.5, True, 1.75), (0.25, False, 1.375)],
)
async def test_prefetched_discovery_paces_first_power(paced, mock_api, latency, timed, first_power):
    coordinator, clock = paced
    units = [{"sysSn": SERIAL, "minv": "SMILE5-INV"}]
    clock.now = latency + 0.125  # Setup work after the discovery response.
    timing = {"started_at": 0.0, "completed_at": latency} if timed else {}
    coordinator.set_prefetched_ess_list(units, **timing)
    assert await coordinator._async_get_ess_list() == units
    mock_api.getLastPowerData.side_effect = clock.replies(0.25, {"soc": 50})
    await coordinator._read(mock_api.getLastPowerData, SERIAL)

    mock_api.getESSList.assert_not_awaited()
    assert clock.starts == [first_power]
    assert coordinator.api_diagnostics()["startup_power_timing"] is None


@pytest.mark.parametrize("repeat", [False, True])
async def test_queued_reads_are_serial_and_repeated_endpoint_waits_across_serials(paced, mock_api, repeat):
    coordinator, clock = paced
    mock_api.getLastPowerData.side_effect = clock.replies(1.5, {"soc": 50})
    # Accessing a bound method twice can produce different callable objects.
    second = clock.replies(0.25, {"soc": 25} if repeat else {"eload": 3})
    second.__name__ = "getLastPowerData" if repeat else "getSumDataForCustomer"
    await asyncio.gather(
        coordinator._read(mock_api.getLastPowerData, SERIAL),
        coordinator._read(second, SERIAL2),
    )
    assert clock.starts == [0, 2.5 if repeat else 1.75]


@pytest.mark.parametrize("operation", ["verification", "write", "direct_read"])
async def test_control_and_direct_calls_keep_a_full_gap_on_both_sides(paced, mock_api, operation):
    coordinator, clock = paced
    mock_api.getLastPowerData.side_effect = clock.replies(0.25, {"soc": 50})
    mock_api.getSumDataForCustomer.side_effect = clock.replies(0.25, {"eload": 3})
    await coordinator._read(mock_api.getLastPowerData, SERIAL)
    if operation == "verification":
        mock_api.getVerificationCode.side_effect = clock.replies(0.25, None)
        await coordinator.async_request_verification_code(SERIAL, "mock-code")
    elif operation == "write":
        mock_api.setEvChargerCurrentsBySn.side_effect = clock.replies(0.25, None)
        await coordinator.set_ev_charger_current(SERIAL, 16)
    else:
        mock_api.getChargeConfigInfo.side_effect = clock.replies(0.25, {"gridCharge": 1})
        await coordinator._call_cloud_api(mock_api.getChargeConfigInfo, SERIAL)
    await coordinator._read(mock_api.getSumDataForCustomer, SERIAL)
    assert clock.starts == [0, 1.25, 2.5]


@pytest.mark.parametrize("failure", [None, _api_error(6017), TimeoutError(), asyncio.CancelledError()])
async def test_failed_read_discards_previous_timing_credit(paced, mock_api, failure):
    coordinator, clock = paced
    mock_api.getLastPowerData.side_effect = clock.replies(0.25, {"soc": 50})
    mock_api.getSumDataForCustomer.side_effect = clock.replies(0.75, failure)
    mock_api.getESSList.side_effect = clock.replies(0.25, [{"sysSn": SERIAL}])
    await coordinator._read(mock_api.getLastPowerData, SERIAL)
    if isinstance(failure, (TimeoutError, asyncio.CancelledError)):
        with pytest.raises(type(failure)):
            await coordinator._read(mock_api.getSumDataForCustomer, SERIAL)
    else:
        assert await coordinator._read(mock_api.getSumDataForCustomer, SERIAL) is None
    await coordinator._read(mock_api.getESSList)

    assert clock.starts == [0, 1, 2.75]
    assert clock.waits == [0.75, 1]


@pytest.mark.parametrize("retry_rejected", [False, True])
async def test_6053_waits_from_rejection_and_again_from_retry_completion(paced, mock_api, retry_rejected):
    coordinator, clock = paced
    retry = _api_error(6053) if retry_rejected else {"eload": 3}
    mock_api.getLastPowerData.side_effect = clock.replies(0.25, {"soc": 50})
    mock_api.getSumDataForCustomer.side_effect = clock.replies(0.75, _api_error(6053), retry)
    mock_api.getESSList.side_effect = clock.replies(0.25, _api_error(6053))
    await coordinator._read(mock_api.getLastPowerData, SERIAL)
    # A caller already queued before the rejection must also respect the slow lane.
    result, following = await asyncio.gather(
        coordinator._read(mock_api.getSumDataForCustomer, SERIAL),
        coordinator._read(mock_api.getESSList),
    )
    assert result == (None if retry_rejected else retry)
    assert not coordinator.api_diagnostics()["fast_api_lane"]
    assert following is None

    assert clock.starts == [0, 1, 11.75, 22.5]
    assert clock.waits == [0.75, 10, 10]
    assert mock_api.getSumDataForCustomer.await_count == 2
    mock_api.getESSList.assert_awaited_once()


def _too_many_requests(value):
    return aiohttp.ClientResponseError(
        request_info=SimpleNamespace(real_url="https://example.invalid/?secret=hidden-code"),
        history=(), status=429, headers={"Retry-After": value},
    )


@pytest.mark.parametrize("header", ["", "2", "bogus", "-1", "NaN", "Mon, 01 Jan 2024 00:00:00 GMT"])
async def test_http_429_preserves_minimum_and_never_replays_write(paced, mock_api, header, caplog):
    coordinator, clock = paced
    mock_api.setEvChargerCurrentsBySn.side_effect = clock.replies(0.25, _too_many_requests(header))
    mock_api.getLastPowerData.side_effect = clock.replies(0.25, {"soc": 50})
    with pytest.raises(aiohttp.ClientError, match="HTTP 429"):
        await coordinator._call_cloud_api(mock_api.setEvChargerCurrentsBySn, sysSn=SERIAL, currentsetting=16)
    await coordinator._read(mock_api.getLastPowerData, SERIAL)
    mock_api.setEvChargerCurrentsBySn.assert_awaited_once()
    assert clock.starts == [0, 10.25]
    assert not coordinator.api_diagnostics()["fast_api_lane"]
    assert "hidden-code" not in caplog.text + str(coordinator.raw_responses())


@pytest.mark.parametrize("header", ["30", "Tue, 15 Dec 2026 00:00:30 GMT"])
@pytest.mark.parametrize("after_6053", [False, True])
async def test_http_429_respects_long_retry_after_without_parking_controls(
    paced, mock_api, monkeypatch, header, after_6053,
):
    coordinator, clock = paced
    monkeypatch.setattr(module.dt_util, "utcnow", lambda: datetime(2026, 12, 15, tzinfo=UTC))
    replies = [_too_many_requests(header)]
    if after_6053:
        replies.insert(0, _api_error(6053))
    mock_api.getLastPowerData.side_effect = clock.replies(0.25, *replies)
    with pytest.raises(aiohttp.ClientError, match="HTTP 429"):
        await coordinator._read(mock_api.getLastPowerData, SERIAL)
    assert mock_api.getLastPowerData.await_count == len(replies)
    rejected_at = clock.now
    with pytest.raises(aiohttp.ClientError, match="cooldown"):
        await coordinator._call_cloud_api(mock_api.setEvChargerCurrentsBySn, sysSn=SERIAL, currentsetting=16)
    mock_api.setEvChargerCurrentsBySn.assert_not_awaited()
    assert clock.now == rejected_at
    clock.now += 25
    mock_api.getESSList.side_effect = clock.replies(0.25, [{"sysSn": SERIAL}])
    await coordinator._read(mock_api.getESSList)
    assert clock.starts[-1] == rejected_at + 30
    assert clock.waits[-1] == 5


async def test_rate_limited_first_power_propagates_deadline_to_setup(make_coordinator, mock_api):
    coordinator = make_coordinator(entry=_entry())
    deadlines = {}
    coordinator.hass.data.setdefault.return_value = deadlines
    coordinator.enable_staged_startup()
    coordinator.set_prefetched_ess_list([{"sysSn": SERIAL}])
    mock_api.getLastPowerData.side_effect = _too_many_requests("90")
    with pytest.raises(ConfigEntryNotReady) as exc:
        await coordinator.async_config_entry_first_refresh()
    assert 89 < exc.value.retry_after <= 90
    assert coordinator.entry.entry_id in deadlines
    mock_api.getOneDateEnergyBySn.assert_not_awaited()
    mock_api.getSumDataForCustomer.assert_not_awaited()
