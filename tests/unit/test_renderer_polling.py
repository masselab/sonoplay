import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from sonoplay.core.ids import TrackUri
from sonoplay.dlna.renderer_replies import PositionInfo, TransportInfo
from sonoplay.dlna.transport_state import TransportState
from sonoplay.plex.adapters import PlexDlnaAdapter
from sonoplay.plex.dlna_state import DlnaState
from sonoplay.plex.state_change import StateChange


def _skip_post_operation_and_auto_next_checks(change: StateChange) -> bool:
    return True


@pytest.mark.asyncio
async def test_track_switch_settles_when_renderer_continues_playing(
    uninitialized_adapter: PlexDlnaAdapter,
) -> None:
    old_uri = TrackUri("http://pms.example/old")
    new_uri = TrackUri("http://pms.example/new")
    renderer = SimpleNamespace(name="renderer", get_position_info=AsyncMock(), get_transport_info=AsyncMock())
    adapter = uninitialized_adapter
    adapter.dlna = renderer
    adapter.loop = asyncio.get_running_loop()
    adapter._operation_sequence = 0
    adapter._operation = None
    adapter._check_post_operation_false_stop = _skip_post_operation_and_auto_next_checks
    with patch.object(DlnaState, "start_looping"):
        adapter.state = DlnaState(adapter, adapter.state_changed_callback)
    operation = adapter._start_transport_operation(new_uri, paused=False, transcoded=False)
    adapter.state.state = TransportState.TRANSITIONING

    renderer.get_transport_info.return_value = TransportInfo(state=TransportState.PLAYING)
    renderer.get_position_info.return_value = PositionInfo(track_uri=old_uri, elapsed_ms=1000, track_duration_ms=180000)
    await adapter.state.check(None, check_count=10)
    assert not operation.state_ready

    renderer.get_position_info.return_value = PositionInfo(track_uri=new_uri, elapsed_ms=1000, track_duration_ms=180000)
    await adapter.state.check(None, check_count=11)
    assert operation.state_confirmed
    assert operation.settled.is_set()
