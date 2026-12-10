from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from sonoplay.dlna.dlna_device import DlnaDevice, devices
from sonoplay.dlna.virtual.devices import VirtualDeviceSummary
from sonoplay.dlna.virtual.registry import (
    UnknownMemberError,
    VirtualDeviceError,
    VirtualDeviceUpdate,
    create_virtual_device,
    delete_virtual_device,
    list_physical_device_snapshots,
    list_virtual_devices,
    list_virtual_devices_with_summaries,
    update_virtual_device,
)
from sonoplay.plex import pin_login
from sonoplay.plex.adapters import adapter_by_device
from sonoplay.plex.now_playing import artwork_urls as track_artwork_urls
from sonoplay.plex.now_playing import now_playing_track
from sonoplay.plex.pin_login import PlexTvPin
from sonoplay.plex.subscribe import sub_man
from sonoplay.settings import settings
from sonoplay.version import VERSION
from sonoplay.web.lifecycle import guess_host_ip, uptime_seconds
from sonoplay.web.schemas import (
    ApiDeviceEntry,
    ApiDevicesResponse,
    AudioSettingsResponse,
    AudioSettingsUpdate,
    AudioSettingsUpdateResponse,
    DeviceCounts,
    ErrorMessage,
    HealthResponse,
    OnboardingApiResponse,
    OnboardingStateUpdate,
    UnknownMemberDetail,
    VirtualDeviceCreatePayload,
    VirtualDevicesResponse,
    VirtualDeviceUpdatePayload,
)
from sonoplay.web.validation import VirtualDeviceIdPath

router = APIRouter()

logger = logging.getLogger(__name__)


def _count_user_configured_devices() -> int:
    return sum(1 for record in settings.load_data().values() if record.token is not None or record.alias is not None)


@router.get("/health")
async def health() -> HealthResponse:
    return HealthResponse(
        uptime_seconds=uptime_seconds(),
        devices=DeviceCounts(physical=len(devices), virtual=len(list_virtual_devices())),
        subscribers=sum(len(subs) for subs in sub_man.subscribers.values()),
        version=VERSION,
    )


@contextmanager
def _virtual_device_errors() -> Generator[None]:
    try:
        yield
    except UnknownMemberError as exc:
        detail = UnknownMemberDetail(message=str(exc), member_uuid=exc.member_uuid)
        raise HTTPException(status_code=404, detail=detail.model_dump()) from exc
    except VirtualDeviceError as exc:
        raise HTTPException(status_code=400, detail=ErrorMessage(message=str(exc)).model_dump()) from exc


@router.get("/api/virtual-devices")
async def api_virtual_devices() -> VirtualDevicesResponse:
    return VirtualDevicesResponse(
        virtual_devices=tuple(await list_virtual_devices_with_summaries()),
        physical_devices=tuple(await list_physical_device_snapshots()),
    )


def _onboarding_response() -> OnboardingApiResponse:
    enabled = settings.enable_onboarding_wizard
    state = settings.datastore.get_onboarding_state()
    user_configured_devices = _count_user_configured_devices()
    virtual_device_count = len(list_virtual_devices())
    eligible = enabled and not state.completed and user_configured_devices == 0 and virtual_device_count == 0
    return OnboardingApiResponse(
        enabled=enabled,
        completed=state.completed,
        completed_at=state.completed_at,
        steps=state.steps,
        eligible=eligible,
        stored_device_count=len(settings.datastore.get_all_device_uuids()),
        user_configured_device_count=user_configured_devices,
        virtual_device_count=virtual_device_count,
    )


@router.get("/api/onboarding")
async def api_get_onboarding_state() -> OnboardingApiResponse:
    return _onboarding_response()


@router.post("/api/onboarding")
async def api_update_onboarding_state(payload: OnboardingStateUpdate) -> OnboardingApiResponse:
    if not settings.enable_onboarding_wizard:
        raise HTTPException(status_code=400, detail=ErrorMessage(message="Onboarding wizard disabled").model_dump())

    now = datetime.now(UTC)
    settings.datastore.update_onboarding_state(lambda current: payload.applied_to(current, now))
    return _onboarding_response()


@router.get("/api/audio-settings")
async def api_get_audio_settings() -> AudioSettingsResponse:
    stored = settings.datastore.get_audio_settings()
    return AudioSettingsResponse(bitrate_kbps=stored.bitrate_kbps, sample_rate_hz=stored.sample_rate_hz)


@router.post("/api/audio-settings")
async def api_update_audio_settings(payload: AudioSettingsUpdate) -> AudioSettingsUpdateResponse:
    settings.datastore.update_audio_settings(payload.applied_to)
    stored = settings.datastore.get_audio_settings()
    return AudioSettingsUpdateResponse(bitrate_kbps=stored.bitrate_kbps, sample_rate_hz=stored.sample_rate_hz)


@router.post("/api/virtual-devices")
async def api_create_virtual_device(payload: VirtualDeviceCreatePayload) -> VirtualDeviceSummary:
    with _virtual_device_errors():
        summary = await create_virtual_device(payload.name, payload.member_uuids)
        logger.info("Virtual device created: %s (%s)", summary.name, summary.uuid)
        return summary


def virtual_device_update(payload: VirtualDeviceUpdatePayload) -> VirtualDeviceUpdate:
    command = payload.command()
    if command is None:
        raise HTTPException(status_code=400, detail=ErrorMessage(message="No changes supplied").model_dump())
    return command


@router.put("/api/virtual-devices/{virtual_uuid}")
async def api_update_virtual_device(
    virtual_uuid: VirtualDeviceIdPath, update: Annotated[VirtualDeviceUpdate, Depends(virtual_device_update)]
) -> VirtualDeviceSummary:
    with _virtual_device_errors():
        return await update_virtual_device(virtual_uuid, update)


@router.delete("/api/virtual-devices/{virtual_uuid}", status_code=204)
async def api_delete_virtual_device(virtual_uuid: VirtualDeviceIdPath) -> Response:
    with _virtual_device_errors():
        await delete_virtual_device(virtual_uuid)
        logger.info("Virtual device deleted: %s", virtual_uuid)
    return Response(status_code=204)


async def _link_pin_unless_bound(device: DlnaDevice, binded: bool) -> PlexTvPin | None:
    if binded:
        return None
    try:
        return await pin_login.get_pin(device)
    except Exception:
        return None


async def _device_entry(d: DlnaDevice) -> ApiDeviceEntry:
    adapter = await adapter_by_device(d)
    stats = adapter.stats_snapshot()
    lib = adapter.plex_lib
    track = adapter.current_track_info
    binded = adapter.plex_bind_token is not None
    return ApiDeviceEntry(
        uuid=d.uuid,
        name=d.name,
        ip=d.ip,
        model=d.model,
        binded=binded,
        status=stats.status,
        play_count=stats.play_count,
        play_duration_ms=stats.play_duration_ms,
        current_session_ms=stats.current_session_ms,
        elapsed_ms=adapter.state.elapsed,
        current_track=now_playing_track(track, lib) if track else None,
        artwork_urls=tuple(track_artwork_urls(track, lib)) if track else (),
        plex_client=None if lib.server is None else lib.server.client_info(),
        link_pin=await _link_pin_unless_bound(d, binded),
    )


@router.get("/api/devices")
async def api_devices(request: Request) -> ApiDevicesResponse:
    await guess_host_ip(request)
    devices_list = tuple([await _device_entry(d) for d in devices])
    return ApiDevicesResponse(devices=devices_list, total_devices=len(devices_list))
