from datetime import UTC, datetime
import logging
from typing import NoReturn

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from sonoplay.dlna.dlna_device import (
    devices,
)
from sonoplay.dlna.virtual.devices import VirtualDeviceSummaryDict
from sonoplay.dlna.virtual.registry import (
    CapabilityMismatchError,
    UnknownMemberError,
    VirtualDeviceError,
    create_virtual_device,
    delete_virtual_device,
    list_physical_device_snapshots,
    list_virtual_devices,
    list_virtual_devices_with_summaries,
    update_virtual_device,
)
from sonoplay.plex import pin_login
from sonoplay.plex.adapters import adapter_by_device
from sonoplay.plex.subscribe import sub_man
from sonoplay.settings import settings
from sonoplay.version import VERSION
from sonoplay.web.lifecycle import apply_stored_audio_settings, guess_host_ip, uptime_seconds
from sonoplay.web.schemas import (
    ApiDeviceEntryDict,
    ApiDevicesResponseDict,
    ApiTrackInfoDict,
    AudioPresetsDict,
    AudioSettingsResponseDict,
    AudioSettingsUpdate,
    AudioSettingsUpdateResponseDict,
    HealthResponseDict,
    OnboardingApiResponseDict,
    OnboardingStateUpdate,
    PlexClientInfoDict,
    VirtualDeviceCreatePayload,
    VirtualDevicesResponseDict,
    VirtualDeviceUpdatePayload,
)
from sonoplay.web.validation import require_valid_uuid

router = APIRouter()

logger = logging.getLogger(__name__)


def _count_user_configured_devices() -> int:
    data = settings.load_data()
    count = 0
    for uuid, entry in data.items():
        if not isinstance(entry, dict):
            continue
        if uuid.startswith("__"):
            continue
        token = entry.get("token")
        alias = entry.get("alias")
        if token or alias:
            count += 1
    return count


@router.get("/health")
async def health() -> HealthResponseDict:
    virtual_devs = list_virtual_devices()
    return {
        "status": "ok",
        "uptime_seconds": uptime_seconds(),
        "devices": {"physical": len(devices), "virtual": len(virtual_devs)},
        "subscribers": sum(len(subs) for subs in sub_man.subscribers.values()),
        "version": VERSION,
    }


def _virtual_device_error_to_http(exc: Exception) -> NoReturn:
    if isinstance(exc, CapabilityMismatchError):
        raise HTTPException(
            status_code=400,
            detail={
                "type": "capability_mismatch",
                "message": str(exc),
                "offending_members": getattr(exc, "offending_members", []),
            },
        )
    if isinstance(exc, UnknownMemberError):
        raise HTTPException(
            status_code=404,
            detail={
                "type": "unknown_member",
                "message": str(exc),
                "member_uuid": exc.member_uuid,
            },
        )
    if isinstance(exc, VirtualDeviceError):
        raise HTTPException(status_code=400, detail={"message": str(exc)})
    raise exc


@router.get("/api/virtual-devices")
async def api_virtual_devices() -> VirtualDevicesResponseDict:
    virtual_devices = await list_virtual_devices_with_summaries()
    physical_devices = await list_physical_device_snapshots()
    return {
        "virtual_devices": virtual_devices,
        "physical_devices": physical_devices,
    }


@router.get("/api/onboarding")
async def api_get_onboarding_state() -> OnboardingApiResponseDict:
    enabled = settings.enable_onboarding_wizard
    state = settings.datastore.get_onboarding_state()
    stored_devices = len(settings.datastore.get_all_device_uuids())
    user_configured_devices = _count_user_configured_devices()
    virtual_device_count = len(list_virtual_devices())
    eligible = enabled and not state.get("completed") and user_configured_devices == 0 and virtual_device_count == 0
    return {
        "enabled": enabled,
        "completed": state["completed"],
        "completed_at": state.get("completed_at"),
        "steps": state.get("steps", {}),
        "eligible": eligible,
        "stored_device_count": stored_devices,
        "user_configured_device_count": user_configured_devices,
        "virtual_device_count": virtual_device_count,
    }


@router.post("/api/onboarding")
async def api_update_onboarding_state(payload: OnboardingStateUpdate) -> OnboardingApiResponseDict:
    if not settings.enable_onboarding_wizard:
        raise HTTPException(status_code=400, detail={"message": "Onboarding wizard disabled"})

    completed_at = None
    if payload.completed is True:
        completed_at = datetime.now(UTC).isoformat()
    elif payload.completed is False:
        completed_at = None

    settings.datastore.set_onboarding_state(
        completed=payload.completed,
        steps=payload.steps if payload.steps is not None else None,
        completed_at=completed_at,
    )

    state = settings.datastore.get_onboarding_state()
    stored_devices = len(settings.datastore.get_all_device_uuids())
    user_configured_devices = _count_user_configured_devices()
    virtual_device_count = len(list_virtual_devices())
    eligible = (
        settings.enable_onboarding_wizard
        and not state.get("completed")
        and user_configured_devices == 0
        and virtual_device_count == 0
    )

    return {
        "enabled": settings.enable_onboarding_wizard,
        "completed": state["completed"],
        "completed_at": state.get("completed_at"),
        "steps": state.get("steps", {}),
        "eligible": eligible,
        "stored_device_count": stored_devices,
        "user_configured_device_count": user_configured_devices,
        "virtual_device_count": virtual_device_count,
    }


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
        "bitrate_kbps": stored.get("bitrate_kbps"),
        "sample_rate_hz": stored.get("sample_rate_hz"),
        "presets": _audio_slider_presets_for_ui(),
    }


@router.post("/api/audio-settings")
async def api_update_audio_settings(payload: AudioSettingsUpdate) -> AudioSettingsUpdateResponseDict:
    settings.datastore.set_audio_settings(bitrate_kbps=payload.bitrate_kbps, sample_rate_hz=payload.sample_rate_hz)

    apply_stored_audio_settings()
    stored = settings.datastore.get_audio_settings()
    return {
        "success": True,
        "bitrate_kbps": stored.get("bitrate_kbps"),
        "sample_rate_hz": stored.get("sample_rate_hz"),
    }


@router.post("/api/virtual-devices")
async def api_create_virtual_device(payload: VirtualDeviceCreatePayload) -> VirtualDeviceSummaryDict:
    try:
        summary = await create_virtual_device(payload.name.strip(), payload.member_uuids)
        logger.info(f"Virtual device created: {summary.get('name', 'unknown')} ({summary.get('uuid', 'unknown')})")
    except Exception as exc:
        _virtual_device_error_to_http(exc)
    return summary


@router.put("/api/virtual-devices/{virtual_uuid}")
async def api_update_virtual_device(virtual_uuid: str, payload: VirtualDeviceUpdatePayload) -> VirtualDeviceSummaryDict:
    require_valid_uuid(virtual_uuid)
    if payload.name is None and payload.member_uuids is None:
        raise HTTPException(status_code=400, detail={"message": "No changes supplied"})
    try:
        summary = await update_virtual_device(
            virtual_uuid,
            name=payload.name.strip() if payload.name else None,
            member_uuids=payload.member_uuids,
        )
    except Exception as exc:
        _virtual_device_error_to_http(exc)
    return summary


@router.delete("/api/virtual-devices/{virtual_uuid}", status_code=204)
async def api_delete_virtual_device(virtual_uuid: str) -> Response:
    require_valid_uuid(virtual_uuid)
    try:
        await delete_virtual_device(virtual_uuid)
        logger.info(f"Virtual device deleted: {virtual_uuid}")
    except Exception as exc:
        _virtual_device_error_to_http(exc)
    return Response(status_code=204)


@router.get("/api/devices")
async def api_devices(request: Request) -> ApiDevicesResponseDict:
    await guess_host_ip(request)
    devices_list: list[ApiDeviceEntryDict] = []

    for d in devices:
        adapter = await adapter_by_device(d)
        stats = adapter.stats_snapshot()

        current_track: ApiTrackInfoDict | None = None
        artwork_urls: list[str] = []
        plex_client: PlexClientInfoDict | None = None

        if adapter.plex_lib and adapter.plex_lib.address:
            plex_client = {
                "protocol": adapter.plex_lib.protocol,
                "address": adapter.plex_lib.address,
                "port": adapter.plex_lib.port,
                "machine_id": adapter.plex_lib.machine_id,
            }

        if adapter.current_track_info:
            track = adapter.current_track_info
            current_track = {
                "title": getattr(track, "title", None),
                "artist": getattr(track, "grandparentTitle", None),
                "album": getattr(track, "parentTitle", None),
                "duration": getattr(track, "duration", None),
                "key": getattr(track, "key", None),
                "ratingKey": getattr(track, "ratingKey", None),
                "grandparentKey": getattr(track, "grandparentKey", None),
                "parentKey": getattr(track, "parentKey", None),
                "grandparentRatingKey": getattr(track, "grandparentRatingKey", None),
                "parentRatingKey": getattr(track, "parentRatingKey", None),
            }

            plex_lib = adapter.plex_lib
            if plex_lib and plex_lib.protocol and plex_lib.address:
                track_key = getattr(track, "key", None)
                if track_key and plex_lib.machine_id:
                    current_track["plex_web_url"] = (
                        f"{plex_lib.protocol}://{plex_lib.address}:{plex_lib.port}/web/index.html#!/server/{plex_lib.machine_id}/details?key={track_key}"
                    )

                for attr in ["thumb", "art", "grandparentThumb", "parentThumb"]:
                    artwork_path = getattr(track, attr, None)
                    if artwork_path:
                        artwork_urls.append(plex_lib.build_url(artwork_path, token=True))

        device_data: ApiDeviceEntryDict = {
            "uuid": d.uuid,
            "name": d.name,
            "ip": d.ip,
            "model": d.model,
            "binded": adapter.plex_bind_token is not None,
            "status": stats["status"],
            "play_count": stats["play_count"],
            "play_duration_ms": stats["play_duration_ms"],
            "current_session_ms": stats["current_session_ms"],
            "elapsed_ms": adapter.state.elapsed or 0,
            "current_track": current_track,
            "artwork_urls": artwork_urls,
            "plex_client": plex_client,
        }

        if not device_data["binded"]:
            pin, pin_id = await pin_login.get_pin(d)
            device_data["pin"] = pin
            device_data["pin_id"] = pin_id

        devices_list.append(device_data)

    return {"devices": devices_list, "total_devices": len(devices_list)}
