import asyncio
from dataclasses import dataclass, field
from enum import Enum, StrEnum
from typing import Self

from sonoplay.core.ids import TrackUri
from sonoplay.dlna.renderer_replies import TransportChangeEvent
from sonoplay.dlna.transport_state import TransportState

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
class RendererSnapshot:
    state: TransportState | None
    volume: int | None
    elapsed: int
    current_uri: TrackUri | None
    current_track_duration: int
    muted: bool | None


def _change[T](old: T, new: T) -> FieldChange[T] | None:
    return None if old == new else FieldChange(old, new)


@dataclass(frozen=True)
class StateChange:
    state: FieldChange[TransportState | None] | None = None
    volume: FieldChange[int | None] | None = None
    elapsed: FieldChange[int] | None = None
    current_uri: FieldChange[TrackUri | None] | None = None
    current_track_duration: FieldChange[int] | None = None
    muted: FieldChange[bool | None] | None = None

    @classmethod
    def between(cls, before: RendererSnapshot, after: RendererSnapshot) -> Self:
        return cls(
            state=_change(before.state, after.state),
            volume=_change(before.volume, after.volume),
            elapsed=_change(before.elapsed, after.elapsed),
            current_uri=_change(before.current_uri, after.current_uri),
            current_track_duration=_change(before.current_track_duration, after.current_track_duration),
            muted=_change(before.muted, after.muted),
        )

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
    def new_state(self) -> TransportState | None:
        return self.state.new if self.state else None

    @property
    def old_state(self) -> TransportState | None:
        return self.state.old if self.state else None

    @property
    def new_uri(self) -> TrackUri | None:
        return self.current_uri.new if self.current_uri else None

    @property
    def old_uri(self) -> TrackUri | None:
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

    def is_woken_by(self, change: StateChange) -> bool:
        return not self.fields or bool(self.fields & change.changed_fields)


class UriUpdate(Enum):
    KEEP = "keep"
    CLEAR = "clear"


@dataclass(frozen=True)
class StateUpdate:
    state: TransportState | None = None
    uri: TrackUri | UriUpdate = UriUpdate.KEEP
    elapsed_ms: int | None = None

    @classmethod
    def from_event(cls, event: TransportChangeEvent) -> Self:
        return cls(
            state=event.state,
            uri=UriUpdate.KEEP if event.uri is None else event.uri,
            elapsed_ms=event.elapsed_ms,
        )

    def next_uri(self, current: TrackUri | None) -> TrackUri | None:
        match self.uri:
            case UriUpdate.KEEP:
                return current
            case UriUpdate.CLEAR:
                return None
            case uri:
                return uri


@dataclass(frozen=True)
class PolledTransport:
    uri: TrackUri
    state: TransportState
