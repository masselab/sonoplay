import asyncio
from collections.abc import Iterable
from dataclasses import replace
import json
import logging
from typing import TypedDict
import uuid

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
    now_iso,
    read_store,
    store_path,
)
from sonoplay.plex.adapters import adapter_by_device, adapters, remove_adapter
from sonoplay.plex.gdm import PlexGDM
from sonoplay.settings import atomic_write_text, settings
from sonoplay.settings.datastore import DeviceStatus

logger = logging.getLogger(__name__)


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


class CapabilityMismatchError(VirtualDeviceError):
    def __init__(self, message: str, offending_members: list[str] | None = None):
        super().__init__(message)
        self.offending_members = offending_members or []


class UnknownMemberError(VirtualDeviceError):
    def __init__(self, member_uuid: str):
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
    adapter_created = False
    if adapter is None:
        adapter = await adapter_by_device(device)
        adapter_created = True
    if adapter_created:
        adapter.start_plex_tv_notify()
    if settings.host_ip not in (None, "0.0.0.0"):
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

    if device is None:
        device = _virtual_devices.get(uuid_value)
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
        raw = await read_store()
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


async def _resolve_physical_members(member_uuids: Iterable[str]) -> list["DlnaDevice"]:
    resolved: list[DlnaDevice] = []
    unique_requested_in_order = list(dict.fromkeys(member_uuids))
    by_uuid = {device.uuid: device for device in physical_devices}
    for member_uuid in unique_requested_in_order:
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

    member_signatures = {device.uuid: capability_signature(device) for device in member_devices}
    unique_signatures = set(member_signatures.values())
    is_heterogeneous = len(unique_signatures) > 1

    first_member_signature_as_group_reference = member_signatures[member_devices[0].uuid]

    member_capabilities: dict[str, MemberCapabilityDict] = {}
    for device in member_devices:
        member_capabilities[device.uuid] = {
            "volume_min": device.volume_min,
            "volume_max": device.volume_max,
            "volume_step": device.volume_step,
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
    now = now_iso()
    definition = VirtualDeviceDefinition(
        uuid=virtual_uuid,
        name=name,
        member_uuids=[device.uuid for device in member_devices],
        capabilities_hash=first_member_signature_as_group_reference,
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
        await _save_registry()

    await _ensure_virtual_runtime(device)
    return await device.summary()


async def update_virtual_device(
    uuid_value: str, *, name: str | None = None, member_uuids: list[str] | None = None
) -> VirtualDeviceSummaryDict:
    async with _registry_lock:
        device = _virtual_devices.get(uuid_value)
        if device is None:
            raise VirtualDeviceError(f"Virtual device {uuid_value} not found")

        current_definition = device.definition
        new_name = name or current_definition.name

        is_rename_keeping_membership_and_metadata = member_uuids is None
        if is_rename_keeping_membership_and_metadata:
            definition = replace(
                current_definition,
                name=new_name,
                member_uuids=list(current_definition.member_uuids),
                metadata=current_definition.metadata.copy(),
                member_capabilities=dict(current_definition.member_capabilities),
                updated_at=now_iso(),
            )
        else:
            member_devices = await _resolve_physical_members(member_uuids)
            definition = await _build_definition(new_name, member_devices, existing_uuid=uuid_value)

        device.update_definition(definition)
        await device.refresh_member_snapshot()
        await _save_registry()

    await _ensure_virtual_runtime(device)
    return await device.summary()


async def delete_virtual_device(uuid_value: str) -> None:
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
        status = stats.get("status", DeviceStatus.OFFLINE)
        if status == DeviceStatus.PLAYING:
            lamp_class = "lamp-playing"
            label = "Playing"
        elif status == DeviceStatus.ONLINE:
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
