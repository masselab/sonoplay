import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sonoplay.core.ids import PlexKey, PlexToken, TrackUri
from sonoplay.dlna.transport_state import TransportState
from sonoplay.plex.adapters import ActiveOperation, PlexDlnaAdapter
from sonoplay.settings import Settings
from sonoplay.settings.datastore import JSONDataStore


def loading_operation() -> ActiveOperation:
    return ActiveOperation(4, TrackUri("http://pms/a.flac"), target_paused=False, track_was_transcoded=False)


@pytest.fixture
def adapter(uninitialized_adapter: PlexDlnaAdapter) -> PlexDlnaAdapter:
    uninitialized_adapter.dlna = MagicMock(pause=AsyncMock())
    uninitialized_adapter.state = MagicMock(elapsed=1000, state=TransportState.PLAYING)
    uninitialized_adapter.queue = MagicMock(selected_offset=3)
    uninitialized_adapter.seek = AsyncMock()
    uninitialized_adapter.next = AsyncMock()
    uninitialized_adapter.play_selected_queue_item = AsyncMock()
    uninitialized_adapter._operation = None
    uninitialized_adapter._next = AsyncMock()
    return uninitialized_adapter


async def test_prev_early_in_a_track_goes_to_the_previous_track(adapter: PlexDlnaAdapter) -> None:
    await adapter.prev()

    adapter._next.assert_awaited_once_with(adapter.queue, revert=True)


async def test_prev_on_the_first_track_restarts_it_instead_of_stopping(adapter: PlexDlnaAdapter) -> None:
    adapter.queue.selected_offset = 0

    await adapter.prev()

    adapter.seek.assert_awaited_once_with(0)
    adapter._next.assert_not_awaited()


async def test_pause_while_a_track_loads_is_sent_once_it_plays(adapter: PlexDlnaAdapter) -> None:
    adapter.state.state = TransportState.TRANSITIONING
    adapter._operation = loading_operation()

    await adapter.pause()

    adapter.dlna.pause.assert_not_awaited()
    assert adapter._operation.target_paused


async def test_pause_while_loading_waits_for_the_load_even_if_the_poll_reports_playing(
    adapter: PlexDlnaAdapter,
) -> None:
    adapter.state.state = TransportState.PLAYING
    adapter._operation = loading_operation()

    await adapter.pause()

    adapter.dlna.pause.assert_not_awaited()
    assert adapter._operation.target_paused


async def test_pause_while_idle_and_playing_pauses_the_renderer_now(adapter: PlexDlnaAdapter) -> None:
    await adapter.pause()

    adapter.dlna.pause.assert_awaited_once()
    assert adapter._operation is None


async def test_skip_to_a_track_outside_the_loaded_queue_keeps_playing_the_current_one(
    adapter: PlexDlnaAdapter,
) -> None:
    adapter.queue.select_track_key = AsyncMock(return_value=False)

    await adapter.skip_to_track(PlexKey("/library/metadata/999"))

    adapter.play_selected_queue_item.assert_not_awaited()
    adapter.state.update.assert_not_called()


async def test_a_queue_being_loaded_keeps_the_previous_queue_until_it_arrives(adapter: PlexDlnaAdapter) -> None:
    previous_queue = adapter.queue
    new_queue = MagicMock()
    queues_seen_during_load = []

    async def load(*_args: object) -> MagicMock:
        queues_seen_during_load.append(adapter.queue)
        return new_queue

    adapter.plex_lib = MagicMock()
    adapter._virtual_controller = None
    with patch("sonoplay.plex.adapters.PlayQueue.load", side_effect=load):
        await adapter.play_media(MagicMock(), MagicMock())

    assert queues_seen_during_load == [previous_queue]
    assert adapter.queue is new_queue
    adapter.play_selected_queue_item.assert_awaited_once()


async def test_a_failed_queue_load_leaves_no_queue(adapter: PlexDlnaAdapter) -> None:
    adapter.plex_lib = MagicMock()
    adapter._virtual_controller = None
    with (
        patch("sonoplay.plex.adapters.PlayQueue.load", AsyncMock(side_effect=OSError("unreachable"))),
        pytest.raises(OSError),
    ):
        await adapter.play_media(MagicMock(), MagicMock())

    assert adapter.queue is None
    adapter.play_selected_queue_item.assert_not_awaited()


def test_failed_write_leaves_the_cached_token_unchanged(tmp_path: Path) -> None:
    (tmp_path / "data.json").write_text(json.dumps({"uuid:a": {"token": "old"}}))
    settings = Settings(config_path=str(tmp_path))
    settings.get_token_for_uuid("uuid:a")

    with patch("sonoplay.settings.atomic_write_text", side_effect=OSError("disk full")), pytest.raises(OSError):
        settings.set_token_for_uuid("uuid:a", PlexToken("new"))

    assert settings.get_token_for_uuid("uuid:a") == "old"


def test_audio_limits_not_saved_in_the_ui_follow_the_environment(tmp_path: Path) -> None:
    settings = Settings(config_path=str(tmp_path), audio_transcode_threshold_kbps=900)

    assert JSONDataStore(settings).get_audio_settings().bitrate_kbps == 900
