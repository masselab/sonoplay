from dataclasses import dataclass
import logging
from typing import Self

from sonoplay.core.ids import TrackUri, parse_track_uri
from sonoplay.dlna.transport_state import TransportState, parse_transport_state
from sonoplay.dlna.xml import XmlElement, element, elements, parse_duration_ms, text

logger = logging.getLogger(__name__)

TRUTHY_UPNP_BOOLEANS = frozenset({"1", "true", "yes"})


@dataclass(frozen=True)
class TransportInfo:
    state: TransportState

    @classmethod
    def from_soap(cls, body: XmlElement) -> Self | None:
        state = parse_transport_state(text(body, "CurrentTransportState"))
        return None if state is None else cls(state=state)


@dataclass(frozen=True)
class PositionInfo:
    track_uri: TrackUri | None
    elapsed_ms: int
    track_duration_ms: int

    @classmethod
    def from_soap(cls, body: XmlElement) -> Self:
        return cls(
            track_uri=parse_track_uri(text(body, "TrackURI")),
            elapsed_ms=parse_duration_ms(body.get("RelTime")),
            track_duration_ms=parse_duration_ms(body.get("TrackDuration")),
        )


def volume_from_soap(body: XmlElement) -> int | None:
    reported = text(body, "CurrentVolume")
    if reported is None:
        return None
    try:
        return int(reported)
    except ValueError:
        return None


def mute_from_soap(body: XmlElement) -> bool | None:
    reported = text(body, "CurrentMute")
    if reported is None:
        return None
    return reported.strip().lower() in TRUTHY_UPNP_BOOLEANS


def play_allowed_from_soap(body: XmlElement) -> bool:
    return "Play" in (text(body, "Actions") or "")


def _reported_elapsed_ms(instance: XmlElement) -> int | None:
    position = text(instance, "RelativeTimePosition", "@val")
    return parse_duration_ms(position) if position else None


@dataclass(frozen=True)
class TransportChangeEvent:
    state: TransportState | None
    uri: TrackUri | None
    elapsed_ms: int | None

    @classmethod
    def from_notify(cls, notify: XmlElement) -> Self | None:
        instance = next(
            (
                found
                for event_property in elements(element(notify, "propertyset"), "property")
                if (found := element(event_property, "LastChange", "Event", "InstanceID")) is not None
            ),
            None,
        )
        if instance is None:
            return None
        event = cls(
            state=parse_transport_state(text(instance, "TransportState", "@val")),
            uri=parse_track_uri(text(instance, "AVTransportURI", "@val")),
            elapsed_ms=_reported_elapsed_ms(instance),
        )
        if event == cls(state=None, uri=None, elapsed_ms=None):
            logger.debug("ignoring notice no info")
            return None
        return event
