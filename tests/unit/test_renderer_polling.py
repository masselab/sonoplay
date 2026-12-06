import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from dotmap import DotMap
import pytest

from sonoplay.plex.adapters import PlexDlnaAdapter
from sonoplay.plex.dlna_state import DlnaState


def _skip_post_operation_and_auto_next_checks(change: DotMap) -> bool:
    return True


@pytest.mark.asyncio
async def test_track_switch_settles_when_renderer_continues_playing(
    uninitialized_adapter: PlexDlnaAdapter,
) -> None:
    old_uri = "http://pms.example/old"
    new_uri = "http://pms.example/new"
    renderer = SimpleNamespace(name="renderer", GetPositionInfo=AsyncMock(), GetTransportInfo=AsyncMock())
    adapter = uninitialized_adapter
    adapter.dlna = renderer
    adapter.loop = asyncio.get_running_loop()
    adapter._operation_sequence = 0
    adapter._check_post_operation_false_stop = _skip_post_operation_and_auto_next_checks
    with patch.object(DlnaState, "start_looping"):
        adapter.state = DlnaState(adapter, adapter.state_changed_callback)
    adapter._start_transport_operation(new_uri)
    adapter.state.state = "TRANSITIONING"

    renderer.GetTransportInfo.return_value = DotMap(CurrentTransportState="PLAYING")
    renderer.GetPositionInfo.return_value = DotMap(TrackURI=old_uri, RelTime="00:00:01", TrackDuration="00:03:00")
    await adapter.state.check(None, check_count=10)
    assert not adapter._active_operation_state_ready

    renderer.GetPositionInfo.return_value.TrackURI = new_uri
    await adapter.state.check(None, check_count=11)
    assert adapter._active_operation_state_confirmed
    assert adapter._active_operation_event.is_set()
