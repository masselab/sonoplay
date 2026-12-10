from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from plex_factories import make_play_queue_page, make_plex_server

from sonoplay.core.ids import DeviceId
from sonoplay.plex.adapters import TimelineState
from sonoplay.plex.companion import RepeatMode
from sonoplay.plex.models import PlexTrack
from sonoplay.plex.play_state import PlexPlayState
from sonoplay.plex.subscribe import TIMELINE_STOPPED, SubscribeManager, format_timeline_state, with_command_id

TRACK = PlexTrack.model_validate(
    {
        "key": "/library/metadata/1",
        "ratingKey": "1",
        "playQueueItemID": 10,
        "duration": 180000,
        "title": "Song {Remix} {0} & more",
        "parentTitle": "Album",
    }
)


def _timeline(**overrides: object) -> TimelineState:
    fields = {
        "state": PlexPlayState.PLAYING,
        "time": 1500,
        "volume": None,
        "muted": False,
        "shuffle": False,
        "repeat": RepeatMode.ALL,
        "track": TRACK,
        "page": make_play_queue_page((TRACK,), selected_item_id=10),
        "server": make_plex_server(),
    }
    fields.update(overrides)
    return TimelineState(**fields)


def test_track_title_with_braces_keeps_its_text_and_gets_the_command_id() -> None:
    timeline = with_command_id(format_timeline_state(_timeline()), 7)

    assert 'commandID="7"' in timeline
    assert 'title="Song {Remix} {0} &amp; more"' in timeline


def test_timeline_attributes_keep_plex_order_and_omit_unknown_values() -> None:
    attributes = _timeline().attributes().as_xml_attributes()

    assert list(attributes)[:6] == ["state", "time", "mute", "shuffle", "repeat", "duration"]
    assert "artist" not in attributes and "volume" not in attributes
    assert (attributes["repeat"], attributes["itemType"], attributes["port"]) == (2, "music", 32400)


def test_pms_params_carry_the_token_and_only_the_timeline_keys_pms_reads() -> None:
    params = _timeline(volume=40).pms_params().as_query()

    assert params == {
        "X-Plex-Token": "secret-token",
        "state": PlexPlayState.PLAYING,
        "time": 1500,
        "shuffle": 0,
        "repeat": 2,
        "duration": 180000,
        "key": "/library/metadata/1",
        "ratingKey": "1",
        "containerKey": "/playQueues/1",
        "playQueueItemID": 10,
    }


def test_stopped_timeline_gets_the_command_id() -> None:
    assert 'commandID="3"' in with_command_id(TIMELINE_STOPPED, 3)


FULL_TRACK = PlexTrack.model_validate(
    {
        "key": "/library/metadata/7",
        "ratingKey": "7",
        "playQueueItemID": 11,
        "duration": 215000,
        "title": "T",
        "grandparentTitle": "A & B",
        "parentTitle": "Al",
        "thumb": "/t",
        "art": "/a",
        "grandparentThumb": "/gt",
        "parentThumb": "/pt",
    }
)
BARE_TRACK = PlexTrack.model_validate({"key": "/library/metadata/8", "ratingKey": "8", "playQueueItemID": 12})
CONTROLLABLE_MUSIC = (
    '<MediaContainer commandID="{command_id}"><Timeline controllable="playPause,stop,volume,shuffle,repeat,'
    'seekTo,skipPrevious,skipNext,stepBack,stepForward" type="music" '
)
OTHER_TIMELINES_STOPPED = (
    '<Timeline type="video" state="stopped"/><Timeline type="photo" state="stopped"/></MediaContainer> '
)


def test_timeline_for_a_fully_described_track_is_byte_identical() -> None:
    timeline = _timeline(track=FULL_TRACK, volume=40, muted=True, shuffle=True, state=PlexPlayState.PAUSED)

    assert format_timeline_state(timeline) == (
        CONTROLLABLE_MUSIC + 'state="paused" time="1500" volume="40" mute="1" shuffle="1" repeat="2" '
        'duration="215000" key="/library/metadata/7" ratingKey="7" containerKey="/playQueues/1" playQueueID="1" '
        'playQueueVersion="1" playQueueItemID="11" title="T" artist="A &amp; B" album="Al" thumb="/t" art="/a" '
        'grandparentThumb="/gt" parentThumb="/pt" protocol="http" address="192.168.1.50" port="32400" '
        'machineIdentifier="pms-1" itemType="music"/>' + OTHER_TIMELINES_STOPPED
    )


def test_timeline_for_a_bare_track_is_byte_identical() -> None:
    assert format_timeline_state(_timeline(track=BARE_TRACK)) == (
        CONTROLLABLE_MUSIC + 'state="playing" time="1500" mute="0" shuffle="0" repeat="2" duration="0" '
        'key="/library/metadata/8" ratingKey="8" containerKey="/playQueues/1" playQueueID="1" playQueueVersion="1" '
        'playQueueItemID="12" protocol="http" address="192.168.1.50" port="32400" machineIdentifier="pms-1" '
        'itemType="music"/>' + OTHER_TIMELINES_STOPPED
    )


def test_pms_params_for_a_bare_track_report_a_zero_duration() -> None:
    assert _timeline(track=BARE_TRACK).pms_params().as_query() == {
        "X-Plex-Token": "secret-token",
        "state": "playing",
        "time": 1500,
        "shuffle": 0,
        "repeat": 2,
        "duration": 0,
        "key": "/library/metadata/8",
        "ratingKey": "8",
        "containerKey": "/playQueues/1",
        "playQueueItemID": 12,
    }


async def test_pms_notify_sends_the_timeline_as_query_and_the_client_identity_as_headers() -> None:
    device = SimpleNamespace(uuid=DeviceId("RINCON_000E58123456"), name="Kitchen", model="Sonos One")
    adapter = MagicMock(queue=object(), no_notice=False, plex_state=PlexPlayState.PLAYING)
    adapter.get_state = AsyncMock(return_value=_timeline())
    adapter.plex_lib.get_timeline.return_value = "http://pms/:/timeline"
    session = MagicMock()
    session.get.return_value.__aenter__.return_value.ok = True
    manager = SubscribeManager()

    with (
        patch("sonoplay.plex.subscribe.adapter_by_device", AsyncMock(return_value=adapter)),
        patch("sonoplay.plex.subscribe.http_session", return_value=session),
    ):
        await manager.notify_server_device(device, force=True)

    sent = session.get.call_args.kwargs
    assert sent["params"]["X-Plex-Token"] == "secret-token" and sent["params"]["state"] == "playing"
    assert not any(name.startswith("X-Plex-Device") for name in sent["params"])
    assert sent["headers"]["X-Plex-Client-Identifier"] == "RINCON_000E58123456"
    assert sent["headers"]["X-Plex-Model"] == "Sonos One"
