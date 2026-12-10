from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StringConstraints,
    model_serializer,
)

from sonoplay.core.ids import DeviceId, DeviceIdField, PinId
from sonoplay.core.serialization import is_none
from sonoplay.dlna.virtual.devices import VirtualDeviceSummary
from sonoplay.dlna.virtual.registry import (
    PhysicalDeviceSnapshot,
    RenameVirtualDevice,
    ReplaceVirtualDeviceMembers,
    VirtualDeviceUpdate,
)
from sonoplay.plex.now_playing import NowPlayingTrack
from sonoplay.plex.pin_login import PlexTvPin
from sonoplay.plex.server import PlexClientInfo
from sonoplay.settings.datastore import AudioSettings, DeviceStatus, JsonObject, Onboarding, StoredTime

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

    def applied_to(self, current: Onboarding, now: datetime) -> Onboarding:
        updated = current.model_copy(update=self.model_dump(exclude_none=True))
        return updated.model_copy(update={"completed_at": now}) if self.completed else updated


class AudioSettingsUpdate(BaseModel):
    model_config = FROZEN

    bitrate_kbps: BitrateLimit | None = None
    sample_rate_hz: SampleRateLimit | None = None

    def applied_to(self, current: AudioSettings) -> AudioSettings:
        return AudioSettings.model_validate(
            {**current.model_dump(exclude_unset=True), **self.model_dump(exclude_none=True)}
        )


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


class VirtualDevicesResponse(BaseModel):
    model_config = FROZEN

    virtual_devices: tuple[VirtualDeviceSummary, ...]
    physical_devices: tuple[PhysicalDeviceSnapshot, ...]


class OnboardingApiResponse(BaseModel):
    model_config = FROZEN

    enabled: bool
    completed: bool
    completed_at: StoredTime | None
    steps: JsonObject
    eligible: bool
    stored_device_count: int
    user_configured_device_count: int
    virtual_device_count: int


class AudioPreset(BaseModel):
    model_config = FROZEN

    value: int
    label: str
    description: str


class AudioPresets(BaseModel):
    model_config = FROZEN

    bitrate: tuple[AudioPreset, ...]
    sample_rate: tuple[AudioPreset, ...]


AUDIO_SLIDER_PRESETS = AudioPresets(
    bitrate=(
        AudioPreset(value=0, label="Disabled", description="No bitrate limit"),
        AudioPreset(value=320, label="320 kbps", description="High-quality MP3"),
        AudioPreset(value=500, label="500 kbps", description="Safe for all DLNA"),
        AudioPreset(value=1000, label="1000 kbps", description="High-res lossy"),
        AudioPreset(value=1500, label="1500 kbps", description="CD quality safe (default)"),
        AudioPreset(value=3000, label="3000 kbps", description="Hi-Res audio"),
        AudioPreset(value=5000, label="5000 kbps", description="Studio quality"),
    ),
    sample_rate=(
        AudioPreset(value=0, label="Disabled", description="No sample rate limit"),
        AudioPreset(value=44100, label="44.1 kHz", description="CD quality"),
        AudioPreset(value=48000, label="48 kHz", description="Sonos max (default)"),
        AudioPreset(value=96000, label="96 kHz", description="Hi-Res"),
        AudioPreset(value=192000, label="192 kHz", description="Studio quality"),
    ),
)


class AudioSettingsResponse(BaseModel):
    model_config = FROZEN

    bitrate_kbps: int | None
    sample_rate_hz: int | None
    presets: AudioPresets = AUDIO_SLIDER_PRESETS


class AudioSettingsUpdateResponse(BaseModel):
    model_config = FROZEN

    success: bool = True
    bitrate_kbps: int | None
    sample_rate_hz: int | None


class ApiDeviceEntry(BaseModel):
    model_config = FROZEN

    uuid: DeviceId
    name: str
    ip: str
    model: str
    binded: bool
    status: DeviceStatus
    play_count: int
    play_duration_ms: int
    current_session_ms: int
    elapsed_ms: int
    current_track: NowPlayingTrack | None
    artwork_urls: tuple[str, ...]
    plex_client: PlexClientInfo | None
    link_pin: PlexTvPin | None = Field(exclude=True)

    @model_serializer(mode="wrap")
    def _with_link_pin(self, handler: SerializerFunctionWrapHandler) -> JsonObject:
        entry: JsonObject = handler(self)
        if self.link_pin is None:
            return entry
        return {**entry, "pin": self.link_pin.code, "pin_id": self.link_pin.id}


class ApiDevicesResponse(BaseModel):
    model_config = FROZEN

    devices: tuple[ApiDeviceEntry, ...]
    total_devices: int


class ErrorMessage(BaseModel):
    model_config = FROZEN

    message: str


class UnknownMemberDetail(BaseModel):
    model_config = FROZEN

    type: Literal["unknown_member"] = "unknown_member"
    message: str
    member_uuid: DeviceId


class LinkStatusResponse(BaseModel):
    model_config = FROZEN

    status: Literal["linked", "not_linked", "unlinked"]
    pin: str | None = Field(None, exclude_if=is_none)
    pin_id: PinId | None = Field(None, exclude_if=is_none)
    message: str | None = Field(None, exclude_if=is_none)


class PlexStatusResponse(BaseModel):
    model_config = FROZEN

    connected: bool
