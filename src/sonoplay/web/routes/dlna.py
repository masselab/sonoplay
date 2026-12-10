from fastapi import APIRouter, Request

from sonoplay.dlna.registry import get_device_by_uuid
from sonoplay.dlna.renderer_replies import TransportChangeEvent
from sonoplay.plex.adapters import adapter_by_device
from sonoplay.web.validation import CallbackDeviceId

router = APIRouter()


@router.api_route("/dlna/callback/{uuid}", methods=["NOTIFY"])
async def dlna_subscribe(request: Request, device_id: CallbackDeviceId) -> str:
    device = await get_device_by_uuid(device_id)
    if device is None:
        return ""
    adapter = await adapter_by_device(device)
    event = TransportChangeEvent.from_notify(await request.body())
    if event is not None:
        adapter.update_state(event)
    return ""
