from typing import NotRequired, TypedDict

from pydantic import BaseModel, Field

from sonoplay.dlna.virtual.devices import VirtualDeviceSummaryDict
from sonoplay.dlna.virtual.registry import (
    PhysicalDeviceSnapshotDict,
)
from sonoplay.settings.datastore import JsonObject


class VirtualDeviceCreatePayload(BaseModel):
    name: str = Field(..., min_length=1)
    member_uuids: list[str] = Field(..., min_length=1)


class VirtualDeviceUpdatePayload(BaseModel):
    name: str | None = Field(default=None, min_length=1)
    member_uuids: list[str] | None = Field(default=None, min_length=1)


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


class ApiTrackInfoDict(TypedDict):
    title: str | None
    artist: str | None
    album: str | None
    duration: int | None
    key: str | None
    ratingKey: str | None
    grandparentKey: str | None
    parentKey: str | None
    grandparentRatingKey: str | None
    parentRatingKey: str | None
    plex_web_url: NotRequired[str]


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
    current_track: ApiTrackInfoDict | None
    artwork_urls: list[str]
    plex_client: PlexClientInfoDict | None
    pin: NotRequired[str]
    pin_id: NotRequired[str]


class ApiDevicesResponseDict(TypedDict):
    devices: list[ApiDeviceEntryDict]
    total_devices: int
