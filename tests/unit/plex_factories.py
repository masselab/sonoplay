from types import SimpleNamespace

from sonoplay.plex.models import PlexPlayQueuePage, PlexTrack
from sonoplay.plex.play_queue import PlayQueue, PlayQueueKey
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


def make_play_queue_page(
    tracks: tuple[PlexTrack, ...] = (),
    *,
    selected_item_id: int = 1,
    selected_offset: int = 0,
    total: int | None = None,
) -> PlexPlayQueuePage:
    return PlexPlayQueuePage.model_validate(
        {
            "playQueueID": 1,
            "playQueueVersion": 1,
            "playQueueSelectedItemID": selected_item_id,
            "playQueueSelectedItemOffset": selected_offset,
            "playQueueTotalCount": total,
            "Metadata": tracks,
        }
    )


def make_play_queue(plex_lib: PlexLib | None = None, page: PlexPlayQueuePage | None = None) -> PlayQueue:
    return PlayQueue(PlayQueueKey(1), plex_lib or make_plex_lib(), page or make_play_queue_page())
