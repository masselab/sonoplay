from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

from sonoplay.plex.headers import PlexRequestHeaders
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
        headers = PlexRequestHeaders.identifying(self.device, self.client_identifier)
        accept = "application/json" if accept_json else None
        return headers.model_copy(update={"accept": accept}).as_headers()

    def get_timeline(self) -> str:
        return self.build_url("/:/timeline", token=False)
