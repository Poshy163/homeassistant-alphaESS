"""Tests for the data parsing helpers in the AlphaESS coordinator."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.alphaess.coordinator import (
    DataProcessor,
    InverterDataParser,
    ScheduleWriteError,
    TimeHelper,
)
from custom_components.alphaess.enums import AlphaESSNames

from .test_legacy_schedule_on_null import system as system
from .test_periodic_schedule import SERIAL, _legacy_charge, _legacy_discharge


@pytest.fixture
def parser() -> InverterDataParser:
    """Return a parser instance."""
    return InverterDataParser(DataProcessor())


class TestDataProcessor:
    def test_process_value_passthrough(self):
        assert DataProcessor.process_value(5) == 5
        assert DataProcessor.process_value(0) == 0
        assert DataProcessor.process_value("x") == "x"
        assert DataProcessor.process_value(False) is False

    def test_process_value_empty(self):
        assert DataProcessor.process_value(None) is None
        assert DataProcessor.process_value("") is None
        assert DataProcessor.process_value("   ") is None
        assert DataProcessor.process_value(None, default=7) == 7
        assert DataProcessor.process_value("", default="d") == "d"

    def test_safe_get(self):
        assert DataProcessor.safe_get({"a": 1}, "a") == 1
        assert DataProcessor.safe_get({"a": ""}, "a", "d") == "d"
        assert DataProcessor.safe_get(None, "a", "d") == "d"
        assert DataProcessor.safe_get({}, "missing") is None


class TestTimeHelper:
    def test_get_rounded_time_format(self):
        start, _ = TimeHelper.calculate_time_window(0, UTC)
        assert start.minute in (0, 15, 30, 45)
        assert start.second == start.microsecond == 0

    def test_get_rounded_time_past_45_rolls_to_next_hour(self, freezer):
        freezer.move_to("2026-06-11 10:50:00")
        assert TimeHelper.calculate_time_window(0, UTC)[0] == datetime(2026, 6, 11, 11, tzinfo=UTC)

    def test_get_rounded_time_mid_hour(self, freezer):
        freezer.move_to("2026-06-11 10:20:00")
        assert TimeHelper.calculate_time_window(0, UTC)[0] == datetime(2026, 6, 11, 10, 30, tzinfo=UTC)

    def test_calculate_time_window(self):
        start, end = TimeHelper.calculate_time_window(60, UTC)
        assert end - start == timedelta(hours=1)

    def test_next_quarter_skips_missing_hour(self, freezer):
        freezer.move_to("2026-10-03T16:25:00Z")  # 01:55 ACST
        start, end = TimeHelper.calculate_time_window(30, ZoneInfo("Australia/Adelaide"))
        assert (start.hour, start.minute, end.hour, end.minute) == (3, 0, 3, 30)

    @pytest.mark.parametrize("instant", ["2026-04-04T15:25:00Z", "2026-10-03T16:10:00Z"])
    def test_unrepresentable_clock_change_is_rejected(self, freezer, instant):
        freezer.move_to(instant)
        with pytest.raises(ScheduleWriteError, match="clock change"):
            TimeHelper.calculate_time_window(30, ZoneInfo("Australia/Adelaide"))


class TestParseEnergyData:
    @pytest.mark.parametrize("bad", [True, "0", {}, -1, float("inf"), float("nan"), 10**400])
    def test_invalid_counters_do_not_affect_valid_zero(self, parser, bad):
        data = parser.parse_energy_data({"epv": bad, "eOutput": 0, "theDate": 200})
        assert data[AlphaESSNames.SolarProduction] is None
        assert data[AlphaESSNames.DailyPvGeneration] is None
        assert data[AlphaESSNames.SolarToLoad] is None
        assert data[AlphaESSNames.DailyFeedIn] == 0
        assert data[AlphaESSNames.DailyEnergyDate] is None

    def test_full_payload(self, parser):
        data = parser.parse_energy_data(
            {
                "epv": 10.0,
                "eOutput": 2.0,
                "eGridCharge": 1.0,
                "eCharge": 5.0,
                "eInput": 3.0,
                "eDischarge": 4.0,
                "eChargingPile": 1.5,
                "theDate": "2026-06-11",
            }
        )
        assert data[AlphaESSNames.SolarProduction] == 10.0
        assert data[AlphaESSNames.SolarToLoad] == 8.0  # epv - eOutput
        assert data[AlphaESSNames.SolarToBattery] == 4.0  # eCharge - eGridCharge
        assert data[AlphaESSNames.GridToBattery] == 1.0
        assert data[AlphaESSNames.EVCharger] == 1.5
        assert data[AlphaESSNames.DailyEnergyDate] == "2026-06-11"

    def test_missing_values_produce_none(self, parser):
        data = parser.parse_energy_data({})
        assert data[AlphaESSNames.SolarProduction] is None
        assert data[AlphaESSNames.SolarToLoad] is None
        assert data[AlphaESSNames.SolarToBattery] is None


class TestParseSummaryData:
    def test_invalid_counts_and_percentages_are_isolated(self, parser):
        data = parser.parse_summary_data({
            "moneyType": [], "eload": -1, "treeNum": False, "totalIncome": -0.15,
            "eselfConsumption": 1.1, "eselfSufficiency": 0,
        }, fallback_currency="AUD")
        assert data[AlphaESSNames.CurrencyCode] == "AUD"
        assert data[AlphaESSNames.TotalLoad] is None
        assert data[AlphaESSNames.treePlanted] is None
        assert data[AlphaESSNames.Income] == -0.15
        assert data[AlphaESSNames.SelfConsumption] is None
        assert data[AlphaESSNames.SelfSufficiency] == 0

    def test_currency_from_api(self, parser):
        data = parser.parse_summary_data({"moneyType": "GBP", "eload": 5})
        assert data[AlphaESSNames.CurrencyCode] == "GBP"
        assert data["Currency"] == "GBP"
        assert data[AlphaESSNames.TotalLoad] == 5

    def test_currency_fallback(self, parser):
        data = parser.parse_summary_data({}, fallback_currency="EUR")
        assert data[AlphaESSNames.CurrencyCode] == "EUR"

    def test_currency_unknown(self, parser):
        data = parser.parse_summary_data({})
        assert data[AlphaESSNames.CurrencyCode] == "Unknown"

    def test_a_symbol_is_reported_as_a_code(self, parser):
        """AlphaESS switched moneyType from "EUR" to "€"; the sensor is named
        Currency Code and Home Assistant's monetary class needs one."""
        data = parser.parse_summary_data({"moneyType": "€", "eload": 5})
        assert data[AlphaESSNames.CurrencyCode] == "EUR"
        assert data["Currency"] == "EUR"

    def test_an_ambiguous_symbol_uses_the_configured_currency(self, parser):
        data = parser.parse_summary_data(
            {"moneyType": "$"}, fallback_currency="AUD",
        )
        assert data[AlphaESSNames.CurrencyCode] == "AUD"

    def test_self_consumption_scaling(self, parser):
        data = parser.parse_summary_data(
            {"eselfConsumption": 0.5, "eselfSufficiency": 0.25}
        )
        assert data[AlphaESSNames.SelfConsumption] == 50
        assert data[AlphaESSNames.SelfSufficiency] == 25

    def test_self_consumption_null(self, parser):
        data = parser.parse_summary_data({})
        assert data[AlphaESSNames.SelfConsumption] is None
        assert data[AlphaESSNames.SelfSufficiency] is None


class TestLegacyScheduleDisplay:
    """Exercise both slots through a complete poll and the shared schedule view."""

    async def test_charge_config(self, system, mock_api):
        mock_api.getChargeConfigInfo.return_value = _legacy_charge(limit=95)
        data = (await system._async_update_data())[SERIAL]
        assert data["gridCharge"] == 1
        assert data[AlphaESSNames.batHighCap] == 95
        assert data[AlphaESSNames.ChargeTime1] == "01:00 - 05:00"
        # An unused slot (start == end) reads as "Not set"
        # instead of a zero-length midnight window.
        assert data[AlphaESSNames.ChargeTime2] == "Not set"
        assert data["charge_timeChaf1"] == "01:00"

    async def test_discharge_config(self, system, mock_api):
        mock_api.getDisChargeConfigInfo.return_value = _legacy_discharge(
            enabled=0, limit=15, begin1="00:00", end1="00:00", begin2="20:00", end2="23:00",
        )
        data = (await system._async_update_data())[SERIAL]
        assert data["ctrDis"] == 0
        assert data[AlphaESSNames.batUseCap] == 15
        assert data[AlphaESSNames.DischargeTime1] == "Not set"
        assert data[AlphaESSNames.DischargeTime2] == "20:00 - 23:00"
        assert data["discharge_timeDise2"] == "23:00"


class TestParsePowerData:
    def test_basic_power(self, parser):
        data = parser.parse_power_data(
            {
                "soc": 88,
                "pbat": -500,
                "pload": 1200,
                "ppv": 3000,
                "pgrid": -1800,
                "ppvDetail": {"ppv1": 1500, "ppv2": 1500},
                "pgridDetail": {"pmeterL1": -600, "pmeterL2": -600, "pmeterL3": -600},
            },
        )
        assert data[AlphaESSNames.BatterySOC] == 88
        assert data[AlphaESSNames.Load] == 1200
        assert data[AlphaESSNames.PPV1] == 1500
        assert data[AlphaESSNames.GridIOL3] == -600

    def test_ev_connectors_only_when_present(self, parser):
        data = parser.parse_power_data(
            {"pevDetail": {"ev1Power": 7000}}
        )
        assert data[AlphaESSNames.ElectricVehiclePowerOne] == 7000
        assert AlphaESSNames.ElectricVehiclePowerTwo not in data

    def test_instantaneous_zero_is_a_real_reading(self, parser):
        data = parser.parse_power_data({"soc": 0})
        assert data[AlphaESSNames.BatterySOC] == 0
        assert AlphaESSNames.StateOfCharge not in data


class TestParseEvData:
    @pytest.mark.parametrize(("raw", "expected"), [
        ("10", 10), (0, 0), (-1, None), ("N/A", None), (True, None),
        ("NaN", None), ("inf", None), (10**400, None),
    ])
    def test_household_current(self, parser, raw, expected):
        assert parser.ev_current({"currentsetting": raw}) == expected

    @pytest.mark.parametrize(("payload", "expected"), [
        ([{"evchargerStatus": 0}], 0),
        ({"evchargerStatus": "3"}, 3),
        ([None, {"evchargerSn": "EV123", "evchargerStatus": 4}], 4),
        ([{"evchargerSn": "EV-other", "evchargerStatus": 3}], None),
        ([{"evchargerStatus": 2}, {"evchargerStatus": 3}], None),
        ([{"evchargerSn": "EV123", "evchargerStatus": 2},
          {"evchargerSn": "EV123", "evchargerStatus": 3}], None),
        ([], None),
        (["bad row"], None),
        ({"evchargerStatus": True}, None),
        ({"evchargerStatus": "invalid"}, None),
        ({}, None),
    ])
    def test_charger_status(self, parser, payload, expected):
        assert parser.parse_ev_status(payload, "EV123") == expected

    def test_list_payload(self, parser):
        data = parser.parse_ev_data(
            [{"evchargerSn": "EV123", "evchargerModel": "SMILE-EVCT11"}],
            {"EVStatus": {"evchargerStatus": 3}, "EVCurrent": {"currentsetting": 16}},
        )
        assert data[AlphaESSNames.evchargersn] == "EV123"
        assert data[AlphaESSNames.evchargerstatus] == 3
        assert data[AlphaESSNames.evcurrentsetting] == 16

    def test_empty(self, parser):
        assert parser.parse_ev_data(None, {}) == {}
        assert parser.parse_ev_data([], {}) == {}


class TestParseLocalIpData:
    @pytest.mark.parametrize("raw", [None, {}, {"status": None, "device_info": None}, {"status": [], "device_info": ""}])
    def test_empty(self, parser, raw):
        assert parser.parse_local_ip_data(raw) == {}

    @pytest.mark.parametrize("module", [0, "0", None])
    def test_connection_codes_come_from_status(self, parser, module):
        info = {} if module is None else {"ethmoudle": module, "g4moudle": module}
        parsed = parser.parse_local_ip_data({"status": {"ethstatus": -1, "g4status": -3}, "device_info": info})
        assert parsed[AlphaESSNames.ethernetModule] == -1
        assert parsed[AlphaESSNames.fourGModule] == -3

    def test_unsupported_modules_do_not_publish_connection_states(self, parser):
        parsed = parser.parse_local_ip_data({
            "status": {"serverstatus": 0, "wifistatus": 5, "ethstatus": 0, "g4status": 0},
            "device_info": {"ethmoudle": -1, "g4moudle": -1},
        })
        assert parsed[AlphaESSNames.wifiStatus] == 5
        assert parsed[AlphaESSNames.cloudConnectionStatus] == 0
        assert parsed[AlphaESSNames.ethernetModule] is None
        assert parsed[AlphaESSNames.fourGModule] is None

    def test_payload(self, parser):
        data = parser.parse_local_ip_data(
            {
                "ip": "192.168.1.50",
                "status": {"devstatus": 1, "wifistatus": 5},
                "device_info": {"sn": "AL1234", "sw": "1.2.3"},
            }
        )
        assert data[AlphaESSNames.localIP] == "192.168.1.50"
        assert data[AlphaESSNames.deviceStatus] == 1
        assert data[AlphaESSNames.wifiStatus] == 5
        assert data[AlphaESSNames.deviceSerialNumber] == "AL1234"
        assert data[AlphaESSNames.softwareVersion] == "1.2.3"
