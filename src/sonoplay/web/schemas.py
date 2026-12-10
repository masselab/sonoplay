from datetime import datetime
from typing import Annotated, Literal, NotRequired, TypedDict

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from sonoplay.core.ids import DeviceId, DeviceIdField, PinId
from sonoplay.core.serialization import is_none
from sonoplay.dlna.virtual.devices import VirtualDeviceSummaryDict
from sonoplay.dlna.virtual.registry import (
    PhysicalDeviceSnapshotDict,
    RenameVirtualDevice,
    ReplaceVirtualDeviceMembers,
    VirtualDeviceUpdate,
)
from sonoplay.plex.now_playing import NowPlayingTrackDict
from sonoplay.plex.server import PlexClientInfoDict
from sonoplay.settings.datastore import JsonObject, StoredAudioSettingsDict, StoredOnboardingDict

FROZEN = ConfigDict(frozen=True)


def _unique_in_order(member_uuids: tuple[DeviceId, ...]) -> tuple[DeviceId, ...]:
    return tuple(dict.fromkeys(member_uuids))


type DeviceName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
type MemberIds = Annotated[tuple[DeviceIdField, ...], Field(min_length=1), AfterValidator(_unique_in_order)]
type BitrateLimit = Annotated[int, Field(ge=0, le=10000)]
type SampleRateLimit = Annotated[int, Field(ge=0, le=384000)]


class VirtualDeviceCreatePayload(BaseModel):
    model_config = FROZEN

    name: DeviceName
    member_uuids: MemberIds


class VirtualDeviceUpdatePayload(BaseModel):
    model_config = FROZEN

    name: DeviceName | None = None
    member_uuids: MemberIds | None = None

    def command(self) -> VirtualDeviceUpdate | None:
        if self.member_uuids is not None:
            return ReplaceVirtualDeviceMembers(member_uuids=self.member_uuids, name=self.name)
        if self.name is not None:
            return RenameVirtualDevice(name=self.name)
        return None


class OnboardingStateUpdate(BaseModel):
    model_config = FROZEN

    completed: bool | None = None
    steps: JsonObject | None = None

    def changes(self, now: datetime) -> StoredOnboardingDict:
        changes = StoredOnboardingDict()
        if self.completed is not None:
            changes["completed"] = self.completed
        if self.completed:
            changes["completed_at"] = now.isoformat()
        if self.steps is not None:
            changes["steps"] = self.steps
        return changes


class AudioSettingsUpdate(BaseModel):
    model_config = FROZEN

    bitrate_kbps: BitrateLimit | None = None
    sample_rate_hz: SampleRateLimit | None = None

    def changes(self) -> StoredAudioSettingsDict:
        changes = StoredAudioSettingsDict()
        if self.bitrate_kbps is not None:
            changes["bitrate_kbps"] = self.bitrate_kbps or None
        if self.sample_rate_hz is not None:
            changes["sample_rate_hz"] = self.sample_rate_hz or None
        return changes


class DeviceCounts(BaseModel):
    model_config = FROZEN

    physical: int
    virtual: int


class HealthResponse(BaseModel):
    model_config = FROZEN

    status: Literal["ok"] = "ok"
    uptime_seconds: int
    devices: DeviceCounts
    subscribers: int
    version: str


class DisconnectResponse(BaseModel):
    model_config = FROZEN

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
    pin_id: NotRequired[PinId]


class ApiDevicesResponseDict(TypedDict):
    devices: list[ApiDeviceEntryDict]
    total_devices: int


class ErrorMessage(BaseModel):
    model_config = FROZEN

    message: str


class UnknownMemberDetail(BaseModel):
    model_config = FROZEN

    type: Literal["unknown_member"] = "unknown_member"
    message: str
    member_uuid: DeviceId


class PlexStatusResponse(BaseModel):
    model_config = FROZEN

    connected: bool


class LinkStatusResponse(BaseModel):
    model_config = FROZEN

    status: Literal["linked", "not_linked", "unlinked"]
    pin: str | None = Field(None, exclude_if=is_none)
    pin_id: PinId | None = Field(None, exclude_if=is_none)
    message: str | None = Field(None, exclude_if=is_none)
