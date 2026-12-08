from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from sonoplay.web.routes.player import router

TARGET = "0f0e0d0c-0b0a-0908-0706-050403020100"
HEADERS = {"x-plex-target-client-identifier": TARGET, "x-plex-client-identifier": "plexamp"}


@pytest.fixture
def adapter() -> MagicMock:
    return MagicMock(next=AsyncMock(), play=AsyncMock(), stop=AsyncMock(), pause=AsyncMock())


@pytest.fixture
def client(adapter: MagicMock):
    app = FastAPI()
    app.include_router(router)
    with (
        patch("sonoplay.web.routes.player.sub_man.update_command_id"),
        patch("sonoplay.web.routes.player.adapter_by_device", AsyncMock(return_value=adapter)),
        patch("sonoplay.web.routes.player.build_response", AsyncMock(return_value="")),
        patch("sonoplay.web.validation.get_device_by_uuid", AsyncMock(return_value=MagicMock())) as lookup,
    ):
        yield TestClient(app), lookup


def test_skip_next_on_an_unknown_device_is_404(client) -> None:
    test_client, lookup = client
    lookup.return_value = None

    assert test_client.get("/player/playback/skipNext?commandID=1", headers=HEADERS).status_code == 404


def test_skip_next_for_video_skips_the_device_lookup(client, adapter: MagicMock) -> None:
    test_client, lookup = client

    assert test_client.get("/player/playback/skipNext?commandID=1&type=video", headers=HEADERS).status_code == 200
    lookup.assert_not_awaited()
    adapter.next.assert_not_awaited()


def test_play_for_video_stops_the_renderer(client, adapter: MagicMock) -> None:
    test_client, _ = client

    test_client.get("/player/playback/play?commandID=1&type=video", headers=HEADERS)

    adapter.stop.assert_awaited_once()
    adapter.play.assert_not_awaited()


def test_invalid_target_uuid_is_rejected_before_any_lookup(client) -> None:
    test_client, lookup = client

    response = test_client.get(
        "/player/playback/pause?commandID=1", headers={"x-plex-target-client-identifier": "bad id!"}
    )

    assert response.status_code == 400
    lookup.assert_not_awaited()
