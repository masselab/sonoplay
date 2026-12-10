import asyncio

from sonoplay.core.ids import TrackUri
from sonoplay.dlna.renderer_replies import TransportChangeEvent
from sonoplay.dlna.transport_state import TransportState
from sonoplay.plex.state_change import (
    FieldChange,
    RendererSnapshot,
    StateChange,
    StateChangeWaiter,
    StateField,
    StateUpdate,
    UriUpdate,
)


def test_empty_change_is_falsy() -> None:
    assert not StateChange()


def test_uri_cleared_to_none_still_counts_as_a_change() -> None:
    change = StateChange(current_uri=FieldChange("http://pms/a.flac", None))

    assert change
    assert change.changed_fields == {StateField.CURRENT_URI}
    assert (change.old_uri, change.new_uri) == ("http://pms/a.flac", None)


def test_regular_elapsed_tick_is_recognised() -> None:
    assert StateChange(elapsed=FieldChange(1000, 2000)).is_only_a_regular_elapsed_tick
    assert not StateChange(elapsed=FieldChange(1000, 9000)).is_only_a_regular_elapsed_tick
    assert not StateChange(elapsed=FieldChange(1000, 2000), volume=FieldChange(10, 20)).is_only_a_regular_elapsed_tick


def test_waiter_without_fields_wakes_on_any_change() -> None:
    assert StateChangeWaiter(event=asyncio.Event()).is_woken_by(StateChange(muted=FieldChange(False, True)))


def test_waiter_wakes_only_on_its_fields() -> None:
    waiter = StateChangeWaiter(event=asyncio.Event(), fields=frozenset({StateField.VOLUME}))

    assert waiter.is_woken_by(StateChange(volume=FieldChange(10, 20)))
    assert not waiter.is_woken_by(StateChange(elapsed=FieldChange(1000, 2000)))
    assert not waiter.is_woken_by(StateChange(muted=FieldChange(False, True)))


def _event(
    state: TransportState | None = None, uri: TrackUri | None = None, elapsed_ms: int | None = None
) -> TransportChangeEvent:
    return TransportChangeEvent(state=state, uri=uri, elapsed_ms=elapsed_ms)


def test_event_without_uri_keeps_the_current_uri() -> None:
    update = StateUpdate.from_event(_event(state=TransportState.PLAYING))

    assert update == StateUpdate(state=TransportState.PLAYING, uri=UriUpdate.KEEP, elapsed_ms=None)
    assert update.next_uri(TrackUri("http://pms/a.flac")) == "http://pms/a.flac"


def test_event_with_uri_replaces_the_current_uri() -> None:
    update = StateUpdate.from_event(_event(uri=TrackUri("http://pms/b.flac"), elapsed_ms=0))

    assert update.next_uri(TrackUri("http://pms/a.flac")) == "http://pms/b.flac"
    assert update.elapsed_ms == 0


def _snapshot(**overrides: object) -> RendererSnapshot:
    values: dict[str, object] = {
        "state": TransportState.PLAYING,
        "volume": 30,
        "elapsed": 1000,
        "current_uri": TrackUri("http://pms/a.flac"),
        "current_track_duration": 180000,
        "muted": False,
    }
    values.update(overrides)
    return RendererSnapshot(**values)


def test_change_between_equal_snapshots_is_empty() -> None:
    assert not StateChange.between(_snapshot(), _snapshot())


def test_change_between_snapshots_holds_only_the_fields_that_moved() -> None:
    change = StateChange.between(_snapshot(), _snapshot(state=TransportState.STOPPED, current_uri=None))

    assert change.changed_fields == {StateField.STATE, StateField.CURRENT_URI}
    assert (change.old_state, change.new_state) == (TransportState.PLAYING, TransportState.STOPPED)
    assert change.new_uri is None
