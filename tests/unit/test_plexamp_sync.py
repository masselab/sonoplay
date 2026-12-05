"""Unit tests for Plexamp / HEOS sync resilience and state-machine fixes."""

import asyncio
from datetime import UTC, datetime, timedelta
from functools import lru_cache
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

if TYPE_CHECKING:
    from dlna.dlna_device import DlnaDevice
    from plex.adapters import DlnaState, PlexDlnaAdapter
    from plex.subscribe import SubscribeManager


@lru_cache(maxsize=1)
def _load_real_modules() -> tuple[
    type["DlnaDevice"],
    type["DlnaState"],
    type["PlexDlnaAdapter"],
    dict[str, "PlexDlnaAdapter"],
    object,
    str,
    type["SubscribeManager"],
]:
    """Clear any stubbed sys.modules entries from earlier test files and import real modules."""
    stub_prefixes = (
        "utils",
        "dotmap",
        "xmltodict",
        "settings",
        "aiohttp",
        "dlna",
        "plex",
        "starlette",
        "fastapi",
        "pydantic",
        "jinja2",
        "uvicorn",
        "version",
    )
    for key in list(sys.modules):
        if not (key in stub_prefixes or key.startswith(tuple(f"{p}." for p in stub_prefixes))):
            continue
        mod = sys.modules[key]
        if isinstance(mod, MagicMock) or (
            hasattr(mod, "__file__") and mod.__file__ and "<stub" in str(mod.__file__)
        ):
            del sys.modules[key]

    if isinstance(getattr(sys.modules.get("plex.adapters"), "parse_timedelta", None), MagicMock) or isinstance(
        getattr(sys.modules.get("plex.subscribe"), "settings", None), MagicMock
    ):
        for mod_name in list(sys.modules):
            if mod_name == "plex" or mod_name.startswith("plex."):
                sys.modules.pop(mod_name, None)

    from dlna.dlna_device import DlnaDevice
    import dlna.quirks  # noqa: F401
    from plex.adapters import DlnaState, PlexDlnaAdapter, adapters
    from plex.plexserver import timeline_poll
    from plex.subscribe import TIMELINE_STOPPED, SubscribeManager

    return DlnaDevice, DlnaState, PlexDlnaAdapter, adapters, timeline_poll, TIMELINE_STOPPED, SubscribeManager


def _make_fake_dlna(dlna_cls: type["DlnaDevice"], uuid: str = "dev-1", name: str = "Denon HEOS") -> MagicMock:
    dlna = MagicMock(spec=dlna_cls)
    dlna.uuid = uuid
    dlna.name = name
    dlna.volume_min = 0
    dlna.volume_max = 100
    dlna.volume_step = 1
    dlna.get_subscribe_timeout = MagicMock(return_value=300)
    dlna.stop_subscribe = MagicMock()
    return dlna


def _make_adapter(
    *,
    uuid: str = "dev-1",
    state_str: str | None = "STOPPED",
    has_queue: bool = True,
) -> "PlexDlnaAdapter":
    dlna_cls, dlna_state_cls, adapter_cls, _, _, _, _ = _load_real_modules()
    adapter = adapter_cls.__new__(adapter_cls)
    adapter.dlna = _make_fake_dlna(dlna_cls, uuid=uuid)
    adapter.loop = asyncio.get_running_loop()
    adapter._active_operation_id = 0
    adapter._active_target_uri = None
    adapter._active_operation_event = None
    adapter._active_operation_uri_confirmed = False
    adapter._active_operation_state_ready = False
    adapter._active_operation_state_confirmed = False
    adapter._active_operation_target_paused = False
    adapter._transport_state_override = None
    adapter._auto_next_in_flight = False
    adapter._seen_playing_since_operation = False
    adapter._operation_start_time = 0.0
    adapter._last_finished_operation_time = 0.0
    adapter._last_finished_operation_uri = None
    adapter._in_false_stop_recovery = False
    adapter._controlled_by_virtual_device = False
    adapter._suppress_auto_next = False
    adapter._transport_cancel_requested = False
    adapter.state_changed = AsyncMock()
    adapter.wait_state_change_events = []
    adapter.no_notice = False
    adapter.shuffle = 0
    adapter.plex_lib = MagicMock()
    adapter.plex_lib.get_info.return_value = {
        "protocol": "http",
        "address": "127.0.0.1",
        "port": 32400,
        "machineIdentifier": "pms-1",
    }
    if has_queue:
        queue = MagicMock()
        queue.repeat = 0
        queue.allow_shuffle = AsyncMock(return_value=False)
        queue.get_track_info = AsyncMock(
            return_value={
                "duration": 180000,
                "key": "/library/metadata/1",
                "ratingKey": "1",
                "containerKey": "/playQueues/1",
                "playQueueID": 1,
                "playQueueVersion": 1,
                "playQueueItemID": 10,
                "title": "Track",
                "artist": "Artist",
                "album": "Album",
                "thumb": "",
                "art": "",
                "grandparentThumb": "",
                "parentThumb": "",
            }
        )
        adapter.queue = queue
    else:
        adapter.queue = None

    with patch.object(dlna_state_cls, "start_looping"):
        dlna_state = dlna_state_cls(adapter, adapter.state_changed_callback)
    dlna_state._state = state_str
    dlna_state._elapsed = 1234
    dlna_state._volume = 50
    dlna_state._muted = False
    dlna_state._current_uri = "http://example.com/track.flac"
    dlna_state._current_track_duration = 180000
    dlna_state.last_access_time = datetime.now(UTC) - timedelta(minutes=10)
    adapter.state = dlna_state
    return adapter


class _FakePostContext:
    def __init__(self, *, error: Exception | None = None) -> None:
        self._error = error
        self.status = 200

    async def __aenter__(self) -> "_FakePostContext":
        if self._error is not None:
            raise self._error
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    def raise_for_status(self) -> None:
        return None


@pytest.mark.asyncio
async def test_subscriber_last_seen_refresh_and_ttl() -> None:
    dlna_cls, _, _, _, _, _, subscribe_mgr_cls = _load_real_modules()
    mgr = subscribe_mgr_cls()
    mgr.subscribers = {}

    with patch("plex.subscribe.settings", SimpleNamespace(subscriber_ttl_seconds=300)):
        await mgr.add_subscriber("target-1", "client-1", "10.0.0.2", 32400, "http", 1)
        sub = mgr.get_subscriber("target-1", "client-1")
        assert sub is not None

        stale_ts = datetime.now(UTC) - timedelta(seconds=350)
        sub.last_seen = stale_ts
        mgr.update_command_id("target-1", "client-1", 2)
        assert sub.last_seen > stale_ts
        assert mgr.cleanup_stale_subscribers() == 0

        sub.last_seen = stale_ts
        mgr.touch_subscriber("client-1")
        assert sub.last_seen > stale_ts
        assert mgr.cleanup_stale_subscribers() == 0

        sub.last_seen = stale_ts
        await mgr.add_subscriber("target-1", "client-1", "10.0.0.99", 32500, "https", 3)
        same_sub = mgr.get_subscriber("target-1", "client-1")
        assert same_sub is sub
        assert same_sub.host == "10.0.0.99"
        assert same_sub.port == 32500
        assert same_sub.protocol == "https"
        assert same_sub.command_id == 3
        assert same_sub.last_seen > stale_ts

        sub.last_seen = stale_ts
        device = _make_fake_dlna(dlna_cls, "target-1")
        mock_http = MagicMock()
        mock_http.post.return_value = _FakePostContext()
        with (
            patch("plex.subscribe.g._http", mock_http),
            patch("plex.subscribe.subscriber_send_headers", return_value={}),
        ):
            await sub.send("<MediaContainer commandID=\"{command_id}\"/>", device)
        assert sub.last_seen > stale_ts
        assert mgr.cleanup_stale_subscribers() == 0


@pytest.mark.asyncio
async def test_subscriber_send_backoff_and_recovery() -> None:
    dlna_cls, _, _, _, _, _, subscribe_mgr_cls = _load_real_modules()
    mgr = subscribe_mgr_cls()
    mgr.subscribers = {}
    await mgr.add_subscriber("target-1", "client-mobile", "10.0.0.5", 32400)
    sub = mgr.get_subscriber("target-1", "client-mobile")
    assert sub is not None
    device = _make_fake_dlna(dlna_cls, "target-1")

    mock_http = MagicMock()
    mock_http.post.side_effect = [
        _FakePostContext(error=TimeoutError("sleep-1")),
        _FakePostContext(error=TimeoutError("sleep-2")),
        _FakePostContext(),
    ]
    with (
        patch("plex.subscribe.g._http", mock_http),
        patch("plex.subscribe.subscriber_send_headers", return_value={}),
        patch("plex.subscribe.time.monotonic", side_effect=[100.0, 100.0, 101.0, 102.5, 102.5, 107.0, 107.0]),
    ):
        # 1st attempt fails -> backoff 2s (until 102.0)
        await sub.send("<MediaContainer commandID=\"{command_id}\"/>", device)
        assert sub.consecutive_errors == 1
        assert mgr.get_subscriber("target-1", "client-mobile") is sub

        # Within backoff window (101.0 < 102.0) -> skipped, no HTTP call
        await sub.send("<MediaContainer commandID=\"{command_id}\"/>", device)
        assert mock_http.post.call_count == 1

        # After backoff expires (102.5 >= 102.0) -> 2nd failure -> backoff 4s (until 106.5)
        await sub.send("<MediaContainer commandID=\"{command_id}\"/>", device)
        assert sub.consecutive_errors == 2
        assert mgr.get_subscriber("target-1", "client-mobile") is sub

        # After 2nd backoff expires (107.0 >= 106.5) -> succeeds and resets
        await sub.send("<MediaContainer commandID=\"{command_id}\"/>", device)
        assert sub.consecutive_errors == 0
        assert mock_http.post.call_count == 3

        # Verify timeout=3s was passed
        _, kwargs = mock_http.post.call_args
        assert kwargs["timeout"].total == 3


@pytest.mark.asyncio
async def test_remove_subscriber_skips_stop_subscribe_when_active() -> None:
    _, _, _, adapters_map, _, _, subscribe_mgr_cls = _load_real_modules()
    mgr = subscribe_mgr_cls()
    mgr.subscribers = {}
    adapter = _make_adapter(uuid="dev-playing", state_str="PLAYING", has_queue=True)
    await mgr.add_subscriber("dev-playing", "client-1", "10.0.0.5", 32400)

    with (
        patch("plex.subscribe.get_device_by_uuid", AsyncMock(return_value=adapter.dlna)),
        patch.dict(adapters_map, {"dev-playing": adapter}, clear=False),
    ):
        await mgr.remove_subscriber("client-1", target_uuid="dev-playing")

    adapter.dlna.stop_subscribe.assert_not_called()


@pytest.mark.asyncio
async def test_get_state_and_msg_for_device_preserve_playing_during_transition() -> None:
    _, _, _, _, _, timeline_stopped, subscribe_mgr_cls = _load_real_modules()
    adapter = _make_adapter(uuid="dev-trans", state_str="STOPPED", has_queue=True)
    adapter._transport_state_override = {"state": "TRANSITIONING", "current_uri": "http://example.com/2.flac"}

    state = await adapter.get_state()
    assert state["state"] == "playing"

    mgr = subscribe_mgr_cls()
    with patch("plex.subscribe.adapter_by_device", AsyncMock(return_value=adapter)):
        msg = await mgr.msg_for_device(adapter.dlna)
    assert msg is not None
    assert msg != timeline_stopped
    assert 'state="playing"' in msg

    adapter._transport_state_override = None
    adapter._auto_next_in_flight = True
    state_auto = await adapter.get_state()
    assert state_auto["state"] == "playing"
    with patch("plex.subscribe.adapter_by_device", AsyncMock(return_value=adapter)):
        msg_auto = await mgr.msg_for_device(adapter.dlna)
    assert msg_auto is not None
    assert msg_auto != timeline_stopped


@pytest.mark.asyncio
async def test_timeline_poll_caps_wait_and_touches_access_time() -> None:
    _, _, _, _, timeline_poll_fn, _, _ = _load_real_modules()
    adapter = _make_adapter(uuid="dev-poll", state_str="PLAYING", has_queue=True)
    adapter.no_notice = True
    old_access = adapter.state.last_access_time

    request = SimpleNamespace(
        url="http://127.0.0.1:8080/player/timeline/poll?commandID=7&wait=0",
        query_params={},
        headers={
            "x-plex-target-client-identifier": "dev-poll",
            "x-plex-client-identifier": "client-poll",
        },
        client=("127.0.0.1", 50000),
    )

    with (
        patch("plex.plexserver.guess_host_ip", AsyncMock()),
        patch("plex.plexserver.get_device_by_uuid", AsyncMock(return_value=adapter.dlna)),
        patch("plex.plexserver.adapter_by_device", AsyncMock(return_value=adapter)),
        patch("plex.plexserver.sub_man.msg_for_device", AsyncMock(return_value=None)),
        patch("plex.plexserver.sub_man.notify_server_device", AsyncMock()),
        patch("plex.plexserver.sub_man.touch_subscriber") as mock_touch_sub,
        patch("plex.plexserver.asyncio.sleep", AsyncMock()) as mock_sleep,
        patch("plex.plexserver.settings", SimpleNamespace(plex_notify_interval=0.5)),
    ):
        response = await timeline_poll_fn(
            request=request,
            commandID=7,
            wait=0,
            target_uuid="dev-poll",
            client_uuid="client-poll",
        )

    assert response.status_code == 200
    assert b'state="playing"' in response.body
    assert adapter.state.last_access_time > old_access
    mock_touch_sub.assert_called_once_with("client-poll")
    assert mock_sleep.await_count == 5


@pytest.mark.asyncio
async def test_dlna_state_check_ignores_empty_state_and_callback_is_threadsafe() -> None:
    adapter = _make_adapter(uuid="dev-check", state_str="PLAYING", has_queue=True)
    dlna_state = adapter.state
    dlna_state.begin_change_session = MagicMock()
    dlna_state.end_change_session = MagicMock(return_value=None)
    dlna_state.dlna.GetPositionInfo = AsyncMock(
        return_value=SimpleNamespace(
            TrackURI="http://example.com/track.flac",
            RelTime="0:00:05",
            TrackDuration="0:03:00",
        )
    )
    dlna_state.dlna.GetTransportInfo = AsyncMock(return_value=SimpleNamespace(CurrentTransportState=""))
    dlna_state.dlna.GetVolume = AsyncMock(return_value=SimpleNamespace(CurrentVolume="50"))
    dlna_state.dlna.GetMute = AsyncMock(return_value=SimpleNamespace(CurrentMute="0"))

    with patch("plex.adapters.DotMap", lambda: SimpleNamespace(result=None)):
        async with aiohttp.ClientSession() as client:
            await dlna_state.check(client, check_count=0)

    assert dlna_state.state == "PLAYING"

    # Verify state_changed_callback uses loop.call_soon_threadsafe for _active_operation_event.set
    event = asyncio.Event()
    adapter._active_operation_id = 1
    adapter._active_target_uri = "http://example.com/track.flac"
    adapter._active_operation_event = event
    adapter._active_operation_state_ready = True
    adapter._active_operation_uri_confirmed = False
    adapter._active_operation_state_confirmed = False

    mock_loop = MagicMock(spec=asyncio.AbstractEventLoop)
    mock_loop.is_closed.return_value = False
    mock_loop.is_running.return_value = True
    adapter.loop = mock_loop

    class _Change(dict[str, object]):
        def __getattr__(self, name: str) -> object:
            return self.get(name)

        def toDict(self) -> dict[str, object]:
            return dict(self)

    changed = _Change({"current_uri": "http://example.com/track.flac", "state": "PLAYING"})
    with patch("plex.adapters.asyncio.run_coroutine_threadsafe") as mock_rcts:
        adapter.state_changed_callback(changed, polled_transport=("http://example.com/track.flac", "PLAYING"))
        mock_rcts.call_args[0][0].close()

    mock_loop.call_soon_threadsafe.assert_called_once_with(event.set)


@pytest.mark.asyncio
async def test_wait_for_event_returns_on_change_and_cleans_up_on_timeout() -> None:
    adapter = _make_adapter(uuid="dev-wait", state_str="PLAYING", has_queue=True)

    waiter = asyncio.create_task(adapter.wait_for_event(interesting_fields=["volume"]))
    await asyncio.sleep(0)
    assert len(adapter.wait_state_change_events) == 1
    adapter.wait_state_change_events[0]["event"].set()
    await asyncio.wait_for(waiter, 1)
    assert adapter.wait_state_change_events == []

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await adapter.wait_for_event()
    assert adapter.wait_state_change_events == []
