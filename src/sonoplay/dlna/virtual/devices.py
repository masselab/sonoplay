import asyncio
from collections.abc import Awaitable, Callable, Iterable
from datetime import timedelta
import logging
from typing import TypedDict

import aiohttp

from sonoplay.dlna.dlna_device import DlnaDevice
from sonoplay.dlna.dlna_device import devices as physical_devices
from sonoplay.dlna.renderer_replies import PositionInfo, TransportInfo
from sonoplay.dlna.transport_state import TransportState
from sonoplay.dlna.virtual.store import (
    CapabilitySnapshotDict,
    MemberSnapshotDict,
    VirtualDeviceDefinition,
    capability_signature,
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
from sonoplay.plex.now_playing import NowPlayingTrackDict, now_playing_track
from sonoplay.plex.now_playing import artwork_urls as track_artwork_urls
from sonoplay.settings import settings
from sonoplay.settings.datastore import DeviceStatus

logger = logging.getLogger(__name__)

SOLO_STOP_SETTLE_SECONDS = 0.3
PLAY_DELAY_WITHOUT_CAN_PLAY_POLLING_SECONDS = 0.1


class MemberDetailDict(TypedDict):
    uuid: str
    name: str
    ip: str | None
    status: DeviceStatus
    available: bool
    play_count: int
    play_duration_ms: int
    current_session_ms: int
    capabilities_hash: str | None


class PlexClientInfoDict(TypedDict):
    protocol: str | None
    address: str | None
    port: int | str | None
    machine_id: str | None


class VirtualDeviceSummaryDict(TypedDict):
    uuid: str
    name: str
    model: str
    ip: str
    status: str
    status_label: str
    status_class: str
    members: list[MemberDetailDict]
    member_count: int
    missing_members: list[str]
    binded: bool
    pin: str | None
    pin_id: int | str | None
    play_count: int
    play_duration_ms: int
    current_session_ms: int
    elapsed_ms: int
    current_track: NowPlayingTrackDict | None
    artwork_urls: list[str]
    plex_client: PlexClientInfoDict | None
    capabilities: CapabilitySnapshotDict


class VirtualDlnaDevice:
    def __init__(self, definition: VirtualDeviceDefinition):
        self.update_definition(definition)
        self.volume_min = GROUP_VOLUME_MIN
        self.volume_max = GROUP_VOLUME_MAX
        self.volume_step = 1
        self._group_session_active = False
        self._attached_adapters: dict[str, PlexDlnaAdapter] = {}
        self._suspended_member_uuids: set[str] = set()
        self._active_target_uri: str | None = None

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
        self.member_uuids = list(definition.member_uuids)
        self.capabilities_hash = definition.capabilities_hash
        self.is_heterogeneous = definition.is_heterogeneous
        self.member_capabilities = dict(definition.member_capabilities)
        metadata = definition.metadata or {}
        self._metadata = metadata
        self.manufacturer = ""
        self.model = metadata.get("model", f"{self.name} (Virtual Group)")
        self.ip = metadata.get("ip", "virtual")
        self.services = metadata.get("services", [])

    async def wait_for_can_play(self, client: aiohttp.ClientSession | None = None, max_wait: float = 5.0) -> bool:
        await asyncio.sleep(PLAY_DELAY_WITHOUT_CAN_PLAY_POLLING_SECONDS)
        return True

    async def _resolve_members(self) -> tuple[list["DlnaDevice"], list[str]]:
        resolved: list[DlnaDevice] = []
        member_order = {uuid: idx for idx, uuid in enumerate(self.member_uuids)}

        for device in physical_devices:
            if device.uuid in member_order:
                await device.get_data()
                resolved.append(device)
        resolved.sort(key=lambda d: member_order.get(d.uuid, 0))
        missing = [uuid for uuid in self.member_uuids if uuid not in {d.uuid for d in resolved}]
        return resolved, missing

    def _ensure_control(self, member_adapters: Iterable["PlexDlnaAdapter"]):
        active_ids = set()
        for adapter in member_adapters:
            if self._is_member_suspended(adapter.dlna.uuid):
                continue
            active_ids.add(adapter.dlna.uuid)
            current = self._attached_adapters.get(adapter.dlna.uuid)
            if current is not adapter or adapter.virtual_controller() is not self:
                adapter.attach_virtual_controller(self)
                self._attached_adapters[adapter.dlna.uuid] = adapter
        self._detach_adapters_no_longer_active(active_ids)

    def _detach_adapters_no_longer_active(self, active_ids: set[str]) -> None:
        for member_uuid, adapter in list(self._attached_adapters.items()):
            if member_uuid not in active_ids:
                adapter.detach_virtual_controller(self)
                self._attached_adapters.pop(member_uuid, None)

    def _release_all_control(self):
        for adapter in list(self._attached_adapters.values()):
            adapter.detach_virtual_controller(self)
        self._attached_adapters.clear()

    def _is_member_suspended(self, member_uuid: str) -> bool:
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
        resolved, _ = await self._resolve_members()
        if not resolved:
            raise RuntimeError("Virtual device has no available members online")

        if method_name in ("SetAVTransportURI", "Play"):
            if self._suspended_member_uuids:
                logger.info(
                    "virtual group %s: resuming %d suspended member(s) for %s",
                    self.name,
                    len(self._suspended_member_uuids),
                    method_name,
                )
            self._suspended_member_uuids.clear()
            active_devices = resolved
        else:
            active_devices = self._filter_active_devices(resolved)
            if not active_devices:
                logger.info(
                    "virtual group %s: no active members available for %s; skipping command", self.name, method_name
                )
                return

        member_adapters = []
        for device in active_devices:
            member_adapters.append(await adapter_by_device(device))
        self._ensure_control(member_adapters)

        async def call_member_with_logging(device: "DlnaDevice") -> None:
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

        tasks = [call_member_with_logging(device) for device in active_devices]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        _first_success_or_raise_last_exception(results)

    async def _aggregate_first[T](
        self,
        call: Callable[["DlnaDevice"], Awaitable[T | None]],
    ) -> T | None:
        resolved, _ = await self._resolve_members()
        for device in resolved:
            try:
                result = await call(device)
                if result is not None:
                    return result
            except Exception:
                continue
        return None

    async def handle_member_stop_request(self, adapter: "PlexDlnaAdapter") -> None:
        logger.debug("virtual group %s: ignoring stop request routed from member %s", self.name, adapter.dlna.name)

    async def set_av_transport_uri(self, uri: str, metadata: str, client: aiohttp.ClientSession | None = None) -> None:
        if not uri:
            raise ValueError("SetAVTransportURI requires a non-empty CurrentURI")

        resolved, _ = await self._resolve_members()
        member_adapters = []
        for device in resolved:
            member_adapters.append(await adapter_by_device(device))
        self._ensure_control(member_adapters)
        await self._stop_solo_playback_so_group_start_owns_transport_state(resolved, member_adapters)

        try:
            self._group_session_active = True
            self._active_target_uri = uri
            await self._fan_out(
                "SetAVTransportURI",
                lambda device: device.set_av_transport_uri(uri, metadata, client=client),
            )
        except Exception:
            self._group_session_active = False
            self._active_target_uri = None
            self._release_all_control()
            raise

    @staticmethod
    def _is_playing_solo(adapter: "PlexDlnaAdapter") -> bool:
        state_value = adapter.state.state
        stats = adapter.stats_snapshot()
        return (state_value == TransportState.PLAYING) or (stats["status"] == DeviceStatus.PLAYING)

    async def _stop_solo_playback_so_group_start_owns_transport_state(
        self, resolved: list["DlnaDevice"], member_adapters: list["PlexDlnaAdapter"]
    ) -> None:
        handoff_adapters = []
        for device, adapter in zip(resolved, member_adapters, strict=True):
            if self._is_playing_solo(adapter):
                handoff_adapters.append((device, adapter))

        for device, adapter in handoff_adapters:
            elapsed_ms = adapter.state.elapsed
            logger.info(
                "virtual group %s: stopping solo playback on %s before group start (elapsed=%dms)",
                self.name,
                device.name,
                elapsed_ms,
            )
            try:
                await adapter.stop(force=True)
            except Exception as exc:
                logger.warning(
                    "virtual group %s: failed to stop %s prior to group hand-off: %s", self.name, device.name, exc
                )
            await asyncio.sleep(SOLO_STOP_SETTLE_SECONDS)

    async def play(self, client: aiohttp.ClientSession | None = None) -> None:
        self._group_session_active = True
        await self._fan_out("Play", lambda device: device.play(client=client))

    async def stop(self, client: aiohttp.ClientSession | None = None) -> None:
        self._group_session_active = False
        self._active_target_uri = None
        try:
            await self._fan_out("Stop", lambda device: device.stop(client=client))
        finally:
            self._release_all_control()

    async def pause(self, client: aiohttp.ClientSession | None = None) -> None:
        await self._fan_out("Pause", lambda device: device.pause(client=client))

    async def seek(self, target: str, client: aiohttp.ClientSession | None = None) -> None:
        await self._fan_out("Seek", lambda device: device.seek(target, client=client))

    async def set_volume(self, volume: int, client: aiohttp.ClientSession | None = None) -> None:
        resolved, _ = await self._resolve_members()
        active_devices = self._filter_active_devices(resolved)
        if not active_devices:
            logger.info("virtual group %s: no active members available for SetVolume; skipping command", self.name)
            return

        member_adapters = []
        for device in active_devices:
            member_adapters.append(await adapter_by_device(device))
        self._ensure_control(member_adapters)

        coros = []
        for device in active_devices:
            device_volume = self._device_volume_for_group_volume(device, volume)
            coros.append(device.set_volume(device_volume, client=client))
        results = await asyncio.gather(*coros, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                raise result

    def _device_volume_for_group_volume(self, device: "DlnaDevice", volume_value: int) -> int:
        heterogeneous_member_has_stored_capabilities = self.is_heterogeneous and device.uuid in self.member_capabilities
        if heterogeneous_member_has_stored_capabilities:
            caps = self.member_capabilities[device.uuid]
            return map_volume_to_device(
                volume_value,
                caps["volume_min"],
                caps["volume_max"],
            )
        return convert_volume(
            volume_value,
            100,
            0,
            device.volume_max,
            device.volume_min,
            device.volume_step,
        )

    def _group_volume_for_device_volume(self, device: "DlnaDevice", device_volume: int) -> int:
        caps = self.member_capabilities.get(device.uuid) if self.is_heterogeneous else None
        if caps is not None:
            return map_device_to_group_volume(device_volume, caps["volume_min"], caps["volume_max"])
        return map_device_to_group_volume(device_volume, device.volume_min, device.volume_max)

    async def get_volume(self, client: aiohttp.ClientSession | None = None) -> int | None:
        resolved, _ = await self._resolve_members()
        active_devices = self._filter_active_devices(resolved)
        volumes = []
        for device in active_devices:
            try:
                device_volume = await device.get_volume(client=client)
            except Exception:
                continue
            if device_volume is not None:
                volumes.append(self._group_volume_for_device_volume(device, device_volume))
        if not volumes:
            return 0
        return sum(volumes) // len(volumes)

    async def get_mute(self, client: aiohttp.ClientSession | None = None) -> bool | None:
        resolved, _ = await self._resolve_members()
        any_muted = False
        for device in self._filter_active_devices(resolved):
            try:
                any_muted = any_muted or bool(await device.get_mute(client=client))
            except Exception:
                continue
        return any_muted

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
        state_val = info.state.upper() if info is not None and info.state else None

        member_state = await self._summarize_member_state(expected_uri)
        state_val = self._prioritize_state(state_val, member_state)

        operation = adapter.transport_operation()
        playing_once_confirmed = TransportState.PLAYING if operation.state_confirmed else TransportState.TRANSITIONING

        if override_before_polling_members:
            state_val = self._prioritize_state(state_val, override_before_polling_members.state)

        if not state_val:
            state_val = playing_once_confirmed if expected_uri else TransportState.STOPPED

        if state_val == TransportState.STOPPED and expected_uri and operation.in_progress:
            state_val = playing_once_confirmed

        if operation.target_paused:
            state_val = TransportState.PAUSED_PLAYBACK if operation.state_confirmed else TransportState.TRANSITIONING

        return TransportInfo(state=state_val)

    async def get_renderer_transport_info(self) -> TransportInfo | None:
        resolved, _ = await self._resolve_members()
        states: list[str] = []
        for device in self._filter_active_devices(resolved):
            try:
                info = await device.get_transport_info()
            except Exception:
                continue
            if info is not None and info.state:
                states.append(info.state.upper())
        return TransportInfo(state=self._least_settled_member_state(states)) if states else None

    @staticmethod
    def _least_settled_member_state(states: list[str]) -> str:
        for state in (TransportState.PLAYING, TransportState.TRANSITIONING, TransportState.PAUSED_PLAYBACK):
            if state in states:
                return state
        return states[0]

    async def get_position_info(self, client: aiohttp.ClientSession | None = None) -> PositionInfo | None:
        if self._must_hide_members_solo_playback_from_group_stats:
            return PositionInfo(track_uri="", elapsed=timedelta(0), track_duration=timedelta(0))

        adapter = await adapter_by_device(self)
        override_state = adapter.transport_operation().override
        current_uri = None
        if override_state:
            current_uri = override_state.current_uri or self._active_target_uri
        else:
            current_uri = self._active_target_uri

        track = adapter.current_track_info
        track_duration = timedelta(milliseconds=track.duration) if track and track.duration else timedelta(0)

        if override_state:
            return PositionInfo(track_uri=current_uri or "", elapsed=timedelta(0), track_duration=track_duration)

        info = await self._aggregate_first(lambda device: device.get_position_info(client=client))
        if info is None:
            return PositionInfo(track_uri=current_uri or "", elapsed=timedelta(0), track_duration=track_duration)

        return PositionInfo(
            track_uri=current_uri or info.track_uri,
            elapsed=info.elapsed,
            track_duration=info.track_duration or track_duration,
        )

    @staticmethod
    def _state_priority(state: str | None) -> int:
        priority_map: dict[str, int] = {
            TransportState.PLAYING: 500,
            TransportState.PAUSED_PLAYBACK: 400,
            TransportState.TRANSITIONING: 300,
            TransportState.STOPPED: 150,
            TransportState.NO_MEDIA_PRESENT: 100,
        }
        if state is None:
            return 0
        return priority_map.get(state.upper(), 0)

    @classmethod
    def _prioritize_state(cls, current: str | None, candidate: str | None) -> str | None:
        candidate_norm = candidate.upper() if candidate else None
        current_norm = current.upper() if current else None
        if candidate_norm is None:
            return current_norm
        if current_norm is None:
            return candidate_norm
        if cls._state_priority(candidate_norm) > cls._state_priority(current_norm):
            return candidate_norm
        return current_norm

    async def _summarize_member_state(self, expected_uri: str | None) -> str | None:
        resolved, _ = await self._resolve_members()
        active_devices = self._filter_active_devices(resolved)
        if not active_devices:
            return None

        best_state: str | None = None
        best_score = -1
        for device in active_devices:
            adapter = await adapter_by_device(device)
            raw_state = adapter.state.state
            if raw_state is None:
                continue
            normalized = raw_state.upper()
            if not normalized:
                continue
            score = self._state_priority(normalized)
            current_uri = adapter.state.current_uri
            if expected_uri:
                if current_uri == expected_uri:
                    score += 1000
                elif current_uri:
                    score -= 50
            if score > best_score:
                best_state = normalized
                best_score = score
        return best_state

    def _capability_snapshot(self) -> CapabilitySnapshotDict:
        return {
            "services": list(self.services),
            "volume": {
                "min": self.volume_min,
                "max": self.volume_max,
                "step": self.volume_step,
            },
            "model": self.model,
            "capabilities_hash": self.capabilities_hash,
            "members": list(self.member_uuids),
        }

    async def member_details(self) -> list[MemberDetailDict]:
        resolved, _ = await self._resolve_members()
        resolved_map = {d.uuid: d for d in resolved}
        details: list[MemberDetailDict] = []

        expected_uri = self._active_target_uri if self._group_session_active else None

        for member_uuid in self.member_uuids:
            device = resolved_map.get(member_uuid)
            if device is not None:
                adapter = await adapter_by_device(device)
                stats = adapter.stats_snapshot()
                state_value = adapter.state.state
                normalized_state = state_value.upper() if state_value else None
                current_uri = adapter.state.current_uri
                elapsed_ms = adapter.state.elapsed
                status = stats["status"]

                if normalized_state == TransportState.PLAYING:
                    status = DeviceStatus.PLAYING
                elif normalized_state == TransportState.PAUSED_PLAYBACK:
                    status = DeviceStatus.PAUSED
                elif normalized_state == TransportState.TRANSITIONING:
                    if self._group_session_active or (expected_uri and current_uri == expected_uri):
                        status = DeviceStatus.PLAYING
                    elif status == DeviceStatus.OFFLINE:
                        status = DeviceStatus.ONLINE
                elif normalized_state == TransportState.STOPPED and self._group_session_active:
                    if expected_uri and current_uri == expected_uri and elapsed_ms > 0:
                        status = DeviceStatus.PLAYING

                if status in {DeviceStatus.ONLINE, DeviceStatus.OFFLINE} and self._group_session_active:
                    if expected_uri and current_uri == expected_uri:
                        status = DeviceStatus.PLAYING
                    elif adapter.is_controlled_by_virtual_device and elapsed_ms > 0:
                        status = DeviceStatus.PLAYING

                available = status in {DeviceStatus.ONLINE, DeviceStatus.PLAYING, DeviceStatus.PAUSED}
                details.append(
                    {
                        "uuid": member_uuid,
                        "name": device.name,
                        "ip": device.ip,
                        "status": status,
                        "available": available,
                        "play_count": stats["play_count"],
                        "play_duration_ms": stats["play_duration_ms"],
                        "current_session_ms": stats["current_session_ms"],
                        "capabilities_hash": capability_signature(device),
                    }
                )
            else:
                details.append(self._unresolved_member_detail_always_offline(member_uuid))
        return details

    def _unresolved_member_detail_always_offline(self, member_uuid: str) -> MemberDetailDict:
        snapshot = self._metadata.get("members_snapshot", {}).get(member_uuid)
        stored_stats_may_still_say_playing = settings.get_device_stats(member_uuid)
        return {
            "uuid": member_uuid,
            "name": snapshot["name"] if snapshot else member_uuid,
            "ip": snapshot["ip"] if snapshot else None,
            "status": DeviceStatus.OFFLINE,
            "available": False,
            "play_count": stored_stats_may_still_say_playing["play_count"],
            "play_duration_ms": stored_stats_may_still_say_playing["play_duration_ms"],
            "current_session_ms": stored_stats_may_still_say_playing.get("current_session_ms", 0),
            "capabilities_hash": snapshot["capabilities_hash"] if snapshot else None,
        }

    async def summary(self) -> VirtualDeviceSummaryDict:
        resolved, missing = await self._resolve_members()
        details = await self.member_details()

        overall_status: list[str] = []
        current_track: NowPlayingTrackDict | None = None
        artwork_urls: list[str] = []
        plex_client: PlexClientInfoDict | None = None

        for detail in details:
            status = detail["status"]
            overall_status.append(status)

        virtual_adapter = await adapter_by_device(self)
        virtual_stats_excluding_members_solo_play = virtual_adapter.stats_snapshot()
        aggregated_play_count = virtual_stats_excluding_members_solo_play["play_count"]
        aggregated_play_duration = virtual_stats_excluding_members_solo_play["play_duration_ms"]
        aggregated_session = virtual_stats_excluding_members_solo_play["current_session_ms"]

        if virtual_adapter.current_track_info and current_track is None:
            current_track = now_playing_track(virtual_adapter.current_track_info, virtual_adapter.plex_lib)
            artwork_urls.extend(track_artwork_urls(virtual_adapter.current_track_info, virtual_adapter.plex_lib))
        if plex_client is None and virtual_adapter.plex_lib and virtual_adapter.plex_lib.address:
            plex_client = PlexClientInfoDict(
                protocol=virtual_adapter.plex_lib.protocol,
                address=virtual_adapter.plex_lib.address,
                port=virtual_adapter.plex_lib.port,
                machine_id=virtual_adapter.plex_lib.machine_id,
            )

        if plex_client is None:
            plex_client = await self._plex_client_fallback_from_members(resolved)

        status_key, status_class, status_label = self._aggregate_status_lamp(overall_status)

        token = settings.get_token_for_uuid(self.uuid)
        binded = token is not None
        pin_code = None
        pin_id = None
        if not binded:
            pin_code, pin_id = await pin_login.get_pin(self)

        return {
            "uuid": self.uuid,
            "name": self.name,
            "model": self.model,
            "ip": self.ip,
            "status": status_key,
            "status_label": status_label,
            "status_class": status_class,
            "members": details,
            "member_count": len(self.member_uuids),
            "missing_members": missing,
            "binded": binded,
            "pin": pin_code,
            "pin_id": pin_id,
            "play_count": aggregated_play_count,
            "play_duration_ms": aggregated_play_duration,
            "current_session_ms": aggregated_session,
            "elapsed_ms": virtual_adapter.state.elapsed,
            "current_track": current_track,
            "artwork_urls": artwork_urls,
            "plex_client": plex_client,
            "capabilities": self._capability_snapshot(),
        }

    @staticmethod
    async def _plex_client_fallback_from_members(resolved: list["DlnaDevice"]) -> PlexClientInfoDict | None:
        for device in resolved:
            adapter = await adapter_by_device(device)
            if adapter.plex_lib and adapter.plex_lib.address:
                return PlexClientInfoDict(
                    protocol=adapter.plex_lib.protocol,
                    address=adapter.plex_lib.address,
                    port=adapter.plex_lib.port,
                    machine_id=adapter.plex_lib.machine_id,
                )
        return None

    def _aggregate_status_lamp(self, member_statuses: list[str]) -> tuple[str, str, str]:
        available_count = sum(1 for status in member_statuses if status in {DeviceStatus.PLAYING, DeviceStatus.ONLINE})
        if available_count == len(self.member_uuids) and available_count > 0:
            return "all_available", "lamp-online", "Available"
        if available_count == 0:
            return "unavailable", "lamp-offline", "Unavailable"
        return "degraded", "lamp-playing", "Degraded"

    async def refresh_member_snapshot(self) -> None:
        resolved, _ = await self._resolve_members()
        snapshot: dict[str, MemberSnapshotDict] = {}
        for device in resolved:
            snapshot[device.uuid] = {
                "name": device.name,
                "ip": device.ip,
                "model": device.model,
                "capabilities_hash": capability_signature(device),
            }
        self._metadata.setdefault("members_snapshot", {}).update(snapshot)
        self.definition.metadata = self._metadata


def _first_success_or_raise_last_exception[T](results: list[T | BaseException]) -> T | None:
    first_success: T | None = None
    last_exception: BaseException | None = None
    for result in results:
        if isinstance(result, BaseException):
            last_exception = result
        elif first_success is None:
            first_success = result
    if first_success is None and last_exception is not None:
        raise last_exception
    return first_success
