# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025 plexdlnaplayer-enhanced contributors
#
# This file is part of plexdlnaplayer-enhanced, a fork of plexdlnaplayer.
# Original project: https://github.com/songchenwen/plexdlnaplayer
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, TypedDict
import uuid

import aiohttp
from dotmap import DotMap

from dlna.dlna_device import ActionFieldValue
from settings import settings
from settings.datastore import JsonValue
from utils import convert_volume, extract_value

logger = logging.getLogger(__name__)

if TYPE_CHECKING:  # pragma: no cover - type checking only
    from dlna.dlna_device import DlnaDevice
    from plex.adapters import PlexDlnaAdapter
    from plex.gdm import PlexGDM

# Local imports placed inside functions when necessary to avoid circular dependencies.


class VolumeMetaDict(TypedDict):
    min: int
    max: int
    step: int


class MemberSnapshotDict(TypedDict):
    name: str
    ip: str
    model: str
    capabilities_hash: str


class MemberCapabilityDict(TypedDict):
    volume_min: int
    volume_max: int
    volume_step: int
    capability_hash: str


class VirtualDeviceMetadataDict(TypedDict, total=False):
    model: str
    ip: str
    services: list[str]
    volume: VolumeMetaDict
    members_snapshot: dict[str, MemberSnapshotDict]


class VirtualDeviceDefDict(TypedDict):
    uuid: str
    name: str
    member_uuids: list[str]
    capabilities_hash: str
    metadata: VirtualDeviceMetadataDict
    created_at: str
    updated_at: str
    is_heterogeneous: bool
    member_capabilities: dict[str, MemberCapabilityDict]


class CapabilitySnapshotDict(TypedDict):
    services: list[str]
    volume: VolumeMetaDict
    model: str
    capabilities_hash: str
    members: list[str]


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


class PhysicalDeviceSnapshotDict(TypedDict):
    uuid: str
    name: str
    model: str
    ip: str
    status: str
    status_class: str
    status_label: str
    play_count: int
    play_duration_ms: int
    capabilities_hash: str
    services: list[str]
    volume: VolumeMetaDict


class SetAVTransportURIPayload(TypedDict):
    CurrentURI: str
    CurrentURIMetaData: NotRequired[str]


class VirtualDeviceError(Exception):
    """Base error for virtual device operations."""


class CapabilityMismatchError(VirtualDeviceError):
    """Raised when selected members do not share identical capabilities."""

    def __init__(self, message: str, offending_members: list[str] | None = None):
        super().__init__(message)
        self.offending_members = offending_members or []


class UnknownMemberError(VirtualDeviceError):
    """Raised when a requested member device cannot be found."""

    def __init__(self, member_uuid: str):
        super().__init__(f"Unknown member device {member_uuid}")
        self.member_uuid = member_uuid


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _store_path() -> Path:
    """Return the virtual device store path (same base directory as settings data)."""
    base = Path(settings.config_path)
    base.mkdir(parents=True, exist_ok=True)
    return base.joinpath("virtual_devices.json")


def _as_int(value: JsonValue, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return default


def _parse_volume_meta(raw: JsonValue | VolumeMetaDict) -> VolumeMetaDict | None:
    if not isinstance(raw, Mapping):
        return None
    return VolumeMetaDict(
        min=_as_int(raw.get("min"), 0),
        max=_as_int(raw.get("max"), 100),
        step=_as_int(raw.get("step"), 1),
    )


def _parse_members_snapshot(raw: JsonValue | Mapping[str, MemberSnapshotDict]) -> dict[str, MemberSnapshotDict] | None:
    if not isinstance(raw, Mapping):
        return None
    snapshots: dict[str, MemberSnapshotDict] = {}
    for member_uuid, item in raw.items():
        if not isinstance(item, Mapping):
            continue
        snapshots[member_uuid] = MemberSnapshotDict(
            name=str(item.get("name", "")),
            ip=str(item.get("ip", "")),
            model=str(item.get("model", "")),
            capabilities_hash=str(item.get("capabilities_hash", "")),
        )
    return snapshots


def _parse_metadata(raw: JsonValue | VirtualDeviceMetadataDict) -> VirtualDeviceMetadataDict:
    if not isinstance(raw, Mapping):
        return VirtualDeviceMetadataDict()
    metadata = VirtualDeviceMetadataDict()
    model = raw.get("model")
    if isinstance(model, str):
        metadata["model"] = model
    ip = raw.get("ip")
    if isinstance(ip, str):
        metadata["ip"] = ip
    services = raw.get("services")
    if isinstance(services, Iterable) and not isinstance(services, (str, bytes)):
        metadata["services"] = [str(s) for s in services]
    volume = _parse_volume_meta(raw.get("volume"))
    if volume is not None:
        metadata["volume"] = volume
    members_snapshot = _parse_members_snapshot(raw.get("members_snapshot"))
    if members_snapshot is not None:
        metadata["members_snapshot"] = members_snapshot
    return metadata


def _parse_member_capabilities(raw: JsonValue | Mapping[str, MemberCapabilityDict]) -> dict[str, MemberCapabilityDict]:
    if not isinstance(raw, Mapping):
        return {}
    caps: dict[str, MemberCapabilityDict] = {}
    for member_uuid, item in raw.items():
        if not isinstance(item, Mapping):
            continue
        caps[member_uuid] = MemberCapabilityDict(
            volume_min=_as_int(item.get("volume_min"), 0),
            volume_max=_as_int(item.get("volume_max"), 100),
            volume_step=_as_int(item.get("volume_step"), 1),
            capability_hash=str(item.get("capability_hash", "")),
        )
    return caps


async def _read_store() -> list[VirtualDeviceDefDict]:
    path = _store_path()
    if not path.exists():
        return []

    def _read() -> list[VirtualDeviceDefDict]:
        with path.open("r", encoding="utf-8") as fh:
            try:
                loaded = json.load(fh)
            except json.JSONDecodeError:
                return []
        if not isinstance(loaded, list):
            return []
        definitions: list[VirtualDeviceDefDict] = []
        for entry in loaded:
            if isinstance(entry, Mapping) and "uuid" in entry and "name" in entry:
                definitions.append(VirtualDeviceDefinition.from_dict(entry).to_dict())
        return definitions

    return await asyncio.to_thread(_read)


async def _write_store(definitions: Iterable[VirtualDeviceDefDict]) -> None:
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    data = list(definitions)

    def _write() -> None:
        with path.open("w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=4)

    await asyncio.to_thread(_write)


@dataclass
class VirtualDeviceDefinition:
    uuid: str
    name: str
    member_uuids: list[str]
    capabilities_hash: str
    metadata: VirtualDeviceMetadataDict = field(default_factory=VirtualDeviceMetadataDict)
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)
    is_heterogeneous: bool = False
    member_capabilities: dict[str, MemberCapabilityDict] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, payload: Mapping[str, JsonValue] | VirtualDeviceDefDict) -> "VirtualDeviceDefinition":
        raw_members = payload.get("member_uuids", [])
        member_uuids = (
            [str(m) for m in raw_members]
            if isinstance(raw_members, Iterable) and not isinstance(raw_members, (str, bytes))
            else []
        )
        return cls(
            uuid=str(payload["uuid"]),
            name=str(payload["name"]),
            member_uuids=member_uuids,
            capabilities_hash=str(payload.get("capabilities_hash", "")),
            metadata=_parse_metadata(payload.get("metadata")),
            created_at=str(payload.get("created_at", _now_iso())),
            updated_at=str(payload.get("updated_at", _now_iso())),
            is_heterogeneous=bool(payload.get("is_heterogeneous", False)),
            member_capabilities=_parse_member_capabilities(payload.get("member_capabilities")),
        )

    def to_dict(self) -> VirtualDeviceDefDict:
        return VirtualDeviceDefDict(
            uuid=self.uuid,
            name=self.name,
            member_uuids=list(self.member_uuids),
            capabilities_hash=self.capabilities_hash,
            metadata=_parse_metadata(self.metadata),
            created_at=self.created_at,
            updated_at=self.updated_at,
            is_heterogeneous=self.is_heterogeneous,
            member_capabilities=_parse_member_capabilities(self.member_capabilities),
        )


class VirtualDlnaDevice:
    """Runtime representation of a virtual DLNA group."""

    def __init__(self, definition: VirtualDeviceDefinition):
        self.definition = definition
        self.uuid = definition.uuid
        self.name = definition.name
        self.member_uuids = list(definition.member_uuids)
        self.capabilities_hash = definition.capabilities_hash
        # Heterogeneous support
        self.is_heterogeneous = definition.is_heterogeneous
        self.member_capabilities = dict(definition.member_capabilities)
        metadata = definition.metadata or {}
        self.model = metadata.get("model", f"{self.name} (Virtual Group)")
        self.ip = metadata.get("ip", "virtual")
        volume_meta = metadata.get("volume", {})
        self.volume_min = volume_meta.get("min", 0)
        self.volume_max = volume_meta.get("max", 100)
        self.volume_step = volume_meta.get("step", 1)
        self.services = metadata.get("services", [])
        self._metadata = metadata
        self._lock = asyncio.Lock()
        # Track if this virtual device is actively playing (commanded to play, not just members playing)
        self._is_actively_playing = False
        self._attached_adapters: dict[str, PlexDlnaAdapter] = {}
        self._suspended_member_uuids: set[str] = set()
        self._active_target_uri: str | None = None

    # ---------------------------------------------------------------------
    # Utility helpers
    # ---------------------------------------------------------------------
    def __repr__(self) -> str:
        return f"VirtualDlnaDevice(name={self.name!r}, members={len(self.member_uuids)})"

    def __str__(self) -> str:
        return self.name

    async def get_data(self):
        """Parity with DlnaDevice API. Nothing to hydrate, but keep awaitable."""
        return self

    def update_definition(self, definition: VirtualDeviceDefinition) -> None:
        self.definition = definition
        self.uuid = definition.uuid
        self.name = definition.name
        self.member_uuids = list(definition.member_uuids)
        self.capabilities_hash = definition.capabilities_hash
        # Heterogeneous support
        self.is_heterogeneous = definition.is_heterogeneous
        self.member_capabilities = dict(definition.member_capabilities)
        metadata = definition.metadata or {}
        self._metadata = metadata
        self.model = metadata.get("model", f"{self.name} (Virtual Group)")
        self.ip = metadata.get("ip", "virtual")
        volume_meta = metadata.get("volume", {})
        self.volume_min = volume_meta.get("min", 0)
        self.volume_max = volume_meta.get("max", 100)
        self.volume_step = volume_meta.get("step", 1)
        self.services = metadata.get("services", [])

    # ------------------------------------------------------------------
    # Member resolution helpers
    # ------------------------------------------------------------------
    async def _resolve_members(self) -> tuple[list["DlnaDevice"], list[str]]:
        from dlna.dlna_device import devices as physical_devices  # avoid circular import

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
        from plex.adapters import adapter_by_device  # local import to avoid cycle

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
            if current is not adapter:
                adapter.attach_virtual_controller(self)
                self._attached_adapters[adapter.dlna.uuid] = adapter
        # Detach adapters that are no longer active members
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
        from plex.adapters import adapter_by_device  # local import to avoid cycle

        resolved, _ = await self._resolve_members()
        if not resolved:
            raise RuntimeError("Virtual device has no available members online")

        if method_name in ("SetAVTransportURI", "Play"):
            if self._suspended_member_uuids:
                logger.info(
                    "virtual group %s: resuming %d suspended member(s) for %s",
                    self.name, len(self._suspended_member_uuids), method_name
                )
            self._suspended_member_uuids.clear()
            active_devices = resolved
        else:
            active_devices = self._filter_active_devices(resolved)
            if not active_devices:
                logger.info(
                    "virtual group %s: no active members available for %s; skipping command",
                    self.name, method_name
                )
                return None

        # Set flag on all member adapters to prevent them from tracking stats
        member_adapters = []
        for device in active_devices:
            member_adapters.append(await adapter_by_device(device))
        self._ensure_control(member_adapters)
        previous_flags: list[bool] = []
        for adapter in member_adapters:
            previous_flags.append(adapter._controlled_by_virtual_device)
            adapter._controlled_by_virtual_device = True

        try:
            # Helper to call method on a single device with logging
            async def call_member(device: "DlnaDevice") -> T:
                logger.debug("virtual group %s: %s start for member %s", self.name, method_name, device.name)
                try:
                    result = await call(device)
                    summary = self._summarize_result(result)
                    logger.debug(
                        "virtual group %s: %s success for member %s -> %s",
                        self.name, method_name, device.name, summary
                    )
                    return result
                except Exception as exc:
                    logger.warning(
                        "virtual group %s: %s error for member %s: %s %s",
                        self.name, method_name, device.name, exc.__class__.__name__, exc
                    )
                    raise

            # Fan out to all members in parallel
            tasks = [
                call_member(device)
                for device in active_devices
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            # Extract first success, track last exception
            first_success: T | None = None
            last_exception: BaseException | None = None
            for result in results:
                if isinstance(result, BaseException):
                    last_exception = result
                elif first_success is None:
                    first_success = result
            if first_success is None and last_exception is not None:
                raise last_exception
        finally:
            # Always restore the previous flag value after commands complete
            for adapter, previous in zip(member_adapters, previous_flags, strict=True):
                adapter._controlled_by_virtual_device = previous
        return first_success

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
        # Ignore direct stop requests while members are under virtual control so group playback persists
        logger.debug(
            "virtual group %s: ignoring stop request routed from member %s",
            self.name, adapter.dlna.name
        )

    # ------------------------------------------------------------------
    # DLNA-like control surface
    # ------------------------------------------------------------------
    async def SetAVTransportURI(
        self,
        data: SetAVTransportURIPayload | Mapping[str, ActionFieldValue] | str,
        client: aiohttp.ClientSession | None = None,
    ) -> DotMap | None:
        from plex.adapters import adapter_by_device  # local import to avoid cycle

        # Accept either a dict (CurrentURI + CurrentURIMetaData, the form used by
        # PlexDlnaAdapter) or a bare URI string, for backward compatibility.
        if isinstance(data, Mapping):
            raw_uri = data.get("CurrentURI")
            uri = str(raw_uri) if raw_uri is not None else None
            raw_meta = data.get("CurrentURIMetaData", "")
            metadata = str(raw_meta) if raw_meta is not None else ""
        else:
            uri = data
            metadata = ""
        if not uri:
            raise ValueError("SetAVTransportURI requires a non-empty CurrentURI")

        # Before starting virtual device playback, force any solo-playing members to
        # stop cleanly so the upcoming group start owns transport state entirely.
        resolved, _ = await self._resolve_members()
        member_adapters = []
        for device in resolved:
            member_adapters.append(await adapter_by_device(device))
        self._ensure_control(member_adapters)

        # Identify members that appear to be actively playing on their own.
        handoff_adapters = []
        for device, adapter in zip(resolved, member_adapters, strict=True):
            state_value = getattr(adapter.state, "state", None)
            stats = adapter.stats_snapshot()
            is_playing = (state_value == "PLAYING") or (stats.get("status") == "playing")
            if is_playing:
                handoff_adapters.append((device, adapter))

        for device, adapter in handoff_adapters:
            elapsed_ms = getattr(adapter.state, "elapsed", 0) or 0
            logger.info(
                "virtual group %s: stopping solo playback on %s before group start (elapsed=%dms)",
                self.name, device.name, elapsed_ms
            )
            try:
                await adapter.stop(force=True)
            except Exception as exc:
                logger.warning(
                    "virtual group %s: failed to stop %s prior to group hand-off: %s",
                    self.name, device.name, exc
                )
            await asyncio.sleep(0.3)

        try:
            self._is_actively_playing = True  # Virtual device is being commanded to play
            self._active_target_uri = uri
            return await self._fan_out(
                "SetAVTransportURI",
                lambda device: device.SetAVTransportURI(
                    {"CurrentURI": uri, "CurrentURIMetaData": metadata},
                    client=client,
                ),
            )
        except Exception:
            self._is_actively_playing = False
            self._active_target_uri = None
            self._release_all_control()
            raise

    async def Play(self, client: aiohttp.ClientSession | None = None) -> DotMap | None:
        self._is_actively_playing = True  # Virtual device is being commanded to play
        return await self._fan_out("Play", lambda device: device.Play(client=client))

    async def Stop(self, client: aiohttp.ClientSession | None = None) -> DotMap | None:
        self._is_actively_playing = False  # Virtual device is being stopped
        self._active_target_uri = None
        try:
            return await self._fan_out("Stop", lambda device: device.Stop(client=client))
        finally:
            self._release_all_control()

    async def Pause(self, client: aiohttp.ClientSession | None = None) -> DotMap | None:
        self._is_actively_playing = False  # Virtual device is being paused
        return await self._fan_out("Pause", lambda device: device.Pause(client=client))

    async def Seek(self, position: str, client: aiohttp.ClientSession | None = None) -> DotMap | None:
        return await self._fan_out("Seek", lambda device: device.Seek(position, client=client))

    async def SetVolume(self, volume_value: int, client: aiohttp.ClientSession | None = None) -> bool:
        from dlna.virtual.volume import map_volume_to_device
        from plex.adapters import adapter_by_device  # local import to avoid cycle

        resolved, _ = await self._resolve_members()
        active_devices = self._filter_active_devices(resolved)
        if not active_devices:
            logger.info("virtual group %s: no active members available for SetVolume; skipping command", self.name)
            return True

        # Set flag on all member adapters to prevent them from tracking stats
        member_adapters = []
        for device in active_devices:
            member_adapters.append(await adapter_by_device(device))
        self._ensure_control(member_adapters)
        previous_flags: list[bool] = []
        for adapter in member_adapters:
            previous_flags.append(adapter._controlled_by_virtual_device)
            adapter._controlled_by_virtual_device = True

        try:
            coros = []
            for device in active_devices:
                # For heterogeneous groups, use member_capabilities for volume mapping
                if self.is_heterogeneous and device.uuid in self.member_capabilities:
                    caps = self.member_capabilities[device.uuid]
                    device_volume = map_volume_to_device(
                        volume_value,
                        caps.get("volume_min", 0),
                        caps.get("volume_max", 100),
                    )
                else:
                    # Homogeneous or missing capabilities: use device attributes
                    device_volume = convert_volume(
                        volume_value,
                        100,
                        0,
                        getattr(device, "volume_max", 100),
                        getattr(device, "volume_min", 0),
                        getattr(device, "volume_step", 1),
                    )
                coros.append(device.SetVolume(device_volume, client=client))
            results = await asyncio.gather(*coros, return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    raise result
        finally:
            # Always clear the flag after commands complete
            for adapter, previous in zip(member_adapters, previous_flags, strict=True):
                adapter._controlled_by_virtual_device = previous
        return True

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
                        volumes.append(int(raw_vol))
            except Exception:
                continue
        if not volumes:
            # All member queries failed even though devices were resolved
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

    async def GetTransportInfo(self, client: aiohttp.ClientSession | None = None) -> DotMap:
        from plex.adapters import adapter_by_device  # local import to avoid cycle

        # Only return playing state if this virtual device was explicitly commanded to play
        # This prevents stats from incrementing when only member devices are playing individually
        if not self._is_actively_playing:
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

        if state_val == "STOPPED" and expected_uri and (
            getattr(adapter, "_active_operation_id", 0) or getattr(adapter, "_active_operation_state_ready", False)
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
        from plex.adapters import adapter_by_device  # local import to avoid cycle

        # Only return position info if this virtual device was explicitly commanded to play
        # This prevents stats from incrementing when only member devices are playing individually
        if not self._is_actively_playing:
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
        from plex.adapters import adapter_by_device  # local import to avoid cycle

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

    # ------------------------------------------------------------------
    # Summaries and diagnostics
    # ------------------------------------------------------------------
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
        from plex.adapters import adapter_by_device
        from settings import settings as settings_singleton

        resolved, missing = await self._resolve_members()
        resolved_map = {d.uuid: d for d in resolved}
        details: list[MemberDetailDict] = []

        expected_uri = self._active_target_uri if self._is_actively_playing else None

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
                    if self._is_actively_playing or (expected_uri and current_uri == expected_uri):
                        status = "playing"
                    elif status == "offline":
                        status = "online"
                elif normalized_state == "STOPPED" and self._is_actively_playing:
                    if expected_uri and current_uri == expected_uri and elapsed_ms > 0:
                        status = "playing"

                if status in {"online", "offline"} and self._is_actively_playing:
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
                # Device is not currently resolved (offline/missing)
                snapshot = self._metadata.get("members_snapshot", {}).get(member_uuid, {})
                stored_stats = settings_singleton.get_device_stats(member_uuid)
                # IMPORTANT: Override status to "offline" since device is not in resolved list
                # Even if stored_stats says "playing" or "online", if it's not resolved, it's offline
                details.append(
                    {
                        "uuid": member_uuid,
                        "name": snapshot.get("name", member_uuid),
                        "ip": snapshot.get("ip"),
                        "status": "offline",  # Force offline status for unresolved devices
                        "available": False,
                        "play_count": stored_stats.get("play_count", 0),
                        "play_duration_ms": stored_stats.get("play_duration_ms", 0),
                        "current_session_ms": stored_stats.get("current_session_ms", 0),
                        "capabilities_hash": snapshot.get("capabilities_hash"),
                    }
                )
        return details

    async def summary(self) -> VirtualDeviceSummaryDict:
        from plex import pin_login
        from plex.adapters import adapter_by_device

        resolved, missing = await self._resolve_members()
        details = await self.member_details()

        overall_status: list[str] = []
        current_track: CurrentTrackSummaryDict | None = None
        artwork_urls: list[str] = []
        plex_client: PlexClientInfoDict | None = None

        # Collect member statuses for overall health
        for detail in details:
            status = detail.get("status", "offline")
            overall_status.append(status)


        # Get stats ONLY from the virtual device's own adapter
        # (not from member devices - only when playing directly to virtual device)
        virtual_adapter = await adapter_by_device(self)
        virtual_stats = virtual_adapter.stats_snapshot()
        aggregated_play_count = virtual_stats.get("play_count", 0)
        aggregated_play_duration = virtual_stats.get("play_duration_ms", 0)
        aggregated_session = virtual_stats.get("current_session_ms", 0)

        # Check the virtual device's own adapter for current track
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

        # Check member devices only for Plex connection fallback (not for stats or track info)
        if plex_client is None:
            for device in resolved:
                adapter = await adapter_by_device(device)
                if adapter.plex_lib and adapter.plex_lib.address:
                    plex_client = PlexClientInfoDict(
                        protocol=adapter.plex_lib.protocol,
                        address=adapter.plex_lib.address,
                        port=adapter.plex_lib.port,
                        machine_id=adapter.plex_lib.machine_id,
                    )
                    break

        # Determine aggregate status lamp
        available_count = sum(1 for status in overall_status if status in {"playing", "online"})
        if available_count == len(self.member_uuids) and available_count > 0:
            status_key = "all_available"
            status_class = "lamp-online"
            status_label = "Available"
        elif available_count == 0:
            status_key = "unavailable"
            status_class = "lamp-offline"
            status_label = "Unavailable"
        else:
            status_key = "degraded"
            status_class = "lamp-playing"
            status_label = "Degraded"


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


_registry_lock = asyncio.Lock()
_virtual_devices: dict[str, VirtualDlnaDevice] = {}
_virtual_gdm_sessions: dict[str, "PlexGDM"] = {}


async def _ensure_virtual_runtime(device: VirtualDlnaDevice) -> None:
    """Ensure adapter and discovery advertisement exist for a virtual device."""
    from plex.adapters import adapter_by_device
    from plex.adapters import adapters as adapter_registry
    from plex.gdm import PlexGDM

    adapter = adapter_registry.get(device.uuid)
    adapter_created = False
    if adapter is None:
        adapter = await adapter_by_device(device)
        adapter_created = True
    if adapter_created:
        adapter.start_plex_tv_notify()
    if settings.host_ip not in (None, "0.0.0.0"):
        asyncio.create_task(adapter.update_plex_tv_connection())

    existing_gdm = _virtual_gdm_sessions.get(device.uuid)
    if existing_gdm is not None:
        existing_gdm.stop()
    gdm = PlexGDM(device)
    _virtual_gdm_sessions[device.uuid] = gdm
    gdm.run()

    settings.mark_device_status(device.uuid, "online")


async def _stop_virtual_runtime(uuid_value: str, device: VirtualDlnaDevice | None = None) -> None:
    """Tear down adapter and discovery advertisement for a virtual device."""
    from plex.adapters import adapters as adapter_registry
    from plex.adapters import remove_adapter
    from plex.subscribe import sub_man

    adapter = adapter_registry.get(uuid_value)
    if adapter is not None:
        try:
            adapter.state.state = "STOPPED"
            adapter.state._thread_should_stop = True
            running_loop = getattr(adapter.state, "running_loop", None)
            looping_event = getattr(adapter.state, "looping_wait_event", None)
            if running_loop is not None and not running_loop.is_closed():
                def _wake() -> None:
                    if looping_event is not None:
                        looping_event.set()

                running_loop.call_soon_threadsafe(_wake)
            elif looping_event is not None:
                looping_event.set()
        except Exception as e:
            logger.debug("Expected cleanup error during adapter wakeup: %s", e)
        adapter.queue = None
        await remove_adapter(adapter)

    if device is None:
        device = _virtual_devices.get(uuid_value)
    if device is not None:
        try:
            await sub_man.notify_device_disconnected(device)
            await sub_man.notify_server_device(device, force=True)
        except Exception as e:
            logger.debug("Expected cleanup error during subscription notification: %s", e)

    gdm = _virtual_gdm_sessions.pop(uuid_value, None)
    if gdm is not None:
        gdm.stop()

    settings.mark_device_status(uuid_value, "offline")


async def load_virtual_devices() -> None:
    async with _registry_lock:
        # Tear down any existing runtime before reloading
        for uuid_value, device in list(_virtual_devices.items()):
            await _stop_virtual_runtime(uuid_value, device=device)
        _virtual_devices.clear()
        raw = await _read_store()
        for entry in raw:
            definition = VirtualDeviceDefinition.from_dict(entry)
            device = VirtualDlnaDevice(definition)
            _virtual_devices[device.uuid] = device
            await _ensure_virtual_runtime(device)


def list_virtual_devices() -> list[VirtualDlnaDevice]:
    return list(_virtual_devices.values())


async def list_virtual_devices_with_summaries() -> list[VirtualDeviceSummaryDict]:
    devices = list_virtual_devices()
    return [await device.summary() for device in devices]


async def get_virtual_device_by_uuid(uuid_value: str) -> VirtualDlnaDevice | None:
    device = _virtual_devices.get(uuid_value)
    if device is None:
        return None
    await device.get_data()
    return device


def capability_signature(device: "DlnaDevice") -> str:
    services = sorted(getattr(device, "services", {}).keys())
    volume_info = {
        "min": getattr(device, "volume_min", 0),
        "max": getattr(device, "volume_max", 100),
        "step": getattr(device, "volume_step", 1),
    }
    model = getattr(device, "model", "")
    info = getattr(device, "info", {}) or {}
    extra = {}
    if isinstance(info, dict):
        device_block = info.get("device", {})
        if isinstance(device_block, dict):
            for key in ("X_DLNACAP", "X_DLNADOC", "modelName", "modelDescription"):
                if key in device_block:
                    extra[key] = device_block[key]
    fingerprint = {
        "services": services,
        "volume": volume_info,
        "model": model,
        "extra": extra,
    }
    serialized = json.dumps(fingerprint, sort_keys=True, default=str)
    return uuid.uuid5(uuid.NAMESPACE_DNS, serialized).hex


async def _resolve_physical_members(member_uuids: Iterable[str]) -> list["DlnaDevice"]:
    from dlna.dlna_device import devices as physical_devices

    resolved: list[DlnaDevice] = []
    requested = list(dict.fromkeys(member_uuids))  # preserve order, remove duplicates
    by_uuid = {device.uuid: device for device in physical_devices}
    for member_uuid in requested:
        device = by_uuid.get(member_uuid)
        if device is None:
            raise UnknownMemberError(member_uuid)
        await device.get_data()
        resolved.append(device)
    return resolved


async def _build_definition(
    name: str, member_devices: list["DlnaDevice"], existing_uuid: str | None = None
) -> VirtualDeviceDefinition:
    if not member_devices:
        raise VirtualDeviceError("Virtual device must include at least one member")

    # Compute signatures for all members
    member_signatures = {device.uuid: capability_signature(device) for device in member_devices}
    unique_signatures = set(member_signatures.values())
    is_heterogeneous = len(unique_signatures) > 1

    # Use first device's signature as the group's reference
    reference_signature = member_signatures[member_devices[0].uuid]

    # Store per-member capabilities
    member_capabilities: dict[str, MemberCapabilityDict] = {}
    for device in member_devices:
        member_capabilities[device.uuid] = {
            "volume_min": getattr(device, "volume_min", 0),
            "volume_max": getattr(device, "volume_max", 100),
            "volume_step": getattr(device, "volume_step", 1),
            "capability_hash": member_signatures[device.uuid],
        }

    volume_info: VolumeMetaDict = {
        "min": member_devices[0].volume_min,
        "max": member_devices[0].volume_max,
        "step": member_devices[0].volume_step,
    }
    metadata: VirtualDeviceMetadataDict = {
        "model": f"{name} (Virtual Group)",
        "ip": settings.host_ip or "virtual",
        "services": sorted(member_devices[0].services.keys()),
        "volume": volume_info,
        "members_snapshot": {
            device.uuid: {
                "name": device.name,
                "ip": device.ip,
                "model": device.model,
                "capabilities_hash": capability_signature(device),
            }
            for device in member_devices
        },
    }

    virtual_uuid = existing_uuid or f"virtual-{uuid.uuid4()}"
    now = _now_iso()
    definition = VirtualDeviceDefinition(
        uuid=virtual_uuid,
        name=name,
        member_uuids=[device.uuid for device in member_devices],
        capabilities_hash=reference_signature,
        is_heterogeneous=is_heterogeneous,
        member_capabilities=member_capabilities,
        metadata=metadata,
        created_at=now if existing_uuid is None else _virtual_devices[existing_uuid].definition.created_at,
        updated_at=now,
    )
    return definition


async def create_virtual_device(name: str, member_uuids: list[str]) -> VirtualDeviceSummaryDict:
    async with _registry_lock:
        member_devices = await _resolve_physical_members(member_uuids)
        definition = await _build_definition(name, member_devices)
        device = VirtualDlnaDevice(definition)
        _virtual_devices[device.uuid] = device
        # Persist to store
        raw = await _read_store()
        raw.append(definition.to_dict())
        await _write_store(raw)

    await _ensure_virtual_runtime(device)
    return await device.summary()


async def update_virtual_device(
    uuid_value: str, *, name: str | None = None, member_uuids: list[str] | None = None
) -> VirtualDeviceSummaryDict:
    async with _registry_lock:
        device = _virtual_devices.get(uuid_value)
        if device is None:
            raise VirtualDeviceError(f"Virtual device {uuid_value} not found")

        # Load current definition data
        current_definition = device.definition
        new_name = name or current_definition.name

        if member_uuids is None:
            # Rename only – keep existing membership/meta, just bump updated_at/name
            definition = VirtualDeviceDefinition(
                uuid=current_definition.uuid,
                name=new_name,
                member_uuids=list(current_definition.member_uuids),
                capabilities_hash=current_definition.capabilities_hash,
                metadata=current_definition.metadata.copy(),
                created_at=current_definition.created_at,
                updated_at=_now_iso(),
            )
        else:
            member_devices = await _resolve_physical_members(member_uuids)
            definition = await _build_definition(new_name, member_devices, existing_uuid=uuid_value)

        # Update runtime + store
        device.update_definition(definition)
        await device.refresh_member_snapshot()

        raw = await _read_store()
        for idx, entry in enumerate(raw):
            if entry.get("uuid") == uuid_value:
                raw[idx] = definition.to_dict()
                break
        await _write_store(raw)

    await _ensure_virtual_runtime(device)
    return await device.summary()


async def delete_virtual_device(uuid_value: str) -> None:
    async with _registry_lock:
        device = _virtual_devices.pop(uuid_value, None)
        if device is None:
            return

        raw = await _read_store()
        raw = [entry for entry in raw if entry.get("uuid") != uuid_value]
        await _write_store(raw)

    await _stop_virtual_runtime(uuid_value, device=device)
    settings.set_token_for_uuid(uuid_value, None)


async def list_physical_device_snapshots() -> list[PhysicalDeviceSnapshotDict]:
    from dlna.dlna_device import devices as physical_devices
    from plex.adapters import adapter_by_device

    snapshots: list[PhysicalDeviceSnapshotDict] = []
    for device in physical_devices:
        await device.get_data()
        adapter = await adapter_by_device(device)
        stats = adapter.stats_snapshot()
        status = stats.get("status", "offline")
        if status == "playing":
            lamp_class = "lamp-playing"
            label = "Playing"
        elif status == "online":
            lamp_class = "lamp-online"
            label = "Available"
        else:
            lamp_class = "lamp-offline"
            label = "Unavailable"
        snapshots.append(
            {
                "uuid": device.uuid,
                "name": device.name,
                "model": device.model,
                "ip": device.ip,
                "status": status,
                "status_class": lamp_class,
                "status_label": label,
                "play_count": stats.get("play_count", 0),
                "play_duration_ms": stats.get("play_duration_ms", 0),
                "capabilities_hash": capability_signature(device),
                "services": sorted(device.services.keys()),
                "volume": {
                    "min": device.volume_min,
                    "max": device.volume_max,
                    "step": device.volume_step,
                },
            }
        )
    return snapshots
