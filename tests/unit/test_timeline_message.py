from sonoplay.plex.subscribe import TIMELINE_STOPPED, format_timeline_state, with_command_id


def test_track_title_with_braces_keeps_its_text_and_gets_the_command_id() -> None:
    timeline = with_command_id(format_timeline_state({"state": "playing", "title": "Song {Remix} {0}"}), 7)

    assert 'commandID="7"' in timeline
    assert 'title="Song {Remix} {0}"' in timeline


def test_stopped_timeline_gets_the_command_id() -> None:
    assert 'commandID="3"' in with_command_id(TIMELINE_STOPPED, 3)
