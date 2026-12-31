"""Exercise the Home Assistant HTTP adapter without reaching any system."""

import asyncio
import hashlib
import json
import logging
import ssl
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from alphaess.alphaess import BASEURL, AlphaESSApiError, alphaess
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.redact import REDACTED

from custom_components.alphaess import client as client_module
from custom_components.alphaess.client import AlphaESSClient
from custom_components.alphaess.diagnostics import async_get_config_entry_diagnostics
from custom_components.alphaess.snapshot import build_raw_snapshot

from .conftest import FakeEntry

SECRET = "sentinel-never-print"
SERIAL = "INVERTER123"


@pytest.fixture
def client():
    return AlphaESSClient(
        "app", "secret", session=MagicMock(), ipaddress="192.0.2.1",
        verify_ssl=False, raise_on_error=True,
    )


def _response(body, *, status=200):
    ctx = MagicMock()
    reply = ctx.__aenter__.return_value
    reply.status = status
    reply.raise_for_status = MagicMock()
    reply.json = AsyncMock(return_value=body)
    return ctx


@pytest.mark.parametrize("method", ["api_get", "api_post"])
async def test_cloud_transport_is_bounded_and_does_not_retry(client, method, monkeypatch):
    transport = AsyncMock(return_value={"test": "response"})
    monkeypatch.setattr(alphaess, method, transport)
    assert await getattr(client, method)("url", {}) == {"test": "response"}
    transport.assert_awaited_once_with("url", {})

    async def hang(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(client_module, "CLOUD_TIMEOUT", 0)
    transport.side_effect = hang
    with pytest.raises(TimeoutError, match="no reply within 0s"):
        await getattr(client, method)("url", {})
    assert transport.await_count == 2


@pytest.mark.parametrize("body", [None, [], {"code": 200}, ValueError("not JSON")])
async def test_unreadable_reply_is_an_ordinary_request_failure(client, body):
    """The library raises a bare AttributeError or KeyError for an empty or odd HTTP 200."""
    client.session.get.return_value = _response(None)
    client.session.get.return_value.__aenter__.return_value.json.side_effect = [body]
    with pytest.raises(aiohttp.ClientError, match="unreadable reply"):
        await client.getESSList()


async def test_http_204_during_write_is_an_uncertain_response_without_replay(client):
    response = _response(None, status=204).__aenter__.return_value
    client.session.post = AsyncMock(return_value=response)
    with pytest.raises(aiohttp.ClientError, match="unreadable reply"):
        await client.api_post("https://example.invalid", {})
    client.session.post.assert_awaited_once()


async def test_certificate_error_keeps_its_own_type_and_reason(client):
    error = aiohttp.ClientConnectorCertificateError(MagicMock(), ssl.SSLCertVerificationError("expired"))
    client.session.get.side_effect = error
    with pytest.raises(aiohttp.ClientConnectorCertificateError) as caught:
        await client.getESSList()
    assert caught.value is error


@pytest.mark.parametrize(
    ("method", "verb", "field"),
    [("getVerificationCode", "GET", "checkCode"), ("bindSn", "POST", "code")],
)
async def test_secret_request_preserves_protocol_and_has_no_debug_output(client, method, verb, field, caplog):
    client.session.request.return_value = _response({"code": 200, "data": SECRET})
    with caplog.at_level(logging.DEBUG):
        assert await getattr(client, method)(SERIAL, SECRET) is None
    assert SECRET not in caplog.text
    call = client.session.request.call_args
    assert call.args == (verb, f"{BASEURL}/{method}")
    assert call.kwargs["params" if verb == "GET" else "json"] == {"sysSn": SERIAL, field: SECRET}
    assert call.kwargs["ssl"] is False
    assert call.kwargs["allow_redirects"] is False
    headers = call.kwargs["headers"]
    assert headers["appId"] == "app"
    assert headers["sign"] == hashlib.sha512(f"appsecret{headers['timeStamp']}".encode()).hexdigest()


async def test_api_rejection_preserves_only_the_return_code_and_known_explanation(client):
    client.session.request.return_value = _response({"code": 6003, "msg": SECRET, "expMsg": SECRET})
    with pytest.raises(AlphaESSApiError) as err:
        await client.bindSn(SERIAL, SECRET)
    assert err.value.code == 6003
    assert SECRET not in str(err.value)


@pytest.mark.parametrize("body,status", [(None, 200), ({"code": "200"}, 200), ({}, 302), ({}, 500)])
async def test_invalid_binding_response_is_not_success(client, body, status):
    client.session.request.return_value = _response(body, status=status)
    with pytest.raises(aiohttp.ClientError):
        await client.bindSn(SERIAL, SECRET)


async def test_url_in_transport_error_is_never_exposed(client):
    client.session.request.side_effect = aiohttp.ClientError(f"?checkCode={SECRET}")
    with pytest.raises(aiohttp.ClientError) as err:
        await client.getVerificationCode(SERIAL, SECRET)
    assert SECRET not in str(err.value)
    assert err.value.__suppress_context__


@pytest.mark.parametrize("envelope", [{"code": 200}, {"msg": "Success"}, {"info": "Success"}])
@pytest.mark.parametrize("data", [None, {"executeCycleType": None}, {"executeCycleType": 1}])
async def test_periodic_get_preserves_successful_payloads(client, envelope, data):
    client.session.request.return_value = _response({**envelope, "data": data})
    assert await client.getTimeChargeBySn(SERIAL) == data
    call = client.session.request.call_args
    assert call.args == ("GET", f"{BASEURL}/getTimeChargeBySn")
    assert call.kwargs["params"] == {"sysSn": SERIAL}
    assert call.kwargs["json"] is None


@pytest.mark.parametrize("code", [6017, 6007, 6053, 10001, 7999])
async def test_periodic_rejection_is_structured_without_logging_or_echoing_the_url(client, code, caplog):
    client.session.request.return_value = _response({"code": code, "info": "Refused", "expMsg": "More detail"})
    with caplog.at_level(logging.DEBUG), pytest.raises(AlphaESSApiError) as err:
        await client.getTimeChargeBySn(SERIAL)
    assert err.value.code == code
    assert err.value.msg == "Refused"
    assert err.value.expMsg == "More detail"
    assert SERIAL not in str(err.value)
    assert not caplog.records
    if code == 6017:
        assert err.value.description == "No operation permissions"
    client.raise_on_error = False
    assert await client.getTimeChargeBySn(SERIAL) is None


async def test_periodic_get_preserves_coordinator_retry_and_permission_fallback(client, make_coordinator, caplog):
    coordinator = make_coordinator()
    coordinator.api = client
    client.session.request.side_effect = [_response({"code": 6053}), _response({"code": 6017})]
    assert await coordinator.async_probe_periodic_readable(SERIAL) is False
    assert client.session.request.call_count == 2
    assert coordinator._fast_api_lane is False
    assert coordinator.is_legacy_backup_active(SERIAL)
    assert not caplog.records


@pytest.mark.parametrize("http_status", [200, 401])
async def test_periodic_auth_errors_reach_reauth(client, make_coordinator, http_status):
    coordinator = make_coordinator()
    coordinator.api = client
    ctx = _response({"code": 6007}, status=http_status)
    ctx.__aenter__.return_value.raise_for_status.side_effect = aiohttp.ClientResponseError(
        request_info=MagicMock(), history=(), status=http_status,
    )
    client.session.request.return_value = ctx
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator.async_probe_periodic_readable(SERIAL)


async def test_malformed_schedule_and_transport_failure_are_not_permission_denials(client):
    client.session.request.side_effect = [_response({}), TimeoutError()]
    with pytest.raises(aiohttp.ClientError):
        await client.getTimeChargeBySn(SERIAL)
    with pytest.raises(TimeoutError):
        await client.getTimeChargeBySn(SERIAL)


async def test_shared_session_local_data_has_no_credentials(client):
    client.session.get.side_effect = [
        _response({"devstatus": 1, "wifipwd": SECRET}),
        _response({"sw": "v1", "key": SECRET, "password": SECRET, "username": SECRET, "apn": SECRET}),
    ]
    result = await client.async_get_local_data("192.0.2.1")
    assert SECRET not in json.dumps(result)
    assert result["device_info"]["sw"] == "v1"
    assert result["status"]["devstatus"] == 1
    assert [call.kwargs["params"]["command"] for call in client.session.get.call_args_list] == ["status", "devinfo"]
    for call in client.session.get.call_args_list:
        assert str(call.args[0]) == "http://192.0.2.1/config"
        assert call.kwargs["allow_redirects"] is False
    client.session.close.assert_not_called()


async def test_concurrent_loggers_never_change_the_shared_address(client):
    def resource(url, *, params, **kwargs):
        return _response({params["command"]: url.host})

    client.session.get.side_effect = resource
    addresses = ("192.0.2.2", "2001:db8::2")
    results = await asyncio.gather(*(client.async_get_local_data(ip) for ip in addresses))
    assert results == [{"status": {"status": ip}, "device_info": {"devinfo": ip}} for ip in addresses]
    assert client.ipaddress == "192.0.2.1"


@pytest.mark.parametrize("bad", [_response({}, status=404), _response([]), TimeoutError(), ValueError()])
async def test_one_bad_local_resource_does_not_hide_the_other(client, bad):
    client.session.get.side_effect = [bad, _response({"sw": "v1"})]
    assert await client.async_get_local_data("192.0.2.1") == {"status": None, "device_info": {"sw": "v1"}}


async def test_local_timeout_covers_the_body(client, monkeypatch):
    monkeypatch.setattr(client_module, "LOCAL_TIMEOUT", 0)
    stalled = _response({})
    client.session.get.side_effect = [stalled, _response({"sw": "v1"})]

    # Simulate a peer that returns the headers but never finishes the response.
    async def hang(**kwargs):
        await asyncio.Event().wait()

    stalled.__aenter__.return_value.json.side_effect = hang
    assert await client.async_get_local_data("192.0.2.1") == {"status": None, "device_info": {"sw": "v1"}}


@pytest.mark.parametrize("method", ["getVerificationCode", "bindSn"])
@pytest.mark.parametrize("outcome", ["success", "retry", "rejection", "transport"])
async def test_gate_never_logs_or_caches_binding_credentials(
    method, outcome, make_coordinator, mock_api, caplog
):
    coordinator = make_coordinator()
    endpoint = getattr(mock_api, method)
    error = AlphaESSApiError(6004, expMsg=SECRET, path=f"?checkCode={SECRET}")
    endpoint.side_effect = {
        "success": [{"code": SECRET}],
        "retry": [AlphaESSApiError(6053), SECRET],
        "rejection": [error],
        "transport": [TimeoutError(SECRET)],
    }[outcome]
    with caplog.at_level(logging.DEBUG):
        if outcome in ("rejection", "transport"):
            with pytest.raises((AlphaESSApiError, TimeoutError)):
                await coordinator._call_cloud_api(endpoint, SERIAL, SECRET)
        else:
            await coordinator._call_cloud_api(endpoint, SERIAL, SECRET)
    assert SECRET not in caplog.text
    assert SECRET not in json.dumps(coordinator.raw_responses())
    assert SECRET not in json.dumps(build_raw_snapshot(FakeEntry(), coordinator, version="test"))


async def test_no_local_credentials_in_parsed_data_cache_or_downloads(make_coordinator, mock_hass):
    coordinator = make_coordinator()
    local = {"status": {"devstatus": 1}, "device_info": {"key": SECRET, "username": SECRET, "password": SECRET}}
    coordinator._record_local_raw(SERIAL, "192.0.2.1", local)
    coordinator.data = {SERIAL: coordinator.parser.parse_local_ip_data(local)}
    coordinator.data[SERIAL]["Last Successful Power Update"] = datetime(2026, 12, 15, tzinfo=UTC)
    assert SECRET not in repr(coordinator.data)
    assert SECRET not in json.dumps(coordinator.raw_responses())
    assert coordinator.raw_responses()[SERIAL]["getIPData"]["response"]["device_info"]["key"] == REDACTED
    entry = FakeEntry(options={"_migrated_ip": SECRET, "nested": {"token": SECRET}})
    entry.runtime_data = coordinator
    assert SECRET not in json.dumps(await async_get_config_entry_diagnostics(mock_hass, entry))
    assert SECRET not in json.dumps(build_raw_snapshot(entry, coordinator, version="test"))


async def test_binding_http_limit_preserves_delay_and_masks_secret(client, make_coordinator, caplog):
    coordinator = make_coordinator()
    coordinator.api = client
    client.session.request.side_effect = aiohttp.ClientResponseError(
        request_info=MagicMock(real_url=f"https://example.invalid/?checkCode={SECRET}"),
        history=(), status=429, headers={"Retry-After": "50"},
    )
    with pytest.raises(client_module.AlphaESSRateLimited) as err:
        await coordinator.async_request_verification_code(SERIAL, SECRET)
    assert err.value.retry_after == 50
    assert not coordinator.api_diagnostics()["fast_api_lane"]
    assert SECRET not in str(err.value) + caplog.text + str(coordinator.raw_responses())
    assert client.session.request.call_count == 1
