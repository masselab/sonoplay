from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from sonoplay.core.ids import TrackUri
from sonoplay.dlna.renderer_replies import TransportChangeEvent
from sonoplay.dlna.transport_state import TransportState
from sonoplay.plex.adapters import PlexDlnaAdapter
from sonoplay.plex.dlna_state import DlnaState
from sonoplay.plex.state_change import StateChange, StateUpdate, UriUpdate

LOADED_URI = TrackUri("http://pms/a.flac")


@pytest.fixture
def state(uninitialized_adapter: PlexDlnaAdapter) -> Iterator[DlnaState]:
    changes: list[StateChange] = []
    uninitialized_adapter.dlna = SimpleNamespace(name="renderer")
    with patch.object(DlnaState, "start_looping"):
        dlna_state = DlnaState(uninitialized_adapter, lambda changed, **_: changes.append(changed))
        dlna_state.state = TransportState.PLAYING
        dlna_state.current_uri = LOADED_URI
        dlna_state.elapsed = 4000
        yield dlna_state


def test_update_keeps_the_uri_unless_told_otherwise(state: DlnaState) -> None:
    with patch.object(DlnaState, "start_looping"):
        state.update(StateUpdate(state=TransportState.PAUSED_PLAYBACK))

    assert (state.state, state.current_uri, state.elapsed) == (TransportState.PAUSED_PLAYBACK, LOADED_URI, 4000)


def test_update_clears_the_uri_and_sets_elapsed_ms(state: DlnaState) -> None:
    with patch.object(DlnaState, "start_looping"):
        state.update(StateUpdate(uri=UriUpdate.CLEAR, elapsed_ms=1500))

    assert (state.state, state.current_uri, state.elapsed) == (TransportState.PLAYING, None, 1500)


def test_adapter_applies_a_notify_state_and_keeps_the_unreported_uri(
    uninitialized_adapter: PlexDlnaAdapter, state: DlnaState
) -> None:
    uninitialized_adapter.state = state
    event = TransportChangeEvent(state=TransportState.STOPPED, uri=None, elapsed_ms=None)

    with patch.object(DlnaState, "start_looping"):
        uninitialized_adapter.update_state(event)

    assert (state.state, state.current_uri) == (TransportState.STOPPED, LOADED_URI)
