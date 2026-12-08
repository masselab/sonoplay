from typing import TYPE_CHECKING, TypedDict

from starlette.datastructures import QueryParams

from sonoplay.plex.play_queue import PlayQueue
from sonoplay.settings import settings

if TYPE_CHECKING:
    from sonoplay.dlna.dlna_device import DlnaDevice
    from sonoplay.dlna.virtual.devices import VirtualDlnaDevice


class PlexLibInfoDict(TypedDict):
    protocol: str
    address: str
    port: int | str
    machineIdentifier: str


class PlexLib:
    def __init__(self) -> None:
        self.protocol: str = ""
        self.address: str = ""
        self.port: int | str = ""
        self.token: str = ""
        self.machine_id: str = ""
        self.client_identifier: str = ""
        self.device: DlnaDevice | VirtualDlnaDevice | None = None

    def build_url(self, resource: str, token: bool = True) -> str:
        if settings.pms_address:
            url = f"http://{settings.pms_address}:{self.port}{resource}"
        else:
            url = f"{self.protocol}://{self.address}:{self.port}{resource}"
        if token:
            if "?" in resource:
                url += f"&X-Plex-Token={self.token}"
            else:
                url += f"?X-Plex-Token={self.token}"
        return url

    def update(self, query: QueryParams | None) -> None:
        if query is None:
            return
        self.protocol = query.get("protocol", self.protocol)
        self.address = query.get("address", self.address)
        port_raw = query.get("port")
        if port_raw is not None:
            self.port = int(port_raw)
        elif self.port != "":
            self.port = int(self.port)
        self.token = query.get("token", self.token)
        self.machine_id = query.get("machineIdentifier", self.machine_id)
        self.client_identifier = query.get("clientIdentifier", self.client_identifier)

    def request_headers(self, *, accept_json: bool = False) -> dict[str, str]:
        device = self.device
        descriptor = (
            settings.client_model
            or (device.model if device else None)
            or (device.name if device else None)
            or settings.product
        )
        candidates: dict[str, str | None] = {
            "Accept": "application/json" if accept_json else None,
            "X-Plex-Client-Identifier": self.client_identifier or (device.uuid if device else None) or self.machine_id,
            "X-Plex-Product": settings.product,
            "X-Plex-Version": settings.version,
            "X-Plex-Platform": settings.platform,
            "X-Plex-Platform-Version": settings.platform_version,
            "X-Plex-Device-Name": (device.name if device else None) or settings.client_device_name or settings.product,
            "X-Plex-Device": settings.client_device or descriptor,
            "X-Plex-Model": descriptor,
            "X-Plex-Client-Profile-Name": settings.client_profile,
            "X-Plex-Provides": "player,pubsub-player",
        }
        return {name: value for name, value in candidates.items() if value}

    def get_info(self) -> PlexLibInfoDict:
        return {
            "protocol": self.protocol,
            "address": self.address,
            "port": self.port,
            "machineIdentifier": self.machine_id,
        }

    def get_queue(self, container_key: str) -> PlayQueue:
        return PlayQueue(container_key, self)

    def get_timeline(self) -> str:
        return self.build_url("/:/timeline", token=False)
