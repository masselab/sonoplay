from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from plex_factories import make_play_queue, make_plex_lib, make_plex_server
from pydantic import ValidationError
import pytest

from sonoplay.core.ids import parse_plex_token
from sonoplay.plex.adapters import PlexDlnaAdapter
from sonoplay.plex.gdm import GdmClientProtocol
from sonoplay.plex.models import PlexTrack
from sonoplay.plex.pin_login import PlexTvPin, parse_plex_tv_pin
from sonoplay.plex.play_queue import PlayQueueKey
from sonoplay.settings.datastore import AudioSettings
from sonoplay.web.routes.ui import PlexTvLink, plex_tv_link_from_http


@pytest.mark.parametrize(
    ("xml", "expected"),
    [
        ('<pin id="123" code="ABCD" authToken=""/>', PlexTvPin(id="123", code="ABCD", auth_token=None)),
        ('<pin id="123" code="ABCD" authToken="tok"/>', PlexTvPin(id="123", code="ABCD", auth_token="tok")),
        ('<?xml version="1.0"?><pin id="7" code="WXYZ"><location/></pin>', PlexTvPin(id="7", code="WXYZ")),
    ],
)
def test_parse_plex_tv_pin_reads_the_pin_attributes(xml: str, expected: PlexTvPin) -> None:
    assert parse_plex_tv_pin(xml) == expected


@pytest.mark.parametrize(
    "xml", ['<pin code="ABCD"/>', '<pin id="1" code=""/>', '<pin id="x1" code="ABCD"/>', "<user/>"]
)
def test_parse_plex_tv_pin_rejects_replies_without_a_usable_pin(xml: str) -> None:
    with pytest.raises(ValidationError):
        parse_plex_tv_pin(xml)


@pytest.mark.parametrize(
    ("raw", "expected"), [("tok", "tok"), (" tok ", "tok"), ("", None), ("  ", None), (None, None)]
)
def test_parse_plex_token(raw: str | None, expected: str | None) -> None:
    assert parse_plex_token(raw) == expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [(200, PlexTvLink.LINKED), (401, PlexTvLink.REVOKED), (404, PlexTvLink.REVOKED), (500, PlexTvLink.UNVERIFIED)],
)
def test_plex_tv_link_from_http(status: int, expected: PlexTvLink) -> None:
    assert plex_tv_link_from_http(status) is expected


def _gdm_protocol() -> tuple[GdmClientProtocol, MagicMock]:
    protocol = GdmClientProtocol(MagicMock(client_data="Name: Speaker\n"))
    transport = MagicMock()
    protocol.transport = transport
    return protocol, transport


def test_gdm_answers_an_m_search() -> None:
    protocol, transport = _gdm_protocol()

    protocol.datagram_received(b"M-SEARCH * HTTP/1.0\r\n\r\n", ("10.0.0.9", 32414))

    transport.sendto.assert_called_once_with(b"HTTP/1.0 200 OK\nName: Speaker\n", ("10.0.0.9", 32414))


def test_gdm_drops_a_packet_that_is_not_utf8() -> None:
    protocol, transport = _gdm_protocol()

    protocol.datagram_received(b"M-SEARCH \xff\xfe", ("10.0.0.9", 32414))

    transport.sendto.assert_not_called()


def _track_with_media(**media: int) -> PlexTrack:
    return PlexTrack.model_validate(
        {"key": "/t/1", "ratingKey": "1", "playQueueItemID": 1, "Media": [{"Part": [{"key": "/p"}], **media}]}
    )


@pytest.mark.parametrize(
    ("media", "playable"),
    [({}, True), ({"bitrate": 320}, True), ({"bitrate": 4000}, False), ({"audioSampleRate": 192000}, False)],
)
def test_track_is_playable_unless_its_known_bitrate_or_sample_rate_exceeds_the_limits(
    media: dict[str, int], playable: bool
) -> None:
    limits = AudioSettings(bitrate_kbps=2000, sample_rate_hz=48000)

    with patch("sonoplay.plex.play_queue.settings.datastore.get_audio_settings", return_value=limits):
        assert make_play_queue().is_track_playable(_track_with_media(**media)) is playable


async def test_a_failed_queue_load_leaves_the_adapter_without_a_queue(uninitialized_adapter: PlexDlnaAdapter) -> None:
    adapter = uninitialized_adapter
    adapter.plex_lib = make_plex_lib()
    adapter.queue = make_play_queue()
    adapter.state = MagicMock()
    adapter.virtual_controller = MagicMock(return_value=None)
    adapter.play_selected_queue_item = AsyncMock()
    failing_load = AsyncMock(side_effect=aiohttp.ClientError("pms down"))

    with patch("sonoplay.plex.adapters.PlayQueue.load", failing_load), pytest.raises(aiohttp.ClientError):
        await adapter.play_media(PlayQueueKey(5), make_plex_server())

    assert adapter.queue is None
    adapter.play_selected_queue_item.assert_not_awaited()
