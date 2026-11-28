"""Pydantic request/response models for Sonoplay API."""

from pydantic import BaseModel, Field

from settings.datastore import JsonValue


class VirtualDeviceCreatePayload(BaseModel):
    """Payload for creating a new virtual device."""

    name: str = Field(..., min_length=1)
    member_uuids: list[str] = Field(..., min_length=1)


class VirtualDeviceUpdatePayload(BaseModel):
    """Payload for updating an existing virtual device."""

    name: str | None = Field(default=None, min_length=1)
    member_uuids: list[str] | None = Field(default=None, min_length=1)


class OnboardingStateUpdate(BaseModel):
    """Payload for updating onboarding wizard state."""

    completed: bool | None = None
    steps: dict[str, JsonValue] | None = Field(default=None)


class AudioSettingsUpdate(BaseModel):
    """Payload for updating device audio settings."""

    bitrate_kbps: int | None = Field(default=None, ge=0, le=10000)
    sample_rate_hz: int | None = Field(default=None, ge=0, le=384000)


__all__ = [
    "VirtualDeviceCreatePayload",
    "VirtualDeviceUpdatePayload",
    "OnboardingStateUpdate",
    "AudioSettingsUpdate",
]
