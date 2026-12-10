import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from enum import StrEnum
import logging
from typing import Annotated

import aiohttp
from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, computed_field

from sonoplay.core.ids import DeviceId, HostIp, PinId, TrackUri
from sonoplay.dlna.dlna_device import DlnaDevice
from sonoplay.dlna.dlna_device import devices as physical_devices
from sonoplay.dlna.renderer_replies import PositionInfo, TransportInfo
from sonoplay.dlna.transport_state import TransportState
from sonoplay.dlna.virtual.store import (
    CapabilitySnapshot,
    VirtualDeviceDefinition,
    VolumeMeta,
    capability_signature,
    member_snapshot,
)
from sonoplay.dlna.volume import (
    GROUP_VOLUME_MAX,
    GROUP_VOLUME_MIN,
    convert_volume,
    map_device_to_group_volume,
    map_volume_to_device,
)
from sonoplay.plex import pin_login
from sonoplay.plex.adapters import PlexDlnaAdapter, adapter_by_device
from sonoplay.plex.now_playing import NowPlayingTrack, now_playing_track
from sonoplay.plex.now_playing import artwork_urls as track_artwork_urls
from sonoplay.plex.pin_login import PlexTvPin
from sonoplay.plex.server import PlexClientInfo
from sonoplay.settings import settings
from sonoplay.settings.datastore import DeviceStatus

logger = logging.getLogger(__name__)

SOLO_STOP_SETTLE_SECONDS = 0.3
PLAY_DELAY_WITHOUT_CAN_PLAY_POLLING_SECONDS = 0.1
_LEAST_SETTLED_FIRST = (TransportState.PLAYING, TransportState.TRANSITIONING, TransportState.PAUSED_PLAYBACK)
_STATE_PRIORITY: dict[TransportState, int] = {
    TransportState.PLAYING: 500,
    TransportState.PAUSED_PLAYBACK: 400,
    TransportState.TRANSITIONING: 300,
    TransportState.STOPPED: 150,
    TransportState.NO_MEDIA_PRESENT: 100,
    TransportState.RECORDING: 0,
    TransportState.PAUSED_RECORDING: 0,
}


VIRTUAL_IP_LABEL = "virtual"


def _ip_or_virtual_label(ip: HostIp | None) -> str:
    return VIRTUAL_IP_LABEL if ip is None else ip


class GroupLampStatus(StrEnum):
    ALL_AVAILABLE = "all_available"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"


GROUP_LAMP_CLASS_AND_LABEL: dict[GroupLampStatus, tuple[str, str]] = {
    GroupLampStatus.ALL_AVAILABLE: ("lamp-online", "Available"),
    GroupLampStatus.DEGRADED: ("lamp-playing", "Degraded"),
    GroupLampStatus.UNAVAILABLE: ("lamp-offline", "Unavailable"),
}
AVAILABLE_MEMBER_STATUSES = frozenset({DeviceStatus.ONLINE, DeviceStatus.PLAYING, DeviceStatus.PAUSED})


class MemberDetail(BaseModel):
    model_config = ConfigDict(frozen=True)

    uuid: DeviceId
    name: str
    ip: str | None
    status: DeviceStatus
    available: bool
    play_count: int
    play_duration_ms: int
    current_session_ms: int
    capabilities_hash: str | None


class VirtualDeviceSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    uuid: DeviceId
    name: str
    model: str
    ip: Annotated[HostIp | None, PlainSerializer(_ip_or_virtual_label)]
    status: GroupLampStatus
    status_label: str
    status_class: str
    members: tuple[MemberDetail, ...]
    member_count: int
    missing_members: tuple[DeviceId, ...]
    binded: bool
    link_pin: PlexTvPin | None = Field(exclude=True)
    play_count: int
    play_duration_ms: int
    current_session_ms: int
    elapsed_ms: int
    current_track: NowPlayingTrack | None
    artwork_urls: tuple[str, ...]
    plex_client: PlexClientInfo | None
    capabilities: CapabilitySnapshot

    @computed_field
    @property
    def pin(self) -> str | None:
        return None if self.link_pin is None else self.link_pin.code

    @computed_field
    @property
    def pin_id(self) -> PinId | None:
        return None if self.link_pin is None else self.link_pin.id


class VirtualDlnaDevice:
    def __init__(self, definition: VirtualDeviceDefinition):
        self.update_definition(definition)
        self.volume_min = GROUP_VOLUME_MIN
        self.volume_max = GROUP_VOLUME_MAX
        self.volume_step = 1
        self._group_session_active = False
        self._attached_adapters: dict[DeviceId, PlexDlnaAdapter] = {}
        self._suspended_member_uuids: set[DeviceId] = set()
        self._active_target_uri: TrackUri | None = None

    def __repr__(self) -> str:
        return f"VirtualDlnaDevice(name={self.name!r}, members={len(self.member_uuids)})"

    def __str__(self) -> str:
        return self.name

    async def get_data(self):
        return self

    def update_definition(self, definition: VirtualDeviceDefinition) -> None:
        self.definition = definition
        self.uuid = definition.uuid
        self.name = definition.name
        self.member_uuids = definition.member_uuids
        self.capabilities_hash = definition.capabilities_hash
        self.manufacturer = ""
        self.model = definition.model
        self.ip = definition.metadata.ip
        self.services = definition.metadata.services

    async def wait_for_can_play(self, max_wait: float = 5.0) -> bool:
        await asyncio.sleep(PLAY_DELAY_WITHOUT_CAN_PLAY_POLLING_SECONDS)
        return True

    def _resolve_members(self) -> tuple[list["DlnaDevice"], tuple[DeviceId, ...]]:
        resolved: list[DlnaDevice] = []
        member_order = {uuid: idx for idx, uuid in enumerate(self.member_uuids)}

        for device in physical_devices:
            if device.uuid in member_order:
                resolved.append(device)
        resolved.sort(key=lambda d: member_order.get(d.uuid, 0))
        resolved_uuids = {d.uuid for d in resolved}
        return resolved, tuple(uuid for uuid in self.member_uuids if uuid not in resolved_uuids)

    async def _active_members(self) -> list["DlnaDevice"]:
        resolved, _ = self._resolve_members()
        return self._filter_active_devices(resolved)

    async def _take_control_of(self, devices: Iterable["DlnaDevice"]) -> list["PlexDlnaAdapter"]:
        member_adapters = [await adapter_by_device(device) for device in devices]
        self._ensure_control(member_adapters)
        return member_adapters

    def _ensure_control(self, member_adapters: Iterable["PlexDlnaAdapter"]):
        active_ids: set[DeviceId] = set()
        for adapter in member_adapters:
            if self._is_member_suspended(adapter.dlna.uuid):
                continue
            active_ids.add(adapter.dlna.uuid)
            current = self._attached_adapters.get(adapter.dlna.uuid)
            if current is not adapter or adapter.virtual_controller() is not self:
                adapter.attach_virtual_controller(self)
                self._attached_adapters[adapter.dlna.uuid] = adapter
        self._detach_adapters_no_longer_active(active_ids)

    def _detach_adapters_no_longer_active(self, active_ids: set[DeviceId]) -> None:
        for member_uuid, adapter in list(self._attached_adapters.items()):
            if member_uuid not in active_ids:
                adapter.detach_virtual_controller(self)
                self._attached_adapters.pop(member_uuid, None)

    def _release_all_control(self):
        for adapter in list(self._attached_adapters.values()):
            adapter.detach_virtual_controller(self)
        self._attached_adapters.clear()

    def _is_member_suspended(self, member_uuid: DeviceId) -> bool:
        return member_uuid in self._suspended_member_uuids

    def suspend_member(self, adapter: "PlexDlnaAdapter", *, reason: str = "") -> None:
        member_uuid = adapter.dlna.uuid
        if member_uuid in self._suspended_member_uuids:
            return
        self._suspended_member_uuids.add(member_uuid)
        note = f" ({reason})" if reason else ""
        logger.info("virtual group %s: suspending member %s%s", self.name, adapter.dlna.name, note)
        if adapter.virtual_controller() is self:
            adapter.detach_virtual_controller(self)
        self._attached_adapters.pop(member_uuid, None)

    def _filter_active_devices(self, devices: Iterable["DlnaDevice"]) -> list["DlnaDevice"]:
        return [device for device in devices if not self._is_member_suspended(device.uuid)]

    async def _fan_out(
        self,
        method_name: str,
        call: Callable[["DlnaDevice"], Awaitable[None]],
    ) -> None:
        resolved, _ = self._resolve_members()
        if not resolved:
            raise RuntimeError("Virtual device has no available members online")
        active_devices = self._members_for(method_name, resolved)
        if not active_devices:
            logger.info(
                "virtual group %s: no active members available for %s; skipping command", self.name, method_name
            )
            return
        await self._take_control_of(active_devices)
        results = await asyncio.gather(
            *(self._call_member_with_logging(method_name, call, device) for device in active_devices),
            return_exceptions=True,
        )
        _raise_last_member_failure(results)

    def _members_for(self, method_name: str, resolved: list["DlnaDevice"]) -> list["DlnaDevice"]:
        if method_name not in ("SetAVTransportURI", "Play"):
            return self._filter_active_devices(resolved)
        if self._suspended_member_uuids:
            logger.info(
                "virtual group %s: resuming %d suspended member(s) for %s",
                self.name,
                len(self._suspended_member_uuids),
                method_name,
            )
        self._suspended_member_uuids.clear()
        return resolved

    async def _call_member_with_logging(
        self, method_name: str, call: Callable[["DlnaDevice"], Awaitable[None]], device: "DlnaDevice"
    ) -> None:
        logger.debug("virtual group %s: %s start for member %s", self.name, method_name, device.name)
        try:
            await call(device)
            logger.debug("virtual group %s: %s success for member %s", self.name, method_name, device.name)
        except Exception as exc:
            logger.warning(
                "virtual group %s: %s error for member %s: %s %s",
                self.name,
                method_name,
                device.name,
                exc.__class__.__name__,
                exc,
            )
            raise

    async def _aggregate_first[T](
        self,
        call: Callable[["DlnaDevice"], Awaitable[T | None]],
    ) -> T | None:
        resolved, _ = self._resolve_members()
        async for _, reply in _member_replies(resolved, call):
            return reply
        return None

    async def handle_member_stop_request(self, adapter: "PlexDlnaAdapter") -> None:
        logger.debug("virtual group %s: ignoring stop request routed from member %s", self.name, adapter.dlna.name)

    async def set_av_transport_uri(self, uri: TrackUri, metadata: str) -> None:
        resolved, _ = self._resolve_members()
        member_adapters = await self._take_control_of(resolved)
        await self._stop_solo_playback_so_group_start_owns_transport_state(resolved, member_adapters)

        try:
            self._group_session_active = True
            self._active_target_uri = uri
            await self._fan_out(
                "SetAVTransportURI",
                lambda device: device.set_av_transport_uri(uri, metadata),
            )
        except Exception:
            self._group_session_active = False
            self._active_target_uri = None
            self._release_all_control()
            raise

    @staticmethod
    def _is_playing_solo(adapter: "PlexDlnaAdapter") -> bool:
        return adapter.state.state == TransportState.PLAYING or adapter.stats_snapshot().status == DeviceStatus.PLAYING

    async def _stop_solo_playback_so_group_start_owns_transport_state(
        self, resolved: list["DlnaDevice"], member_adapters: list["PlexDlnaAdapter"]
    ) -> None:
        handoff_adapters = [
            (device, adapter)
            for device, adapter in zip(resolved, member_adapters, strict=True)
            if self._is_playing_solo(adapter)
        ]
        for device, adapter in handoff_adapters:
            logger.info(
                "virtual group %s: stopping solo playback on %s before group start (elapsed=%dms)",
                self.name,
                device.name,
                adapter.state.elapsed,
            )
            try:
                await adapter.stop(force=True)
            except Exception as exc:
                logger.warning(
                    "virtual group %s: failed to stop %s prior to group hand-off: %s", self.name, device.name, exc
                )
            await asyncio.sleep(SOLO_STOP_SETTLE_SECONDS)

    async def play(self) -> None:
        self._group_session_active = True
        await self._fan_out("Play", lambda device: device.play())

    async def stop(self) -> None:
        self._group_session_active = False
        self._active_target_uri = None
        try:
            await self._fan_out("Stop", lambda device: device.stop())
        finally:
            self._release_all_control()

    async def pause(self) -> None:
        await self._fan_out("Pause", lambda device: device.pause())

    async def seek(self, target: str) -> None:
        await self._fan_out("Seek", lambda device: device.seek(target))

    async def set_volume(self, volume: int) -> None:
        active_devices = await self._active_members()
        if not active_devices:
            logger.info("virtual group %s: no active members available for SetVolume; skipping command", self.name)
            return
        await self._take_control_of(active_devices)
        results = await asyncio.gather(
            *(device.set_volume(self._device_volume_for_group_volume(device, volume)) for device in active_devices),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                raise result

    def _device_volume_for_group_volume(self, device: "DlnaDevice", volume_value: int) -> int:
        caps = self.definition.stored_volume_ranges.get(device.uuid)
        if caps is not None:
            return map_volume_to_device(volume_value, caps.volume_min, caps.volume_max)
        return convert_volume(volume_value, 100, 0, device.volume_max, device.volume_min, device.volume_step)

    def _group_volume_for_device_volume(self, device: "DlnaDevice", device_volume: int) -> int:
        caps = self.definition.stored_volume_ranges.get(device.uuid)
        if caps is not None:
            return map_device_to_group_volume(device_volume, caps.volume_min, caps.volume_max)
        return map_device_to_group_volume(device_volume, device.volume_min, device.volume_max)

    async def get_volume(self, client: aiohttp.ClientSession | None = None) -> int | None:
        volumes = [
            self._group_volume_for_device_volume(device, device_volume)
            async for device, device_volume in _member_replies(
                await self._active_members(), lambda device: device.get_volume(client=client)
            )
        ]
        return sum(volumes) // len(volumes) if volumes else 0

    async def get_mute(self, client: aiohttp.ClientSession | None = None) -> bool | None:
        async for _, muted in _member_replies(
            await self._active_members(), lambda device: device.get_mute(client=client)
        ):
            if muted:
                return True
        return False

    @property
    def _must_hide_members_solo_playback_from_group_stats(self) -> bool:
        return not self._group_session_active

    async def get_transport_info(self, client: aiohttp.ClientSession | None = None) -> TransportInfo | None:
        if self._must_hide_members_solo_playback_from_group_stats:
            return TransportInfo(state=TransportState.STOPPED)

        adapter = await adapter_by_device(self)
        override_before_polling_members = adapter.transport_operation().override
        expected_uri = self._active_target_uri
        info = await self._aggregate_first(lambda device: device.get_transport_info(client=client))
        state_val = info.state if info is not None else None

        member_state = await self._summarize_member_state(expected_uri)
        state_val = self._prioritize_state(state_val, member_state)

        operation = adapter.transport_operation()
        playing_once_confirmed = TransportState.PLAYING if operation.state_confirmed else TransportState.TRANSITIONING

        if override_before_polling_members:
            state_val = self._prioritize_state(state_val, override_before_polling_members.state)

        if state_val is None:
            state_val = playing_once_confirmed if expected_uri is not None else TransportState.STOPPED

        if state_val == TransportState.STOPPED and expected_uri is not None and operation.in_progress:
            state_val = playing_once_confirmed

        if operation.target_paused:
            state_val = TransportState.PAUSED_PLAYBACK if operation.state_confirmed else TransportState.TRANSITIONING

        return TransportInfo(state=state_val)

    async def get_renderer_transport_info(self) -> TransportInfo | None:
        states = [
            info.state
            async for _, info in _member_replies(
                await self._active_members(), lambda device: device.get_transport_info()
            )
        ]
        return TransportInfo(state=self._least_settled_member_state(states)) if states else None

    @staticmethod
    def _least_settled_member_state(states: list[TransportState]) -> TransportState:
        return next((state for state in _LEAST_SETTLED_FIRST if state in states), states[0])

    async def get_position_info(self, client: aiohttp.ClientSession | None = None) -> PositionInfo | None:
        if self._must_hide_members_solo_playback_from_group_stats:
            return PositionInfo(track_uri=None, elapsed_ms=0, track_duration_ms=0)

        adapter = await adapter_by_device(self)
        override_state = adapter.transport_operation().override
        current_uri = override_state.current_uri if override_state else self._active_target_uri
        track = adapter.current_track_info
        track_duration_ms = track.duration if track and track.duration else 0

        info = None
        if not override_state:
            info = await self._aggregate_first(lambda device: device.get_position_info(client=client))
        if info is None:
            return PositionInfo(track_uri=current_uri, elapsed_ms=0, track_duration_ms=track_duration_ms)

        return PositionInfo(
            track_uri=current_uri or info.track_uri,
            elapsed_ms=info.elapsed_ms,
            track_duration_ms=info.track_duration_ms or track_duration_ms,
        )

    @staticmethod
    def _prioritize_state(current: TransportState | None, candidate: TransportState | None) -> TransportState | None:
        reported = [state for state in (current, candidate) if state is not None]
        return max(reported, key=_STATE_PRIORITY.__getitem__, default=None)

    async def _summarize_member_state(self, expected_uri: TrackUri | None) -> TransportState | None:
        best_state: TransportState | None = None
        best_score = -1
        for device in await self._active_members():
            adapter = await adapter_by_device(device)
            member_state = adapter.state.state
            if member_state is None:
                continue
            score = _STATE_PRIORITY[member_state]
            current_uri = adapter.state.current_uri
            if expected_uri is not None:
                if current_uri == expected_uri:
                    score += 1000
                elif current_uri is not None:
                    score -= 50
            if score > best_score:
                best_state = member_state
                best_score = score
        return best_state

    def _capability_snapshot(self) -> CapabilitySnapshot:
        return CapabilitySnapshot(
            services=tuple(self.services),
            volume=VolumeMeta(min=self.volume_min, max=self.volume_max, step=self.volume_step),
            model=self.model,
            capabilities_hash=self.capabilities_hash,
            members=self.member_uuids,
        )

    async def member_details(self) -> list[MemberDetail]:
        resolved, _ = self._resolve_members()
        resolved_map: dict[DeviceId, DlnaDevice] = {d.uuid: d for d in resolved}
        expected_uri = self._active_target_uri if self._group_session_active else None
        return [
            await self._resolved_member_detail(device, expected_uri)
            if (device := resolved_map.get(member_uuid)) is not None
            else self._unresolved_member_detail_always_offline(member_uuid)
            for member_uuid in self.member_uuids
        ]

    async def _resolved_member_detail(self, device: "DlnaDevice", expected_uri: TrackUri | None) -> MemberDetail:
        adapter = await adapter_by_device(device)
        stats = adapter.stats_snapshot()
        status = self._member_status(adapter, stats.status, expected_uri)
        return MemberDetail(
            uuid=device.uuid,
            name=device.name,
            ip=device.ip,
            status=status,
            available=status in AVAILABLE_MEMBER_STATUSES,
            play_count=stats.play_count,
            play_duration_ms=stats.play_duration_ms,
            current_session_ms=stats.current_session_ms,
            capabilities_hash=capability_signature(device),
        )

    def _member_status(
        self, adapter: PlexDlnaAdapter, reported_status: DeviceStatus, expected_uri: TrackUri | None
    ) -> DeviceStatus:
        on_group_uri = expected_uri is not None and adapter.state.current_uri == expected_uri
        has_elapsed = adapter.state.elapsed > 0
        match adapter.state.state:
            case TransportState.PLAYING:
                return DeviceStatus.PLAYING
            case TransportState.PAUSED_PLAYBACK:
                return DeviceStatus.PAUSED
            case TransportState.TRANSITIONING if self._group_session_active or on_group_uri:
                return DeviceStatus.PLAYING
            case TransportState.STOPPED if on_group_uri and has_elapsed:
                return DeviceStatus.PLAYING
            case TransportState.TRANSITIONING if reported_status == DeviceStatus.OFFLINE:
                status = DeviceStatus.ONLINE
            case _:
                status = reported_status
        idle_member_of_active_group = (
            status in {DeviceStatus.ONLINE, DeviceStatus.OFFLINE} and self._group_session_active
        )
        if idle_member_of_active_group and (on_group_uri or (adapter.is_controlled_by_virtual_device and has_elapsed)):
            return DeviceStatus.PLAYING
        return status

    def _unresolved_member_detail_always_offline(self, member_uuid: DeviceId) -> MemberDetail:
        snapshot = self.definition.metadata.members_snapshot.get(member_uuid)
        name, ip, capabilities_hash = (
            (member_uuid, None, None) if snapshot is None else (snapshot.name, snapshot.ip, snapshot.capabilities_hash)
        )
        stored_stats_may_still_say_playing = settings.get_device_stats(member_uuid)
        return MemberDetail(
            uuid=member_uuid,
            name=name,
            ip=ip,
            status=DeviceStatus.OFFLINE,
            available=False,
            play_count=stored_stats_may_still_say_playing.play_count,
            play_duration_ms=stored_stats_may_still_say_playing.play_duration_ms,
            current_session_ms=0,
            capabilities_hash=capabilities_hash,
        )

    async def summary(self) -> VirtualDeviceSummary:
        resolved, missing = self._resolve_members()
        details = await self.member_details()

        virtual_adapter = await adapter_by_device(self)
        virtual_stats_excluding_members_solo_play = virtual_adapter.stats_snapshot()
        track = virtual_adapter.current_track_info
        plex_lib = virtual_adapter.plex_lib
        plex_client = _plex_client_info(virtual_adapter) or await self._plex_client_fallback_from_members(resolved)
        lamp = self._aggregate_status_lamp([detail.status for detail in details])
        lamp_class, lamp_label = GROUP_LAMP_CLASS_AND_LABEL[lamp]

        binded = settings.get_token_for_uuid(self.uuid) is not None
        pin = None if binded else await pin_login.get_pin(self)

        return VirtualDeviceSummary(
            uuid=self.uuid,
            name=self.name,
            model=self.model,
            ip=self.ip,
            status=lamp,
            status_label=lamp_label,
            status_class=lamp_class,
            members=tuple(details),
            member_count=len(self.member_uuids),
            missing_members=missing,
            binded=binded,
            link_pin=pin,
            play_count=virtual_stats_excluding_members_solo_play.play_count,
            play_duration_ms=virtual_stats_excluding_members_solo_play.play_duration_ms,
            current_session_ms=virtual_stats_excluding_members_solo_play.current_session_ms,
            elapsed_ms=virtual_adapter.state.elapsed,
            current_track=now_playing_track(track, plex_lib) if track else None,
            artwork_urls=tuple(track_artwork_urls(track, plex_lib)) if track else (),
            plex_client=plex_client,
            capabilities=self._capability_snapshot(),
        )

    @staticmethod
    async def _plex_client_fallback_from_members(resolved: list["DlnaDevice"]) -> PlexClientInfo | None:
        for device in resolved:
            plex_client = _plex_client_info(await adapter_by_device(device))
            if plex_client is not None:
                return plex_client
        return None

    def _aggregate_status_lamp(self, member_statuses: list[DeviceStatus]) -> GroupLampStatus:
        available_count = sum(1 for status in member_statuses if status in {DeviceStatus.PLAYING, DeviceStatus.ONLINE})
        if available_count == len(self.member_uuids) and available_count > 0:
            return GroupLampStatus.ALL_AVAILABLE
        if available_count == 0:
            return GroupLampStatus.UNAVAILABLE
        return GroupLampStatus.DEGRADED

    async def refresh_member_snapshot(self) -> None:
        resolved, _ = self._resolve_members()
        metadata = self.definition.metadata
        members_snapshot = {
            **metadata.members_snapshot,
            **{device.uuid: member_snapshot(device) for device in resolved},
        }
        self.definition = self.definition.model_copy(
            update={"metadata": metadata.model_copy(update={"members_snapshot": members_snapshot})}
        )


async def _member_replies[T](
    devices: Iterable["DlnaDevice"], call: Callable[["DlnaDevice"], Awaitable[T | None]]
) -> AsyncIterator[tuple["DlnaDevice", T]]:
    for device in devices:
        try:
            reply = await call(device)
        except Exception:
            continue
        if reply is not None:
            yield device, reply


def _raise_last_member_failure(results: list[None | BaseException]) -> None:
    failures = [result for result in results if isinstance(result, BaseException)]
    if failures:
        raise failures[-1]


def _plex_client_info(adapter: PlexDlnaAdapter) -> PlexClientInfo | None:
    server = adapter.plex_lib.server
    return None if server is None else server.client_info()
