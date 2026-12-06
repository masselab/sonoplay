from collections import OrderedDict
from unittest.mock import AsyncMock, patch

import pytest

import sonoplay.plex.plexserver as server


@pytest.mark.asyncio
async def test_discovery_cache_expires_and_evicts_old_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_discovery_errors", OrderedDict())
    with (
        patch.object(server, "_DISCOVERY_ERROR_LIMIT", 2),
        patch.object(server, "_DISCOVERY_ERROR_TTL", 5),
        patch.object(server.time, "monotonic", return_value=10) as clock,
        patch.object(server.DlnaDevice, "get_data", new_callable=AsyncMock) as get_data,
        patch.object(server.logger, "log") as log,
    ):
        get_data.side_effect = OSError("test renderer unavailable")
        first = "http://renderer.example/first"
        await server.on_new_dlna_device(first)
        await server.on_new_dlna_device(first)
        assert log.call_count == 1

        clock.return_value = 16
        await server.on_new_dlna_device(first)
        assert log.call_count == 2

        await server.on_new_dlna_device("http://renderer.example/second")
        await server.on_new_dlna_device("http://renderer.example/third")
        assert len(server._discovery_errors) == 2
        assert first not in server._discovery_errors
