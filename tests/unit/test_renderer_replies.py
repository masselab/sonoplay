import pytest

from sonoplay.core.ids import TrackUri, parse_track_uri
from sonoplay.dlna.dlna_device import DlnaDevice, DlnaDeviceService
from sonoplay.dlna.renderer_replies import (
    PositionInfo,
    TransportChangeEvent,
    TransportInfo,
    mute_from_soap,
    play_allowed_from_soap,
    volume_from_soap,
)
from sonoplay.dlna.transport_state import TransportState, parse_transport_state
from sonoplay.dlna.xml import UPNP_AVT_SERVICE_TYPE, parse_xml


def test_position_reply_parses_times_to_ms_and_uri() -> None:
    reply = PositionInfo.from_soap({"TrackURI": "http://pms/a.flac", "RelTime": "0:01:05", "TrackDuration": "0:03:00"})

    assert reply == PositionInfo(track_uri=TrackUri("http://pms/a.flac"), elapsed_ms=65000, track_duration_ms=180000)


def test_position_reply_without_times_reads_as_zero() -> None:
    reply = PositionInfo.from_soap({"RelTime": "NOT_IMPLEMENTED"})

    assert reply == PositionInfo(track_uri=None, elapsed_ms=0, track_duration_ms=0)


@pytest.mark.parametrize("reported", ["", "   "])
def test_position_reply_with_blank_track_uri_has_no_track(reported: str) -> None:
    assert PositionInfo.from_soap({"TrackURI": reported}).track_uri is None


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        ("PLAYING", TransportState.PLAYING),
        ("playing", TransportState.PLAYING),
        (" Paused_Playback ", TransportState.PAUSED_PLAYBACK),
        ("RECORDING", TransportState.RECORDING),
        ("PAUSED_RECORDING", TransportState.PAUSED_RECORDING),
    ],
)
def test_transport_reply_state_is_parsed_case_insensitively(reported: str, expected: TransportState) -> None:
    assert TransportInfo.from_soap({"CurrentTransportState": reported}) == TransportInfo(state=expected)


@pytest.mark.parametrize("reported", ["", "X_VENDOR_BUFFERING", None])
def test_transport_reply_without_a_known_state_is_dropped(reported: str | None) -> None:
    assert TransportInfo.from_soap({"CurrentTransportState": reported}) is None


@pytest.mark.parametrize(("reported", "expected"), [("37", 37), ("loud", None), (None, None)])
def test_volume_reply_is_an_int_or_unknown(reported: str | None, expected: int | None) -> None:
    assert volume_from_soap({"CurrentVolume": reported}) == expected


@pytest.mark.parametrize(("reported", "expected"), [("1", True), ("TRUE", True), ("0", False), (None, None)])
def test_mute_reply_accepts_each_upnp_boolean_form(reported: str | None, expected: bool | None) -> None:
    assert mute_from_soap({"CurrentMute": reported}) is expected


@pytest.mark.parametrize(
    ("reported", "expected"), [("Play,Stop,Seek", True), ("Stop,Seek", False), ("", False), (None, False)]
)
def test_transport_actions_reply_tells_whether_play_is_allowed(reported: str | None, expected: bool) -> None:
    assert play_allowed_from_soap({"Actions": reported}) is expected


def _notify(*properties: str) -> bytes:
    body = "".join(f"<e:property>{p}</e:property>" for p in properties)
    return f'<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">{body}</e:propertyset>'.encode()


def _last_change(*variables: str) -> str:
    body = "".join(variables)
    return (
        "<LastChange>&lt;Event xmlns=&quot;urn:schemas-upnp-org:metadata-1-0/AVT/&quot;&gt;"
        f"&lt;InstanceID val=&quot;0&quot;&gt;{body}&lt;/InstanceID&gt;&lt;/Event&gt;</LastChange>"
    )


def _variable(name: str, value: str) -> str:
    return f"&lt;{name} val=&quot;{value}&quot;/&gt;"


LAST_CHANGE = _last_change(_variable("TransportState", "PAUSED_PLAYBACK"))


def test_notify_finds_last_change_among_other_properties() -> None:
    event = TransportChangeEvent.from_notify(parse_xml(_notify("<Volume>10</Volume>", LAST_CHANGE)))

    assert event == TransportChangeEvent(state=TransportState.PAUSED_PLAYBACK, uri=None, elapsed_ms=None)


def test_notify_parses_state_uri_and_position() -> None:
    last_change = _last_change(
        _variable("TransportState", "playing"),
        _variable("AVTransportURI", "http://pms/a.flac"),
        _variable("RelativeTimePosition", "0:02:03"),
    )

    event = TransportChangeEvent.from_notify(parse_xml(_notify(last_change)))

    assert event == TransportChangeEvent(
        state=TransportState.PLAYING, uri=TrackUri("http://pms/a.flac"), elapsed_ms=123000
    )


def test_notify_with_empty_uri_and_unknown_state_keeps_only_the_position() -> None:
    last_change = _last_change(
        _variable("TransportState", "X_VENDOR_BUFFERING"),
        _variable("AVTransportURI", ""),
        _variable("RelativeTimePosition", "NOT_IMPLEMENTED"),
    )

    event = TransportChangeEvent.from_notify(parse_xml(_notify(last_change)))

    assert event == TransportChangeEvent(state=None, uri=None, elapsed_ms=0)


def test_notify_without_any_transport_variable_is_ignored() -> None:
    last_change = _last_change(_variable("TransportState", "X_VENDOR_BUFFERING"), _variable("AVTransportURI", ""))

    assert TransportChangeEvent.from_notify(parse_xml(_notify(last_change))) is None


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


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://pms/a.flac", "http://pms/a.flac"),
        (" http://pms/a.flac\n", "http://pms/a.flac"),
        ("", None),
        (None, None),
    ],
)
def test_parse_track_uri(raw: str | None, expected: str | None) -> None:
    assert parse_track_uri(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("transitioning", TransportState.TRANSITIONING), ("NO_MEDIA_PRESENT", TransportState.NO_MEDIA_PRESENT)],
)
def test_parse_transport_state(raw: str, expected: TransportState) -> None:
    assert parse_transport_state(raw) is expected


@pytest.mark.parametrize("raw", ["", "  ", "BUFFERING", None])
def test_parse_transport_state_drops_unknown_values(raw: str | None) -> None:
    assert parse_transport_state(raw) is None
