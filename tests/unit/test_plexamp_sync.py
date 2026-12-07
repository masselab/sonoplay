import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from sonoplay.dlna.renderer_replies import PositionInfo, TransportInfo
from sonoplay.dlna.transport_state import TransportState
from sonoplay.plex.adapters import PlexDlnaAdapter, TransportStateOverride, adapters
from sonoplay.plex.dlna_state import DlnaState
from sonoplay.plex.state_change import FieldChange, StateChange, StateField
from sonoplay.plex.subscribe import TIMELINE_STOPPED, SubscribeManager
from sonoplay.web.routes.player import timeline_poll

type AdapterFactory = Callable[..., PlexDlnaAdapter]
type FakeDlnaFactory = Callable[[str], MagicMock]

SUBSCRIBER_SEND_TIMEOUT_SECONDS = 3


@pytest.fixture
def make_adapter(make_fake_dlna: FakeDlnaFactory) -> AdapterFactory:
    def build(
        *,
        uuid: str = "dev-1",
        state_str: str | None = "STOPPED",
        has_queue: bool = True,
    ) -> PlexDlnaAdapter:
        adapter = PlexDlnaAdapter.__new__(PlexDlnaAdapter)
        adapter.dlna = make_fake_dlna(uuid)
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
        adapter._requested_volume = None
        adapter._requested_volume_until = 0.0
        adapter._volume_lock = None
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

        with patch.object(DlnaState, "start_looping"):
            dlna_state = DlnaState(adapter, adapter.state_changed_callback)
        dlna_state._state = state_str
        dlna_state._elapsed = 1234
        dlna_state._volume = 50
        dlna_state._muted = False
        dlna_state._current_uri = "http://example.com/track.flac"
        dlna_state._current_track_duration = 180000
        dlna_state.last_access_time = datetime.now(UTC) - timedelta(minutes=10)
        adapter.state = dlna_state
        return adapter

    return build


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
async def test_subscriber_last_seen_refresh_and_ttl(make_fake_dlna: FakeDlnaFactory) -> None:
    mgr = SubscribeManager()
    mgr.subscribers = {}

    with patch("sonoplay.plex.subscribe.settings", SimpleNamespace(subscriber_ttl_seconds=300)):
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
        device = make_fake_dlna("target-1")
        mock_http = MagicMock()
        mock_http.post.return_value = _FakePostContext()
        with (
            patch("sonoplay.core.http._session", mock_http),
            patch("sonoplay.plex.subscribe.subscriber_send_headers", return_value={}),
        ):
            await sub.send('<MediaContainer commandID="{command_id}"/>', device)
        assert sub.last_seen > stale_ts
        assert mgr.cleanup_stale_subscribers() == 0


@pytest.mark.asyncio
async def test_subscriber_send_backoff_and_recovery(make_fake_dlna: FakeDlnaFactory) -> None:
    mgr = SubscribeManager()
    mgr.subscribers = {}
    await mgr.add_subscriber("target-1", "client-mobile", "10.0.0.5", 32400)
    sub = mgr.get_subscriber("target-1", "client-mobile")
    assert sub is not None
    device = make_fake_dlna("target-1")

    mock_http = MagicMock()
    mock_http.post.side_effect = [
        _FakePostContext(error=TimeoutError("sleep-1")),
        _FakePostContext(error=TimeoutError("sleep-2")),
        _FakePostContext(),
    ]
    first_failure_at = 100.0
    inside_first_two_second_backoff = 101.0
    after_first_backoff = 102.5
    after_second_four_second_backoff = 107.0
    clock_readings = [
        first_failure_at,
        first_failure_at,
        inside_first_two_second_backoff,
        after_first_backoff,
        after_first_backoff,
        after_second_four_second_backoff,
        after_second_four_second_backoff,
    ]
    with (
        patch("sonoplay.core.http._session", mock_http),
        patch("sonoplay.plex.subscribe.subscriber_send_headers", return_value={}),
        patch("sonoplay.plex.subscribe.time.monotonic", side_effect=clock_readings),
    ):
        await sub.send('<MediaContainer commandID="{command_id}"/>', device)
        assert sub.consecutive_errors == 1
        assert mgr.get_subscriber("target-1", "client-mobile") is sub

        await sub.send('<MediaContainer commandID="{command_id}"/>', device)
        assert mock_http.post.call_count == 1

        await sub.send('<MediaContainer commandID="{command_id}"/>', device)
        assert sub.consecutive_errors == 2
        assert mgr.get_subscriber("target-1", "client-mobile") is sub

        await sub.send('<MediaContainer commandID="{command_id}"/>', device)
        assert sub.consecutive_errors == 0
        assert mock_http.post.call_count == 3

        _, kwargs = mock_http.post.call_args
        assert kwargs["timeout"].total == SUBSCRIBER_SEND_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_remove_subscriber_skips_stop_subscribe_when_active(make_adapter: AdapterFactory) -> None:
    mgr = SubscribeManager()
    mgr.subscribers = {}
    adapter = make_adapter(uuid="dev-playing", state_str="PLAYING", has_queue=True)
    await mgr.add_subscriber("dev-playing", "client-1", "10.0.0.5", 32400)

    with (
        patch("sonoplay.plex.subscribe.get_device_by_uuid", AsyncMock(return_value=adapter.dlna)),
        patch.dict(adapters, {"dev-playing": adapter}, clear=False),
    ):
        await mgr.remove_subscriber("client-1", target_uuid="dev-playing")

    adapter.dlna.stop_subscribe.assert_not_called()


@pytest.mark.asyncio
async def test_get_state_and_msg_for_device_preserve_playing_during_transition(make_adapter: AdapterFactory) -> None:
    adapter = make_adapter(uuid="dev-trans", state_str="STOPPED", has_queue=True)
    adapter._transport_state_override = TransportStateOverride(
        TransportState.TRANSITIONING, "http://example.com/2.flac"
    )

    state = await adapter.get_state()
    assert state["state"] == "playing"

    mgr = SubscribeManager()
    with patch("sonoplay.plex.subscribe.adapter_by_device", AsyncMock(return_value=adapter)):
        msg = await mgr.msg_for_device(adapter.dlna)
    assert msg is not None
    assert msg != TIMELINE_STOPPED
    assert 'state="playing"' in msg

    adapter._transport_state_override = None
    adapter._auto_next_in_flight = True
    state_auto = await adapter.get_state()
    assert state_auto["state"] == "playing"
    with patch("sonoplay.plex.subscribe.adapter_by_device", AsyncMock(return_value=adapter)):
        msg_auto = await mgr.msg_for_device(adapter.dlna)
    assert msg_auto is not None
    assert msg_auto != TIMELINE_STOPPED


@pytest.mark.asyncio
async def test_timeline_poll_caps_wait_and_touches_access_time(make_adapter: AdapterFactory) -> None:
    adapter = make_adapter(uuid="dev-poll", state_str="PLAYING", has_queue=True)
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
        patch("sonoplay.web.routes.player.guess_host_ip", AsyncMock()),
        patch("sonoplay.web.routes.player.get_device_by_uuid", AsyncMock(return_value=adapter.dlna)),
        patch("sonoplay.web.routes.player.adapter_by_device", AsyncMock(return_value=adapter)),
        patch("sonoplay.web.routes.player.sub_man.msg_for_device", AsyncMock(return_value=None)),
        patch("sonoplay.web.routes.player.sub_man.notify_server_device", AsyncMock()),
        patch("sonoplay.web.routes.player.sub_man.touch_subscriber") as mock_touch_sub,
        patch("sonoplay.web.routes.player.asyncio.sleep", AsyncMock()) as mock_sleep,
        patch("sonoplay.web.routes.player.settings", SimpleNamespace(plex_notify_interval=0.5)),
    ):
        response = await timeline_poll(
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
async def test_dlna_state_check_ignores_empty_state_and_callback_runs_on_adapter_loop(
    make_adapter: AdapterFactory,
) -> None:
    adapter = make_adapter(uuid="dev-check", state_str="PLAYING", has_queue=True)
    dlna_state = adapter.state
    dlna_state.begin_change_session = MagicMock()
    dlna_state.end_change_session = MagicMock(return_value=None)
    dlna_state.dlna.get_position_info = AsyncMock(
        return_value=PositionInfo(
            track_uri="http://example.com/track.flac",
            elapsed=timedelta(seconds=5),
            track_duration=timedelta(minutes=3),
        )
    )
    dlna_state.dlna.get_transport_info = AsyncMock(return_value=TransportInfo(state=None))
    dlna_state.dlna.get_volume = AsyncMock(return_value=50)
    dlna_state.dlna.get_mute = AsyncMock(return_value=False)

    async with aiohttp.ClientSession() as client:
        await dlna_state.check(client, check_count=0)

    assert dlna_state.state == "PLAYING"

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

    changed = StateChange(
        current_uri=FieldChange(None, "http://example.com/track.flac"), state=FieldChange(None, "PLAYING")
    )
    polled = ("http://example.com/track.flac", "PLAYING")
    adapter.state_changed_callback(changed, polled_transport=polled)

    mock_loop.call_soon_threadsafe.assert_called_once_with(adapter._on_state_change, changed, polled)
    assert not event.is_set()


@pytest.mark.asyncio
async def test_wait_for_event_returns_on_change_and_cleans_up_on_timeout(make_adapter: AdapterFactory) -> None:
    adapter = make_adapter(uuid="dev-wait", state_str="PLAYING", has_queue=True)

    waiter = asyncio.create_task(adapter.wait_for_event(fields=frozenset({StateField.VOLUME})))
    await asyncio.sleep(0)
    assert len(adapter.wait_state_change_events) == 1
    adapter.wait_state_change_events[0].event.set()
    await asyncio.wait_for(waiter, 1)
    assert adapter.wait_state_change_events == []

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await adapter.wait_for_event()
    assert adapter.wait_state_change_events == []
