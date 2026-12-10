from collections.abc import Iterator, Mapping
from dataclasses import dataclass
import logging
import re
from urllib.parse import urljoin

from pydantic import BaseModel, ConfigDict, Field

from sonoplay.core.ids import DeviceId, LocationUrl
from sonoplay.dlna.xml import (
    UPNP_AVT_SERVICE_TYPE,
    UPNP_RC_SERVICE_TYPE,
    XmlElement,
    element,
    elements,
    parse_xml,
    text,
)
from sonoplay.settings import settings

logger = logging.getLogger(__name__)

MISSING_IDENTITY_MESSAGE = "no friendlyName or UDN in device description"
REQUIRED_RENDERER_SERVICE_TYPES = (UPNP_AVT_SERVICE_TYPE, UPNP_RC_SERVICE_TYPE)
SERVICE_TYPE_BY_LOWERCASE_PREFIX = {
    "urn:schemas-upnp-org:service:avtransport:": UPNP_AVT_SERVICE_TYPE,
    "urn:schemas-upnp-org:service:renderingcontrol:": UPNP_RC_SERVICE_TYPE,
}
VOLUME_STATE_VARIABLE = "Volume"


class NotARendererError(Exception):
    pass


@dataclass(frozen=True)
class ServiceEndpoint:
    service_type: str
    control_url: str
    event_url: str
    scpd_url: str


class DescriptionFingerprint(BaseModel):
    model_config = ConfigDict(frozen=True)

    dlna_cap: str | None = Field(serialization_alias="X_DLNACAP")
    dlna_doc: str | None = Field(serialization_alias="X_DLNADOC")
    model_name: str | None = Field(serialization_alias="modelName")
    model_description: str | None = Field(serialization_alias="modelDescription")


@dataclass(frozen=True)
class DeviceDescription:
    friendly_name: str
    udn: DeviceId
    manufacturer: str
    model: str
    av_transport: ServiceEndpoint
    rendering_control: ServiceEndpoint
    services: Mapping[str, ServiceEndpoint]
    fingerprint: DescriptionFingerprint


@dataclass(frozen=True)
class ActionSpec:
    name: str
    argument_names: tuple[str, ...]


@dataclass(frozen=True)
class VolumeRange:
    minimum: int = 0
    maximum: int = 100
    step: int = 1


@dataclass(frozen=True)
class ServiceSpec:
    actions: Mapping[str, ActionSpec]
    volume_range: VolumeRange


def normalized_service_type(service_type: str) -> str:
    lowered = service_type.lower()
    return next(
        (normalized for prefix, normalized in SERVICE_TYPE_BY_LOWERCASE_PREFIX.items() if lowered.startswith(prefix)),
        service_type,
    )


def _without_default_namespace(xml: str) -> str:
    return re.sub(' xmlns="[^"]+"', "", xml, count=1)


def _device_tree(device_section: XmlElement) -> Iterator[XmlElement]:
    yield device_section
    for child in elements(device_section.get("deviceList"), "device"):
        yield from _device_tree(child)


def _declared_services(section: XmlElement) -> Iterator[tuple[str, XmlElement]]:
    for service in elements(section.get("serviceList"), "service"):
        service_type = text(service, "serviceType")
        if service_type:
            yield service_type, service


def _service_endpoint(service_type: str, service: XmlElement, location: LocationUrl) -> ServiceEndpoint:
    return ServiceEndpoint(
        service_type=service_type,
        control_url=urljoin(location, text(service, "controlURL") or ""),
        event_url=urljoin(location, text(service, "eventSubURL") or ""),
        scpd_url=urljoin(location, text(service, "SCPDURL") or ""),
    )


def _service_endpoints(device: XmlElement, location: LocationUrl) -> dict[str, ServiceEndpoint]:
    endpoints: dict[str, ServiceEndpoint] = {}
    for section in _device_tree(device):
        for service_type, service in _declared_services(section):
            endpoints.setdefault(
                normalized_service_type(service_type), _service_endpoint(service_type, service, location)
            )
    return endpoints


def _declares_av_transport(section: XmlElement) -> bool:
    return any(
        normalized_service_type(service_type) == UPNP_AVT_SERVICE_TYPE
        for service_type, _ in _declared_services(section)
    )


def _renderer_section_name(device: XmlElement) -> str:
    return next(
        (
            name
            for section in _device_tree(device)
            if _declares_av_transport(section) and (name := text(section, "friendlyName"))
        ),
        "",
    )


def _display_name(root_name: str, renderer_name: str) -> str:
    return renderer_name if renderer_name and renderer_name.lower() != root_name.lower() else root_name


def parse_device_description(xml: str, location: LocationUrl) -> DeviceDescription:
    device = element(parse_xml(_without_default_namespace(xml)), "root", "device")
    if device is None:
        raise NotARendererError(MISSING_IDENTITY_MESSAGE)
    name = _display_name(text(device, "friendlyName") or "", _renderer_section_name(device))
    udn = (text(device, "UDN") or "").removeprefix("uuid:")
    if not name or not udn:
        raise NotARendererError(MISSING_IDENTITY_MESSAGE)
    services = _service_endpoints(device, location)
    av_transport = services.get(UPNP_AVT_SERVICE_TYPE)
    rendering_control = services.get(UPNP_RC_SERVICE_TYPE)
    if av_transport is None or rendering_control is None:
        missing = [service_type for service_type in REQUIRED_RENDERER_SERVICE_TYPES if service_type not in services]
        raise NotARendererError(f"{name} is not a media renderer (missing {', '.join(missing)})")
    return DeviceDescription(
        friendly_name=name,
        udn=DeviceId(udn),
        manufacturer=text(device, "manufacturer") or "",
        model=text(device, "modelDescription") or settings.product,
        av_transport=av_transport,
        rendering_control=rendering_control,
        services=services,
        fingerprint=DescriptionFingerprint(
            dlna_cap=text(device, "X_DLNACAP"),
            dlna_doc=text(device, "X_DLNADOC"),
            model_name=text(device, "modelName"),
            model_description=text(device, "modelDescription"),
        ),
    )


def _action_spec(name: str, action: XmlElement) -> ActionSpec:
    arguments = elements(element(action, "argumentList"), "argument")
    return ActionSpec(name=name, argument_names=tuple(arg for argument in arguments if (arg := text(argument, "name"))))


def _action_specs(spec: XmlElement) -> dict[str, ActionSpec]:
    actions: dict[str, ActionSpec] = {}
    for action in elements(element(spec, "scpd", "actionList"), "action"):
        name = text(action, "name")
        if name:
            actions.setdefault(name, _action_spec(name, action))
    return actions


def _int_or_default(reported: str | None, default: int) -> int:
    return default if reported is None else int(reported)


def _volume_range(spec: XmlElement) -> VolumeRange:
    allowed_range = next(
        (
            found
            for variable in elements(element(spec, "scpd", "serviceStateTable"), "stateVariable")
            if text(variable, "name") == VOLUME_STATE_VARIABLE and (found := element(variable, "allowedValueRange"))
        ),
        None,
    )
    if allowed_range is None:
        return VolumeRange()
    defaults = VolumeRange()
    try:
        return VolumeRange(
            minimum=_int_or_default(text(allowed_range, "minimum"), defaults.minimum),
            maximum=_int_or_default(text(allowed_range, "maximum"), defaults.maximum),
            step=_int_or_default(text(allowed_range, "step"), defaults.step),
        )
    except ValueError:
        logger.exception("Unexpected error parsing volume range")
        return defaults


def parse_service_spec(xml: str) -> ServiceSpec:
    spec = parse_xml(_without_default_namespace(xml))
    return ServiceSpec(actions=_action_specs(spec), volume_range=_volume_range(spec))
