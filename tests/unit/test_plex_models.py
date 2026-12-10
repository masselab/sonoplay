import json

from pydantic import ValidationError
import pytest

from sonoplay.plex.models import NO_MEDIA, UNLIMITED, PlexPlayQueueResponse, PlexTrack, TrackSource

PLAY_QUEUE_RESPONSE = {
    "MediaContainer": {
        "size": 2,
        "playQueueID": 42,
        "playQueueVersion": 3,
        "playQueueSelectedItemID": 1002,
        "playQueueSelectedItemOffset": 5,
        "playQueueTotalCount": 120,
        "playQueueShuffled": False,
        "Metadata": [
            {
                "key": "/library/metadata/11",
                "ratingKey": "11",
                "playQueueItemID": 1001,
                "title": "First",
                "grandparentTitle": "Artist",
                "parentTitle": "Album",
                "duration": 200000,
                "Media": [{"bitrate": 320, "container": "mp3", "Part": [{"key": "/library/parts/1/file.mp3"}]}],
            },
            {"key": "/library/metadata/12", "ratingKey": "12", "playQueueItemID": 1002, "title": "Second"},
        ],
    }
}


def _track_json(**overrides: object) -> str:
    track = {"key": "/library/metadata/11", "ratingKey": "11", "playQueueItemID": 1001}
    track.update(overrides)
    return json.dumps(track)


def test_play_queue_response_parses_into_named_fields() -> None:
    page = PlexPlayQueueResponse.model_validate_json(json.dumps(PLAY_QUEUE_RESPONSE)).media_container

    assert (page.play_queue_id, page.selected_item_id, page.selected_item_offset) == (42, 1002, 5)
    first, second = page.tracks
    assert (first.artist, first.album, first.duration) == ("Artist", "Album", 200000)
    assert first.source == TrackSource(
        part_key="/library/parts/1/file.mp3", container="mp3", bitrate_kbps=320, sample_rate_hz=0
    )
    assert second.source == NO_MEDIA


def test_part_container_wins_over_media_container() -> None:
    media = [{"container": "mp4", "audioSampleRate": 96000, "Part": [{"key": "/p", "container": "flac"}]}]

    source = PlexTrack.model_validate_json(_track_json(Media=media)).source

    assert (source.part_key, source.container, source.sample_rate_hz) == ("/p", "flac", 96000)


def test_media_without_parts_can_only_be_transcoded() -> None:
    source = PlexTrack.model_validate_json(_track_json(Media=[{"container": "flac"}])).source

    assert (source.part_key, source.container) == (None, "flac")


def test_fields_plex_adds_later_are_ignored() -> None:
    track = PlexTrack.model_validate_json(_track_json(librarySectionTitle="Music", userRating=8.0))

    assert track.rating_key == "11"


@pytest.mark.parametrize(
    "bad_field",
    [
        {"ratingKey": 11},
        {"playQueueItemID": "1001"},
        {"duration": "200000"},
        {"Media": [{"bitrate": "320"}]},
        {"Media": [{"Part": [{"key": 1}]}]},
        {"Media": {"bitrate": 320}},
    ],
)
def test_wrong_wire_types_are_rejected_instead_of_coerced(bad_field: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        PlexTrack.model_validate_json(_track_json(**bad_field))


@pytest.mark.parametrize("missing", ["key", "playQueueItemID"])
def test_track_without_its_key_or_queue_item_id_is_rejected(missing: str) -> None:
    track = json.loads(_track_json())
    del track[missing]

    with pytest.raises(ValidationError):
        PlexTrack.model_validate_json(json.dumps(track))


def test_queue_without_selected_item_is_rejected() -> None:
    container = dict(PLAY_QUEUE_RESPONSE["MediaContainer"])
    del container["playQueueSelectedItemID"]

    with pytest.raises(ValidationError):
        PlexPlayQueueResponse.model_validate_json(json.dumps({"MediaContainer": container}))


@pytest.mark.parametrize("wire_value", [True, 1, "1"])
def test_allow_shuffle_accepts_each_form_plex_uses(wire_value: object) -> None:
    container = dict(PLAY_QUEUE_RESPONSE["MediaContainer"], allowShuffle=wire_value)

    page = PlexPlayQueueResponse.model_validate_json(json.dumps({"MediaContainer": container})).media_container

    assert page.allow_shuffle is True


@pytest.mark.parametrize("total", [None, 0])
def test_queue_without_a_total_is_unlimited_and_not_shuffleable(total: int | None) -> None:
    container = dict(PLAY_QUEUE_RESPONSE["MediaContainer"], playQueueTotalCount=total)

    page = PlexPlayQueueResponse.model_validate_json(json.dumps({"MediaContainer": container})).media_container

    assert (page.total_count, page.allow_shuffle) == (UNLIMITED, False)


def test_queue_with_a_total_and_no_shuffle_flag_is_shuffleable() -> None:
    page = PlexPlayQueueResponse.model_validate_json(json.dumps(PLAY_QUEUE_RESPONSE)).media_container

    assert (page.total_count, page.allow_shuffle) == (120, True)


def test_parsed_tracks_cannot_be_changed() -> None:
    track = PlexTrack.model_validate_json(_track_json())

    with pytest.raises(ValidationError):
        track.title = "Edited"


@pytest.mark.parametrize(("raw", "expected"), [({}, 0), ({"duration": None}, 0), ({"duration": 215000}, 215000)])
def test_track_duration_is_milliseconds_with_zero_for_unknown(raw: dict[str, object], expected: int) -> None:
    assert PlexTrack.model_validate_json(_track_json(**raw)).duration == expected


def test_track_with_a_text_duration_is_rejected() -> None:
    with pytest.raises(ValidationError):
        PlexTrack.model_validate_json(_track_json(duration="3:35"))


def test_display_title_and_artist_name_a_track_plex_did_not_describe() -> None:
    bare = PlexTrack.model_validate({"key": "/library/metadata/8", "ratingKey": "8", "playQueueItemID": 12})
    named = bare.model_copy(update={"title": "Song", "artist": "Band"})

    assert (bare.display_title, bare.display_artist) == ("Unknown Title", "Unknown Artist")
    assert (named.display_title, named.display_artist) == ("Song", "Band")
    assert bare.title is None
    blank = bare.model_copy(update={"title": "", "artist": ""})
    assert (blank.display_title, blank.display_artist) == ("Unknown Title", "Unknown Artist")
