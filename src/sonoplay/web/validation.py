from typing import Annotated

from fastapi import Depends, Form, Header, HTTPException, Query, Request
from pydantic import BeforeValidator, ValidationError

from sonoplay.core.ids import ClientId, DeviceId, parse_client_id, parse_device_id
from sonoplay.dlna.dlna_device import DlnaDevice
from sonoplay.dlna.registry import get_device_by_uuid
from sonoplay.dlna.virtual.devices import VirtualDlnaDevice
from sonoplay.plex.companion import MediaType, parse_media_type
from sonoplay.plex.play_queue import PlayQueueKey, parse_play_queue_key
from sonoplay.plex.server import PlexServer
from sonoplay.web.lifecycle import guess_host_ip

type Device = DlnaDevice | VirtualDlnaDevice


def _device_id_or_400(raw: str | None) -> DeviceId:
    device_id = None if raw is None else parse_device_id(raw)
    if device_id is None:
        raise HTTPException(status_code=400, detail="Invalid UUID format")
    return device_id


async def device_or_404(device_id: DeviceId) -> Device:
    device = await get_device_by_uuid(device_id)
    if device is None:
        raise HTTPException(404, f"device not found {device_id}")
    return device


def target_id(raw: Annotated[str | None, Header(alias="x-plex-target-client-identifier")] = None) -> DeviceId:
    return _device_id_or_400(raw)


TargetId = Annotated[DeviceId, Depends(target_id)]


async def host_learning_target_id(device_id: TargetId, request: Request) -> DeviceId:
    await guess_host_ip(request)
    return device_id


HostLearningTargetId = Annotated[DeviceId, Depends(host_learning_target_id)]


async def target_device(device_id: TargetId) -> Device:
    return await device_or_404(device_id)


Target = Annotated[Device, Depends(target_device)]


async def host_learning_target_device(device_id: HostLearningTargetId) -> Device:
    return await device_or_404(device_id)


HostLearningTarget = Annotated[Device, Depends(host_learning_target_device)]

MediaTypeQuery = Annotated[MediaType, Query(alias="type"), BeforeValidator(parse_media_type)]


async def music_target(device_id: TargetId, media_type: MediaTypeQuery = MediaType.MUSIC) -> Device | None:
    if media_type is not MediaType.MUSIC:
        return None
    return await device_or_404(device_id)


MusicTarget = Annotated[Device | None, Depends(music_target)]


def callback_device_id(uuid: str) -> DeviceId:
    return _device_id_or_400(uuid)


CallbackDeviceId = Annotated[DeviceId, Depends(callback_device_id)]


def virtual_device_id(virtual_uuid: str) -> DeviceId:
    return _device_id_or_400(virtual_uuid)


VirtualDeviceIdPath = Annotated[DeviceId, Depends(virtual_device_id)]


def form_device_id(uuid: Annotated[str, Form()]) -> DeviceId:
    return _device_id_or_400(uuid)


FormDeviceId = Annotated[DeviceId, Depends(form_device_id)]


def play_queue_key(raw: Annotated[str, Query(alias="containerKey")]) -> PlayQueueKey:
    key = parse_play_queue_key(raw)
    if key is None:
        raise HTTPException(422, "containerKey is not a /playQueues/<id> key")
    return key


PlayQueueKeyQuery = Annotated[PlayQueueKey, Depends(play_queue_key)]


def client_id(raw: Annotated[str | None, Header(alias="x-plex-client-identifier")] = None) -> ClientId | None:
    return parse_client_id(raw)


OptionalClientId = Annotated[ClientId | None, Depends(client_id)]


def required_client_id(client: OptionalClientId) -> ClientId:
    if client is None:
        raise HTTPException(400, "missing client identifier")
    return client


RequiredClientId = Annotated[ClientId, Depends(required_client_id)]


def polling_client_id(
    header: OptionalClientId,
    query: Annotated[str | None, Query(alias="X-Plex-Client-Identifier")] = None,
) -> ClientId | None:
    return header or parse_client_id(query)


PollingClientId = Annotated[ClientId | None, Depends(polling_client_id)]


def client_host(request: Request) -> str:
    if request.client is None:
        raise HTTPException(400, "missing client address")
    return request.client.host


ClientHost = Annotated[str, Depends(client_host)]

PlexServerQuery = Annotated[PlexServer, Query()]


def complete_plex_server(request: Request) -> PlexServer | None:
    try:
        return PlexServer.model_validate(request.query_params)
    except ValidationError:
        return None


CompletePlexServerQuery = Annotated[PlexServer | None, Depends(complete_plex_server)]
CommandId = Annotated[int, Query(alias="commandID", ge=0)]
