from urllib.parse import urljoin

from sonoplay.core.ids import DeviceId, LocationUrl
from sonoplay.dlna.dlna_device import DlnaDevice
from sonoplay.dlna.upnp_documents import (
    ActionSpec,
    DescriptionFingerprint,
    DeviceDescription,
    ServiceEndpoint,
    ServiceSpec,
    VolumeRange,
)
from sonoplay.dlna.xml import UPNP_AVT_SERVICE_TYPE, UPNP_RC_SERVICE_TYPE

RENDERER_LOCATION = "http://10.0.0.5:1400/description.xml"


def make_endpoint(
    service_type: str,
    location: str = RENDERER_LOCATION,
    control_path: str = "/ctl",
    event_path: str = "/evt",
    scpd_path: str = "/scpd.xml",
) -> ServiceEndpoint:
    return ServiceEndpoint(
        service_type=service_type,
        control_url=urljoin(location, control_path),
        event_url=urljoin(location, event_path),
        scpd_url=urljoin(location, scpd_path),
    )


def make_service_spec(*action_names: str, volume_range: VolumeRange | None = None) -> ServiceSpec:
    return ServiceSpec(
        actions={name: ActionSpec(name=name, argument_names=()) for name in action_names},
        volume_range=volume_range or VolumeRange(),
    )


def make_dlna_device(
    location: str = RENDERER_LOCATION,
    *,
    udn: str = "renderer-1",
    name: str = "Renderer",
    manufacturer: str = "",
    model: str = "Renderer",
    av_transport: ServiceEndpoint | None = None,
    av_transport_actions: tuple[str, ...] = (),
    volume_range: VolumeRange | None = None,
) -> DlnaDevice:
    avt = av_transport or make_endpoint(UPNP_AVT_SERVICE_TYPE, location)
    rc = make_endpoint(UPNP_RC_SERVICE_TYPE, location, "/rc")
    description = DeviceDescription(
        friendly_name=name,
        udn=DeviceId(udn),
        manufacturer=manufacturer,
        model=model,
        av_transport=avt,
        rendering_control=rc,
        services={UPNP_AVT_SERVICE_TYPE: avt, UPNP_RC_SERVICE_TYPE: rc},
        fingerprint=DescriptionFingerprint(dlna_cap=None, dlna_doc=None, model_name=None, model_description=None),
    )
    specs = {
        avt: make_service_spec(*av_transport_actions),
        rc: make_service_spec(volume_range=volume_range),
    }
    return DlnaDevice(LocationUrl(location), description, specs)
