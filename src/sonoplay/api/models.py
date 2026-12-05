from pydantic import BaseModel, Field

from settings.datastore import JsonValue


class VirtualDeviceCreatePayload(BaseModel):
    name: str = Field(..., min_length=1)
    member_uuids: list[str] = Field(..., min_length=1)


class VirtualDeviceUpdatePayload(BaseModel):
    name: str | None = Field(default=None, min_length=1)
    member_uuids: list[str] | None = Field(default=None, min_length=1)


class OnboardingStateUpdate(BaseModel):
    completed: bool | None = None
    steps: dict[str, JsonValue] | None = Field(default=None)


class AudioSettingsUpdate(BaseModel):
    bitrate_kbps: int | None = Field(default=None, ge=0, le=10000)
    sample_rate_hz: int | None = Field(default=None, ge=0, le=384000)


__all__ = [
    "VirtualDeviceCreatePayload",
    "VirtualDeviceUpdatePayload",
    "OnboardingStateUpdate",
    "AudioSettingsUpdate",
]
