import asyncio
from collections.abc import Iterator
import logging
from unittest.mock import AsyncMock, MagicMock, patch

from dlna_factories import make_dlna_device
import pytest

from sonoplay.core.ids import TrackUri
from sonoplay.core.tasks import cancel_background_tasks, spawn
from sonoplay.dlna.dlna_device import DlnaDevice, devices
from sonoplay.dlna.virtual.devices import VirtualDlnaDevice
from sonoplay.dlna.virtual.store import MemberCapability, VirtualDeviceDefinition, VirtualDeviceMetadata, VolumeMeta
from sonoplay.plex.adapters import ActiveOperation, PlexDlnaAdapter
from sonoplay.plex.dlna_state import DlnaState
from sonoplay.plex.subscribe import SubscribeManager
from sonoplay.settings.datastore import DeviceStats
from sonoplay.web import lifecycle


async def _fail() -> None:
    raise RuntimeError("boom")


async def _wait_forever() -> None:
    await asyncio.Event().wait()


async def test_background_task_failure_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    task = spawn(_fail(), name="failing job")
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)

    assert any("failing job" in record.getMessage() for record in caplog.records if record.levelno == logging.ERROR)


async def test_cancel_background_tasks_stops_pending_tasks() -> None:
    task = spawn(_wait_forever(), name="long job")

    await cancel_background_tasks()

    assert task.cancelled()


def _group(*, heterogeneous: bool) -> VirtualDlnaDevice:
    return VirtualDlnaDevice(
        VirtualDeviceDefinition(
            uuid="virtual-1",
            name="Group",
            member_uuids=("uuid:a", "uuid:b"),
            capabilities_hash="hash",
            metadata=VirtualDeviceMetadata(volume=VolumeMeta(min=0, max=60, step=1)),
            is_heterogeneous=heterogeneous,
            member_capabilities={
                "uuid:a": MemberCapability(volume_min=0, volume_max=60, volume_step=1, capability_hash="a"),
                "uuid:b": MemberCapability(volume_min=0, volume_max=100, volume_step=1, capability_hash="b"),
            },
        )
    )


def _member(uuid: str, volume_max: int, current_volume: int) -> MagicMock:
    member = MagicMock(spec=DlnaDevice)
    member.uuid = uuid
    member.volume_min = 0
    member.volume_max = volume_max
    member.get_volume = AsyncMock(return_value=current_volume)
    return member


async def test_group_exposes_a_plain_percentage_volume_range() -> None:
    group = _group(heterogeneous=True)

    assert (group.volume_min, group.volume_max, group.volume_step) == (0, 100, 1)


async def test_group_volume_reads_back_what_was_set_on_mixed_range_members() -> None:
    group = _group(heterogeneous=True)
    members = [_member("uuid:a", 60, 30), _member("uuid:b", 100, 50)]
    group._resolve_members = MagicMock(return_value=(members, []))

    volume = await group.get_volume()

    assert volume == 50


async def test_paused_group_keeps_reporting_member_state() -> None:
    group = _group(heterogeneous=False)
    group._fan_out = AsyncMock(return_value=None)

    await group.play()
    await group.pause()

    assert group._session is not None


GROUP_TARGET = TrackUri("http://pms/library/parts/7/file.flac")


def _group_without_members() -> VirtualDlnaDevice:
    group = _group(heterogeneous=False)
    group._resolve_members = MagicMock(return_value=([], []))
    group._take_control_of = AsyncMock(return_value=[])
    group._release_all_control = MagicMock()
    group._fan_out = AsyncMock(return_value=None)
    return group


async def test_play_after_set_uri_keeps_the_group_target() -> None:
    group = _group_without_members()

    await group.set_av_transport_uri(GROUP_TARGET, "")
    await group.play()

    assert group._session is not None
    assert group._session.target_uri == GROUP_TARGET


async def test_stop_ends_the_group_session() -> None:
    group = _group_without_members()
    await group.set_av_transport_uri(GROUP_TARGET, "")

    await group.stop()

    assert group._session is None
    group._release_all_control.assert_called_once()


async def test_a_rejected_set_uri_leaves_no_group_session() -> None:
    group = _group_without_members()
    group._fan_out = AsyncMock(side_effect=RuntimeError("rejected"))

    with pytest.raises(RuntimeError):
        await group.set_av_transport_uri(GROUP_TARGET, "")

    assert group._session is None
    group._release_all_control.assert_called_once()


async def test_subscriber_added_during_device_lookup_does_not_kill_notify_loop() -> None:
    manager = SubscribeManager()
    manager.subscribers = {"uuid:a": [MagicMock()]}
    manager.running = True
    lookups = 0

    async def lookup_that_adds_a_subscriber(uuid: str) -> None:
        nonlocal lookups
        lookups += 1
        manager.subscribers.setdefault(f"uuid:new-{lookups}", [MagicMock()])
        if lookups >= 3:
            manager.running = False

    with (
        patch("sonoplay.plex.subscribe.get_device_by_uuid", lookup_that_adds_a_subscriber),
        patch("sonoplay.plex.subscribe.settings", MagicMock(plex_notify_interval=0)),
        patch.object(manager, "notify", AsyncMock()),
    ):
        await asyncio.wait_for(manager.start(), timeout=2)

    assert lookups >= 3


@pytest.fixture
def restored_device_registry() -> Iterator[None]:
    devices_before = list(devices)
    gdm_before = dict(lifecycle._gdm_by_uuid)
    yield
    devices[:] = devices_before
    lifecycle._gdm_by_uuid.clear()
    lifecycle._gdm_by_uuid.update(gdm_before)


def _discovered_kitchen(location: str) -> DlnaDevice:
    return make_dlna_device(location, udn="uuid:moved", name="Kitchen")


async def _discover_kitchen_at(location: str, *, old_location_answers: bool) -> None:
    with (
        patch.object(DlnaDevice, "load", AsyncMock(side_effect=_discovered_kitchen)),
        patch.object(DlnaDevice, "loop_subscribe", AsyncMock()),
        patch("sonoplay.web.lifecycle._answers_at_its_location", AsyncMock(return_value=old_location_answers)),
        patch("sonoplay.web.lifecycle.adapter_by_device", AsyncMock(return_value=MagicMock())),
        patch("sonoplay.web.lifecycle.settings", MagicMock()),
        patch("sonoplay.web.lifecycle.PlexGDM", MagicMock()),
    ):
        await lifecycle.on_new_dlna_device(location)


def _registered_kitchen(location: str) -> DlnaDevice:
    old = make_dlna_device(location, udn="uuid:moved")
    old.remove_self = AsyncMock(side_effect=lambda: devices.remove(old))
    devices.append(old)
    return old


@pytest.mark.usefixtures("restored_device_registry")
async def test_renderer_that_moved_replaces_its_stale_entry() -> None:
    old = _registered_kitchen("http://10.0.0.5:1400/description.xml")
    moved_location = "http://10.0.0.9:1400/description.xml"

    await _discover_kitchen_at(moved_location, old_location_answers=False)

    old.remove_self.assert_awaited_once()
    assert [device.location_url for device in devices if device.uuid == "uuid:moved"] == [moved_location]


@pytest.mark.usefixtures("restored_device_registry")
async def test_renderer_announcing_a_second_live_location_keeps_its_session() -> None:
    old = _registered_kitchen("http://10.0.0.5:1400/description.xml")

    await _discover_kitchen_at("http://172.17.0.1:1400/description.xml", old_location_answers=True)

    old.remove_self.assert_not_awaited()
    assert [device for device in devices if device.uuid == "uuid:moved"] == [old]


async def test_group_reclaims_a_member_another_group_released() -> None:
    first = _group(heterogeneous=False)
    second = _group(heterogeneous=False)
    member = PlexDlnaAdapter.__new__(PlexDlnaAdapter)
    member.dlna = MagicMock(uuid="uuid:a")
    member._virtual_controller = None

    first._ensure_control([member])
    second._ensure_control([member])
    second._release_all_control()
    first._ensure_control([member])

    assert member.virtual_controller() is first
    assert member.is_controlled_by_virtual_device


def test_closed_dlna_state_never_restarts_its_polling_thread() -> None:
    state = object.__new__(DlnaState)
    state._closed = True
    state._runtime = None

    state.start_looping()

    assert state._runtime is None


async def test_skipping_a_rejected_track_releases_the_pending_transport_operation(
    uninitialized_adapter: PlexDlnaAdapter,
) -> None:
    adapter = uninitialized_adapter
    adapter.dlna = MagicMock()
    operation = ActiveOperation(1, TrackUri("http://pms/a.flac"), target_paused=False, track_was_transcoded=True)
    adapter._operation = operation
    adapter._transport_cancel_requested = False
    adapter.next = AsyncMock()

    adapter._skip_track_rejected_after_transcode()
    await asyncio.sleep(0)

    assert operation.settled.is_set()
    assert adapter._transport_cancel_requested
    adapter.next.assert_awaited_once()


def test_offline_member_never_snapshotted_still_has_a_detail_row(monkeypatch: pytest.MonkeyPatch) -> None:
    group = _group(heterogeneous=False)
    stats_without_a_session = DeviceStats(play_count=3, play_duration_ms=1000)
    monkeypatch.setattr(
        "sonoplay.dlna.virtual.devices.settings", MagicMock(get_device_stats=lambda uuid: stats_without_a_session)
    )

    detail = group._unresolved_member_detail_always_offline("uuid:never-seen")

    assert (detail.name, detail.ip, detail.current_session_ms) == ("uuid:never-seen", None, 0)
