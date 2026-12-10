import asyncio
from unittest.mock import MagicMock

import pytest

from sonoplay.dlna.quirks import DeviceQuirks
from sonoplay.dlna.transport_state import TransportState
import sonoplay.plex.adapters
from sonoplay.plex.adapters import PlexDlnaAdapter, TransportStateOverride
from sonoplay.plex.state_change import FieldChange, StateChange

OLD_URI = "http://pms/library/parts/1/file.flac"
NEW_URI = "http://pms/library/parts/2/file.flac"
PREMATURE_STOP_QUIRKS = DeviceQuirks(
    ignore_premature_stopped=True,
    wait_for_can_play=False,
    detect_end_by_elapsed=False,
    subscription_timeout=120,
    control_timeout=None,
)


def _skip_post_operation_and_auto_next_checks(change: StateChange) -> bool:
    return True


@pytest.fixture
def loading_adapter(monkeypatch: pytest.MonkeyPatch, uninitialized_adapter: PlexDlnaAdapter) -> PlexDlnaAdapter:
    monkeypatch.setattr(sonoplay.plex.adapters, "get_device_quirks", lambda device: PREMATURE_STOP_QUIRKS)
    adapter = uninitialized_adapter
    adapter.dlna = MagicMock()
    adapter.dlna.name = "renderer"
    adapter.state = MagicMock()
    adapter.loop = MagicMock()
    adapter.loop.is_closed.return_value = False
    adapter.loop.is_running.return_value = False
    adapter._seen_playing_since_operation = False
    adapter._operation_start_time = None
    adapter._active_operation_id = 1
    adapter._active_target_uri = NEW_URI
    adapter._active_operation_event = asyncio.Event()
    adapter._active_operation_uri_confirmed = False
    adapter._active_operation_state_ready = False
    adapter._active_operation_state_confirmed = False
    adapter._transport_state_override = TransportStateOverride(TransportState.TRANSITIONING, None)
    adapter._check_post_operation_false_stop = _skip_post_operation_and_auto_next_checks
    return adapter


def test_premature_stopped_with_target_uri_keeps_uri_confirmation(loading_adapter):
    loading_adapter._on_state_change(
        StateChange(state=FieldChange("TRANSITIONING", "STOPPED"), current_uri=FieldChange(OLD_URI, NEW_URI)), None
    )
    assert loading_adapter._active_operation_uri_confirmed

    loading_adapter._on_state_change(StateChange(state=FieldChange("TRANSITIONING", "PLAYING")), None)
    assert loading_adapter._active_operation_state_confirmed
    assert loading_adapter._active_operation_event.is_set()


def test_premature_stopped_for_another_uri_confirms_nothing(loading_adapter):
    loading_adapter._on_state_change(
        StateChange(state=FieldChange("TRANSITIONING", "STOPPED"), current_uri=FieldChange(None, OLD_URI)), None
    )
    assert not loading_adapter._active_operation_uri_confirmed


def test_poll_still_playing_previous_track_does_not_confirm_track_switch(loading_adapter):
    poll_started_before_set_uri = StateChange(
        current_uri=FieldChange(None, OLD_URI), state=FieldChange("TRANSITIONING", "PLAYING")
    )
    poll_sees_new_uri_still_loading = StateChange(
        current_uri=FieldChange(OLD_URI, NEW_URI), state=FieldChange("PLAYING", "TRANSITIONING")
    )
    new_track_starts = StateChange(state=FieldChange("TRANSITIONING", "PLAYING"))

    loading_adapter._on_state_change(poll_started_before_set_uri, None)
    loading_adapter._on_state_change(poll_sees_new_uri_still_loading, None)
    assert not loading_adapter._active_operation_event.is_set()

    loading_adapter._on_state_change(new_track_starts, None)
    assert loading_adapter._active_operation_state_confirmed
    assert loading_adapter._active_operation_event.is_set()
