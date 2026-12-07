import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from html import escape as xml_escape
import logging

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import Response

from sonoplay.core.tasks import spawn
from sonoplay.dlna.dlna_device import DlnaDevice
from sonoplay.dlna.registry import get_device_by_uuid
from sonoplay.plex.adapters import adapter_by_device
from sonoplay.plex.headers import timeline_poll_headers
from sonoplay.plex.state_change import StateField
from sonoplay.plex.subscribe import TIMELINE_STOPPED, format_timeline_state, sub_man
from sonoplay.settings import settings
from sonoplay.web.lifecycle import guess_host_ip
from sonoplay.web.responses import XML_OK, build_response
from sonoplay.web.validation import require_valid_uuid

router = APIRouter()

logger = logging.getLogger(__name__)


@router.get("/player/playback/playMedia")
async def play_media(
    request: Request,
    commandID: int,
    containerKey: str,
    key: str,
    offset: int = 0,
    paused: bool = False,
    type_: str = Query("music", alias="type"),
    target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
    client_uuid: str = Header(None, alias="x-plex-client-identifier"),
):
    require_valid_uuid(target_uuid)
    await guess_host_ip(request)
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    device = await get_device_by_uuid(target_uuid)
    if device is None:
        raise HTTPException(404)
    adapter = await adapter_by_device(device, request.query_params)
    if type_ == "music":
        await adapter.play_media(containerKey, key=key, offset=offset, paused=paused, query_params=request.query_params)
    else:
        await adapter.stop()
    return await build_response("", device=device)


@router.get("/player/playback/refreshPlayQueue")
async def refresh_play_queue(
    request: Request,
    commandID: int,
    playQueueID: int,
    target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
    client_uuid: str = Header(None, alias="x-plex-client-identifier"),
):
    require_valid_uuid(target_uuid)
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    device = await get_device_by_uuid(target_uuid)
    if device is None:
        raise HTTPException(404)
    adapter = await adapter_by_device(device, request.query_params)
    await adapter.refresh_queue(playQueueID)
    return await build_response("", device=device)


@router.get("/player/playback/play")
async def play(
    commandID: int,
    type_: str = Query("music", alias="type"),
    target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
    client_uuid: str = Header(None, alias="x-plex-client-identifier"),
):
    require_valid_uuid(target_uuid)
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    device = await get_device_by_uuid(target_uuid)
    if device is None:
        raise HTTPException(404)
    adapter = await adapter_by_device(device)
    if type_ == "music":
        await adapter.play()
    else:
        await adapter.stop()
    return await build_response("", device=device)


@router.get("/player/playback/pause")
async def pause(
    commandID: int,
    type_: str = Query("music", alias="type"),
    target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
    client_uuid: str = Header(None, alias="x-plex-client-identifier"),
):
    require_valid_uuid(target_uuid)
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    device = await get_device_by_uuid(target_uuid)
    if device is None:
        raise HTTPException(404)
    adapter = await adapter_by_device(device)
    if type_ == "music":
        await adapter.pause()
    return await build_response("", device=device)


@router.get("/player/playback/stop")
async def stop(
    request: Request,
    commandID: int,
    type_: str = Query("music", alias="type"),
    target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
    client_uuid: str = Header(None, alias="x-plex-client-identifier"),
):
    require_valid_uuid(target_uuid)
    await guess_host_ip(request)
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    if type_ == "music":
        device = await get_device_by_uuid(target_uuid)
        if device is None:
            raise HTTPException(404, f"device not found {target_uuid}")
        adapter = await adapter_by_device(device)
        await adapter.stop()
    return await build_response(XML_OK, target_uuid=target_uuid)


@router.get("/player/playback/skipNext")
async def next_(
    commandID: int,
    type_: str = Query("music", alias="type"),
    target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
    client_uuid: str = Header(None, alias="x-plex-client-identifier"),
):
    require_valid_uuid(target_uuid)
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    if type_ == "music":
        device = await get_device_by_uuid(target_uuid)
        if device is None:
            raise HTTPException(404, f"device not found {target_uuid}")
        adapter = await adapter_by_device(device)
        await adapter.next()
    return await build_response("", target_uuid=target_uuid)


@router.get("/player/playback/skipPrevious")
async def prev(
    commandID: int,
    type_: str = Query("music", alias="type"),
    target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
    client_uuid: str = Header(None, alias="x-plex-client-identifier"),
):
    require_valid_uuid(target_uuid)
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    if type_ == "music":
        device = await get_device_by_uuid(target_uuid)
        if device is None:
            raise HTTPException(404, f"device not found {target_uuid}")
        adapter = await adapter_by_device(device)
        await adapter.prev()
    return await build_response("", target_uuid=target_uuid)


@router.get("/player/playback/seekTo")
async def seek(
    commandID: int,
    offset: int,
    type_: str = Query("music", alias="type"),
    target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
    client_uuid: str = Header(None, alias="x-plex-client-identifier"),
):
    require_valid_uuid(target_uuid)
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    if type_ == "music":
        device = await get_device_by_uuid(target_uuid)
        if device is None:
            raise HTTPException(404, f"device not found {target_uuid}")
        adapter = await adapter_by_device(device)
        await adapter.seek(offset)
    return await build_response("", target_uuid=target_uuid)


@router.get("/player/playback/skipTo")
async def skip_to(
    commandID: int,
    key: str,
    type_: str = Query("music", alias="type"),
    target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
    client_uuid: str = Header(None, alias="x-plex-client-identifier"),
):
    require_valid_uuid(target_uuid)
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    if type_ == "music":
        device = await get_device_by_uuid(target_uuid)
        if device is None:
            raise HTTPException(404, f"device not found {target_uuid}")
        adapter = await adapter_by_device(device)
        await adapter.skip_to_track(key)
    return await build_response("", target_uuid=target_uuid)


@router.get("/player/playback/setParameters")
async def set_parameters(
    commandID: int,
    type_: str = Query("music", alias="type"),
    shuffle: int | None = None,
    repeat: int | None = None,
    volume: float | None = None,
    target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
    client_uuid: str = Header(None, alias="x-plex-client-identifier"),
) -> Response:
    require_valid_uuid(target_uuid)
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    if type_ == "music":
        device = await get_device_by_uuid(target_uuid)
        if device is None:
            raise HTTPException(404, f"device not found {target_uuid}")
        adapter = await adapter_by_device(device)
        if shuffle is not None:
            adapter.shuffle = shuffle
        if repeat is not None and adapter.queue is not None:
            adapter.queue.repeat = repeat
        if volume is not None:
            await adapter.set_volume(int(volume))
    return await build_response("", target_uuid=target_uuid)


_poll_lock = asyncio.Lock()


_waiting_poll_count = 0


@router.get("/player/timeline/poll")
async def timeline_poll(
    request: Request,
    commandID: int,
    wait: int = 0,
    target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
    client_uuid: str = Header(None, alias="x-plex-client-identifier"),
):
    require_valid_uuid(target_uuid)
    global _waiting_poll_count
    async with _poll_lock:
        _waiting_poll_count += 1
        current_count = _waiting_poll_count
    try:
        if current_count > 3:
            logger.debug(f"High poll count: {current_count}")
        begin_time = datetime.now(UTC)
        await guess_host_ip(request)
        client_id = client_uuid or request.query_params.get("X-Plex-Client-Identifier")
        if client_id:
            sub_man.update_command_id(target_uuid, client_id, commandID)
            sub_man.touch_subscriber(client_id)
        device = await get_device_by_uuid(target_uuid)
        if device is None:
            raise HTTPException(404, f"device not found {target_uuid}")
        if isinstance(device, DlnaDevice):
            spawn(device.loop_subscribe(), name=f"dlna sub {device.name}")
        adapter = await adapter_by_device(device)
        adapter.state.touch_access_time()
        if wait == 1:
            with suppress(TimeoutError):
                async with asyncio.timeout(settings.plex_notify_interval * 20):
                    await adapter.wait_for_event(
                        fields=frozenset({StateField.STATE, StateField.VOLUME, StateField.CURRENT_URI}),
                        wake_on_elapsed_jump=True,
                    )
        max_poll_wait_iterations = 5
        poll_iterations = 0
        msg = await sub_man.msg_for_device(device)
        while msg is None and poll_iterations < max_poll_wait_iterations:
            logger.debug(f"Waiting for message: {target_uuid}")
            await asyncio.sleep(settings.plex_notify_interval)
            poll_iterations += 1
            msg = await sub_man.msg_for_device(device)
        if msg is None:
            if adapter.queue is not None:
                state = await adapter.get_state()
                if state and state.get("state") is not None:
                    msg = format_timeline_state(state)
            if msg is None:
                msg = TIMELINE_STOPPED
        msg = msg.format(command_id=commandID)
        if datetime.now(UTC) - begin_time >= timedelta(milliseconds=500):
            logger.debug(f"Slow poll request: {request.url} took {datetime.now(UTC) - begin_time}")
        spawn(sub_man.notify_server_device(device, force=True), name=f"notify server {device.name}")
        return await build_response(msg, device=device, headers=timeline_poll_headers(device))
    finally:
        async with _poll_lock:
            _waiting_poll_count -= 1


@router.get("/player/timeline/subscribe")
async def subscribe(
    request: Request,
    commandID: int,
    port: int,
    protocol: str = "http",
    target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
    client_uuid: str = Header(None, alias="x-plex-client-identifier"),
) -> Response:
    require_valid_uuid(target_uuid)
    await guess_host_ip(request)
    device = await get_device_by_uuid(target_uuid)
    if device is None:
        raise HTTPException(404, f"device not found {target_uuid}")
    if request.client is None:
        raise HTTPException(400, "missing client address")
    await sub_man.add_subscriber(
        target_uuid, client_uuid, request.client.host, port, protocol=protocol, command_id=commandID
    )
    return await build_response(XML_OK, target_uuid=target_uuid)


@router.get("/player/timeline/unsubscribe")
async def unsubscribe(
    request: Request,
    commandID: int,
    target_uuid: str = Header(None, alias="x-plex-target-client-identifier"),
    client_uuid: str = Header(None, alias="x-plex-client-identifier"),
):
    require_valid_uuid(target_uuid)
    await guess_host_ip(request)
    sub_man.update_command_id(target_uuid, client_uuid, commandID)
    await sub_man.remove_subscriber(client_uuid, target_uuid=target_uuid)
    return await build_response(XML_OK, target_uuid=target_uuid)


@router.get("/resources")
async def resources(request: Request, target_uuid: str = Header(None, alias="x-plex-target-client-identifier")):
    require_valid_uuid(target_uuid)
    await guess_host_ip(request)
    device = await get_device_by_uuid(target_uuid)
    if device is None:
        raise HTTPException(404, f"no device {target_uuid}")
    logger.debug("resource for %s", device.name)
    res = "<MediaContainer>"
    res += (
        f'<Player title="{xml_escape(device.name, quote=True)}" protocol="plex" protocolVersion="1" '
        f'protocolCapabilities="timeline,playback,playqueues" '
        f'machineIdentifier="{device.uuid}" product="{device.model}" '
        f'platform="{settings.platform}" '
        f'platformVersion="{settings.platform_version}" '
        f'version="{settings.version}" deviceClass="stb"/>'
    )
    res += "</MediaContainer>"
    return await build_response(res, device=device)


@router.get("/player/mirror/details")
async def mirror(target_uuid: str = Header(None, alias="x-plex-target-client-identifier")):
    require_valid_uuid(target_uuid)
    device = await get_device_by_uuid(target_uuid)
    if device is None:
        raise HTTPException(404, f"device not found {target_uuid}")
    return await build_response("", target_uuid=target_uuid)
