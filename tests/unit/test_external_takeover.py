"""Unit tests for idle DLNA subscription cleanup and external playback takeover."""

import asyncio
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, NamedTuple
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

if TYPE_CHECKING:
    from dotmap import DotMap

    from dlna.dlna_device import DlnaDevice
    from plex.adapters import DlnaState, PlexDlnaAdapter
    from plex.subscribe import SubscribeManager


class _Modules(NamedTuple):
    DlnaDevice: type["DlnaDevice"]
    DlnaState: type["DlnaState"]
    PlexDlnaAdapter: type["PlexDlnaAdapter"]
    adapters: dict[str, "PlexDlnaAdapter"]
    SubscribeManager: type["SubscribeManager"]
    sub_man: "SubscribeManager"
    DotMap: type["DotMap"]


@lru_cache(maxsize=1)
def _load_real_modules() -> _Modules:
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

    from dotmap import DotMap

    from dlna.dlna_device import DlnaDevice
    import dlna.quirks  # noqa: F401
    from plex.adapters import DlnaState, PlexDlnaAdapter, adapters
    from plex.subscribe import SubscribeManager, sub_man

    return _Modules(DlnaDevice, DlnaState, PlexDlnaAdapter, adapters, SubscribeManager, sub_man, DotMap)


async def _drain_loop() -> None:
    """Let callbacks scheduled with run_coroutine_threadsafe run to completion."""
    for _ in range(5):
        await asyncio.sleep(0)


def _make_fake_dlna(dlna_cls: type["DlnaDevice"], uuid: str = "dev-1", name: str = "Denon HEOS") -> MagicMock:
    dlna = MagicMock(spec=dlna_cls)
    dlna.uuid = uuid
    dlna.name = name
    dlna.volume_min = 0
    dlna.volume_max = 100
    dlna.volume_step = 1
    dlna.get_subscribe_timeout = MagicMock(return_value=300)
    dlna.stop_subscribe = MagicMock()
    dlna.Stop = AsyncMock()
    return dlna


def _make_adapter(
    *,
    uuid: str = "dev-1",
    state_str: str | None = "STOPPED",
    has_queue: bool = True,
) -> "PlexDlnaAdapter":
    mods = _load_real_modules()
    adapter = mods.PlexDlnaAdapter.__new__(mods.PlexDlnaAdapter)
    adapter.dlna = _make_fake_dlna(mods.DlnaDevice, uuid=uuid)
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

    with patch.object(mods.DlnaState, "start_looping"):
        state = mods.DlnaState(adapter, adapter.state_changed_callback)
    state._state = state_str
    state._elapsed = 12000
    state._current_uri = None
    adapter.state = state
    return adapter


@pytest.mark.asyncio
async def test_remove_subscriber_stops_subscribe_when_stopped_even_with_queue() -> None:
    mods = _load_real_modules()
    mgr = mods.SubscribeManager()
    mgr.subscribers = {}
    adapter = _make_adapter(uuid="dev-stopped", state_str="STOPPED", has_queue=True)
    await mgr.add_subscriber("dev-stopped", "client-1", "10.0.0.5", 32400)

    with (
        patch("plex.subscribe.get_device_by_uuid", AsyncMock(return_value=adapter.dlna)),
        patch.dict(mods.adapters, {"dev-stopped": adapter}, clear=False),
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
) -> None:
    mods = _load_real_modules()
    mgr = mods.SubscribeManager()
    mgr.subscribers = {}
    adapter = _make_adapter(uuid="dev-active", state_str=state_str, has_queue=True)
    adapter._auto_next_in_flight = auto_next
    adapter._active_operation_id = op_id
    await mgr.add_subscriber("dev-active", "client-1", "10.0.0.5", 32400)

    with (
        patch("plex.subscribe.get_device_by_uuid", AsyncMock(return_value=adapter.dlna)),
        patch.dict(mods.adapters, {"dev-active": adapter}, clear=False),
    ):
        await mgr.remove_subscriber("client-1", target_uuid="dev-active")

    adapter.dlna.stop_subscribe.assert_not_called()


@pytest.mark.asyncio
async def test_remove_subscriber_stops_subscribe_when_detached_even_if_external_playing() -> None:
    mods = _load_real_modules()
    mgr = mods.SubscribeManager()
    mgr.subscribers = {}
    adapter = _make_adapter(uuid="dev-detached", state_str="PLAYING", has_queue=False)
    await mgr.add_subscriber("dev-detached", "client-1", "10.0.0.5", 32400)

    with (
        patch("plex.subscribe.get_device_by_uuid", AsyncMock(return_value=adapter.dlna)),
        patch.dict(mods.adapters, {"dev-detached": adapter}, clear=False),
    ):
        await mgr.remove_subscriber("client-1", target_uuid="dev-detached")

    adapter.dlna.stop_subscribe.assert_called_once()


@pytest.mark.asyncio
async def test_cleanup_stale_subscribers_stops_idle_dlna_and_keeps_playing_alive() -> None:
    mods = _load_real_modules()
    mgr = mods.SubscribeManager()
    mgr.subscribers = {}

    idle_adapter = _make_adapter(uuid="dev-idle", state_str="STOPPED", has_queue=True)
    playing_adapter = _make_adapter(uuid="dev-play", state_str="PLAYING", has_queue=True)

    await mgr.add_subscriber("dev-idle", "c1", "10.0.0.5", 32400)
    await mgr.add_subscriber("dev-play", "c2", "10.0.0.6", 32400)
    stale_time = datetime.now(timezone.utc) - timedelta(seconds=90)
    mgr.subscribers["dev-idle"][0].last_seen = stale_time
    mgr.subscribers["dev-play"][0].last_seen = stale_time

    with (
        patch("plex.subscribe.settings", SimpleNamespace(subscriber_ttl_seconds=60)),
        patch("plex.subscribe.devices", [idle_adapter.dlna, playing_adapter.dlna]),
        patch.dict(
            mods.adapters,
            {"dev-idle": idle_adapter, "dev-play": playing_adapter},
            clear=False,
        ),
    ):
        removed = mgr.cleanup_stale_subscribers()

    assert removed == 2
    idle_adapter.dlna.stop_subscribe.assert_called_once()
    playing_adapter.dlna.stop_subscribe.assert_not_called()


@pytest.mark.asyncio
async def test_external_playback_takeover_detaches_without_calling_stop() -> None:
    mods = _load_real_modules()
    sub_man, dotmap_cls = mods.sub_man, mods.DotMap
    adapter = _make_adapter(uuid="dev-takeover", state_str="PLAYING", has_queue=True)
    adapter._last_finished_target_uri = "http://192.168.1.10:32400/library/parts/1/file.flac?X-Plex-Token=abc"
    wait_event = asyncio.Event()
    adapter.wait_state_change_events.append({"event": wait_event, "interesting_fields": None})

    notify_disc = AsyncMock()
    check_auto_next_mock = MagicMock(return_value=False)

    with (
        patch.object(sub_man, "notify_device_disconnected", notify_disc),
        patch.object(adapter, "check_auto_next", check_auto_next_mock),
    ):
        changed = dotmap_cls({"current_uri": "spotify:track:xyz", "state": "PLAYING"})
        adapter.state_changed_callback(changed)
        await _drain_loop()

    assert adapter.queue is None
    assert adapter.current_track_info is None
    assert adapter._last_finished_target_uri is None
    assert adapter._suppress_auto_next is True
    adapter.dlna.Stop.assert_not_called()
    notify_disc.assert_awaited_once_with(adapter.dlna)
    assert wait_event.is_set()

    # Subsequent PLAYING -> STOPPED must not trigger check_auto_next
    adapter.state.state = "STOPPED"
    stopped_change = dotmap_cls({"state": "STOPPED", "old": {"state": "PLAYING"}})
    adapter.state_changed_callback(stopped_change)
    await _drain_loop()
    assert adapter.queue is None
    assert adapter._suppress_auto_next is True


@pytest.mark.asyncio
async def test_no_false_takeover_on_empty_html_escaped_or_active_op() -> None:
    mods = _load_real_modules()
    sub_man, dotmap_cls = mods.sub_man, mods.DotMap
    adapter = _make_adapter(uuid="dev-no-takeover", state_str="PLAYING", has_queue=True)
    plex_uri = "http://192.168.1.10:32400/library/parts/1/file.flac?a=1&b=2"
    adapter._last_finished_target_uri = plex_uri
    notify_disc = AsyncMock()

    with (
        patch.object(sub_man, "notify_device_disconnected", notify_disc),
        patch.object(adapter, "check_auto_next", MagicMock(return_value=False)),
    ):
        # 1. Empty / None current_uri
        adapter.state_changed_callback(dotmap_cls({"current_uri": None, "state": "PLAYING"}))
        adapter.state_changed_callback(dotmap_cls({"current_uri": "", "state": "PLAYING"}))
        # 2. HTML-entity-escaped equivalent URI (&amp; vs &)
        adapter.state_changed_callback(
            dotmap_cls(
                {
                    "current_uri": "http://192.168.1.10:32400/library/parts/1/file.flac?a=1&amp;b=2",
                    "state": "PLAYING",
                }
            )
        )
        # 3. Different URI during an active transport operation
        adapter._active_operation_id = 42
        adapter._active_target_uri = plex_uri
        adapter.state_changed_callback(dotmap_cls({"current_uri": "spotify:track:xyz", "state": "PLAYING"}))
        adapter._active_operation_id = 0
        await _drain_loop()

    assert adapter.queue is not None
    assert adapter._last_finished_target_uri == plex_uri
    notify_disc.assert_not_called()


@pytest.mark.asyncio
async def test_notify_device_disconnected_drops_clients_and_stops_idle_subscription() -> None:
    mods = _load_real_modules()
    mgr = mods.SubscribeManager()
    mgr.subscribers = {}
    mgr.last_server_notify_state = {"dev-gone": "playing"}
    adapter = _make_adapter(uuid="dev-gone", state_str="STOPPED", has_queue=False)
    await mgr.add_subscriber("dev-gone", "client-1", "10.0.0.5", 32400)
    send = AsyncMock()

    with (
        patch.object(mgr.subscribers["dev-gone"][0], "send", send),
        patch.dict(mods.adapters, {"dev-gone": adapter}, clear=False),
    ):
        await mgr.notify_device_disconnected(adapter.dlna)

    send.assert_awaited_once()
    assert "dev-gone" not in mgr.subscribers
    assert "dev-gone" not in mgr.last_server_notify_state
    adapter.dlna.stop_subscribe.assert_called_once()
