import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from html import escape as xml_escape
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from sonoplay.core.ids import PLEX_KEY_PATTERN, ClientId, DeviceId, PlexKey
from sonoplay.core.tasks import spawn
from sonoplay.dlna.dlna_device import DlnaDevice
from sonoplay.plex.adapters import PlexDlnaAdapter, adapter_by_device
from sonoplay.plex.companion import MediaType, RepeatMode
from sonoplay.plex.headers import timeline_poll_headers
from sonoplay.plex.play_queue import PlayQueueKey, parse_play_queue_key
from sonoplay.plex.server import PlexProtocol, TcpPort
from sonoplay.plex.subscribe import (
    TIMELINE_STOPPED,
    SubscriberEndpoint,
    format_timeline_state,
    sub_man,
    with_command_id,
)
from sonoplay.settings import settings
from sonoplay.web.responses import XML_OK, device_response, target_response
from sonoplay.web.validation import (
    ClientHost,
    CommandId,
    CompletePlexServerQuery,
    Device,
    HostLearningTarget,
    HostLearningTargetId,
    MediaTypeQuery,
    MusicTarget,
    OptionalClientId,
    PlexServerQuery,
    PollingClientId,
    RequiredClientId,
    Target,
    TargetId,
)

router = APIRouter()

logger = logging.getLogger(__name__)


MAX_POLL_WAIT_ITERATIONS = 5
SLOW_POLL = timedelta(milliseconds=500)

PlexKeyQuery = Annotated[PlexKey, Query(pattern=PLEX_KEY_PATTERN)]
OffsetMs = Annotated[int, Query(ge=0)]
Volume = Annotated[int, Query(ge=0, le=100)]


def play_queue_key(raw: Annotated[str, Query(alias="containerKey")]) -> PlayQueueKey:
    key = parse_play_queue_key(raw)
    if key is None:
        raise HTTPException(422, "containerKey is not a /playQueues/<id> key")
    return key


def _register_command(target: DeviceId, client: ClientId | None, command_id: int) -> None:
    if client is not None:
        sub_man.update_command_id(target, client, command_id)


async def _music_command(
    target: DeviceId,
    device: Device | None,
    client: ClientId | None,
    command_id: int,
    action: Callable[[PlexDlnaAdapter], Awaitable[None]],
) -> Response:
    _register_command(target, client, command_id)
    if device is None:
        return await target_response("", target)
    await action(await adapter_by_device(device))
    return device_response("", device)


@router.get("/player/playback/playMedia")
async def play_media(
    command_id: CommandId,
    container_key: Annotated[PlayQueueKey, Depends(play_queue_key)],
    key: PlexKeyQuery,
    target: HostLearningTargetId,
    device: HostLearningTarget,
    server: PlexServerQuery,
    client: OptionalClientId,
    offset: OffsetMs = 0,
    paused: bool = False,
    media_type: MediaTypeQuery = MediaType.MUSIC,
):
    _register_command(target, client, command_id)
    adapter = await adapter_by_device(device)
    if media_type is MediaType.MUSIC:
        await adapter.play_media(container_key, server, offset=offset, paused=paused)
    else:
        adapter.plex_lib.connect(server)
        await adapter.stop()
    return device_response("", device)


@router.get("/player/playback/refreshPlayQueue")
async def refresh_play_queue(
    command_id: CommandId,
    playQueueID: Annotated[int, Query(ge=1)],
    target: TargetId,
    device: Target,
    server: CompletePlexServerQuery,
    client: OptionalClientId,
):
    _register_command(target, client, command_id)
    adapter = await adapter_by_device(device)
    if server is not None:
        adapter.plex_lib.connect(server)
    await adapter.refresh_queue(playQueueID)
    return device_response("", device)


@router.get("/player/playback/play")
async def play(
    command_id: CommandId,
    target: TargetId,
    device: Target,
    client: OptionalClientId,
    media_type: MediaTypeQuery = MediaType.MUSIC,
):
    _register_command(target, client, command_id)
    adapter = await adapter_by_device(device)
    await (adapter.play() if media_type is MediaType.MUSIC else adapter.stop())
    return device_response("", device)


@router.get("/player/playback/pause")
async def pause(
    command_id: CommandId,
    target: TargetId,
    device: Target,
    client: OptionalClientId,
    media_type: MediaTypeQuery = MediaType.MUSIC,
):
    _register_command(target, client, command_id)
    if media_type is MediaType.MUSIC:
        await (await adapter_by_device(device)).pause()
    return device_response("", device)


@router.get("/player/playback/stop")
async def stop(command_id: CommandId, target: HostLearningTargetId, device: MusicTarget, client: OptionalClientId):
    _register_command(target, client, command_id)
    if device is None:
        return await target_response(XML_OK, target)
    await (await adapter_by_device(device)).stop()
    return device_response(XML_OK, device)


@router.get("/player/playback/skipNext")
async def next_(command_id: CommandId, target: TargetId, device: MusicTarget, client: OptionalClientId):
    return await _music_command(target, device, client, command_id, lambda adapter: adapter.next())


@router.get("/player/playback/skipPrevious")
async def prev(command_id: CommandId, target: TargetId, device: MusicTarget, client: OptionalClientId):
    return await _music_command(target, device, client, command_id, lambda adapter: adapter.prev())


@router.get("/player/playback/seekTo")
async def seek(
    command_id: CommandId, offset: OffsetMs, target: TargetId, device: MusicTarget, client: OptionalClientId
):
    return await _music_command(target, device, client, command_id, lambda adapter: adapter.seek(offset))


@router.get("/player/playback/skipTo")
async def skip_to(
    command_id: CommandId, key: PlexKeyQuery, target: TargetId, device: MusicTarget, client: OptionalClientId
):
    return await _music_command(target, device, client, command_id, lambda adapter: adapter.skip_to_track(key))


@router.get("/player/playback/setParameters")
async def set_parameters(
    command_id: CommandId,
    target: TargetId,
    device: MusicTarget,
    client: OptionalClientId,
    shuffle: bool | None = None,
    repeat: RepeatMode | None = None,
    volume: Volume | None = None,
) -> Response:
    _register_command(target, client, command_id)
    if device is None:
        return await target_response("", target)
    adapter = await adapter_by_device(device)
    if shuffle is not None:
        adapter.shuffle = shuffle
    if repeat is not None:
        adapter.set_repeat(repeat)
    if volume is not None:
        await adapter.set_volume(volume)
    return device_response("", device)


_poll_lock = asyncio.Lock()


_waiting_poll_count = 0


async def _timeline_message(device: Device, adapter: PlexDlnaAdapter) -> str:
    for attempt in range(MAX_POLL_WAIT_ITERATIONS + 1):
        if attempt:
            logger.debug("Waiting for message: %s", device.uuid)
            await asyncio.sleep(settings.plex_notify_interval)
        if (msg := await sub_man.msg_for_device(device)) is not None:
            return msg
    state = await adapter.get_state()
    return TIMELINE_STOPPED if state is None else format_timeline_state(state)


@router.get("/player/timeline/poll")
async def timeline_poll(
    request: Request,
    command_id: CommandId,
    target: HostLearningTargetId,
    client: PollingClientId,
    device: Target,
    wait: bool = False,
):
    global _waiting_poll_count
    async with _poll_lock:
        _waiting_poll_count += 1
        current_count = _waiting_poll_count
    try:
        if current_count > 3:
            logger.debug("High poll count: %s", current_count)
        begin_time = datetime.now(UTC)
        if client is not None:
            sub_man.update_command_id(target, client, command_id)
            sub_man.touch_subscriber(client)
        if isinstance(device, DlnaDevice):
            spawn(device.loop_subscribe(), name=f"dlna sub {device.name}")
        adapter = await adapter_by_device(device)
        adapter.state.touch_access_time()
        if wait:
            with suppress(TimeoutError):
                async with asyncio.timeout(settings.plex_notify_interval * 20):
                    await adapter.wait_for_event()
        msg = with_command_id(await _timeline_message(device, adapter), command_id)
        if datetime.now(UTC) - begin_time >= SLOW_POLL:
            logger.debug("Slow poll request: %s took %s", request.url, datetime.now(UTC) - begin_time)
        spawn(sub_man.notify_server_device(device, force=True), name=f"notify server {device.name}")
        return Response(content=msg, headers=timeline_poll_headers(device))
    finally:
        async with _poll_lock:
            _waiting_poll_count -= 1


@router.get("/player/timeline/subscribe")
async def subscribe(
    command_id: CommandId,
    port: Annotated[TcpPort, Query()],
    target: HostLearningTargetId,
    device: HostLearningTarget,
    client: RequiredClientId,
    host: ClientHost,
    protocol: PlexProtocol = PlexProtocol.HTTP,
) -> Response:
    endpoint = SubscriberEndpoint(protocol=protocol, host=host, port=port)
    await sub_man.add_subscriber(target, client, endpoint, command_id=command_id)
    return device_response(XML_OK, device)


@router.get("/player/timeline/unsubscribe")
async def unsubscribe(command_id: CommandId, target: HostLearningTargetId, client: OptionalClientId):
    if client is not None:
        sub_man.update_command_id(target, client, command_id)
        await sub_man.remove_subscriber(client, target_uuid=target)
    return await target_response(XML_OK, target)


@router.get("/resources")
async def resources(device: HostLearningTarget):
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
    return device_response(res, device)


@router.get("/player/mirror/details")
async def mirror(device: Target):
    return device_response("", device)
