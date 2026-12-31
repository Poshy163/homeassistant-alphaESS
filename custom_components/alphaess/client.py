"""Bound AlphaESS requests and keep binding credentials out of client logs."""

import asyncio
import hashlib
import logging
import time
from contextlib import asynccontextmanager
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp
from homeassistant.helpers.redact import async_redact_data
from homeassistant.util import dt as dt_util
from yarl import URL

from alphaess.alphaess import BASEURL, RETURN_CODES, UNDOCUMENTED_RETURN_CODES, AlphaESSApiError, alphaess

_LOGGER = logging.getLogger(__name__)

CLOUD_TIMEOUT = 15
LOCAL_TIMEOUT = 5

# Redact these on receipt, before any tracing or raw-response caching. Network
# settings used by diagnostic entities are separately redacted on export.
SECRET_FIELDS = frozenset({
    "AppID", "appId", "AppSecret", "appSecret", "checkCode", "check_code",
    "verificationCode", "verification_code", "key", "apn", "username", "password",
    "wifiPassword", "wifipassword", "wifipwd", "token", "access_token", "refresh_token",
})


def systems_by_serial(value: object) -> dict[str, dict[str, Any]] | None:
    """Validate the entire inventory before adding or retiring any inverter."""
    if not isinstance(value, list):
        return None
    systems = {}
    for row in value:
        serial = row.get("sysSn") if isinstance(row, dict) else None
        if not isinstance(serial, str) or not serial or serial != serial.strip():
            return None
        # Preserve discovery order for migrated IPs and the last row's metadata
        # for each serial, just as a normal poll does.
        systems[serial] = dict(row)
    if len(systems) != len(value):
        _LOGGER.warning("getESSList returned duplicate system serials")
    return systems  # An empty account is authoritative.


@asynccontextmanager
async def _cloud_request():
    """Bound a request, and report a silent timeout or unreadable reply as a failed request."""
    try:
        async with asyncio.timeout(CLOUD_TIMEOUT):
            yield
    except aiohttp.ClientError:
        raise  # Certificate errors are also ValueErrors.
    except TimeoutError:
        raise TimeoutError(f"no reply within {CLOUD_TIMEOUT}s") from None
    except (AttributeError, KeyError, ValueError, UnboundLocalError) as err:
        # In 0.0.21 both api_get and api_post reference an unassigned
        # json_response on HTTP 204, before we can inspect the envelope.
        raise aiohttp.ClientError(f"unreadable reply ({type(err).__name__})") from err


class AlphaESSRateLimited(aiohttp.ClientError):
    """A 429 with only the delay retained, never a binding URL or token."""

    def __init__(self, error: aiohttp.ClientResponseError) -> None:
        super().__init__("AlphaESS HTTP 429 rate limit")
        self.retry_after = self._retry_after_seconds((error.headers or {}).get("Retry-After", ""))

    @staticmethod
    def _retry_after_seconds(header: str) -> float:
        """Handle both Retry-After formats. The slow lane enforces the minimum."""
        value = header.strip()
        if value.isascii() and value.isdigit() and len(value) <= 10:
            return float(value)
        try:
            retry_at = parsedate_to_datetime(value)
            return max(0.0, (retry_at - dt_util.utcnow()).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return 0.0


class AlphaESSClient(alphaess):
    """Adapt the pinned client to Home Assistant's shared HTTP session."""

    async def api_get(self, path: str, json: Any = None) -> Any:
        """Bound the entire request, including reading the response body."""
        async with _cloud_request():
            return await super().api_get(path, json)

    async def api_post(self, path: str, json: Any) -> Any:
        """Bound writes without retrying a potentially accepted request."""
        async with _cloud_request():
            return await super().api_post(path, json)

    async def _signed_request(self, endpoint: str, data: dict[str, str]) -> dict[str, Any]:
        """Use the shared session for operations that 0.0.21 logs verbatim."""
        timestamp = str(int(time.time()))
        signature = hashlib.sha512(f"{self.appID}{self.appSecret}{timestamp}".encode("ascii")).hexdigest()
        headers = {"appId": self.appID, "timeStamp": timestamp, "sign": signature}
        get = endpoint != "bindSn"
        async with (
            _cloud_request(),
            self.session.request(
                "GET" if get else "POST",
                f"{BASEURL}/{endpoint}",
                params=data if get else None,
                json=None if get else data,
                headers=headers,
                ssl=self.verify_ssl,
                allow_redirects=False,
            ) as response,
        ):
            if response.status != 200:
                # Preserve HTTP 401 for the coordinator's reauthentication path.
                response.raise_for_status()
                raise aiohttp.ClientError(f"Unexpected HTTP {response.status} on {endpoint}")
            body = await response.json()
        if not isinstance(body, dict):
            raise aiohttp.ClientError(f"Invalid AlphaESS response on {endpoint}")
        return body

    async def getTimeChargeBySn(self, sysSn: str) -> dict[str, Any] | None:
        """Leave capability detection and retry decisions to the coordinator.

        A 6017 is common on systems using the legacy endpoints. The upstream
        wrapper logs it at ERROR with the full URL before raising the exception.
        """
        body = await self._signed_request("getTimeChargeBySn", {"sysSn": sysSn})
        code = body.get("code")
        message = body.get("msg") or body.get("info")
        # The periodic API also documents success through the info field.
        if code == 200 or (code is None and message == "Success"):
            return body.get("data")
        if type(code) is not int:
            raise aiohttp.ClientError("Invalid AlphaESS periodic schedule response")
        if self.raise_on_error:
            raise AlphaESSApiError(
                code, msg=message, expMsg=body.get("expMsg"),
                path=f"{BASEURL}/getTimeChargeBySn",
                description=RETURN_CODES.get(code) or UNDOCUMENTED_RETURN_CODES.get(code),
            )
        return None

    async def _bind_request(self, endpoint: str, data: dict[str, str]) -> None:
        """Omit code-bearing URLs, request bodies and untrusted response text."""
        try:
            body = await self._signed_request(endpoint, data)
        except (aiohttp.ClientError, ValueError, TimeoutError) as err:
            if isinstance(err, aiohttp.ClientResponseError) and err.status == 429:
                raise AlphaESSRateLimited(err) from None
            # aiohttp's errors can contain the full URL, including checkCode.
            raise aiohttp.ClientError("AlphaESS binding request failed") from None
        code = body.get("code")
        if type(code) is not int:
            raise aiohttp.ClientError("Invalid AlphaESS binding response")
        if code != 200:
            raise AlphaESSApiError(code, description=RETURN_CODES.get(code))

    async def getVerificationCode(self, sysSn: str, checkCode: str) -> None:
        """Request a verification email."""
        await self._bind_request("getVerificationCode", {"sysSn": sysSn, "checkCode": checkCode})

    async def bindSn(self, sysSn: str, code: str) -> None:
        """Bind the system identified by the verification code."""
        await self._bind_request("bindSn", {"sysSn": sysSn, "code": code})

    async def async_get_local_data(self, ip: str) -> dict[str, Any]:
        """Read independent logger resources without creating another session."""
        url = URL.build(scheme="http", host=ip, path="/config")

        async def read(command: str) -> dict[str, Any] | None:
            try:
                async with (
                    asyncio.timeout(LOCAL_TIMEOUT),
                    self.session.get(url, params={"command": command}, allow_redirects=False) as response,
                ):
                    if response.status != 200:
                        return None
                    data = await response.json(content_type=None)
            except (aiohttp.ClientError, TimeoutError, ValueError):
                return None
            return async_redact_data(data, SECRET_FIELDS) if isinstance(data, dict) else None

        status, info = await asyncio.gather(read("status"), read("devinfo"))
        return {"status": status, "device_info": info}
