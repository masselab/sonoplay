import asyncio
import logging
from typing import Self
from unittest.mock import AsyncMock, patch

import pytest

from sonoplay.core.ids import LocationUrl, location_host, parse_sid
from sonoplay.dlna import dlna_device
from sonoplay.dlna.discover import DlnaDiscover, SsdpDiscoveryProtocol
from sonoplay.dlna.dlna_device import DlnaDevice
from sonoplay.dlna.renderer_replies import (
    ActionResponse,
    MissingResponseElement,
    UnreadableReply,
    UpnpFault,
    parse_soap_reply,
)
from sonoplay.dlna.upnp_documents import (
    MISSING_IDENTITY_MESSAGE,
    ActionSpec,
    NotARendererError,
    VolumeRange,
    parse_device_description,
    parse_service_spec,
)
from sonoplay.dlna.virtual.store import capability_signature
from sonoplay.dlna.xml import UPNP_AVT_SERVICE_TYPE, UPNP_RC_SERVICE_TYPE

LOCATION = LocationUrl("http://10.0.0.5:1400/xml/description.xml")

RENDERER_DESCRIPTION = """<?xml version="1.0"?>
<root xmlns="urn:schemas-upnp-org:device-1-0" xmlns:dlna="urn:schemas-dlna-org:device-1-0">
  <device>
    <friendlyName>Living Room</friendlyName>
    <manufacturer>Sonos, Inc.</manufacturer>
    <modelName>Sonos One</modelName>
    <dlna:X_DLNADOC>DMR-1.50</dlna:X_DLNADOC>
    <UDN>uuid:RINCON_000E58123456</UDN>
    <serviceList>
      <service><serviceType>urn:schemas-upnp-org:service:DeviceProperties:1</serviceType></service>
      <service><serviceType></serviceType></service>
    </serviceList>
    <deviceList>
      <device>
        <friendlyName>Living Room Media Renderer</friendlyName>
        <serviceList>
          <service>
            <serviceType>urn:schemas-upnp-org:service:avtransport:2</serviceType>
            <controlURL>/avt/control</controlURL>
            <eventSubURL>/avt/event</eventSubURL>
            <SCPDURL>/avt.xml</SCPDURL>
          </service>
          <service>
            <serviceType>urn:schemas-upnp-org:service:RenderingControl:1</serviceType>
            <controlURL>/rc/control</controlURL>
            <SCPDURL>/rc.xml</SCPDURL>
          </service>
        </serviceList>
      </device>
      <device>
        <friendlyName>Second Renderer</friendlyName>
        <serviceList>
          <service>
            <serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>
            <controlURL>/second/control</controlURL>
          </service>
        </serviceList>
      </device>
    </deviceList>
  </device>
</root>"""

MEDIA_SERVER_DESCRIPTION = """<root xmlns="urn:schemas-upnp-org:device-1-0"><device>
  <friendlyName>NAS</friendlyName><UDN>uuid:nas-1</UDN>
  <serviceList><service><serviceType>urn:schemas-upnp-org:service:ContentDirectory:1</serviceType></service>
  </serviceList></device></root>"""

RENDERING_CONTROL_SCPD = """<?xml version="1.0"?>
<scpd xmlns="urn:schemas-upnp-org:service-1-0">
  <actionList>
    <action><name>GetVolume</name><argumentList>
      <argument><name>InstanceID</name></argument><argument><name>Channel</name></argument>
    </argumentList></action>
    <action><name>SetVolume</name></action>
    <action><name></name></action>
  </actionList>
  <serviceStateTable>
    <stateVariable><name>Mute</name></stateVariable>
    <stateVariable><name>Volume</name>
      <allowedValueRange><minimum>0</minimum><maximum>60</maximum><step>2</step></allowedValueRange>
    </stateVariable>
  </serviceStateTable>
</scpd>"""


def _envelope(body: str) -> str:
    return f'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>{body}</s:Body></s:Envelope>'


def _fault(detail: str) -> str:
    return _envelope(f"<s:Fault><faultcode>s:Client</faultcode><faultstring>UPnPError</faultstring>{detail}</s:Fault>")


def test_device_description_keeps_depth_first_first_wins_services_and_the_renderer_name() -> None:
    description = parse_device_description(RENDERER_DESCRIPTION, LOCATION)

    assert description.friendly_name == "Living Room Media Renderer"
    assert description.udn == "RINCON_000E58123456"
    assert description.manufacturer == "Sonos, Inc."
    assert list(description.services) == [
        "urn:schemas-upnp-org:service:DeviceProperties:1",
        UPNP_AVT_SERVICE_TYPE,
        UPNP_RC_SERVICE_TYPE,
    ]
    avt = description.services[UPNP_AVT_SERVICE_TYPE]
    assert avt.service_type == "urn:schemas-upnp-org:service:avtransport:2"
    assert avt.control_url == "http://10.0.0.5:1400/avt/control"
    assert avt.event_url == "http://10.0.0.5:1400/avt/event"
    assert description.services[UPNP_RC_SERVICE_TYPE].event_url == LOCATION
    assert description.fingerprint.model_dump(by_alias=True, exclude_none=True) == {"modelName": "Sonos One"}
    assert description.av_transport == avt
    assert description.rendering_control == description.services[UPNP_RC_SERVICE_TYPE]


def test_device_description_without_model_description_uses_the_product_name() -> None:
    description = parse_device_description(RENDERER_DESCRIPTION, LOCATION)

    assert description.model == dlna_device.settings.product


@pytest.mark.parametrize(
    ("xml", "message"),
    [
        ("<root><specVersion/></root>", MISSING_IDENTITY_MESSAGE),
        ("<root><device><friendlyName>Box</friendlyName></device></root>", MISSING_IDENTITY_MESSAGE),
        (
            MEDIA_SERVER_DESCRIPTION,
            f"NAS is not a media renderer (missing {UPNP_AVT_SERVICE_TYPE}, {UPNP_RC_SERVICE_TYPE})",
        ),
    ],
)
def test_device_description_that_is_not_a_renderer_is_rejected(xml: str, message: str) -> None:
    with pytest.raises(NotARendererError) as rejected:
        parse_device_description(xml, LOCATION)

    assert str(rejected.value) == message


def test_service_spec_keeps_named_actions_and_the_volume_range() -> None:
    spec = parse_service_spec(RENDERING_CONTROL_SCPD)

    assert spec.actions == {
        "GetVolume": ActionSpec(name="GetVolume", argument_names=("InstanceID", "Channel")),
        "SetVolume": ActionSpec(name="SetVolume", argument_names=()),
    }
    assert spec.volume_range == VolumeRange(minimum=0, maximum=60, step=2)


def test_service_spec_without_a_volume_range_uses_the_default_range() -> None:
    assert parse_service_spec("<scpd><actionList/></scpd>").volume_range == VolumeRange()


def test_unreadable_volume_range_falls_back_to_the_default_range(caplog: pytest.LogCaptureFixture) -> None:
    scpd = RENDERING_CONTROL_SCPD.replace("<maximum>60</maximum>", "<maximum>loud</maximum>")

    with caplog.at_level(logging.ERROR):
        spec = parse_service_spec(scpd)

    assert spec.volume_range == VolumeRange()
    assert "Unexpected error parsing volume range" in caplog.text


@pytest.mark.parametrize(
    ("xml", "expected"),
    [
        (
            _envelope(
                f'<u:GetVolumeResponse xmlns:u="{UPNP_RC_SERVICE_TYPE}"><CurrentVolume>12</CurrentVolume>'
                "<Empty/></u:GetVolumeResponse>"
            ),
            ActionResponse(out_args={"CurrentVolume": "12"}),
        ),
        (_envelope(f'<u:GetVolumeResponse xmlns:u="{UPNP_RC_SERVICE_TYPE}"/>'), ActionResponse(out_args={})),
        (
            _fault(
                '<detail><UPnPError xmlns="urn:schemas-upnp-org:control-1-0"><errorCode>716</errorCode>'
                "<errorDescription>Resource Not Found</errorDescription></UPnPError></detail>"
            ),
            UpnpFault(message="UPnP error 716: Resource Not Found", reported_in_error_description=True),
        ),
        (
            _fault(
                '<detail><UPnPError xmlns="urn:schemas-upnp-org:control-1-0"><errorCode>501</errorCode>'
                "</UPnPError></detail>"
            ),
            UpnpFault(message="UPnP error 501: None", reported_in_error_description=False),
        ),
        (_fault(""), UpnpFault(message="SOAP Fault: UPnPError", reported_in_error_description=False)),
        (_envelope("<Other/>"), MissingResponseElement()),
    ],
)
def test_soap_reply_is_parsed_into_one_reply_kind(xml: str, expected: object) -> None:
    assert parse_soap_reply("GetVolume", xml) == expected


def test_unparseable_soap_reply_is_unreadable() -> None:
    assert isinstance(parse_soap_reply("GetVolume", "<s:Envelope"), UnreadableReply)


@pytest.mark.parametrize(
    ("raw", "expected"), [("uuid:sub-1", "uuid:sub-1"), (" uuid:sub-1 ", "uuid:sub-1"), ("", None), (None, None)]
)
def test_parse_sid(raw: str | None, expected: str | None) -> None:
    assert parse_sid(raw) == expected


def test_location_host_is_the_hostname_of_the_location() -> None:
    assert location_host(LOCATION) == "10.0.0.5"


class _Reply:
    def __init__(self, status: int, body: str) -> None:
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


class _Http:
    def __init__(self, description: _Reply) -> None:
        self._description = description

    def get(self, url: str, **kwargs: object) -> _Reply:
        return self._description if url == LOCATION else _Reply(200, RENDERING_CONTROL_SCPD)


async def test_load_builds_a_device_with_required_renderer_services_and_specs() -> None:
    with patch.object(dlna_device, "http_session", return_value=_Http(_Reply(200, RENDERER_DESCRIPTION))):
        device = await DlnaDevice.load(LOCATION)

    assert device.ip == "10.0.0.5"
    assert device.uuid == "RINCON_000E58123456"
    assert device.av_transport is device.services[UPNP_AVT_SERVICE_TYPE]
    assert device.rendering_control.control_url == "http://10.0.0.5:1400/rc/control"
    assert (device.volume_min, device.volume_max, device.volume_step) == (0, 60, 2)
    assert "GetVolume" in device.rendering_control.spec.actions


async def test_load_of_an_unreachable_description_is_not_a_renderer() -> None:
    with (
        patch.object(dlna_device, "http_session", return_value=_Http(_Reply(404, ""))),
        pytest.raises(NotARendererError, match=MISSING_IDENTITY_MESSAGE),
    ):
        await DlnaDevice.load(LOCATION)


async def test_capability_signature_is_unchanged_by_the_typed_description() -> None:
    with patch.object(dlna_device, "http_session", return_value=_Http(_Reply(200, RENDERER_DESCRIPTION))):
        device = await DlnaDevice.load(LOCATION)

    assert capability_signature(device) == "36f4443128a15a578df92cc211fa5a68"


@pytest.mark.parametrize(
    "datagram",
    [
        b"HTTP/1.1 200 OK\r\nLOCATION: /relative/description.xml\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nLOCATION: ftp://10.0.0.5/description.xml\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nST: upnp:rootdevice\r\n\r\n",
    ],
)
async def test_ssdp_announcement_without_a_usable_location_is_dropped(datagram: bytes) -> None:
    discover = DlnaDiscover(AsyncMock())
    protocol = SsdpDiscoveryProtocol(discover)

    protocol.datagram_received(datagram, ("10.0.0.5", 1900))
    await asyncio.sleep(0)

    discover.new_device_callback.assert_not_awaited()


async def test_ssdp_announcement_with_a_location_reaches_discovery() -> None:
    discover = DlnaDiscover(AsyncMock())
    protocol = SsdpDiscoveryProtocol(discover)

    protocol.datagram_received(b"HTTP/1.1 200 OK\r\nLocation: http://10.0.0.5:1400/d.xml\r\n\r\n", ("10.0.0.5", 1900))
    await asyncio.sleep(0)

    discover.new_device_callback.assert_awaited_once_with("http://10.0.0.5:1400/d.xml")
