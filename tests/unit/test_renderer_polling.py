import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from sonoplay.dlna.renderer_replies import PositionInfo, TransportInfo
from sonoplay.plex.adapters import PlexDlnaAdapter
from sonoplay.plex.dlna_state import DlnaState
from sonoplay.plex.state_change import StateChange


def _skip_post_operation_and_auto_next_checks(change: StateChange) -> bool:
    return True


@pytest.mark.asyncio
async def test_track_switch_settles_when_renderer_continues_playing(
    uninitialized_adapter: PlexDlnaAdapter,
) -> None:
    old_uri = "http://pms.example/old"
    new_uri = "http://pms.example/new"
    renderer = SimpleNamespace(name="renderer", get_position_info=AsyncMock(), get_transport_info=AsyncMock())
    adapter = uninitialized_adapter
    adapter.dlna = renderer
    adapter.loop = asyncio.get_running_loop()
    adapter._operation_sequence = 0
    adapter._check_post_operation_false_stop = _skip_post_operation_and_auto_next_checks
    with patch.object(DlnaState, "start_looping"):
        adapter.state = DlnaState(adapter, adapter.state_changed_callback)
    adapter._start_transport_operation(new_uri)
    adapter.state.state = "TRANSITIONING"

    renderer.get_transport_info.return_value = TransportInfo(state="PLAYING")
    renderer.get_position_info.return_value = PositionInfo(
        track_uri=old_uri, elapsed=timedelta(seconds=1), track_duration=timedelta(minutes=3)
    )
    await adapter.state.check(None, check_count=10)
    assert not adapter._active_operation_state_ready

    renderer.get_position_info.return_value = PositionInfo(
        track_uri=new_uri, elapsed=timedelta(seconds=1), track_duration=timedelta(minutes=3)
    )
    await adapter.state.check(None, check_count=11)
    assert adapter._active_operation_state_confirmed
    assert adapter._active_operation_event.is_set()
