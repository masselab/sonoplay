import asyncio
import logging
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sonoplay.core.ids import TrackUri
from sonoplay.dlna.transport_state import TransportState
from sonoplay.plex.adapters import ActiveOperation, PlexDlnaAdapter
from sonoplay.plex.dlna_state import DlnaState, LoopRuntime
from sonoplay.plex.play_state import PlexPlayState
from sonoplay.plex.server import PlexProtocol
from sonoplay.plex.state_change import FieldChange, StateChange, StateUpdate
from sonoplay.plex.subscribe import Subscriber, SubscriberEndpoint

TARGET = TrackUri("http://pms/library/parts/2/file.flac")


def _operation(*, paused: bool = False) -> ActiveOperation:
    return ActiveOperation(1, TARGET, target_paused=paused, track_was_transcoded=False)


def test_a_new_operation_transitions_to_its_target_until_confirmed() -> None:
    operation = _operation()

    assert operation.transitioning_to == TARGET
    operation.state_confirmed = True
    assert operation.transitioning_to is None


def test_a_retried_attempt_forgets_what_the_previous_one_confirmed() -> None:
    operation = _operation()
    first_settled = operation.settled
    operation.uri_confirmed = operation.state_ready = operation.state_confirmed = operation.seen_playing = True
    first_settled.set()

    operation.restart_attempt()

    assert not (operation.uri_confirmed or operation.state_ready or operation.state_confirmed or operation.seen_playing)
    assert operation.settled is not first_settled and not operation.settled.is_set()
    assert operation.transitioning_to == TARGET


@pytest.fixture
def idle_adapter(uninitialized_adapter: PlexDlnaAdapter) -> PlexDlnaAdapter:
    adapter = uninitialized_adapter
    adapter._operation = None
    adapter._auto_next_in_flight = False
    adapter._virtual_controller = None
    adapter.state = MagicMock(state=TransportState.STOPPED, elapsed=4000)
    return adapter


def test_an_idle_adapter_reports_no_transport_operation(idle_adapter: PlexDlnaAdapter) -> None:
    assert idle_adapter.active_operation is None
    assert idle_adapter.transitioning_to is None
    assert not idle_adapter.is_changing_track


def test_a_paused_load_shows_as_paused_at_zero_while_it_transitions(idle_adapter: PlexDlnaAdapter) -> None:
    idle_adapter._operation = _operation(paused=True)

    assert idle_adapter.is_changing_track
    assert idle_adapter._timeline_play_state_and_time() == (PlexPlayState.PAUSED, 0)


async def test_play_during_a_load_cancels_the_pending_pause(idle_adapter: PlexDlnaAdapter) -> None:
    idle_adapter.dlna = MagicMock(play=AsyncMock())
    operation = _operation()
    idle_adapter._operation = operation
    await idle_adapter.pause()

    await idle_adapter.play()

    assert not operation.target_paused


class _StopAtTrackLookup(Exception):
    pass


def _queue_moving_to(adapter: PlexDlnaAdapter, replacement: MagicMock | None) -> MagicMock:
    queue = MagicMock(selected_offset=0, total_count=5)
    queue.selected_track = AsyncMock(side_effect=_StopAtTrackLookup)

    async def select_offset(_offset: int) -> None:
        adapter.queue = replacement

    queue.set_selected_offset = AsyncMock(side_effect=select_offset)
    return queue


async def test_next_plays_nothing_when_the_queue_is_cleared_while_it_selects(idle_adapter: PlexDlnaAdapter) -> None:
    idle_adapter.shuffle = False
    idle_adapter.dlna = MagicMock()
    old_queue = _queue_moving_to(idle_adapter, None)
    idle_adapter.queue = old_queue

    await idle_adapter.next()

    old_queue.selected_track.assert_not_awaited()


async def test_next_plays_the_queue_that_replaced_it_while_it_selects(idle_adapter: PlexDlnaAdapter) -> None:
    idle_adapter.shuffle = False
    idle_adapter.dlna = MagicMock()
    new_queue = MagicMock(selected_track=AsyncMock(side_effect=_StopAtTrackLookup))
    old_queue = _queue_moving_to(idle_adapter, new_queue)
    idle_adapter.queue = old_queue

    with pytest.raises(_StopAtTrackLookup):
        await idle_adapter.next()

    old_queue.selected_track.assert_not_awaited()
    new_queue.selected_track.assert_awaited_once()


PLAYING_TO_STOPPED = StateChange(state=FieldChange(TransportState.PLAYING, TransportState.STOPPED))
OPERATION_FINISHED_AT = 100.0


@pytest.fixture
def adapter_after_an_operation(idle_adapter: PlexDlnaAdapter) -> PlexDlnaAdapter:
    idle_adapter.dlna = MagicMock()
    idle_adapter.state = MagicMock(elapsed=0, current_track_duration=200_000)
    idle_adapter._in_false_stop_recovery = False
    idle_adapter._replay_after_sonos_false_stop = MagicMock()
    operation = _operation()
    idle_adapter._operation = operation
    with patch("sonoplay.plex.adapters.time.monotonic", return_value=OPERATION_FINISHED_AT):
        idle_adapter._finish_transport_operation(operation)
    return idle_adapter


def _false_stop_detected_at(adapter: PlexDlnaAdapter, now: float) -> bool:
    with patch("sonoplay.plex.adapters.time.monotonic", return_value=now):
        return adapter._check_post_operation_false_stop(PLAYING_TO_STOPPED)


@pytest.mark.parametrize("seconds_after_finish", [0.0, 1.5, PlexDlnaAdapter.POST_OPERATION_FALSE_STOP_WINDOW_SECONDS])
def test_a_stop_inside_the_window_after_an_operation_is_replayed(
    adapter_after_an_operation: PlexDlnaAdapter, seconds_after_finish: float, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="sonoplay.plex.adapters")

    assert _false_stop_detected_at(adapter_after_an_operation, OPERATION_FINISHED_AT + seconds_after_finish)

    adapter_after_an_operation._replay_after_sonos_false_stop.assert_called_once()
    assert f"false STOP {seconds_after_finish:.2f}s after transport operation" in caplog.text


def test_a_stop_after_the_window_is_genuine(adapter_after_an_operation: PlexDlnaAdapter) -> None:
    window = PlexDlnaAdapter.POST_OPERATION_FALSE_STOP_WINDOW_SECONDS

    assert not _false_stop_detected_at(adapter_after_an_operation, OPERATION_FINISHED_AT + window + 0.01)
    adapter_after_an_operation._replay_after_sonos_false_stop.assert_not_called()


def test_a_disarmed_window_lets_every_stop_through(adapter_after_an_operation: PlexDlnaAdapter) -> None:
    adapter_after_an_operation._forget_finished_operation_for_false_stop_protection()

    assert not _false_stop_detected_at(adapter_after_an_operation, OPERATION_FINISHED_AT + 0.5)
    adapter_after_an_operation._replay_after_sonos_false_stop.assert_not_called()


def test_a_stop_mid_track_inside_the_window_is_genuine(adapter_after_an_operation: PlexDlnaAdapter) -> None:
    adapter_after_an_operation.state.elapsed = 60_000

    assert not _false_stop_detected_at(adapter_after_an_operation, OPERATION_FINISHED_AT + 0.5)


def test_a_virtual_controller_is_held_until_detached(idle_adapter: PlexDlnaAdapter) -> None:
    group, other = MagicMock(), MagicMock()
    idle_adapter.attach_virtual_controller(group)

    idle_adapter.detach_virtual_controller(other)
    assert idle_adapter.virtual_controller() is group
    idle_adapter.detach_virtual_controller(group)
    assert not idle_adapter.is_controlled_by_virtual_device


def test_subscriber_endpoint_builds_the_timeline_url_once() -> None:
    endpoint = SubscriberEndpoint(PlexProtocol.HTTPS, "10.0.0.9", 32500)
    subscriber = Subscriber("plexamp", SubscriberEndpoint(PlexProtocol.HTTP, "10.0.0.5", 32400))

    subscriber.update_connection(endpoint, command_id=5)

    assert subscriber.endpoint.timeline_url == "https://10.0.0.9:32500/:/timeline"
    assert repr(subscriber) == "10.0.0.9:32500"


def test_state_update_without_a_running_loop_is_applied_at_once() -> None:
    adapter = MagicMock()
    callback = MagicMock()
    state = DlnaState(adapter, callback)

    with patch.object(DlnaState, "start_looping"):
        state.update(StateUpdate(state=TransportState.PLAYING, elapsed_ms=2500))

    assert (state.state, state.elapsed) == (TransportState.PLAYING, 2500)
    [change] = callback.call_args.args
    assert change.new_state == TransportState.PLAYING


async def test_state_loop_runtime_is_created_on_start_and_stops_on_close() -> None:
    adapter = MagicMock()
    adapter.dlna.get_position_info.return_value = None
    state = DlnaState(adapter, MagicMock())
    state.last_access_time = state.last_access_time.replace(year=2000)

    state.start_looping()
    runtime = state._runtime
    assert runtime is not None and runtime.thread.is_alive()
    await state.close()

    assert not runtime.thread.is_alive()
    assert runtime.loop.is_closed()


def test_state_update_before_the_loop_runs_is_applied_once_it_runs() -> None:
    callback = MagicMock()
    state = DlnaState(MagicMock(), callback)
    release_thread = threading.Event()
    thread_not_yet_running_its_loop = threading.Thread(target=release_thread.wait, daemon=True)
    thread_not_yet_running_its_loop.start()
    loop = asyncio.new_event_loop()
    state._runtime = LoopRuntime(thread=thread_not_yet_running_its_loop, loop=loop)
    try:
        state.update(StateUpdate(state=TransportState.PLAYING, elapsed_ms=2500))
        assert state.state is None
        callback.assert_not_called()

        loop.run_until_complete(asyncio.sleep(0.01))

        assert (state.state, state.elapsed) == (TransportState.PLAYING, 2500)
        [change] = callback.call_args.args
        assert change.new_state == TransportState.PLAYING
    finally:
        release_thread.set()
        thread_not_yet_running_its_loop.join()
        loop.close()
