import json

from pydantic import ValidationError
import pytest

from sonoplay.plex.models import PlexPlayQueueResponse, PlexTrack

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
    assert first.first_part is not None and first.first_part.key == "/library/parts/1/file.mp3"
    assert second.first_media is None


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
    ],
)
def test_wrong_wire_types_are_rejected_instead_of_coerced(bad_field: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        PlexTrack.model_validate_json(_track_json(**bad_field))


def test_track_without_its_key_is_rejected() -> None:
    with pytest.raises(ValidationError):
        PlexTrack.model_validate_json(json.dumps({"ratingKey": "11"}))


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


def test_parsed_tracks_cannot_be_changed() -> None:
    track = PlexTrack.model_validate_json(_track_json())

    with pytest.raises(ValidationError):
        track.title = "Edited"
