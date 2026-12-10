from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

from dlna_factories import make_dlna_device
import pytest

from sonoplay.dlna.dlna_device import devices
from sonoplay.plex.adapters import adapters
from sonoplay.plex.subscribe import sub_man
from sonoplay.settings import settings


@pytest.fixture
def restored_device_registry() -> Iterator[None]:
    devices_before = list(devices)
    yield
    devices[:] = devices_before


@pytest.mark.asyncio
@pytest.mark.usefixtures("restored_device_registry")
async def test_removal_never_recreates_an_adapter_or_removes_a_replacement() -> None:
    old = make_dlna_device("http://renderer.example/description", udn="test-renderer")
    replacement = make_dlna_device(old.location_url, udn="test-renderer")
    devices.append(old)

    with (
        patch("sonoplay.plex.adapters.PlexDlnaAdapter") as factory,
        patch.object(type(settings), "mark_device_status") as mark_status,
        patch.object(sub_man, "notify_device_disconnected", new_callable=AsyncMock) as disconnect,
    ):
        await old.remove_self()
        devices.append(replacement)
        await old.remove_self()

        assert old.uuid not in adapters
        assert devices[0] is replacement
        factory.assert_not_called()
        disconnect.assert_awaited_once_with(old)
        mark_status.assert_called_once_with(old.uuid, "offline")
