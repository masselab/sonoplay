import asyncio
from unittest.mock import MagicMock

from dotmap import DotMap
import pytest

import sonoplay.dlna.quirks
from sonoplay.plex.adapters import PlexDlnaAdapter

OLD_URI = "http://pms/library/parts/1/file.flac"
NEW_URI = "http://pms/library/parts/2/file.flac"


def _skip_post_operation_and_auto_next_checks(change: DotMap) -> bool:
    return True


@pytest.fixture
def loading_adapter(monkeypatch: pytest.MonkeyPatch, uninitialized_adapter: PlexDlnaAdapter) -> PlexDlnaAdapter:
    monkeypatch.setattr(sonoplay.dlna.quirks, "get_device_quirks", lambda device: {"ignore_premature_stopped": True})
    adapter = uninitialized_adapter
    adapter.dlna = MagicMock()
    adapter.dlna.name = "renderer"
    adapter.state = MagicMock()
    adapter.loop = MagicMock()
    adapter.loop.is_closed.return_value = False
    adapter._seen_playing_since_operation = False
    adapter._operation_start_time = None
    adapter._active_operation_id = 1
    adapter._active_target_uri = NEW_URI
    adapter._active_operation_event = asyncio.Event()
    adapter._active_operation_uri_confirmed = False
    adapter._active_operation_state_ready = False
    adapter._active_operation_state_confirmed = False
    adapter._transport_state_override = {"state": "TRANSITIONING"}
    adapter._check_post_operation_false_stop = _skip_post_operation_and_auto_next_checks
    return adapter


def test_premature_stopped_with_target_uri_keeps_uri_confirmation(loading_adapter):
    loading_adapter.state_changed_callback(
        DotMap(state="STOPPED", current_uri=NEW_URI, old={"state": "TRANSITIONING", "current_uri": OLD_URI})
    )
    assert loading_adapter._active_operation_uri_confirmed

    loading_adapter.state_changed_callback(DotMap(state="PLAYING", old={"state": "TRANSITIONING"}))
    assert loading_adapter._active_operation_state_confirmed
    assert loading_adapter._active_operation_event.is_set()


def test_premature_stopped_for_another_uri_confirms_nothing(loading_adapter):
    loading_adapter.state_changed_callback(DotMap(state="STOPPED", current_uri=OLD_URI, old={"state": "TRANSITIONING"}))
    assert not loading_adapter._active_operation_uri_confirmed


def test_poll_still_playing_previous_track_does_not_confirm_track_switch(loading_adapter):
    poll_started_before_set_uri = DotMap(
        current_uri=OLD_URI, state="PLAYING", old={"current_uri": None, "state": "TRANSITIONING"}
    )
    poll_sees_new_uri_still_loading = DotMap(
        current_uri=NEW_URI, state="TRANSITIONING", old={"current_uri": OLD_URI, "state": "PLAYING"}
    )
    new_track_starts = DotMap(state="PLAYING", old={"state": "TRANSITIONING"})

    loading_adapter.state_changed_callback(poll_started_before_set_uri)
    loading_adapter.state_changed_callback(poll_sees_new_uri_still_loading)
    assert not loading_adapter._active_operation_event.is_set()

    loading_adapter.state_changed_callback(new_track_starts)
    assert loading_adapter._active_operation_state_confirmed
    assert loading_adapter._active_operation_event.is_set()
