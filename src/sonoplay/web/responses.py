from fastapi.responses import Response

from sonoplay.core.ids import DeviceId
from sonoplay.dlna.dlna_device import DlnaDevice
from sonoplay.dlna.registry import get_device_by_uuid
from sonoplay.dlna.virtual.devices import VirtualDlnaDevice
from sonoplay.plex.headers import plex_server_response_headers

XML_HEADER = '<?xml version="1.0" encoding="UTF-8"?>\n'


XML_OK = XML_HEADER + '<Response code="200" status="OK"/>'


def _unknown_target_headers(device_id: DeviceId) -> dict[str, str]:
    return {
        "Accept": "*/*",
        "Connection": "keep-alive",
        "Accept-Language": "en",
        "X-Plex-Client-Identifier": device_id,
    }


def device_response(content: str, device: DlnaDevice | VirtualDlnaDevice) -> Response:
    return Response(content=content, headers=plex_server_response_headers(device))


async def target_response(content: str, device_id: DeviceId) -> Response:
    device = await get_device_by_uuid(device_id)
    if device is None:
        return Response(content=content, headers=_unknown_target_headers(device_id))
    return device_response(content, device)
