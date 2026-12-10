from types import SimpleNamespace

from sonoplay.plex.plex_lib import PlexLib
from sonoplay.plex.server import PlexServer


def make_plex_server(
    protocol: str = "http",
    address: str = "192.168.1.50",
    port: int = 32400,
    token: str = "secret-token",
    machine_identifier: str = "pms-1",
    client_identifier: str | None = None,
) -> PlexServer:
    return PlexServer(
        protocol=protocol,
        address=address,
        port=port,
        token=token,
        machine_identifier=machine_identifier,
        client_identifier=client_identifier,
    )


def make_plex_lib(server: PlexServer | None = None, device_uuid: str = "dev-1") -> PlexLib:
    lib = PlexLib(SimpleNamespace(uuid=device_uuid, name="Speaker", model="Model"))
    if server is not None:
        lib.connect(server)
    return lib
