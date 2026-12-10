from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from sonoplay.core.ids import TrackUri
from sonoplay.dlna.renderer_replies import PositionInfo, TransportInfo
from sonoplay.dlna.transport_state import TransportState
from sonoplay.plex.adapters import PlexDlnaAdapter
from sonoplay.plex.state_change import StateUpdate

URI = TrackUri("http://pms/library/parts/2144/file.flac")
OFFSET_MS = 21699
OFFSET_TARGET = str(timedelta(milliseconds=OFFSET_MS))


class RendererThatForgetsSeekWhileStoppedAndPausesOnlyWhilePlaying:
    def __init__(self) -> None:
        self.name = "Denon"
        self.state = TransportState.STOPPED
        self.elapsed = timedelta(0)
        self.commands: list[str] = []
        self.polls_before_playing = 0

    async def set_av_transport_uri(self, uri: TrackUri, metadata: str) -> None:
        self.commands.append("SetAVTransportURI")
        self.state = TransportState.STOPPED

    async def seek(self, target: str) -> None:
        self.commands.append(f"Seek {target}")
        h, m, s = target.split(":")
        self.elapsed = timedelta(hours=int(h), minutes=int(m), seconds=float(s))

    async def wait_for_can_play(self, max_wait: float) -> bool:
        return True

    async def play(self) -> None:
        self.commands.append("Play")
        self.elapsed = timedelta(0)
        self.state = TransportState.TRANSITIONING

    async def pause(self) -> None:
        self.commands.append("Pause")
        if self.state == TransportState.PLAYING:
            self.state = TransportState.PAUSED_PLAYBACK

    async def stop(self) -> None:
        self.commands.append("Stop")
        self.state = TransportState.STOPPED

    async def get_renderer_transport_info(self) -> TransportInfo:
        if self.state == TransportState.TRANSITIONING:
            if self.polls_before_playing == 0:
                self.state = TransportState.PLAYING
            else:
                self.polls_before_playing -= 1
        return TransportInfo(state=self.state)

    async def get_position_info(self) -> PositionInfo:
        return PositionInfo(
            track_uri=URI,
            elapsed_ms=int(self.elapsed.total_seconds() * 1000),
            track_duration_ms=int(timedelta(minutes=4).total_seconds() * 1000),
        )


@pytest.fixture
def renderer() -> RendererThatForgetsSeekWhileStoppedAndPausesOnlyWhilePlaying:
    return RendererThatForgetsSeekWhileStoppedAndPausesOnlyWhilePlaying()


@pytest.fixture
def adapter(uninitialized_adapter: PlexDlnaAdapter, renderer, monkeypatch: pytest.MonkeyPatch) -> PlexDlnaAdapter:
    monkeypatch.setattr(PlexDlnaAdapter, "PLAYING_AFTER_LOAD_POLL_SECONDS", 0)
    monkeypatch.setattr(PlexDlnaAdapter, "PAUSE_RETRY_SECONDS", 0)
    uninitialized_adapter.dlna = renderer
    uninitialized_adapter.state = MagicMock()
    uninitialized_adapter.state.current_uri = None
    uninitialized_adapter._transport_cancel_requested = False
    uninitialized_adapter._active_operation_id = 0
    return uninitialized_adapter


async def test_paused_transfer_leaves_renderer_paused_not_stopped(adapter, renderer):
    await adapter._issue_transport_commands(URI, offset=OFFSET_MS, paused=True)

    assert renderer.state == TransportState.PAUSED_PLAYBACK
    adapter.state.update.assert_called_with(StateUpdate(state=TransportState.PAUSED_PLAYBACK))


async def test_transfer_resumes_at_offset_when_play_restarts_track(adapter, renderer):
    await adapter._issue_transport_commands(URI, offset=OFFSET_MS, paused=True)

    assert renderer.elapsed == timedelta(milliseconds=OFFSET_MS)
    assert renderer.commands[-2:] == [f"Seek {OFFSET_TARGET}", "Pause"]


async def test_pause_rejected_while_transitioning_is_sent_again_once_playing(adapter, renderer):
    renderer.polls_before_playing = 5

    await adapter._issue_transport_commands(URI, offset=0, paused=True)

    assert renderer.state == TransportState.PAUSED_PLAYBACK
    assert renderer.commands == ["SetAVTransportURI", "Play", "Pause"]


async def test_paused_transfer_stops_renderer_that_never_plays(adapter, renderer, monkeypatch):
    monkeypatch.setattr(PlexDlnaAdapter, "PLAYING_AFTER_LOAD_MAX_WAIT_SECONDS", 0.05)
    renderer.polls_before_playing = 10**9

    await adapter._issue_transport_commands(URI, offset=0, paused=True)

    assert renderer.commands[-1] == "Stop"


async def test_transfer_from_start_does_not_wait_or_seek(adapter, renderer):
    await adapter._issue_transport_commands(URI, offset=0, paused=False)

    assert renderer.commands == ["SetAVTransportURI", "Play"]


async def test_stop_during_paused_transfer_sends_no_pause(adapter, renderer):
    renderer.polls_before_playing = 10**9

    async def user_stops_after_play() -> None:
        renderer.commands.append("Play")
        renderer.state = TransportState.TRANSITIONING
        adapter._transport_cancel_requested = True

    renderer.play = user_stops_after_play

    await adapter._issue_transport_commands(URI, offset=OFFSET_MS, paused=True)

    assert "Pause" not in renderer.commands
    assert "Stop" not in renderer.commands


async def test_user_play_during_paused_transfer_is_not_overridden(adapter, renderer):
    renderer.polls_before_playing = 3
    real_poll = renderer.get_renderer_transport_info

    async def user_presses_play_while_loading() -> TransportInfo:
        await adapter.play()
        return await real_poll()

    renderer.get_renderer_transport_info = user_presses_play_while_loading

    await adapter._issue_transport_commands(URI, offset=0, paused=True)

    assert "Pause" not in renderer.commands


async def test_user_pause_during_paused_transfer_still_pauses_renderer(adapter, renderer):
    renderer.polls_before_playing = 3
    adapter.state.state = TransportState.TRANSITIONING
    real_poll = renderer.get_renderer_transport_info

    async def user_presses_pause_while_loading() -> TransportInfo:
        await adapter.pause()
        return await real_poll()

    renderer.get_renderer_transport_info = user_presses_pause_while_loading

    await adapter._issue_transport_commands(URI, offset=0, paused=True)

    assert renderer.state == TransportState.PAUSED_PLAYBACK


async def test_user_seek_during_paused_transfer_keeps_pause_and_user_position(adapter, renderer):
    real_poll = renderer.get_renderer_transport_info

    async def user_seeks_while_loading() -> TransportInfo:
        if not any(command.startswith("Seek 0:01") for command in renderer.commands):
            await adapter.seek(60000)
        return await real_poll()

    renderer.get_renderer_transport_info = user_seeks_while_loading

    await adapter._issue_transport_commands(URI, offset=OFFSET_MS, paused=True)

    assert renderer.state == TransportState.PAUSED_PLAYBACK
    assert renderer.elapsed == timedelta(minutes=1)


async def test_gave_up_paused_transfer_is_not_retried(adapter, renderer, monkeypatch):
    monkeypatch.setattr(PlexDlnaAdapter, "PLAYING_AFTER_LOAD_MAX_WAIT_SECONDS", 0.05)
    renderer.polls_before_playing = 10**9

    assert not await adapter._issue_transport_commands(URI, offset=0, paused=True)
