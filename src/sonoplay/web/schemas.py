from typing import Annotated, NotRequired, TypedDict

from pydantic import AfterValidator, BaseModel, Field, StringConstraints

from sonoplay.dlna.virtual.devices import VirtualDeviceSummaryDict
from sonoplay.dlna.virtual.registry import (
    PhysicalDeviceSnapshotDict,
)
from sonoplay.plex.now_playing import NowPlayingTrackDict
from sonoplay.settings.datastore import JsonObject
from sonoplay.web.validation import is_valid_device_uuid


def _require_device_id(value: str) -> str:
    if not is_valid_device_uuid(value):
        raise ValueError("Invalid UUID format")
    return value


type DeviceName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
type DeviceId = Annotated[str, AfterValidator(_require_device_id)]


class VirtualDeviceCreatePayload(BaseModel):
    name: DeviceName
    member_uuids: list[DeviceId] = Field(..., min_length=1)


class VirtualDeviceUpdatePayload(BaseModel):
    name: DeviceName | None = None
    member_uuids: list[DeviceId] | None = Field(default=None, min_length=1)


class OnboardingStateUpdate(BaseModel):
    completed: bool | None = None
    steps: JsonObject | None = Field(default=None)


class AudioSettingsUpdate(BaseModel):
    bitrate_kbps: int | None = Field(default=None, ge=0, le=10000)
    sample_rate_hz: int | None = Field(default=None, ge=0, le=384000)


class HealthDevicesDict(TypedDict):
    physical: int
    virtual: int


class HealthResponseDict(TypedDict):
    status: str
    uptime_seconds: int
    devices: HealthDevicesDict
    subscribers: int
    version: str


class DisconnectResponseDict(TypedDict):
    success: bool
    devices_unlinked: int


class VirtualDevicesResponseDict(TypedDict):
    virtual_devices: list[VirtualDeviceSummaryDict]
    physical_devices: list[PhysicalDeviceSnapshotDict]


class OnboardingApiResponseDict(TypedDict):
    enabled: bool
    completed: bool
    completed_at: str | None
    steps: JsonObject
    eligible: bool
    stored_device_count: int
    user_configured_device_count: int
    virtual_device_count: int


class AudioPresetItemDict(TypedDict):
    value: int
    label: str
    description: str


class AudioPresetsDict(TypedDict):
    bitrate: list[AudioPresetItemDict]
    sample_rate: list[AudioPresetItemDict]


class AudioSettingsResponseDict(TypedDict):
    bitrate_kbps: int | None
    sample_rate_hz: int | None
    presets: AudioPresetsDict


class AudioSettingsUpdateResponseDict(TypedDict):
    success: bool
    bitrate_kbps: int | None
    sample_rate_hz: int | None


class PlexClientInfoDict(TypedDict):
    protocol: str
    address: str
    port: int | str
    machine_id: str


class ApiDeviceEntryDict(TypedDict):
    uuid: str
    name: str
    ip: str
    model: str
    binded: bool
    status: str
    play_count: int
    play_duration_ms: int
    current_session_ms: int
    elapsed_ms: int
    current_track: NowPlayingTrackDict | None
    artwork_urls: list[str]
    plex_client: PlexClientInfoDict | None
    pin: NotRequired[str]
    pin_id: NotRequired[str]


class ApiDevicesResponseDict(TypedDict):
    devices: list[ApiDeviceEntryDict]
    total_devices: int
