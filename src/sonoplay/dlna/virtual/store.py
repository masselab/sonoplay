import asyncio
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Annotated, TypedDict
import uuid

from pydantic import Strict, TypeAdapter, with_config

from sonoplay.dlna.dlna_device import DlnaDevice
from sonoplay.dlna.xml import XmlElement
from sonoplay.settings import quarantine_corrupt_file, settings
from sonoplay.settings.datastore import WRITTEN_BY_US, JsonValue, validate_keeping_valid_fields


@with_config(WRITTEN_BY_US)
class VolumeMetaDict(TypedDict):
    min: int
    max: int
    step: int


@with_config(WRITTEN_BY_US)
class MemberSnapshotDict(TypedDict):
    name: str
    ip: str
    model: str
    capabilities_hash: str


@with_config(WRITTEN_BY_US)
class MemberCapabilityDict(TypedDict):
    volume_min: int
    volume_max: int
    volume_step: int
    capability_hash: str


@with_config(WRITTEN_BY_US)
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


_FINGERPRINTED_DESCRIPTION_KEYS = ("X_DLNACAP", "X_DLNADOC", "modelName", "modelDescription")


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def store_path() -> Path:
    base = Path(settings.config_path)
    base.mkdir(parents=True, exist_ok=True)
    return base.joinpath("virtual_devices.json")


@dataclass
class VirtualDeviceDefinition:
    uuid: str
    name: str
    member_uuids: list[str] = field(default_factory=list)
    capabilities_hash: str = ""
    metadata: VirtualDeviceMetadataDict = field(default_factory=VirtualDeviceMetadataDict)
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)
    is_heterogeneous: Annotated[bool, Strict()] = False
    member_capabilities: dict[str, MemberCapabilityDict] = field(default_factory=dict)

    def to_dict(self) -> VirtualDeviceDefDict:
        return VirtualDeviceDefDict(
            uuid=self.uuid,
            name=self.name,
            member_uuids=list(self.member_uuids),
            capabilities_hash=self.capabilities_hash,
            metadata=deepcopy(self.metadata),
            created_at=self.created_at,
            updated_at=self.updated_at,
            is_heterogeneous=self.is_heterogeneous,
            member_capabilities=deepcopy(self.member_capabilities),
        )


_definition_adapter = TypeAdapter(VirtualDeviceDefinition)


async def read_store() -> list[VirtualDeviceDefinition]:
    path = store_path()
    if not path.exists():
        return []

    def _read() -> list[VirtualDeviceDefinition]:
        loaded: JsonValue = None
        with suppress(json.JSONDecodeError, UnicodeDecodeError), path.open("r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if not isinstance(loaded, list):
            quarantine_corrupt_file(path)
            return []
        validated = (
            validate_keeping_valid_fields(_definition_adapter, entry, f"virtual device #{position}")
            for position, entry in enumerate(loaded)
        )
        return [definition for definition in validated if definition is not None]

    return await asyncio.to_thread(_read)


def volume_meta(device: "DlnaDevice") -> VolumeMetaDict:
    return {"min": device.volume_min, "max": device.volume_max, "step": device.volume_step}


def member_snapshot(device: "DlnaDevice") -> MemberSnapshotDict:
    return {
        "name": device.name,
        "ip": device.ip,
        "model": device.model,
        "capabilities_hash": capability_signature(device),
    }


def capability_signature(device: "DlnaDevice") -> str:
    device_block = device.info.get("device", {}) if device.info is not None else {}
    extra: XmlElement = {}
    if isinstance(device_block, dict):
        extra = {key: device_block[key] for key in _FINGERPRINTED_DESCRIPTION_KEYS if key in device_block}
    fingerprint = {
        "services": sorted(device.services.keys()),
        "volume": volume_meta(device),
        "model": device.model,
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
