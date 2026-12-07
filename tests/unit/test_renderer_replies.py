from datetime import timedelta

import pytest

from sonoplay.dlna.dlna_device import DlnaDevice, DlnaDeviceService
from sonoplay.dlna.renderer_replies import (
    PositionInfo,
    TransportChangeEvent,
    TransportInfo,
    mute_from_soap,
    volume_from_soap,
)
from sonoplay.dlna.xml import UPNP_AVT_SERVICE_TYPE, parse_xml


def test_position_reply_parses_times_and_uri() -> None:
    reply = PositionInfo.from_soap({"TrackURI": "http://pms/a.flac", "RelTime": "0:01:05", "TrackDuration": "0:03:00"})

    assert reply == PositionInfo(
        track_uri="http://pms/a.flac", elapsed=timedelta(minutes=1, seconds=5), track_duration=timedelta(minutes=3)
    )


def test_position_reply_without_times_reads_as_zero() -> None:
    reply = PositionInfo.from_soap({"RelTime": "NOT_IMPLEMENTED"})

    assert (reply.track_uri, reply.elapsed, reply.track_duration) == (None, timedelta(0), timedelta(0))


def test_empty_transport_state_reads_as_unknown() -> None:
    assert TransportInfo.from_soap({"CurrentTransportState": ""}).state is None


@pytest.mark.parametrize(("reported", "expected"), [("37", 37), ("loud", None), (None, None)])
def test_volume_reply_is_an_int_or_unknown(reported: str | None, expected: int | None) -> None:
    assert volume_from_soap({"CurrentVolume": reported}) == expected


@pytest.mark.parametrize(("reported", "expected"), [("1", True), ("TRUE", True), ("0", False), (None, None)])
def test_mute_reply_accepts_each_upnp_boolean_form(reported: str | None, expected: bool | None) -> None:
    assert mute_from_soap({"CurrentMute": reported}) is expected


def _notify(*properties: str) -> bytes:
    body = "".join(f"<e:property>{p}</e:property>" for p in properties)
    return f'<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">{body}</e:propertyset>'.encode()


LAST_CHANGE = (
    "<LastChange>&lt;Event xmlns=&quot;urn:schemas-upnp-org:metadata-1-0/AVT/&quot;&gt;"
    "&lt;InstanceID val=&quot;0&quot;&gt;&lt;TransportState val=&quot;PAUSED_PLAYBACK&quot;/&gt;"
    "&lt;/InstanceID&gt;&lt;/Event&gt;</LastChange>"
)


def test_notify_finds_last_change_among_other_properties() -> None:
    event = TransportChangeEvent.from_notify(parse_xml(_notify("<Volume>10</Volume>", LAST_CHANGE)))

    assert event == TransportChangeEvent(state="PAUSED_PLAYBACK", uri="", position="")


def test_notify_without_last_change_is_ignored() -> None:
    assert TransportChangeEvent.from_notify(parse_xml(_notify("<Volume>10</Volume>"))) is None


class _SoapReply:
    def __init__(self, xml: str) -> None:
        self.status = 200
        self.ok = True
        self._xml = xml

    async def text(self) -> str:
        return self._xml

    async def __aenter__(self) -> "_SoapReply":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


class _ClientReplying:
    def __init__(self, xml: str) -> None:
        self._xml = xml

    def post(self, url: str, **kwargs: object) -> _SoapReply:
        return _SoapReply(self._xml)


def _service() -> DlnaDeviceService:
    device = DlnaDevice("http://10.0.0.5:1400/description.xml")
    device.name = "Renderer"
    service = DlnaDeviceService({"serviceType": UPNP_AVT_SERVICE_TYPE, "controlURL": "/ctl"}, device)
    service._spec_info = {"scpd": {"actionList": {"action": {"name": "GetPositionInfo"}}}}
    return service


def _envelope(body: str) -> str:
    return f'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>{body}</s:Body></s:Envelope>'


async def test_reply_missing_the_action_response_is_no_reply() -> None:
    unknown_namespace_reply = _envelope(
        '<u:GetPositionInfoResponse xmlns:u="urn:schemas-upnp-org:service:AVTransport:3"><TrackURI>x</TrackURI>'
        "</u:GetPositionInfoResponse>"
    )

    assert await _service().control("GetPositionInfo", {}, client=_ClientReplying(unknown_namespace_reply)) is None


async def test_empty_action_response_is_an_empty_reply() -> None:
    empty_reply = _envelope(f'<u:GetPositionInfoResponse xmlns:u="{UPNP_AVT_SERVICE_TYPE}"/>')

    assert await _service().control("GetPositionInfo", {}, client=_ClientReplying(empty_reply)) is not None
