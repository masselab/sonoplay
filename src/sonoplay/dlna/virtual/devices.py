import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
import logging
from typing import NotRequired, TypedDict

import aiohttp
from dotmap import DotMap

from sonoplay.dlna.dlna_device import ActionFieldValue, DlnaDevice
from sonoplay.dlna.dlna_device import devices as physical_devices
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
from sonoplay.dlna.xml import extract_value
from sonoplay.plex import pin_login
from sonoplay.plex.adapters import PlexDlnaAdapter, adapter_by_device
from sonoplay.settings import settings

logger = logging.getLogger(__name__)

SOLO_STOP_SETTLE_SECONDS = 0.3


class MemberDetailDict(TypedDict):
    uuid: str
    name: str
    ip: str | None
    status: str
    available: bool
    play_count: int
    play_duration_ms: int
    current_session_ms: int
    capabilities_hash: str | None


class CurrentTrackSummaryDict(TypedDict):
    title: str | None
    artist: str | None
    album: str | None
    duration: int | None
    key: str | None
    ratingKey: str | None
    grandparentKey: str | None
    parentKey: str | None
    grandparentRatingKey: str | None
    parentRatingKey: str | None
    plex_web_url: NotRequired[str]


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
    current_track: CurrentTrackSummaryDict | None
    artwork_urls: list[str]
    plex_client: PlexClientInfoDict | None
    capabilities: CapabilitySnapshotDict


class SetAVTransportURIPayload(TypedDict):
    CurrentURI: str
    CurrentURIMetaData: NotRequired[str]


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
        self.model = metadata.get("model", f"{self.name} (Virtual Group)")
        self.ip = metadata.get("ip", "virtual")
        self.services = metadata.get("services", [])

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

    async def _primary_device(self) -> "DlnaDevice | None":
        resolved, _ = await self._resolve_members()
        if not resolved:
            return None
        for device in resolved:
            adapter = await adapter_by_device(device)
            stats = adapter.stats_snapshot()
            if stats.get("status") in {"playing", "online"}:
                return device
        return resolved[0]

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

    def _summarize_result(self, result: DotMap | str | int | float | bool | None) -> str:
        if isinstance(result, DotMap):
            keys = list(result.keys())[:5]
            return f"DotMap keys={keys}"
        if isinstance(result, (str, int, float, bool)):
            return f"{type(result).__name__} value={result!r}"
        if result is None:
            return "None"
        return f"{type(result).__name__}"

    async def _fan_out[T: DotMap | str | int | float | bool | None](
        self,
        method_name: str,
        call: Callable[["DlnaDevice"], Awaitable[T]],
    ) -> T | None:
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
                return None

        member_adapters = []
        for device in active_devices:
            member_adapters.append(await adapter_by_device(device))
        self._ensure_control(member_adapters)

        async def call_member_with_logging(device: "DlnaDevice") -> T:
            logger.debug("virtual group %s: %s start for member %s", self.name, method_name, device.name)
            try:
                result = await call(device)
                summary = self._summarize_result(result)
                logger.debug(
                    "virtual group %s: %s success for member %s -> %s", self.name, method_name, device.name, summary
                )
                return result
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
        return _first_success_or_raise_last_exception(results)

    async def _aggregate_first(
        self,
        call: Callable[["DlnaDevice"], Awaitable[DotMap | None]],
    ) -> DotMap | None:
        resolved, _ = await self._resolve_members()
        for device in resolved:
            try:
                result = await call(device)
                if isinstance(result, DotMap):
                    return result
            except Exception:
                continue
        return None

    async def handle_member_stop_request(self, adapter: "PlexDlnaAdapter") -> None:
        logger.debug("virtual group %s: ignoring stop request routed from member %s", self.name, adapter.dlna.name)

    async def SetAVTransportURI(
        self,
        data: SetAVTransportURIPayload | Mapping[str, ActionFieldValue] | str,
        client: aiohttp.ClientSession | None = None,
    ) -> DotMap | None:
        uri, metadata = self._uri_and_metadata_from_dict_or_legacy_bare_uri(data)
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
            return await self._fan_out(
                "SetAVTransportURI",
                lambda device: device.SetAVTransportURI(
                    {"CurrentURI": uri, "CurrentURIMetaData": metadata},
                    client=client,
                ),
            )
        except Exception:
            self._group_session_active = False
            self._active_target_uri = None
            self._release_all_control()
            raise

    @staticmethod
    def _uri_and_metadata_from_dict_or_legacy_bare_uri(
        data: SetAVTransportURIPayload | Mapping[str, ActionFieldValue] | str,
    ) -> tuple[str | None, str]:
        if isinstance(data, Mapping):
            raw_uri = data.get("CurrentURI")
            uri = str(raw_uri) if raw_uri is not None else None
            raw_meta = data.get("CurrentURIMetaData", "")
            metadata = str(raw_meta) if raw_meta is not None else ""
            return uri, metadata
        return data, ""

    @staticmethod
    def _is_playing_solo(adapter: "PlexDlnaAdapter") -> bool:
        state_value = getattr(adapter.state, "state", None)
        stats = adapter.stats_snapshot()
        return (state_value == "PLAYING") or (stats.get("status") == "playing")

    async def _stop_solo_playback_so_group_start_owns_transport_state(
        self, resolved: list["DlnaDevice"], member_adapters: list["PlexDlnaAdapter"]
    ) -> None:
        handoff_adapters = []
        for device, adapter in zip(resolved, member_adapters, strict=True):
            if self._is_playing_solo(adapter):
                handoff_adapters.append((device, adapter))

        for device, adapter in handoff_adapters:
            elapsed_ms = getattr(adapter.state, "elapsed", 0) or 0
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

    async def Play(self, client: aiohttp.ClientSession | None = None) -> DotMap | None:
        self._group_session_active = True
        return await self._fan_out("Play", lambda device: device.Play(client=client))

    async def Stop(self, client: aiohttp.ClientSession | None = None) -> DotMap | None:
        self._group_session_active = False
        self._active_target_uri = None
        try:
            return await self._fan_out("Stop", lambda device: device.Stop(client=client))
        finally:
            self._release_all_control()

    async def Pause(self, client: aiohttp.ClientSession | None = None) -> DotMap | None:
        return await self._fan_out("Pause", lambda device: device.Pause(client=client))

    async def Seek(self, position: str, client: aiohttp.ClientSession | None = None) -> DotMap | None:
        return await self._fan_out("Seek", lambda device: device.Seek(position, client=client))

    async def SetVolume(self, volume_value: int, client: aiohttp.ClientSession | None = None) -> bool:
        resolved, _ = await self._resolve_members()
        active_devices = self._filter_active_devices(resolved)
        if not active_devices:
            logger.info("virtual group %s: no active members available for SetVolume; skipping command", self.name)
            return True

        member_adapters = []
        for device in active_devices:
            member_adapters.append(await adapter_by_device(device))
        self._ensure_control(member_adapters)

        coros = []
        for device in active_devices:
            device_volume = self._device_volume_for_group_volume(device, volume_value)
            coros.append(device.SetVolume(device_volume, client=client))
        results = await asyncio.gather(*coros, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                raise result
        return True

    def _device_volume_for_group_volume(self, device: "DlnaDevice", volume_value: int) -> int:
        heterogeneous_member_has_stored_capabilities = self.is_heterogeneous and device.uuid in self.member_capabilities
        if heterogeneous_member_has_stored_capabilities:
            caps = self.member_capabilities[device.uuid]
            return map_volume_to_device(
                volume_value,
                caps.get("volume_min", 0),
                caps.get("volume_max", 100),
            )
        return convert_volume(
            volume_value,
            100,
            0,
            getattr(device, "volume_max", 100),
            getattr(device, "volume_min", 0),
            getattr(device, "volume_step", 1),
        )

    def _group_volume_for_device_volume(self, device: "DlnaDevice", device_volume: int) -> int:
        caps = self.member_capabilities.get(device.uuid) if self.is_heterogeneous else None
        if caps is not None:
            return map_device_to_group_volume(device_volume, caps["volume_min"], caps["volume_max"])
        return map_device_to_group_volume(device_volume, device.volume_min, device.volume_max)

    async def GetVolume(self, client: aiohttp.ClientSession | None = None) -> DotMap:
        resolved, _ = await self._resolve_members()
        active_devices = self._filter_active_devices(resolved)
        if not active_devices:
            return DotMap(CurrentVolume=0)
        volumes = []
        for device in active_devices:
            try:
                info = await device.GetVolume(client=client)
                if info is not None:
                    raw_vol = extract_value(getattr(info, "CurrentVolume", 0), 0)
                    if isinstance(raw_vol, (int, float, str)):
                        volumes.append(self._group_volume_for_device_volume(device, int(raw_vol)))
            except Exception:
                continue
        if not volumes:
            return DotMap(CurrentVolume=0)
        avg = sum(volumes) // len(volumes)
        return DotMap(CurrentVolume=avg)

    async def GetMute(self, client: aiohttp.ClientSession | None = None) -> DotMap:
        resolved, _ = await self._resolve_members()
        active_devices = self._filter_active_devices(resolved)
        if not active_devices:
            return DotMap(CurrentMute=False)
        any_muted = False
        for device in active_devices:
            try:
                info = await device.GetMute(client=client)
                muted_val = extract_value(getattr(info, "CurrentMute", False), False)
                if isinstance(muted_val, str):
                    muted_val = muted_val.lower() in {"1", "true", "yes"}
                any_muted = any_muted or bool(muted_val)
            except Exception:
                continue
        return DotMap(CurrentMute=any_muted)

    @property
    def _must_hide_members_solo_playback_from_group_stats(self) -> bool:
        return not self._group_session_active

    async def GetTransportInfo(self, client: aiohttp.ClientSession | None = None) -> DotMap:
        if self._must_hide_members_solo_playback_from_group_stats:
            return DotMap(CurrentTransportState="STOPPED")

        adapter = await adapter_by_device(self)
        override_state = getattr(adapter, "_transport_state_override", None)
        expected_uri = self._active_target_uri
        info = await self._aggregate_first(lambda device: device.GetTransportInfo(client=client))

        state_val: str | None = None
        if info is not None:
            raw_state = extract_value(getattr(info, "CurrentTransportState", None), None)
            if raw_state is not None:
                state_val = str(raw_state).upper()

        member_state = await self._summarize_member_state(expected_uri)
        state_val = self._prioritize_state(state_val, member_state)

        if override_state:
            override_val = override_state.get("state", "TRANSITIONING").upper()
            state_val = self._prioritize_state(state_val, override_val)

        if not state_val:
            if expected_uri:
                state_val = (
                    "PLAYING" if getattr(adapter, "_active_operation_state_confirmed", False) else "TRANSITIONING"
                )
            else:
                state_val = "STOPPED"

        if (
            state_val == "STOPPED"
            and expected_uri
            and (
                getattr(adapter, "_active_operation_id", 0) or getattr(adapter, "_active_operation_state_ready", False)
            )
        ):
            state_val = "PLAYING" if getattr(adapter, "_active_operation_state_confirmed", False) else "TRANSITIONING"

        if getattr(adapter, "_active_operation_target_paused", False):
            state_val = (
                "PAUSED_PLAYBACK" if getattr(adapter, "_active_operation_state_confirmed", False) else "TRANSITIONING"
            )

        if info is None:
            info = DotMap()

        info.CurrentTransportState = state_val
        return info

    async def GetPositionInfo(self, client: aiohttp.ClientSession | None = None) -> DotMap:
        if self._must_hide_members_solo_playback_from_group_stats:
            return DotMap(RelTime="00:00:00", TrackDuration="00:00:00", TrackURI="")

        adapter = await adapter_by_device(self)
        override_state = getattr(adapter, "_transport_state_override", None)
        current_uri = None
        if override_state:
            current_uri = override_state.get("current_uri") or self._active_target_uri
        else:
            current_uri = self._active_target_uri

        def _duration_from_track() -> str:
            duration_ms = getattr(getattr(adapter, "current_track_info", None), "duration", None)
            return self._format_ms(duration_ms)

        if override_state:
            track_duration = _duration_from_track()
            return DotMap(
                RelTime="00:00:00",
                TrackDuration=track_duration,
                TrackURI=current_uri or "",
            )

        info = await self._aggregate_first(lambda device: device.GetPositionInfo(client=client))
        if info is None:
            return DotMap(
                RelTime="00:00:00",
                TrackDuration=_duration_from_track(),
                TrackURI=current_uri or "",
            )

        if current_uri:
            reported_uri = extract_value(getattr(info, "TrackURI", None), "")
            if reported_uri != current_uri:
                info.TrackURI = current_uri

        if not getattr(info, "TrackDuration", None):
            info.TrackDuration = _duration_from_track()

        return info

    @staticmethod
    def _state_priority(state: str | None) -> int:
        priority_map = {
            "PLAYING": 500,
            "PAUSED_PLAYBACK": 400,
            "TRANSITIONING": 300,
            "STOPPED": 150,
            "NO_MEDIA_PRESENT": 100,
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
            raw_state = getattr(adapter.state, "state", None)
            if raw_state is None:
                continue
            normalized = raw_state.upper()
            if not normalized:
                continue
            score = self._state_priority(normalized)
            current_uri = getattr(adapter.state, "current_uri", None)
            if expected_uri:
                if current_uri == expected_uri:
                    score += 1000
                elif current_uri:
                    score -= 50
            if score > best_score:
                best_state = normalized
                best_score = score
        return best_state

    @staticmethod
    def _format_ms(duration_ms: int | None) -> str:
        if not duration_ms or duration_ms <= 0:
            return "00:00:00"
        total_seconds = max(0, duration_ms // 1000)
        hours, remainder = divmod(total_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"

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
                state_value = getattr(adapter.state, "state", None)
                normalized_state = state_value.upper() if state_value else None
                current_uri = getattr(adapter.state, "current_uri", None)
                elapsed_ms = getattr(adapter.state, "elapsed", 0) or 0
                status = stats.get("status", "offline")

                if normalized_state == "PLAYING":
                    status = "playing"
                elif normalized_state == "PAUSED_PLAYBACK":
                    status = "paused"
                elif normalized_state == "TRANSITIONING":
                    if self._group_session_active or (expected_uri and current_uri == expected_uri):
                        status = "playing"
                    elif status == "offline":
                        status = "online"
                elif normalized_state == "STOPPED" and self._group_session_active:
                    if expected_uri and current_uri == expected_uri and elapsed_ms > 0:
                        status = "playing"

                if status in {"online", "offline"} and self._group_session_active:
                    if expected_uri and current_uri == expected_uri:
                        status = "playing"
                    elif getattr(adapter, "_controlled_by_virtual_device", False) and elapsed_ms > 0:
                        status = "playing"

                available = status in {"online", "playing", "paused"}
                details.append(
                    {
                        "uuid": member_uuid,
                        "name": device.name,
                        "ip": device.ip,
                        "status": status,
                        "available": available,
                        "play_count": stats.get("play_count", 0),
                        "play_duration_ms": stats.get("play_duration_ms", 0),
                        "current_session_ms": stats.get("current_session_ms", 0),
                        "capabilities_hash": capability_signature(device),
                    }
                )
            else:
                details.append(self._unresolved_member_detail_always_offline(member_uuid))
        return details

    def _unresolved_member_detail_always_offline(self, member_uuid: str) -> MemberDetailDict:
        snapshot = self._metadata.get("members_snapshot", {}).get(member_uuid, {})
        stored_stats_may_still_say_playing = settings.get_device_stats(member_uuid)
        return {
            "uuid": member_uuid,
            "name": snapshot.get("name", member_uuid),
            "ip": snapshot.get("ip"),
            "status": "offline",
            "available": False,
            "play_count": stored_stats_may_still_say_playing.get("play_count", 0),
            "play_duration_ms": stored_stats_may_still_say_playing.get("play_duration_ms", 0),
            "current_session_ms": stored_stats_may_still_say_playing.get("current_session_ms", 0),
            "capabilities_hash": snapshot.get("capabilities_hash"),
        }

    async def summary(self) -> VirtualDeviceSummaryDict:
        resolved, missing = await self._resolve_members()
        details = await self.member_details()

        overall_status: list[str] = []
        current_track: CurrentTrackSummaryDict | None = None
        artwork_urls: list[str] = []
        plex_client: PlexClientInfoDict | None = None

        for detail in details:
            status = detail.get("status", "offline")
            overall_status.append(status)

        virtual_adapter = await adapter_by_device(self)
        virtual_stats_excluding_members_solo_play = virtual_adapter.stats_snapshot()
        aggregated_play_count = virtual_stats_excluding_members_solo_play.get("play_count", 0)
        aggregated_play_duration = virtual_stats_excluding_members_solo_play.get("play_duration_ms", 0)
        aggregated_session = virtual_stats_excluding_members_solo_play.get("current_session_ms", 0)

        if virtual_adapter.current_track_info and current_track is None:
            track = virtual_adapter.current_track_info
            current_track = {
                "title": getattr(track, "title", None),
                "artist": getattr(track, "grandparentTitle", None),
                "album": getattr(track, "parentTitle", None),
                "duration": getattr(track, "duration", None),
                "key": getattr(track, "key", None),
                "ratingKey": getattr(track, "ratingKey", None),
                "grandparentKey": getattr(track, "grandparentKey", None),
                "parentKey": getattr(track, "parentKey", None),
                "grandparentRatingKey": getattr(track, "grandparentRatingKey", None),
                "parentRatingKey": getattr(track, "parentRatingKey", None),
            }
            plex_lib = virtual_adapter.plex_lib
            if plex_lib and plex_lib.protocol and plex_lib.address:
                track_key = getattr(track, "key", None)
                if track_key and plex_lib.machine_id:
                    current_track["plex_web_url"] = (
                        f"{plex_lib.protocol}://{plex_lib.address}:{plex_lib.port}/web/index.html#!/server/"
                        f"{plex_lib.machine_id}/details?key={track_key}"
                    )
                for attr in ["thumb", "art", "grandparentThumb", "parentThumb"]:
                    url = getattr(track, attr, None)
                    if url:
                        artwork_urls.append(plex_lib.build_url(url, token=True))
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
            "elapsed_ms": getattr(virtual_adapter.state, "elapsed", 0) or 0,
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
        available_count = sum(1 for status in member_statuses if status in {"playing", "online"})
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
