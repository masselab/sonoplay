from typing import Protocol

from sonoplay.settings import settings


class PlexDeviceLike(Protocol):
    @property
    def uuid(self) -> str: ...
    @property
    def model(self) -> str | None: ...
    @property
    def name(self) -> str | None: ...


def _base_plex_headers(device: PlexDeviceLike) -> dict[str, str]:
    product = settings.product or device.model or "SonoPlay"
    device_model = settings.client_model or device.model or product
    device_header = settings.client_device or device_model
    device_name = getattr(device, "name", None) or settings.client_device_name or product
    headers: dict[str, str] = {
        "X-Plex-Client-Identifier": device.uuid,
        "X-Plex-Device": device_header,
        "X-Plex-Device-Name": device_name,
        "X-Plex-Platform": settings.platform,
        "X-Plex-Platform-Version": settings.platform_version,
        "X-Plex-Product": product,
        "X-Plex-Version": settings.version,
        "X-Plex-Model": device_model,
    }
    if settings.client_profile:
        headers["X-Plex-Client-Profile-Name"] = settings.client_profile
    return headers


def pms_header(device: PlexDeviceLike) -> dict[str, str]:
    headers = _base_plex_headers(device)
    headers["X-Plex-Provides"] = "player,pubsub-player"
    return headers


def plex_server_response_headers(device: PlexDeviceLike) -> dict[str, str]:
    headers = _base_plex_headers(device)
    headers.update(
        {
            "Accept": "*/*",
            "Connection": "keep-alive",
            "Accept-Language": "en",
            "X-Plex-Provides": "player,pubsub-player",
        }
    )
    return headers


def subscriber_send_headers(device: PlexDeviceLike) -> dict[str, str]:
    headers = _base_plex_headers(device)
    headers.update(
        {
            "Content-Type": "application/xml",
            "Connection": "Keep-Alive",
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": "en,*",
        }
    )
    return headers


def timeline_poll_headers(device: PlexDeviceLike) -> dict[str, str]:
    return {
        "X-Plex-Client-Identifier": device.uuid,
        "X-Plex-Protocol": "1.0",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Max-Age": "1209600",
        "Access-Control-Expose-Headers": "X-Plex-Client-Identifier",
        "Content-Type": "text/xml;charset=utf-8",
    }
