import asyncio
from unittest.mock import MagicMock

import pytest

from sonoplay.plex.adapters import PlexDlnaAdapter


class _SlowRendererRecordingSetVolume:
    volume_max = 100
    volume_min = 0
    volume_step = 1
    name = "renderer"

    def __init__(self, state):
        self.state = state
        self.calls = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def set_volume(self, volume):
        self.calls.append(volume)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        await asyncio.sleep(0.05)
        self.in_flight -= 1
        self.state.volume = volume


@pytest.fixture
def volume_adapter(uninitialized_adapter: PlexDlnaAdapter) -> PlexDlnaAdapter:
    adapter = uninitialized_adapter
    adapter.state = MagicMock()
    adapter.state.volume = 40
    adapter._requested_volume = None
    adapter._requested_volume_until = 0.0
    adapter._volume_lock = asyncio.Lock()
    adapter._pending_volume = None
    adapter.dlna = _SlowRendererRecordingSetVolume(adapter.state)
    return adapter


@pytest.mark.asyncio
async def test_volume_burst_sends_one_request_at_a_time(volume_adapter):
    await asyncio.gather(*[volume_adapter.set_volume(v) for v in (42, 45, 48, 50, 53, 55, 58, 60)])
    assert volume_adapter.dlna.max_in_flight == 1
    assert volume_adapter.dlna.calls == [42, 60]


@pytest.mark.asyncio
async def test_requested_volume_is_reported_while_applied(volume_adapter):
    task = asyncio.ensure_future(volume_adapter.set_volume(60))
    await asyncio.sleep(0)
    assert volume_adapter.state.volume == 40
    assert volume_adapter._reported_volume() == 60
    await task
    assert volume_adapter._reported_volume() == 60


@pytest.mark.asyncio
async def test_failed_set_volume_drops_pending_values(volume_adapter):
    async def failing(volume):
        await asyncio.sleep(0.01)
        raise TimeoutError()

    volume_adapter.dlna.set_volume = failing
    results = await asyncio.gather(*[volume_adapter.set_volume(v) for v in (10, 20)], return_exceptions=True)
    assert isinstance(results[0], asyncio.TimeoutError)
    assert volume_adapter._pending_volume is None
    assert volume_adapter._reported_volume() == 40
