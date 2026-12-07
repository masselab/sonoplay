from datetime import timedelta

import pytest

from sonoplay.dlna.renderer_replies import (
    PositionInfo,
    TransportChangeEvent,
    TransportInfo,
    mute_from_soap,
    volume_from_soap,
)
from sonoplay.dlna.xml import parse_xml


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
