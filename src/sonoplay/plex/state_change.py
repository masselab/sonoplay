import asyncio
from dataclasses import dataclass, field
from enum import StrEnum

NORMAL_ELAPSED_TICK_MS = 1000


class StateField(StrEnum):
    STATE = "state"
    VOLUME = "volume"
    ELAPSED = "elapsed"
    CURRENT_URI = "current_uri"
    CURRENT_TRACK_DURATION = "current_track_duration"
    MUTED = "muted"


@dataclass(frozen=True)
class FieldChange[T]:
    old: T
    new: T


@dataclass(frozen=True)
class StateChange:
    state: FieldChange[str | None] | None = None
    volume: FieldChange[int | None] | None = None
    elapsed: FieldChange[int] | None = None
    current_uri: FieldChange[str | None] | None = None
    current_track_duration: FieldChange[int | None] | None = None
    muted: FieldChange[bool | None] | None = None

    @property
    def changed_fields(self) -> frozenset[StateField]:
        changes = (
            (StateField.STATE, self.state),
            (StateField.VOLUME, self.volume),
            (StateField.ELAPSED, self.elapsed),
            (StateField.CURRENT_URI, self.current_uri),
            (StateField.CURRENT_TRACK_DURATION, self.current_track_duration),
            (StateField.MUTED, self.muted),
        )
        return frozenset(name for name, change in changes if change is not None)

    def __bool__(self) -> bool:
        return bool(self.changed_fields)

    @property
    def new_state(self) -> str | None:
        return self.state.new if self.state else None

    @property
    def old_state(self) -> str | None:
        return self.state.old if self.state else None

    @property
    def new_uri(self) -> str | None:
        return self.current_uri.new if self.current_uri else None

    @property
    def old_uri(self) -> str | None:
        return self.current_uri.old if self.current_uri else None

    @property
    def elapsed_jumped(self) -> bool:
        return self.elapsed is not None and not (0 <= self.elapsed.new - self.elapsed.old <= NORMAL_ELAPSED_TICK_MS)

    @property
    def is_only_a_regular_elapsed_tick(self) -> bool:
        return self.changed_fields == {StateField.ELAPSED} and not self.elapsed_jumped


@dataclass(frozen=True)
class StateChangeWaiter:
    event: asyncio.Event
    fields: frozenset[StateField] = field(default_factory=frozenset)
    wake_on_elapsed_jump: bool = False

    def is_woken_by(self, change: StateChange) -> bool:
        if not self.fields and not self.wake_on_elapsed_jump:
            return True
        return bool(self.fields & change.changed_fields) or (self.wake_on_elapsed_jump and change.elapsed_jumped)
