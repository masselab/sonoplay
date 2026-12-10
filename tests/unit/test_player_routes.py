from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from starlette.requests import Request

from sonoplay.plex.companion import MediaType, RepeatMode, parse_media_type
from sonoplay.plex.play_queue import PlayQueueKey
from sonoplay.plex.server import PlexProtocol, PlexServer
from sonoplay.plex.subscribe import SubscriberEndpoint
from sonoplay.web.routes.player import router
from sonoplay.web.validation import complete_plex_server

TARGET = "0f0e0d0c-0b0a-0908-0706-050403020100"
HEADERS = {"x-plex-target-client-identifier": TARGET, "x-plex-client-identifier": "plexamp"}
SERVER_QUERY = "protocol=http&address=192.168.1.5&port=32400&token=tok&machineIdentifier=pms-1"


@pytest.fixture
def adapter() -> MagicMock:
    return MagicMock(
        next=AsyncMock(),
        play=AsyncMock(),
        stop=AsyncMock(),
        pause=AsyncMock(),
        play_media=AsyncMock(),
        refresh_queue=AsyncMock(),
        set_volume=AsyncMock(),
        shuffle=False,
    )


@pytest.fixture
def client(adapter: MagicMock):
    app = FastAPI()
    app.include_router(router)
    with (
        patch("sonoplay.web.routes.player.sub_man.update_command_id"),
        patch("sonoplay.web.routes.player.sub_man.add_subscriber", AsyncMock()) as add_subscriber,
        patch("sonoplay.web.routes.player.adapter_by_device", AsyncMock(return_value=adapter)),
        patch("sonoplay.web.routes.player.device_response", MagicMock(return_value="")),
        patch("sonoplay.web.routes.player.target_response", AsyncMock(return_value="")),
        patch("sonoplay.web.validation.guess_host_ip", AsyncMock()),
        patch("sonoplay.web.validation.get_device_by_uuid", AsyncMock(return_value=MagicMock())) as lookup,
    ):
        yield TestClient(app), lookup, add_subscriber


def test_skip_next_on_an_unknown_device_is_404(client) -> None:
    test_client, lookup, _ = client
    lookup.return_value = None

    assert test_client.get("/player/playback/skipNext?commandID=1", headers=HEADERS).status_code == 404


def test_skip_next_for_video_skips_the_device_lookup(client, adapter: MagicMock) -> None:
    test_client, lookup, _ = client

    assert test_client.get("/player/playback/skipNext?commandID=1&type=video", headers=HEADERS).status_code == 200
    lookup.assert_not_awaited()
    adapter.next.assert_not_awaited()


def test_unknown_media_type_is_treated_as_not_music(client, adapter: MagicMock) -> None:
    test_client, lookup, _ = client

    assert test_client.get("/player/playback/skipNext?commandID=1&type=clip", headers=HEADERS).status_code == 200
    lookup.assert_not_awaited()
    adapter.next.assert_not_awaited()


def test_play_for_video_stops_the_renderer(client, adapter: MagicMock) -> None:
    test_client, _, _ = client

    test_client.get("/player/playback/play?commandID=1&type=video", headers=HEADERS)

    adapter.stop.assert_awaited_once()
    adapter.play.assert_not_awaited()


@pytest.mark.parametrize("target", [None, "bad id!", ""])
def test_invalid_target_uuid_is_rejected_before_any_lookup(client, target: str | None) -> None:
    test_client, lookup, _ = client
    headers = {} if target is None else {"x-plex-target-client-identifier": target}

    response = test_client.get("/player/playback/pause?commandID=1", headers=headers)

    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid UUID format"}
    lookup.assert_not_awaited()


def test_play_media_hands_the_parsed_server_to_the_adapter(client, adapter: MagicMock) -> None:
    test_client, _, _ = client

    response = test_client.get(
        f"/player/playback/playMedia?commandID=1&containerKey=/playQueues/7&key=/library/metadata/1"
        f"&offset=1500&{SERVER_QUERY}",
        headers=HEADERS,
    )

    assert response.status_code == 200
    container_key, server = adapter.play_media.await_args.args
    assert container_key == PlayQueueKey(7)
    assert server == PlexServer(
        protocol=PlexProtocol.HTTP, address="192.168.1.5", port=32400, token="tok", machine_identifier="pms-1"
    )
    assert adapter.play_media.await_args.kwargs == {"offset": 1500, "paused": False}


@pytest.mark.parametrize(
    "server_query",
    [
        "protocol=http&address=192.168.1.5&port=32400&machineIdentifier=pms-1",
        "protocol=ftp&address=192.168.1.5&port=32400&token=tok&machineIdentifier=pms-1",
        "protocol=http&address=192.168.1.5&port=port&token=tok&machineIdentifier=pms-1",
        "protocol=http&address=192.168.1.5&port=0&token=tok&machineIdentifier=pms-1",
        "protocol=http&address=192.168.1.5&port=32400&token=&machineIdentifier=pms-1",
    ],
)
def test_play_media_without_a_complete_server_is_422(client, adapter: MagicMock, server_query: str) -> None:
    test_client, _, _ = client

    response = test_client.get(
        f"/player/playback/playMedia?commandID=1&containerKey=/playQueues/7&key=/library/metadata/1&{server_query}",
        headers=HEADERS,
    )

    assert response.status_code == 422
    adapter.play_media.assert_not_awaited()


def test_play_media_with_a_container_key_that_is_not_a_play_queue_is_422(client, adapter: MagicMock) -> None:
    test_client, _, _ = client

    response = test_client.get(
        f"/player/playback/playMedia?commandID=1&containerKey=/library/metadata/7&key=/library/metadata/1"
        f"&{SERVER_QUERY}",
        headers=HEADERS,
    )

    assert response.status_code == 422
    adapter.play_media.assert_not_awaited()


def test_play_media_rejects_a_negative_offset(client, adapter: MagicMock) -> None:
    test_client, _, _ = client

    response = test_client.get(
        f"/player/playback/playMedia?commandID=1&containerKey=/playQueues/7&key=/library/metadata/1"
        f"&offset=-1&{SERVER_QUERY}",
        headers=HEADERS,
    )

    assert response.status_code == 422


def test_refresh_play_queue_ignores_an_incomplete_server(client, adapter: MagicMock) -> None:
    test_client, _, _ = client

    response = test_client.get(
        "/player/playback/refreshPlayQueue?commandID=1&playQueueID=7&address=10.0.0.9", headers=HEADERS
    )

    assert response.status_code == 200
    adapter.plex_lib.connect.assert_not_called()
    adapter.refresh_queue.assert_awaited_once_with(7)


def test_refresh_play_queue_connects_a_complete_server(client, adapter: MagicMock) -> None:
    test_client, _, _ = client

    test_client.get(f"/player/playback/refreshPlayQueue?commandID=1&playQueueID=7&{SERVER_QUERY}", headers=HEADERS)

    [server] = adapter.plex_lib.connect.call_args.args
    assert server.address == "192.168.1.5"


def test_set_parameters_applies_typed_values(client, adapter: MagicMock) -> None:
    test_client, _, _ = client

    response = test_client.get(
        "/player/playback/setParameters?commandID=1&shuffle=1&repeat=2&volume=40", headers=HEADERS
    )

    assert response.status_code == 200
    assert adapter.shuffle is True
    adapter.set_repeat.assert_called_once_with(RepeatMode.ALL)
    adapter.set_volume.assert_awaited_once_with(40)


@pytest.mark.parametrize("query", ["repeat=3", "shuffle=2", "volume=101", "volume=-1"])
def test_set_parameters_rejects_out_of_range_values(client, adapter: MagicMock, query: str) -> None:
    test_client, _, _ = client

    assert test_client.get(f"/player/playback/setParameters?commandID=1&{query}", headers=HEADERS).status_code == 422
    adapter.set_volume.assert_not_awaited()


def test_subscribe_requires_a_client_identifier(client) -> None:
    test_client, _, add_subscriber = client

    response = test_client.get(
        "/player/timeline/subscribe?commandID=1&port=32500",
        headers={"x-plex-target-client-identifier": TARGET},
    )

    assert response.status_code == 400
    add_subscriber.assert_not_awaited()


@pytest.mark.parametrize("query", ["port=0", "port=70000", "port=32500&protocol=gopher"])
def test_subscribe_rejects_a_bad_endpoint(client, query: str) -> None:
    test_client, _, add_subscriber = client

    assert test_client.get(f"/player/timeline/subscribe?commandID=1&{query}", headers=HEADERS).status_code == 422
    add_subscriber.assert_not_awaited()


def test_subscribe_registers_the_typed_endpoint(client) -> None:
    test_client, _, add_subscriber = client

    test_client.get("/player/timeline/subscribe?commandID=4&port=32500&protocol=https", headers=HEADERS)

    args = add_subscriber.await_args
    assert args.args == (TARGET, "plexamp", SubscriberEndpoint(PlexProtocol.HTTPS, "testclient", 32500))
    assert args.kwargs == {"command_id": 4}


def test_poll_rejects_a_wait_value_that_is_not_a_boolean(client) -> None:
    test_client, _, _ = client

    assert test_client.get("/player/timeline/poll?commandID=1&wait=2", headers=HEADERS).status_code == 422


@pytest.mark.parametrize(
    ("raw", "expected"), [("music", MediaType.MUSIC), ("video", MediaType.VIDEO), ("clip", MediaType.OTHER)]
)
def test_parse_media_type_maps_unknown_values_to_other(raw: str, expected: MediaType) -> None:
    assert parse_media_type(raw) is expected


def test_complete_plex_server_is_none_when_a_field_is_missing() -> None:
    request = Request({"type": "http", "query_string": b"protocol=http&address=a&port=1&token=t", "headers": []})
    assert complete_plex_server(request) is None


@pytest.mark.parametrize(
    "path",
    [
        f"/player/playback/playMedia?commandID=1&containerKey=/playQueues/7&key=library/metadata/1&{SERVER_QUERY}",
        "/player/playback/skipTo?commandID=1&key=library/metadata/1",
    ],
)
def test_a_plex_key_without_a_leading_slash_is_422(client, adapter: MagicMock, path: str) -> None:
    test_client, _, _ = client

    assert test_client.get(path, headers=HEADERS).status_code == 422
    adapter.play_media.assert_not_awaited()


def test_a_negative_command_id_is_422(client, adapter: MagicMock) -> None:
    test_client, _, _ = client

    assert test_client.get("/player/playback/pause?commandID=-1", headers=HEADERS).status_code == 422
    adapter.pause.assert_not_awaited()


def test_refresh_play_queue_rejects_a_zero_play_queue_id(client, adapter: MagicMock) -> None:
    test_client, _, _ = client

    response = test_client.get("/player/playback/refreshPlayQueue?commandID=1&playQueueID=0", headers=HEADERS)

    assert response.status_code == 422
    adapter.refresh_queue.assert_not_awaited()


def test_poll_reads_the_client_identifier_from_the_query_without_the_header(client) -> None:
    test_client, _, _ = client
    with (
        patch("sonoplay.web.routes.player.sub_man.update_command_id") as update_command_id,
        patch("sonoplay.web.routes.player.sub_man.touch_subscriber") as touch_subscriber,
        patch("sonoplay.web.routes.player.sub_man.notify_server_device", MagicMock()),
        patch("sonoplay.web.routes.player.spawn"),
        patch("sonoplay.web.routes.player._timeline_message", AsyncMock(return_value="<MediaContainer/>")),
        patch("sonoplay.web.routes.player.with_command_id", MagicMock(return_value="")),
        patch("sonoplay.web.routes.player.timeline_poll_headers", MagicMock(return_value={})),
    ):
        response = test_client.get(
            "/player/timeline/poll?commandID=3&X-Plex-Client-Identifier=plexamp",
            headers={"x-plex-target-client-identifier": TARGET},
        )

    assert response.status_code == 200
    update_command_id.assert_called_once_with(TARGET, "plexamp", 3)
    touch_subscriber.assert_called_once_with("plexamp")
