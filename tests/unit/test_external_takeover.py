import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sonoplay.plex.adapters import PlexDlnaAdapter, adapters
from sonoplay.plex.dlna_state import DlnaState
from sonoplay.plex.state_change import FieldChange, StateChange, StateChangeWaiter
from sonoplay.plex.subscribe import SubscribeManager, sub_man

type AdapterFactory = Callable[..., PlexDlnaAdapter]


async def _run_threadsafe_scheduled_callbacks() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.fixture
def make_adapter(make_fake_dlna: Callable[[str], MagicMock]) -> AdapterFactory:
    def build(
        *,
        uuid: str = "dev-1",
        state_str: str | None = "STOPPED",
        has_queue: bool = True,
    ) -> PlexDlnaAdapter:
        adapter = PlexDlnaAdapter.__new__(PlexDlnaAdapter)
        adapter.dlna = make_fake_dlna(uuid)
        adapter.dlna.stop = AsyncMock()
        adapter.loop = asyncio.get_running_loop()
        adapter._active_operation_id = 0
        adapter._active_target_uri = None
        adapter._active_operation_event = None
        adapter._active_operation_uri_confirmed = False
        adapter._active_operation_state_ready = False
        adapter._active_operation_state_confirmed = False
        adapter._active_operation_target_paused = False
        adapter._transport_state_override = None
        adapter._transport_cancel_requested = False
        adapter._last_operation_finish_time = None
        adapter._last_finished_target_uri = None
        adapter._in_false_stop_recovery = False
        adapter._auto_next_in_flight = False
        adapter._seen_playing_since_operation = False
        adapter._controlled_by_virtual_device = False
        adapter._suppress_auto_next = False
        adapter._transport_lock = asyncio.Lock()
        adapter.wait_state_change_events = []
        adapter.plex_lib = None
        adapter.current_track_info = MagicMock() if has_queue else None
        adapter.queue = MagicMock() if has_queue else None

        with patch.object(DlnaState, "start_looping"):
            state = DlnaState(adapter, adapter.state_changed_callback)
        state._state = state_str
        state._elapsed = 12000
        state._current_uri = None
        adapter.state = state
        return adapter

    return build


@pytest.mark.asyncio
async def test_remove_subscriber_stops_subscribe_when_stopped_even_with_queue(make_adapter: AdapterFactory) -> None:
    mgr = SubscribeManager()
    mgr.subscribers = {}
    adapter = make_adapter(uuid="dev-stopped", state_str="STOPPED", has_queue=True)
    await mgr.add_subscriber("dev-stopped", "client-1", "10.0.0.5", 32400)

    with (
        patch("sonoplay.plex.subscribe.get_device_by_uuid", AsyncMock(return_value=adapter.dlna)),
        patch.dict(adapters, {"dev-stopped": adapter}, clear=False),
    ):
        await mgr.remove_subscriber("client-1", target_uuid="dev-stopped")

    adapter.dlna.stop_subscribe.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state_str", "auto_next", "op_id"),
    [
        ("PLAYING", False, 0),
        ("TRANSITIONING", False, 0),
        ("STOPPED", True, 0),
        ("STOPPED", False, 7),
    ],
)
async def test_remove_subscriber_skips_stop_subscribe_when_actively_playing(
    state_str: str,
    auto_next: bool,
    op_id: int,
    make_adapter: AdapterFactory,
) -> None:
    mgr = SubscribeManager()
    mgr.subscribers = {}
    adapter = make_adapter(uuid="dev-active", state_str=state_str, has_queue=True)
    adapter._auto_next_in_flight = auto_next
    adapter._active_operation_id = op_id
    await mgr.add_subscriber("dev-active", "client-1", "10.0.0.5", 32400)

    with (
        patch("sonoplay.plex.subscribe.get_device_by_uuid", AsyncMock(return_value=adapter.dlna)),
        patch.dict(adapters, {"dev-active": adapter}, clear=False),
    ):
        await mgr.remove_subscriber("client-1", target_uuid="dev-active")

    adapter.dlna.stop_subscribe.assert_not_called()


@pytest.mark.asyncio
async def test_remove_subscriber_stops_subscribe_when_detached_even_if_external_playing(
    make_adapter: AdapterFactory,
) -> None:
    mgr = SubscribeManager()
    mgr.subscribers = {}
    adapter = make_adapter(uuid="dev-detached", state_str="PLAYING", has_queue=False)
    await mgr.add_subscriber("dev-detached", "client-1", "10.0.0.5", 32400)

    with (
        patch("sonoplay.plex.subscribe.get_device_by_uuid", AsyncMock(return_value=adapter.dlna)),
        patch.dict(adapters, {"dev-detached": adapter}, clear=False),
    ):
        await mgr.remove_subscriber("client-1", target_uuid="dev-detached")

    adapter.dlna.stop_subscribe.assert_called_once()


@pytest.mark.asyncio
async def test_cleanup_stale_subscribers_stops_idle_dlna_and_keeps_playing_alive(make_adapter: AdapterFactory) -> None:
    mgr = SubscribeManager()
    mgr.subscribers = {}

    idle_adapter = make_adapter(uuid="dev-idle", state_str="STOPPED", has_queue=True)
    playing_adapter = make_adapter(uuid="dev-play", state_str="PLAYING", has_queue=True)

    await mgr.add_subscriber("dev-idle", "c1", "10.0.0.5", 32400)
    await mgr.add_subscriber("dev-play", "c2", "10.0.0.6", 32400)
    stale_time = datetime.now(UTC) - timedelta(seconds=90)
    mgr.subscribers["dev-idle"][0].last_seen = stale_time
    mgr.subscribers["dev-play"][0].last_seen = stale_time

    with (
        patch("sonoplay.plex.subscribe.settings", SimpleNamespace(subscriber_ttl_seconds=60)),
        patch("sonoplay.plex.subscribe.devices", [idle_adapter.dlna, playing_adapter.dlna]),
        patch.dict(
            adapters,
            {"dev-idle": idle_adapter, "dev-play": playing_adapter},
            clear=False,
        ),
    ):
        removed = mgr.cleanup_stale_subscribers()

    assert removed == 2
    idle_adapter.dlna.stop_subscribe.assert_called_once()
    playing_adapter.dlna.stop_subscribe.assert_not_called()


@pytest.mark.asyncio
async def test_external_playback_takeover_detaches_without_calling_stop(make_adapter: AdapterFactory) -> None:
    adapter = make_adapter(uuid="dev-takeover", state_str="PLAYING", has_queue=True)
    adapter._last_finished_target_uri = "http://192.168.1.10:32400/library/parts/1/file.flac?X-Plex-Token=abc"
    wait_event = asyncio.Event()
    adapter.wait_state_change_events.append(StateChangeWaiter(event=wait_event))

    notify_disc = AsyncMock()
    check_auto_next_mock = MagicMock(return_value=False)

    with (
        patch.object(sub_man, "notify_device_disconnected", notify_disc),
        patch.object(adapter, "check_auto_next", check_auto_next_mock),
    ):
        changed = StateChange(current_uri=FieldChange(None, "spotify:track:xyz"), state=FieldChange(None, "PLAYING"))
        adapter.state_changed_callback(changed)
        await _run_threadsafe_scheduled_callbacks()

    assert adapter.queue is None
    assert adapter.current_track_info is None
    assert adapter._last_finished_target_uri is None
    assert adapter._suppress_auto_next is True
    adapter.dlna.stop.assert_not_called()
    notify_disc.assert_awaited_once_with(adapter.dlna)
    assert wait_event.is_set()

    adapter.state.state = "STOPPED"
    stopped_after_takeover = StateChange(state=FieldChange("PLAYING", "STOPPED"))
    adapter.state_changed_callback(stopped_after_takeover)
    await _run_threadsafe_scheduled_callbacks()
    assert adapter.queue is None
    assert adapter._suppress_auto_next is True


@pytest.mark.asyncio
async def test_no_false_takeover_on_empty_html_escaped_or_active_op(make_adapter: AdapterFactory) -> None:
    adapter = make_adapter(uuid="dev-no-takeover", state_str="PLAYING", has_queue=True)
    plex_uri = "http://192.168.1.10:32400/library/parts/1/file.flac?a=1&b=2"
    html_escaped_plex_uri = plex_uri.replace("&", "&amp;")
    adapter._last_finished_target_uri = plex_uri
    notify_disc = AsyncMock()

    with (
        patch.object(sub_man, "notify_device_disconnected", notify_disc),
        patch.object(adapter, "check_auto_next", MagicMock(return_value=False)),
    ):
        adapter.state_changed_callback(
            StateChange(current_uri=FieldChange("previous", None), state=FieldChange(None, "PLAYING"))
        )
        adapter.state_changed_callback(
            StateChange(current_uri=FieldChange(None, ""), state=FieldChange(None, "PLAYING"))
        )
        adapter.state_changed_callback(
            StateChange(current_uri=FieldChange(None, html_escaped_plex_uri), state=FieldChange(None, "PLAYING"))
        )
        adapter._active_operation_id = 42
        adapter._active_target_uri = plex_uri
        adapter.state_changed_callback(
            StateChange(current_uri=FieldChange(None, "spotify:track:xyz"), state=FieldChange(None, "PLAYING"))
        )
        adapter._active_operation_id = 0
        await _run_threadsafe_scheduled_callbacks()

    assert adapter.queue is not None
    assert adapter._last_finished_target_uri == plex_uri
    notify_disc.assert_not_called()


@pytest.mark.asyncio
async def test_notify_device_disconnected_drops_clients_and_stops_idle_subscription(
    make_adapter: AdapterFactory,
) -> None:
    mgr = SubscribeManager()
    mgr.subscribers = {}
    mgr.last_server_notify_state = {"dev-gone": "playing"}
    adapter = make_adapter(uuid="dev-gone", state_str="STOPPED", has_queue=False)
    await mgr.add_subscriber("dev-gone", "client-1", "10.0.0.5", 32400)
    send = AsyncMock()

    with (
        patch.object(mgr.subscribers["dev-gone"][0], "send", send),
        patch.dict(adapters, {"dev-gone": adapter}, clear=False),
    ):
        await mgr.notify_device_disconnected(adapter.dlna)

    send.assert_awaited_once()
    assert "dev-gone" not in mgr.subscribers
    assert "dev-gone" not in mgr.last_server_notify_state
    adapter.dlna.stop_subscribe.assert_called_once()
