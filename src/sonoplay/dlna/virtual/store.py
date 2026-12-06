import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
from pathlib import Path
from typing import TypedDict
import uuid

from sonoplay.dlna.dlna_device import DlnaDevice
from sonoplay.settings import quarantine_corrupt_file, settings
from sonoplay.settings.datastore import JsonValue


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


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def store_path() -> Path:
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


async def read_store() -> list[VirtualDeviceDefDict]:
    path = store_path()
    if not path.exists():
        return []

    def _read() -> list[VirtualDeviceDefDict]:
        try:
            with path.open("r", encoding="utf-8") as fh:
                loaded = json.load(fh)
        except (json.JSONDecodeError, UnicodeDecodeError):
            quarantine_corrupt_file(path)
            return []
        if not isinstance(loaded, list):
            quarantine_corrupt_file(path)
            return []
        definitions: list[VirtualDeviceDefDict] = []
        for entry in loaded:
            if isinstance(entry, Mapping) and "uuid" in entry and "name" in entry:
                definitions.append(VirtualDeviceDefinition.from_dict(entry).to_dict())
        return definitions

    return await asyncio.to_thread(_read)


@dataclass
class VirtualDeviceDefinition:
    uuid: str
    name: str
    member_uuids: list[str]
    capabilities_hash: str
    metadata: VirtualDeviceMetadataDict = field(default_factory=VirtualDeviceMetadataDict)
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)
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
            created_at=str(payload.get("created_at", now_iso())),
            updated_at=str(payload.get("updated_at", now_iso())),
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


class CapabilitySnapshotDict(TypedDict):
    services: list[str]
    volume: VolumeMetaDict
    model: str
    capabilities_hash: str
    members: list[str]
