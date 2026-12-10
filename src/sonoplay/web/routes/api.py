from collections.abc import Generator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from sonoplay.dlna.dlna_device import DlnaDevice, devices
from sonoplay.dlna.virtual.devices import VirtualDeviceSummaryDict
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
from sonoplay.plex.subscribe import sub_man
from sonoplay.settings import settings
from sonoplay.version import VERSION
from sonoplay.web.lifecycle import apply_stored_audio_settings, guess_host_ip, uptime_seconds
from sonoplay.web.schemas import (
    ApiDeviceEntryDict,
    ApiDevicesResponseDict,
    AudioPresetsDict,
    AudioSettingsResponseDict,
    AudioSettingsUpdate,
    AudioSettingsUpdateResponseDict,
    DeviceCounts,
    ErrorMessage,
    HealthResponse,
    OnboardingApiResponseDict,
    OnboardingStateUpdate,
    UnknownMemberDetail,
    VirtualDeviceCreatePayload,
    VirtualDevicesResponseDict,
    VirtualDeviceUpdatePayload,
)
from sonoplay.web.validation import VirtualDeviceIdPath

router = APIRouter()

logger = logging.getLogger(__name__)


def _count_user_configured_devices() -> int:
    return sum(1 for record in settings.load_data().values() if record.get("token") or record.get("alias"))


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
async def api_virtual_devices() -> VirtualDevicesResponseDict:
    virtual_devices = await list_virtual_devices_with_summaries()
    physical_devices = await list_physical_device_snapshots()
    return {
        "virtual_devices": virtual_devices,
        "physical_devices": physical_devices,
    }


def _onboarding_response() -> OnboardingApiResponseDict:
    enabled = settings.enable_onboarding_wizard
    state = settings.datastore.get_onboarding_state()
    user_configured_devices = _count_user_configured_devices()
    virtual_device_count = len(list_virtual_devices())
    eligible = enabled and not state["completed"] and user_configured_devices == 0 and virtual_device_count == 0
    return {
        "enabled": enabled,
        "completed": state["completed"],
        "completed_at": state["completed_at"],
        "steps": state["steps"],
        "eligible": eligible,
        "stored_device_count": len(settings.datastore.get_all_device_uuids()),
        "user_configured_device_count": user_configured_devices,
        "virtual_device_count": virtual_device_count,
    }


@router.get("/api/onboarding")
async def api_get_onboarding_state() -> OnboardingApiResponseDict:
    return _onboarding_response()


@router.post("/api/onboarding")
async def api_update_onboarding_state(payload: OnboardingStateUpdate) -> OnboardingApiResponseDict:
    if not settings.enable_onboarding_wizard:
        raise HTTPException(status_code=400, detail=ErrorMessage(message="Onboarding wizard disabled").model_dump())

    settings.datastore.update_onboarding_state(payload.changes(datetime.now(UTC)))
    return _onboarding_response()


def _audio_slider_presets_for_ui() -> AudioPresetsDict:
    return {
        "bitrate": [
            {"value": 0, "label": "Disabled", "description": "No bitrate limit"},
            {"value": 320, "label": "320 kbps", "description": "High-quality MP3"},
            {"value": 500, "label": "500 kbps", "description": "Safe for all DLNA"},
            {"value": 1000, "label": "1000 kbps", "description": "High-res lossy"},
            {"value": 1500, "label": "1500 kbps", "description": "CD quality safe (default)"},
            {"value": 3000, "label": "3000 kbps", "description": "Hi-Res audio"},
            {"value": 5000, "label": "5000 kbps", "description": "Studio quality"},
        ],
        "sample_rate": [
            {"value": 0, "label": "Disabled", "description": "No sample rate limit"},
            {"value": 44100, "label": "44.1 kHz", "description": "CD quality"},
            {"value": 48000, "label": "48 kHz", "description": "Sonos max (default)"},
            {"value": 96000, "label": "96 kHz", "description": "Hi-Res"},
            {"value": 192000, "label": "192 kHz", "description": "Studio quality"},
        ],
    }


@router.get("/api/audio-settings")
async def api_get_audio_settings() -> AudioSettingsResponseDict:
    stored = settings.datastore.get_audio_settings()
    return {
        "bitrate_kbps": stored["bitrate_kbps"],
        "sample_rate_hz": stored["sample_rate_hz"],
        "presets": _audio_slider_presets_for_ui(),
    }


@router.post("/api/audio-settings")
async def api_update_audio_settings(payload: AudioSettingsUpdate) -> AudioSettingsUpdateResponseDict:
    settings.datastore.update_audio_settings(payload.changes())

    apply_stored_audio_settings()
    stored = settings.datastore.get_audio_settings()
    return {
        "success": True,
        "bitrate_kbps": stored["bitrate_kbps"],
        "sample_rate_hz": stored["sample_rate_hz"],
    }


@router.post("/api/virtual-devices")
async def api_create_virtual_device(payload: VirtualDeviceCreatePayload) -> VirtualDeviceSummaryDict:
    with _virtual_device_errors():
        summary = await create_virtual_device(payload.name, payload.member_uuids)
        logger.info("Virtual device created: %s (%s)", summary["name"], summary["uuid"])
        return summary


def virtual_device_update(payload: VirtualDeviceUpdatePayload) -> VirtualDeviceUpdate:
    command = payload.command()
    if command is None:
        raise HTTPException(status_code=400, detail=ErrorMessage(message="No changes supplied").model_dump())
    return command


@router.put("/api/virtual-devices/{virtual_uuid}")
async def api_update_virtual_device(
    virtual_uuid: VirtualDeviceIdPath, update: Annotated[VirtualDeviceUpdate, Depends(virtual_device_update)]
) -> VirtualDeviceSummaryDict:
    with _virtual_device_errors():
        return await update_virtual_device(virtual_uuid, update)


@router.delete("/api/virtual-devices/{virtual_uuid}", status_code=204)
async def api_delete_virtual_device(virtual_uuid: VirtualDeviceIdPath) -> Response:
    with _virtual_device_errors():
        await delete_virtual_device(virtual_uuid)
        logger.info("Virtual device deleted: %s", virtual_uuid)
    return Response(status_code=204)


async def _device_entry(d: DlnaDevice) -> ApiDeviceEntryDict:
    adapter = await adapter_by_device(d)
    stats = adapter.stats_snapshot()
    lib = adapter.plex_lib
    track = adapter.current_track_info
    entry: ApiDeviceEntryDict = {
        "uuid": d.uuid,
        "name": d.name,
        "ip": d.ip,
        "model": d.model,
        "binded": adapter.plex_bind_token is not None,
        "status": stats["status"],
        "play_count": stats["play_count"],
        "play_duration_ms": stats["play_duration_ms"],
        "current_session_ms": stats["current_session_ms"],
        "elapsed_ms": adapter.state.elapsed,
        "current_track": now_playing_track(track, lib) if track else None,
        "artwork_urls": track_artwork_urls(track, lib) if track else [],
        "plex_client": None if lib.server is None else lib.server.client_info(),
    }
    if not entry["binded"]:
        with suppress(Exception):
            pin = await pin_login.get_pin(d)
            entry["pin"], entry["pin_id"] = pin.code, pin.id
    return entry


@router.get("/api/devices")
async def api_devices(request: Request) -> ApiDevicesResponseDict:
    await guess_host_ip(request)
    devices_list = [await _device_entry(d) for d in devices]
    return {"devices": devices_list, "total_devices": len(devices_list)}
