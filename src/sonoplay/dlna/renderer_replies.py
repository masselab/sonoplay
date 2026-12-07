from dataclasses import dataclass
from datetime import timedelta

from sonoplay.dlna.xml import XmlElement, element, elements, parse_timedelta, text

TRUTHY_UPNP_BOOLEANS = frozenset({"1", "true", "yes"})


@dataclass(frozen=True)
class TransportInfo:
    state: str | None

    @classmethod
    def from_soap(cls, body: XmlElement) -> "TransportInfo":
        return cls(state=text(body, "CurrentTransportState") or None)


@dataclass(frozen=True)
class PositionInfo:
    track_uri: str | None
    elapsed: timedelta
    track_duration: timedelta

    @classmethod
    def from_soap(cls, body: XmlElement) -> "PositionInfo":
        return cls(
            track_uri=text(body, "TrackURI"),
            elapsed=parse_timedelta(body.get("RelTime")),
            track_duration=parse_timedelta(body.get("TrackDuration")),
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


@dataclass(frozen=True)
class TransportChangeEvent:
    state: str
    uri: str
    position: str

    @classmethod
    def from_notify(cls, notify: XmlElement) -> "TransportChangeEvent | None":
        for event_property in elements(element(notify, "propertyset"), "property"):
            instance = element(event_property, "LastChange", "Event", "InstanceID")
            if instance is None:
                continue
            return cls(
                state=text(instance, "TransportState", "@val") or "",
                uri=text(instance, "AVTransportURI", "@val") or "",
                position=text(instance, "RelativeTimePosition", "@val") or "",
            )
        return None

    @property
    def is_empty(self) -> bool:
        return not self.state and not self.uri and not self.position
