from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

from sonoplay.plex.play_queue import PlayQueue
from sonoplay.plex.server import PlexServer
from sonoplay.settings import settings

if TYPE_CHECKING:
    from sonoplay.dlna.dlna_device import DlnaDevice
    from sonoplay.dlna.virtual.devices import VirtualDlnaDevice


class NotConnectedToPlexServerError(RuntimeError):
    pass


@dataclass(frozen=True)
class PlexConnection:
    server: PlexServer
    base_url: str

    @classmethod
    def to(cls, server: PlexServer) -> Self:
        advertised = f"{server.protocol}://{server.address}:{server.port}"
        overridden = None if settings.pms_address is None else f"http://{settings.pms_address}:{server.port}"
        return cls(server=server, base_url=advertised if overridden is None else overridden)


class PlexLib:
    def __init__(self, device: DlnaDevice | VirtualDlnaDevice) -> None:
        self.device = device
        self.client_identifier: str = device.uuid
        self.connection: PlexConnection | None = None

    @property
    def server(self) -> PlexServer | None:
        return None if self.connection is None else self.connection.server

    def connect(self, server: PlexServer) -> None:
        self.connection = PlexConnection.to(server)
        if server.client_identifier is not None:
            self.client_identifier = server.client_identifier

    def connected(self) -> PlexConnection:
        if self.connection is None:
            raise NotConnectedToPlexServerError(f"{self.device.name} has not received a Plex server yet")
        return self.connection

    def connected_server(self) -> PlexServer:
        return self.connected().server

    def build_url(self, resource: str, token: bool = True) -> str:
        connection = self.connected()
        url = f"{connection.base_url}{resource}"
        if token:
            separator = "&" if "?" in resource else "?"
            url += f"{separator}X-Plex-Token={connection.server.token}"
        return url

    def request_headers(self, *, accept_json: bool = False) -> dict[str, str]:
        device = self.device
        descriptor = settings.client_model or device.model or device.name or settings.product
        candidates: dict[str, str | None] = {
            "Accept": "application/json" if accept_json else None,
            "X-Plex-Client-Identifier": self.client_identifier,
            "X-Plex-Product": settings.product,
            "X-Plex-Version": settings.version,
            "X-Plex-Platform": settings.platform,
            "X-Plex-Platform-Version": settings.platform_version,
            "X-Plex-Device-Name": device.name or settings.client_device_name or settings.product,
            "X-Plex-Device": settings.client_device or descriptor,
            "X-Plex-Model": descriptor,
            "X-Plex-Client-Profile-Name": settings.client_profile,
            "X-Plex-Provides": "player,pubsub-player",
        }
        return {name: value for name, value in candidates.items() if value}

    def get_queue(self, container_key: str) -> PlayQueue:
        return PlayQueue(container_key, self)

    def get_timeline(self) -> str:
        return self.build_url("/:/timeline", token=False)
