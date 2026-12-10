from unittest.mock import MagicMock

import pytest

from sonoplay.plex.adapters import PlexDlnaAdapter


@pytest.fixture
def stopped_adapter(uninitialized_adapter: PlexDlnaAdapter) -> PlexDlnaAdapter:
    state = MagicMock()
    state.state = "STOPPED"
    uninitialized_adapter.state = state
    uninitialized_adapter.queue = None
    return uninitialized_adapter


@pytest.mark.asyncio
async def test_get_state_returns_none_when_stopped(stopped_adapter):
    result = await stopped_adapter.get_state()
    assert result is None


@pytest.mark.asyncio
async def test_get_state_returns_none_when_no_media(stopped_adapter):
    stopped_adapter.state.state = "NO_MEDIA_PRESENT"
    result = await stopped_adapter.get_state()
    assert result is None


@pytest.mark.asyncio
async def test_get_state_returns_none_when_transport_state_is_none(stopped_adapter):
    stopped_adapter.state.state = None
    result = await stopped_adapter.get_state()
    assert result is None


@pytest.mark.asyncio
async def test_get_state_returns_none_without_state_tracker(stopped_adapter):
    stopped_adapter.state = None
    result = await stopped_adapter.get_state()
    assert result is None


@pytest.mark.asyncio
async def test_get_state_returns_none_without_queue_even_when_playing(stopped_adapter):
    stopped_adapter.state.state = "PLAYING"
    stopped_adapter.queue = None
    result = await stopped_adapter.get_state()
    assert result is None
