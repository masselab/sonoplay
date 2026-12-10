from dataclasses import replace
from datetime import timedelta
from typing import Self
from unittest.mock import patch

from aiohttp import ClientConnectionError, ClientTimeout
from dlna_factories import make_dlna_device
import pytest

from sonoplay.core.ids import LocationUrl
from sonoplay.dlna import dlna_device
from sonoplay.dlna.dlna_device import DlnaDevice, DlnaDeviceService, ServerErrorException
from sonoplay.dlna.quirks import get_device_quirks
from sonoplay.dlna.xml import UPNP_AVT_SERVICE_TYPE, UPNP_RC_SERVICE_TYPE, parse_timedelta

LOCATION = "http://10.0.0.5:1400/description.xml"

NESTED_RENDERER_DESCRIPTION = """<?xml version="1.0"?>
<root xmlns="urn:schemas-upnp-org:device-1-0">
  <device>
    <friendlyName>Living Room</friendlyName>
    <manufacturer>Acme</manufacturer>
    <UDN>uuid:abc-123</UDN>
    <serviceList><service><serviceType>urn:schemas-upnp-org:service:DeviceProperties:1</serviceType></service></serviceList>
    <deviceList>
      <device>
        <friendlyName>Living Room Media Renderer</friendlyName>
        <serviceList>
          <service>
            <serviceType>urn:schemas-upnp-org:service:avtransport:2</serviceType>
            <controlURL>/avt</controlURL><SCPDURL>/avt.xml</SCPDURL>
          </service>
          <service>
            <serviceType>urn:schemas-upnp-org:service:RenderingControl:1</serviceType>
            <controlURL>/rc</controlURL><SCPDURL>/rc.xml</SCPDURL>
          </service>
        </serviceList>
      </device>
    </deviceList>
  </device>
</root>"""

EMPTY_SCPD = "<scpd><actionList/><serviceStateTable/></scpd>"
POSITION_REPLY = (
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
    f'<u:GetPositionInfoResponse xmlns:u="{UPNP_AVT_SERVICE_TYPE}"><Track>1</Track></u:GetPositionInfoResponse>'
    "</s:Body></s:Envelope>"
)


class _Reply:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self.ok = status < 400
        self._body = body

    async def text(self) -> str:
        return self._body

    def raise_for_status(self) -> None:
        return None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


class _DescriptionServer:
    def get(self, url: str, **kwargs: object) -> _Reply:
        return _Reply(200, NESTED_RENDERER_DESCRIPTION if url == LOCATION else EMPTY_SCPD)


class _ScriptedClient:
    def __init__(self, *outcomes: _Reply | Exception) -> None:
        self._outcomes = list(outcomes)
        self.posts = 0

    def post(self, url: str, **kwargs: object) -> _Reply:
        self.posts += 1
        self.last_timeout = kwargs.get("timeout")
        outcome = self._outcomes.pop(0) if len(self._outcomes) > 1 else self._outcomes[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dlna_device, "RETRY_DELAY_SECONDS", 0)


def _position_service() -> DlnaDeviceService:
    return make_dlna_device(LOCATION, av_transport_actions=("GetPositionInfo",)).av_transport


async def test_renderer_services_are_found_in_a_nested_device_and_normalized() -> None:
    with patch.object(dlna_device, "http_session", return_value=_DescriptionServer()):
        device = await DlnaDevice.load(LocationUrl(LOCATION))

    assert device.uuid == "abc-123"
    assert device.name == "Living Room Media Renderer"
    assert device.ip == "10.0.0.5"
    assert {UPNP_AVT_SERVICE_TYPE, UPNP_RC_SERVICE_TYPE} <= set(device.services)
    assert device.services[UPNP_AVT_SERVICE_TYPE].control_url == "http://10.0.0.5:1400/avt"


async def test_control_retries_a_dropped_connection_then_returns_the_reply() -> None:
    service = _position_service()
    client = _ScriptedClient(ClientConnectionError("reset"), _Reply(200, POSITION_REPLY))

    reply = await service.control("GetPositionInfo", {}, client=client)

    assert reply is not None
    assert client.posts == 2
    assert service.device.repeat_error_count == 0


async def test_control_uses_the_device_control_timeout_quirk() -> None:
    service = _position_service()
    client = _ScriptedClient(_Reply(200, POSITION_REPLY))
    resolved = replace(get_device_quirks(service.device), control_timeout=3.0)

    with patch.object(dlna_device, "get_device_quirks", return_value=resolved):
        await service.control("GetPositionInfo", {}, client=client)

    assert client.last_timeout == ClientTimeout(total=3.0)


async def test_control_gives_up_after_max_retries_and_counts_one_connection_failure() -> None:
    service = _position_service()
    client = _ScriptedClient(ClientConnectionError("unreachable"))

    with pytest.raises(ClientConnectionError):
        await service.control("GetPositionInfo", {}, client=client)

    assert client.posts == dlna_device.MAX_RETRIES
    assert service.device.repeat_error_count == 1


async def test_server_errors_are_retried_but_do_not_count_as_connection_failures() -> None:
    service = _position_service()
    client = _ScriptedClient(_Reply(503, "busy"))

    with pytest.raises(ServerErrorException):
        await service.control("GetPositionInfo", {}, client=client)

    assert client.posts == dlna_device.MAX_RETRIES
    assert service.device.repeat_error_count == 0


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        ("0:03:25", timedelta(minutes=3, seconds=25)),
        ("01:02:03.500", timedelta(hours=1, minutes=2, seconds=3)),
        ("NOT_IMPLEMENTED", timedelta(0)),
        (None, timedelta(0)),
        ("garbage.123", timedelta(0)),
    ],
)
def test_upnp_times_parse_to_whole_seconds(reported: str | None, expected: timedelta) -> None:
    assert parse_timedelta(reported) == expected
