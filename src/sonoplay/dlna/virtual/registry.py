import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, replace
import json
import logging
from typing import TypedDict
import uuid

from sonoplay.core.host_ip import host_ip_source
from sonoplay.core.ids import DeviceId
from sonoplay.core.tasks import spawn
from sonoplay.dlna.device_events import announce_device_disconnected
from sonoplay.dlna.dlna_device import DlnaDevice
from sonoplay.dlna.dlna_device import devices as physical_devices
from sonoplay.dlna.virtual.devices import VirtualDeviceSummaryDict, VirtualDlnaDevice
from sonoplay.dlna.virtual.store import (
    MemberCapabilityDict,
    VirtualDeviceDefinition,
    VirtualDeviceMetadataDict,
    VolumeMetaDict,
    capability_signature,
    member_snapshot,
    now_iso,
    read_store,
    store_path,
    volume_meta,
)
from sonoplay.plex.adapters import adapter_by_device, adapters, remove_adapter
from sonoplay.plex.gdm import PlexGDM
from sonoplay.settings import atomic_write_text, settings
from sonoplay.settings.datastore import DeviceStatus

logger = logging.getLogger(__name__)

_OFFLINE_LAMP = ("lamp-offline", "Unavailable")
_LAMP_BY_STATUS = {
    DeviceStatus.PLAYING: ("lamp-playing", "Playing"),
    DeviceStatus.ONLINE: ("lamp-online", "Available"),
}


class PhysicalDeviceSnapshotDict(TypedDict):
    uuid: str
    name: str
    model: str
    ip: str
    status: DeviceStatus
    status_class: str
    status_label: str
    play_count: int
    play_duration_ms: int
    capabilities_hash: str
    services: list[str]
    volume: VolumeMetaDict


class VirtualDeviceError(Exception):
    pass


class UnknownMemberError(VirtualDeviceError):
    def __init__(self, member_uuid: DeviceId):
        super().__init__(f"Unknown member device {member_uuid}")
        self.member_uuid = member_uuid


async def _save_registry() -> None:
    text = json.dumps([device.definition.to_dict() for device in _virtual_devices.values()], indent=4)
    await asyncio.to_thread(atomic_write_text, store_path(), text)


_registry_lock = asyncio.Lock()


_virtual_devices: dict[str, VirtualDlnaDevice] = {}


_virtual_gdm_sessions: dict[str, "PlexGDM"] = {}


async def _ensure_virtual_runtime(device: VirtualDlnaDevice) -> None:
    adapter = adapters.get(device.uuid)
    if adapter is None:
        adapter = await adapter_by_device(device)
        adapter.start_plex_tv_notify()
    if host_ip_source.current() is not None:
        spawn(adapter.update_plex_tv_connection(), name=f"plex.tv connection {device.name}")

    existing_gdm = _virtual_gdm_sessions.get(device.uuid)
    if existing_gdm is not None:
        existing_gdm.stop()
    gdm = PlexGDM(device)
    _virtual_gdm_sessions[device.uuid] = gdm
    gdm.run()

    settings.mark_device_status(device.uuid, DeviceStatus.ONLINE)


async def _stop_virtual_runtime(uuid_value: str, device: VirtualDlnaDevice | None = None) -> None:
    adapter = adapters.get(uuid_value)
    if adapter is not None:
        await remove_adapter(adapter)

    device = device or _virtual_devices.get(uuid_value)
    if device is not None:
        device._release_all_control()
        try:
            await announce_device_disconnected(device)
        except Exception as e:
            logger.debug("Expected cleanup error during subscription notification: %s", e)

    gdm = _virtual_gdm_sessions.pop(uuid_value, None)
    if gdm is not None:
        gdm.stop()

    settings.mark_device_status(uuid_value, DeviceStatus.OFFLINE)


async def load_virtual_devices() -> None:
    async with _registry_lock:
        for uuid_value, device in list(_virtual_devices.items()):
            await _stop_virtual_runtime(uuid_value, device=device)
        _virtual_devices.clear()
        for definition in await read_store():
            device = VirtualDlnaDevice(definition)
            _virtual_devices[device.uuid] = device
            await _ensure_virtual_runtime(device)


def list_virtual_devices() -> list[VirtualDlnaDevice]:
    return list(_virtual_devices.values())


async def list_virtual_devices_with_summaries() -> list[VirtualDeviceSummaryDict]:
    return [await device.summary() for device in list_virtual_devices()]


async def get_virtual_device_by_uuid(uuid_value: str) -> VirtualDlnaDevice | None:
    device = _virtual_devices.get(uuid_value)
    if device is None:
        return None
    await device.get_data()
    return device


@dataclass(frozen=True)
class RenameVirtualDevice:
    name: str


@dataclass(frozen=True)
class ReplaceVirtualDeviceMembers:
    member_uuids: tuple[DeviceId, ...]
    name: str | None = None


type VirtualDeviceUpdate = RenameVirtualDevice | ReplaceVirtualDeviceMembers


async def _resolve_physical_members(member_uuids: Iterable[DeviceId]) -> list["DlnaDevice"]:
    resolved: list[DlnaDevice] = []
    by_uuid = {device.uuid: device for device in physical_devices}
    for member_uuid in member_uuids:
        device = by_uuid.get(member_uuid)
        if device is None:
            raise UnknownMemberError(member_uuid)
        await device.get_data()
        resolved.append(device)
    return resolved


def _build_definition(
    name: str, member_devices: list["DlnaDevice"], existing_uuid: str | None = None
) -> VirtualDeviceDefinition:
    first_member = member_devices[0]
    member_signatures = {device.uuid: capability_signature(device) for device in member_devices}
    member_capabilities: dict[str, MemberCapabilityDict] = {
        device.uuid: {
            "volume_min": device.volume_min,
            "volume_max": device.volume_max,
            "volume_step": device.volume_step,
            "capability_hash": member_signatures[device.uuid],
        }
        for device in member_devices
    }
    metadata: VirtualDeviceMetadataDict = {
        "model": f"{name} (Virtual Group)",
        "ip": host_ip_source.current() or "virtual",
        "services": sorted(first_member.services.keys()),
        "volume": volume_meta(first_member),
        "members_snapshot": {device.uuid: member_snapshot(device) for device in member_devices},
    }
    now = now_iso()
    return VirtualDeviceDefinition(
        uuid=existing_uuid or f"virtual-{uuid.uuid4()}",
        name=name,
        member_uuids=[device.uuid for device in member_devices],
        capabilities_hash=member_signatures[first_member.uuid],
        is_heterogeneous=len(set(member_signatures.values())) > 1,
        member_capabilities=member_capabilities,
        metadata=metadata,
        created_at=now if existing_uuid is None else _virtual_devices[existing_uuid].definition.created_at,
        updated_at=now,
    )


async def create_virtual_device(name: str, member_uuids: Iterable[DeviceId]) -> VirtualDeviceSummaryDict:
    async with _registry_lock:
        member_devices = await _resolve_physical_members(member_uuids)
        definition = _build_definition(name, member_devices)
        device = VirtualDlnaDevice(definition)
        _virtual_devices[device.uuid] = device
        await _save_registry()

    await _ensure_virtual_runtime(device)
    return await device.summary()


async def update_virtual_device(uuid_value: DeviceId, update: VirtualDeviceUpdate) -> VirtualDeviceSummaryDict:
    async with _registry_lock:
        device = _virtual_devices.get(uuid_value)
        if device is None:
            raise VirtualDeviceError(f"Virtual device {uuid_value} not found")

        current_definition = device.definition
        match update:
            case RenameVirtualDevice(name=name):
                definition = replace(
                    current_definition,
                    name=name,
                    member_uuids=list(current_definition.member_uuids),
                    metadata=current_definition.metadata.copy(),
                    member_capabilities=dict(current_definition.member_capabilities),
                    updated_at=now_iso(),
                )
            case ReplaceVirtualDeviceMembers(member_uuids=member_uuids, name=name):
                member_devices = await _resolve_physical_members(member_uuids)
                new_name = current_definition.name if name is None else name
                definition = _build_definition(new_name, member_devices, existing_uuid=uuid_value)

        device.update_definition(definition)
        await device.refresh_member_snapshot()
        await _save_registry()

    await _ensure_virtual_runtime(device)
    return await device.summary()


async def delete_virtual_device(uuid_value: DeviceId) -> None:
    async with _registry_lock:
        device = _virtual_devices.pop(uuid_value, None)
        if device is None:
            return
        await _save_registry()

    await _stop_virtual_runtime(uuid_value, device=device)
    settings.set_token_for_uuid(uuid_value, None)


async def list_physical_device_snapshots() -> list[PhysicalDeviceSnapshotDict]:
    snapshots: list[PhysicalDeviceSnapshotDict] = []
    for device in physical_devices:
        await device.get_data()
        adapter = await adapter_by_device(device)
        stats = adapter.stats_snapshot()
        status = stats["status"]
        lamp_class, label = _LAMP_BY_STATUS.get(status, _OFFLINE_LAMP)
        snapshots.append(
            {
                "uuid": device.uuid,
                "name": device.name,
                "model": device.model,
                "ip": device.ip,
                "status": status,
                "status_class": lamp_class,
                "status_label": label,
                "play_count": stats["play_count"],
                "play_duration_ms": stats["play_duration_ms"],
                "capabilities_hash": capability_signature(device),
                "services": sorted(device.services.keys()),
                "volume": volume_meta(device),
            }
        )
    return snapshots
