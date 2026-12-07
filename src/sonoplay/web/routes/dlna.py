from fastapi import APIRouter, Request

from sonoplay.dlna.registry import get_device_by_uuid
from sonoplay.dlna.renderer_replies import TransportChangeEvent
from sonoplay.dlna.xml import parse_xml
from sonoplay.plex.adapters import adapter_by_device
from sonoplay.web.validation import require_valid_uuid

router = APIRouter()


@router.api_route("/dlna/callback/{uuid}", methods=["NOTIFY"])
async def dlna_subscribe(request: Request, uuid: str) -> str:
    require_valid_uuid(uuid)
    device = await get_device_by_uuid(uuid)
    if device is None:
        return ""
    adapter = await adapter_by_device(device)
    b = await request.body()
    event = TransportChangeEvent.from_notify(parse_xml(b))
    if event is not None:
        adapter.update_state(event)
    return ""
