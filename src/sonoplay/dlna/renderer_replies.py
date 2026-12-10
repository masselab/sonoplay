from collections.abc import Mapping
from dataclasses import dataclass
import logging
from typing import Self

from sonoplay.core.ids import TrackUri, parse_track_uri
from sonoplay.dlna.transport_state import TransportState, parse_transport_state
from sonoplay.dlna.xml import XmlElement, element, elements, extract_value, parse_duration_ms, parse_xml, text

logger = logging.getLogger(__name__)

TRUTHY_UPNP_BOOLEANS = frozenset({"1", "true", "yes"})


@dataclass(frozen=True)
class ActionResponse:
    out_args: Mapping[str, str]


@dataclass(frozen=True)
class UpnpFault:
    message: str
    reported_in_error_description: bool


@dataclass(frozen=True)
class UnreadableReply:
    reason: str


@dataclass(frozen=True)
class MissingResponseElement:
    pass


type SoapReply = ActionResponse | UpnpFault | UnreadableReply | MissingResponseElement


def _fault_message(fault: XmlElement) -> str:
    error_code = text(fault, "detail", "UPnPError", "errorCode")
    error_desc = text(fault, "detail", "UPnPError", "errorDescription")
    faultstring = text(fault, "faultstring")
    if error_desc or error_code:
        return f"UPnP error {error_code}: {error_desc}"
    if faultstring:
        return f"SOAP Fault: {faultstring}"
    return "SOAP Fault (no details)"


XMLTODICT_NON_CHILD_KEY_PREFIXES = ("@", "#")


def _out_args(response: XmlElement) -> dict[str, str]:
    return {
        name: value
        for name, raw in response.items()
        if not name.startswith(XMLTODICT_NON_CHILD_KEY_PREFIXES) and (value := extract_value(raw)) is not None
    }


def parse_soap_reply(action: str, sanitized_xml: str) -> SoapReply:
    try:
        envelope = parse_xml(sanitized_xml)
    except Exception as parse_error:
        return UnreadableReply(reason=str(parse_error))
    body = element(envelope, "Envelope", "Body")
    fault = element(body, "Fault")
    if fault and text(fault, "detail", "UPnPError", "errorDescription") is not None:
        return UpnpFault(message=_fault_message(fault), reported_in_error_description=True)
    response_name = f"{action}Response"
    if body is not None and response_name in body:
        return ActionResponse(out_args=_out_args(element(body, response_name) or {}))
    if fault:
        return UpnpFault(message=_fault_message(fault), reported_in_error_description=False)
    return MissingResponseElement()


@dataclass(frozen=True)
class TransportInfo:
    state: TransportState

    @classmethod
    def from_soap(cls, out_args: Mapping[str, str]) -> Self | None:
        state = parse_transport_state(out_args.get("CurrentTransportState"))
        return None if state is None else cls(state=state)


@dataclass(frozen=True)
class PositionInfo:
    track_uri: TrackUri | None
    elapsed_ms: int
    track_duration_ms: int

    @classmethod
    def from_soap(cls, out_args: Mapping[str, str]) -> Self:
        return cls(
            track_uri=parse_track_uri(out_args.get("TrackURI")),
            elapsed_ms=parse_duration_ms(out_args.get("RelTime")),
            track_duration_ms=parse_duration_ms(out_args.get("TrackDuration")),
        )


def volume_from_soap(out_args: Mapping[str, str]) -> int | None:
    reported = out_args.get("CurrentVolume")
    if reported is None:
        return None
    try:
        return int(reported)
    except ValueError:
        return None


def mute_from_soap(out_args: Mapping[str, str]) -> bool | None:
    reported = out_args.get("CurrentMute")
    if reported is None:
        return None
    return reported.strip().lower() in TRUTHY_UPNP_BOOLEANS


def play_allowed_from_soap(out_args: Mapping[str, str]) -> bool:
    return "Play" in out_args.get("Actions", "")


def _reported_elapsed_ms(instance: XmlElement) -> int | None:
    position = text(instance, "RelativeTimePosition", "@val")
    return parse_duration_ms(position) if position else None


@dataclass(frozen=True)
class TransportChangeEvent:
    state: TransportState | None
    uri: TrackUri | None
    elapsed_ms: int | None

    @classmethod
    def from_notify(cls, body: bytes) -> Self | None:
        notify = parse_xml(body)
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
