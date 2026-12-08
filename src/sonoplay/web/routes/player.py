import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from html import escape as xml_escape
import logging

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import Response

from sonoplay.core.tasks import spawn
from sonoplay.dlna.dlna_device import DlnaDevice
from sonoplay.dlna.virtual.devices import VirtualDlnaDevice
from sonoplay.plex.adapters import PlexDlnaAdapter, adapter_by_device
from sonoplay.plex.headers import timeline_poll_headers
from sonoplay.plex.subscribe import TIMELINE_STOPPED, format_timeline_state, sub_man, with_command_id
from sonoplay.settings import settings
from sonoplay.web.lifecycle import guess_host_ip
from sonoplay.web.responses import XML_OK, build_response
from sonoplay.web.validation import device_or_404, require_valid_uuid

router = APIRouter()

logger = logging.getLogger(__name__)


TARGET_UUID = Header(None, alias="x-plex-target-client-identifier")
CLIENT_UUID = Header(None, alias="x-plex-client-identifier")
MEDIA_TYPE = Query("music", alias="type")
MAX_POLL_WAIT_ITERATIONS = 5
SLOW_POLL = timedelta(milliseconds=500)


async def _register_command(
    target_uuid: str, client_uuid: str, command_id: int, request: Request | None = None
) -> None:
    require_valid_uuid(target_uuid)
    if request is not None:
        await guess_host_ip(request)
    sub_man.update_command_id(target_uuid, client_uuid, command_id)


async def _adapter_or_404(target_uuid: str) -> PlexDlnaAdapter:
    return await adapter_by_device(await device_or_404(target_uuid))


async def _music_command(
    target_uuid: str,
    client_uuid: str,
    command_id: int,
    type_: str,
    action: Callable[[PlexDlnaAdapter], Awaitable[None]],
) -> Response:
    await _register_command(target_uuid, client_uuid, command_id)
    if type_ == "music":
        await action(await _adapter_or_404(target_uuid))
    return await build_response("", target_uuid=target_uuid)


@router.get("/player/playback/playMedia")
async def play_media(
    request: Request,
    commandID: int,
    containerKey: str,
    key: str,
    offset: int = 0,
    paused: bool = False,
    type_: str = MEDIA_TYPE,
    target_uuid: str = TARGET_UUID,
    client_uuid: str = CLIENT_UUID,
):
    await _register_command(target_uuid, client_uuid, commandID, request)
    device = await device_or_404(target_uuid)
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
    target_uuid: str = TARGET_UUID,
    client_uuid: str = CLIENT_UUID,
):
    await _register_command(target_uuid, client_uuid, commandID)
    device = await device_or_404(target_uuid)
    await (await adapter_by_device(device, request.query_params)).refresh_queue(playQueueID)
    return await build_response("", device=device)


@router.get("/player/playback/play")
async def play(commandID: int, type_: str = MEDIA_TYPE, target_uuid: str = TARGET_UUID, client_uuid: str = CLIENT_UUID):
    await _register_command(target_uuid, client_uuid, commandID)
    device = await device_or_404(target_uuid)
    adapter = await adapter_by_device(device)
    await (adapter.play() if type_ == "music" else adapter.stop())
    return await build_response("", device=device)


@router.get("/player/playback/pause")
async def pause(
    commandID: int, type_: str = MEDIA_TYPE, target_uuid: str = TARGET_UUID, client_uuid: str = CLIENT_UUID
):
    await _register_command(target_uuid, client_uuid, commandID)
    device = await device_or_404(target_uuid)
    if type_ == "music":
        await (await adapter_by_device(device)).pause()
    return await build_response("", device=device)


@router.get("/player/playback/stop")
async def stop(
    request: Request,
    commandID: int,
    type_: str = MEDIA_TYPE,
    target_uuid: str = TARGET_UUID,
    client_uuid: str = CLIENT_UUID,
):
    await _register_command(target_uuid, client_uuid, commandID, request)
    if type_ == "music":
        await (await _adapter_or_404(target_uuid)).stop()
    return await build_response(XML_OK, target_uuid=target_uuid)


@router.get("/player/playback/skipNext")
async def next_(
    commandID: int, type_: str = MEDIA_TYPE, target_uuid: str = TARGET_UUID, client_uuid: str = CLIENT_UUID
):
    return await _music_command(target_uuid, client_uuid, commandID, type_, lambda adapter: adapter.next())


@router.get("/player/playback/skipPrevious")
async def prev(commandID: int, type_: str = MEDIA_TYPE, target_uuid: str = TARGET_UUID, client_uuid: str = CLIENT_UUID):
    return await _music_command(target_uuid, client_uuid, commandID, type_, lambda adapter: adapter.prev())


@router.get("/player/playback/seekTo")
async def seek(
    commandID: int,
    offset: int,
    type_: str = MEDIA_TYPE,
    target_uuid: str = TARGET_UUID,
    client_uuid: str = CLIENT_UUID,
):
    return await _music_command(target_uuid, client_uuid, commandID, type_, lambda adapter: adapter.seek(offset))


@router.get("/player/playback/skipTo")
async def skip_to(
    commandID: int,
    key: str,
    type_: str = MEDIA_TYPE,
    target_uuid: str = TARGET_UUID,
    client_uuid: str = CLIENT_UUID,
):
    return await _music_command(target_uuid, client_uuid, commandID, type_, lambda adapter: adapter.skip_to_track(key))


@router.get("/player/playback/setParameters")
async def set_parameters(
    commandID: int,
    type_: str = MEDIA_TYPE,
    shuffle: int | None = None,
    repeat: int | None = None,
    volume: float | None = None,
    target_uuid: str = TARGET_UUID,
    client_uuid: str = CLIENT_UUID,
) -> Response:
    await _register_command(target_uuid, client_uuid, commandID)
    if type_ != "music":
        return await build_response("", target_uuid=target_uuid)
    adapter = await _adapter_or_404(target_uuid)
    if shuffle is not None:
        adapter.shuffle = shuffle
    if repeat is not None and adapter.queue is not None:
        adapter.queue.repeat = repeat
    if volume is not None:
        await adapter.set_volume(int(volume))
    return await build_response("", target_uuid=target_uuid)


_poll_lock = asyncio.Lock()


_waiting_poll_count = 0


async def _timeline_message(device: DlnaDevice | VirtualDlnaDevice, adapter: PlexDlnaAdapter) -> str:
    for attempt in range(MAX_POLL_WAIT_ITERATIONS + 1):
        if attempt:
            logger.debug("Waiting for message: %s", device.uuid)
            await asyncio.sleep(settings.plex_notify_interval)
        if (msg := await sub_man.msg_for_device(device)) is not None:
            return msg
    state = await adapter.get_state() if adapter.queue is not None else None
    if state and state.get("state") is not None:
        return format_timeline_state(state)
    return TIMELINE_STOPPED


@router.get("/player/timeline/poll")
async def timeline_poll(
    request: Request,
    commandID: int,
    wait: int = 0,
    target_uuid: str = TARGET_UUID,
    client_uuid: str = CLIENT_UUID,
):
    require_valid_uuid(target_uuid)
    global _waiting_poll_count
    async with _poll_lock:
        _waiting_poll_count += 1
        current_count = _waiting_poll_count
    try:
        if current_count > 3:
            logger.debug("High poll count: %s", current_count)
        begin_time = datetime.now(UTC)
        await guess_host_ip(request)
        client_id = client_uuid or request.query_params.get("X-Plex-Client-Identifier")
        if client_id:
            sub_man.update_command_id(target_uuid, client_id, commandID)
            sub_man.touch_subscriber(client_id)
        device = await device_or_404(target_uuid)
        if isinstance(device, DlnaDevice):
            spawn(device.loop_subscribe(), name=f"dlna sub {device.name}")
        adapter = await adapter_by_device(device)
        adapter.state.touch_access_time()
        if wait == 1:
            with suppress(TimeoutError):
                async with asyncio.timeout(settings.plex_notify_interval * 20):
                    await adapter.wait_for_event()
        msg = with_command_id(await _timeline_message(device, adapter), commandID)
        if datetime.now(UTC) - begin_time >= SLOW_POLL:
            logger.debug("Slow poll request: %s took %s", request.url, datetime.now(UTC) - begin_time)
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
    target_uuid: str = TARGET_UUID,
    client_uuid: str = CLIENT_UUID,
) -> Response:
    require_valid_uuid(target_uuid)
    await guess_host_ip(request)
    await device_or_404(target_uuid)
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
    target_uuid: str = TARGET_UUID,
    client_uuid: str = CLIENT_UUID,
):
    await _register_command(target_uuid, client_uuid, commandID, request)
    await sub_man.remove_subscriber(client_uuid, target_uuid=target_uuid)
    return await build_response(XML_OK, target_uuid=target_uuid)


@router.get("/resources")
async def resources(request: Request, target_uuid: str = TARGET_UUID):
    require_valid_uuid(target_uuid)
    await guess_host_ip(request)
    device = await device_or_404(target_uuid)
    logger.debug("resource for %s", device.name)
    res = (
        "<MediaContainer>"
        f'<Player title="{xml_escape(device.name, quote=True)}" protocol="plex" protocolVersion="1" '
        f'protocolCapabilities="timeline,playback,playqueues" '
        f'machineIdentifier="{device.uuid}" product="{device.model}" '
        f'platform="{settings.platform}" '
        f'platformVersion="{settings.platform_version}" '
        f'version="{settings.version}" deviceClass="stb"/>'
        "</MediaContainer>"
    )
    return await build_response(res, device=device)


@router.get("/player/mirror/details")
async def mirror(target_uuid: str = TARGET_UUID):
    require_valid_uuid(target_uuid)
    await device_or_404(target_uuid)
    return await build_response("", target_uuid=target_uuid)
