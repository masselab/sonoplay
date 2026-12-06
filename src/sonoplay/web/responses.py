from fastapi.responses import Response

from sonoplay.dlna.dlna_device import (
    DlnaDevice,
)
from sonoplay.dlna.registry import get_device_by_uuid
from sonoplay.dlna.virtual.devices import VirtualDlnaDevice
from sonoplay.plex.headers import plex_server_response_headers

XML_HEADER = '<?xml version="1.0" encoding="UTF-8"?>\n'


XML_OK = XML_HEADER + '<Response code="200" status="OK"/>'


async def build_response(
    content: str,
    device: DlnaDevice | VirtualDlnaDevice | None = None,
    target_uuid: str | None = None,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> Response:
    if device is None and target_uuid is None:
        raise Exception("device and target uuid cannot both be none")
    if device is None and target_uuid is not None:
        device = await get_device_by_uuid(target_uuid)
    if device is None:
        if headers is None:
            headers = {"Accept": "*/*", "Connection": "keep-alive", "Accept-Language": "en"}
            if target_uuid is not None:
                headers["X-Plex-Client-Identifier"] = target_uuid
    elif headers is None:
        headers = plex_server_response_headers(device)
    return Response(content=content, status_code=status_code, headers=headers)
