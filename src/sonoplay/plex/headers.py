from typing import Literal, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field

from sonoplay.core.ids import DeviceId
from sonoplay.settings import settings

PLAYER_PROVIDES = "player,pubsub-player"


class PlexDeviceLike(Protocol):
    @property
    def uuid(self) -> DeviceId: ...
    @property
    def model(self) -> str: ...
    @property
    def name(self) -> str: ...


class PlexClientHeaders(BaseModel):
    model_config = ConfigDict(frozen=True, serialize_by_alias=True)

    client_identifier: str = Field(serialization_alias="X-Plex-Client-Identifier")
    device: str = Field(serialization_alias="X-Plex-Device")
    device_name: str = Field(serialization_alias="X-Plex-Device-Name")
    platform: str = Field(serialization_alias="X-Plex-Platform")
    platform_version: str = Field(serialization_alias="X-Plex-Platform-Version")
    product: str = Field(serialization_alias="X-Plex-Product")
    version: str = Field(serialization_alias="X-Plex-Version")
    model: str = Field(serialization_alias="X-Plex-Model")
    client_profile: str | None = Field(serialization_alias="X-Plex-Client-Profile-Name")

    @classmethod
    def identifying(cls, device: PlexDeviceLike, client_identifier: str) -> Self:
        model = device.model if settings.client_model is None else settings.client_model
        return cls(
            client_identifier=client_identifier,
            device=model if settings.client_device is None else settings.client_device,
            device_name=device.name,
            platform=settings.platform,
            platform_version=settings.platform_version,
            product=settings.product,
            version=settings.version,
            model=model,
            client_profile=settings.client_profile,
        )

    def as_headers(self) -> dict[str, str]:
        return self.model_dump(by_alias=True, exclude_none=True)


class PmsHeaders(PlexClientHeaders):
    provides: str = Field(PLAYER_PROVIDES, serialization_alias="X-Plex-Provides")


class PlexRequestHeaders(PmsHeaders):
    accept: Literal["application/json"] | None = Field(None, serialization_alias="Accept")


class ServerResponseConnectionHeaders(BaseModel):
    model_config = ConfigDict(frozen=True, serialize_by_alias=True)

    accept: str = Field("*/*", serialization_alias="Accept")
    connection: str = Field("keep-alive", serialization_alias="Connection")
    accept_language: str = Field("en", serialization_alias="Accept-Language")


class ServerResponseHeaders(PlexClientHeaders, ServerResponseConnectionHeaders):
    provides: str = Field(PLAYER_PROVIDES, serialization_alias="X-Plex-Provides")


class UnknownTargetResponseHeaders(ServerResponseConnectionHeaders):
    client_identifier: DeviceId = Field(serialization_alias="X-Plex-Client-Identifier")


class SubscriberSendHeaders(PlexClientHeaders):
    content_type: str = Field("application/xml", serialization_alias="Content-Type")
    connection: str = Field("Keep-Alive", serialization_alias="Connection")
    accept_encoding: str = Field("gzip, deflate", serialization_alias="Accept-Encoding")
    accept_language: str = Field("en,*", serialization_alias="Accept-Language")


def pms_header(device: PlexDeviceLike) -> dict[str, str]:
    return PmsHeaders.identifying(device, device.uuid).as_headers()


def plex_server_response_headers(device: PlexDeviceLike) -> dict[str, str]:
    return ServerResponseHeaders.identifying(device, device.uuid).as_headers()


def unknown_target_response_headers(device_id: DeviceId) -> dict[str, str]:
    return UnknownTargetResponseHeaders(client_identifier=device_id).model_dump(by_alias=True)


def subscriber_send_headers(device: PlexDeviceLike) -> dict[str, str]:
    return SubscriberSendHeaders.identifying(device, device.uuid).as_headers()


def timeline_poll_headers(device: PlexDeviceLike) -> dict[str, str]:
    return {
        "X-Plex-Client-Identifier": device.uuid,
        "X-Plex-Protocol": "1.0",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Max-Age": "1209600",
        "Access-Control-Expose-Headers": "X-Plex-Client-Identifier",
        "Content-Type": "text/xml;charset=utf-8",
    }
