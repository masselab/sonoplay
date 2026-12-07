import asyncio

from sonoplay.plex.state_change import FieldChange, StateChange, StateChangeWaiter, StateField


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


def test_waiter_wakes_only_on_its_fields_or_an_elapsed_jump() -> None:
    waiter = StateChangeWaiter(event=asyncio.Event(), fields=frozenset({StateField.VOLUME}), wake_on_elapsed_jump=True)

    assert waiter.is_woken_by(StateChange(volume=FieldChange(10, 20)))
    assert waiter.is_woken_by(StateChange(elapsed=FieldChange(1000, 60000)))
    assert not waiter.is_woken_by(StateChange(elapsed=FieldChange(1000, 2000)))
    assert not waiter.is_woken_by(StateChange(muted=FieldChange(False, True)))
