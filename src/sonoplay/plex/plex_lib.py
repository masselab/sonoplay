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
        headers = {}
        if accept_json:
            headers["Accept"] = "application/json"
        client_identifier = self.client_identifier or getattr(self.device, "uuid", None) or self.machine_id
        if client_identifier:
            headers["X-Plex-Client-Identifier"] = client_identifier
        product = getattr(settings, "product", None)
        if product:
            headers.setdefault("X-Plex-Product", product)
        version = getattr(settings, "version", None)
        if version:
            headers.setdefault("X-Plex-Version", version)
        platform = getattr(settings, "platform", None)
        if platform:
            headers.setdefault("X-Plex-Platform", platform)
        platform_version = getattr(settings, "platform_version", None)
        if platform_version:
            headers.setdefault("X-Plex-Platform-Version", platform_version)
        device_name = getattr(self.device, "name", None) or getattr(settings, "client_device_name", None) or product
        if device_name:
            headers.setdefault("X-Plex-Device-Name", device_name)
        descriptor = (
            getattr(settings, "client_model", None)
            or getattr(self.device, "model", None)
            or getattr(self.device, "name", None)
            or product
        )
        device_header = getattr(settings, "client_device", None) or descriptor
        if device_header:
            headers.setdefault("X-Plex-Device", device_header)
        if descriptor:
            headers.setdefault("X-Plex-Model", descriptor)
        client_profile = getattr(settings, "client_profile", None)
        if client_profile:
            headers.setdefault("X-Plex-Client-Profile-Name", client_profile)
        headers.setdefault("X-Plex-Provides", "player,pubsub-player")
        return headers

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
