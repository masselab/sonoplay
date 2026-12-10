from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Annotated
import uuid

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, TypeAdapter

from sonoplay.core.ids import DeviceId, HostIp, parse_host_ip
from sonoplay.dlna.dlna_device import DlnaDevice
from sonoplay.settings import quarantine_corrupt_file, settings
from sonoplay.settings.datastore import STORED, JsonValue, StoredFileParser, StoredTime

STORE_FILE_NAME = "virtual_devices.json"


class VolumeMeta(BaseModel):
    model_config = STORED

    min: int
    max: int
    step: int


class MemberSnapshot(BaseModel):
    model_config = STORED

    name: str
    ip: str
    model: str
    capabilities_hash: str


class MemberCapability(BaseModel):
    model_config = STORED

    volume_min: int
    volume_max: int
    volume_step: int
    capability_hash: str


def _stored_host_ip(raw: str | None) -> HostIp | None:
    return None if raw is None else parse_host_ip(raw)


class VirtualDeviceMetadata(BaseModel):
    model_config = STORED

    ip: Annotated[HostIp | None, BeforeValidator(_stored_host_ip)] = None
    services: tuple[str, ...] = ()
    members_snapshot: Mapping[DeviceId, MemberSnapshot] = {}


def _now() -> datetime:
    return datetime.now(UTC)


class VirtualDeviceDefinition(BaseModel):
    model_config = STORED

    uuid: DeviceId
    name: str
    member_uuids: tuple[DeviceId, ...] = ()
    capabilities_hash: str = ""
    metadata: VirtualDeviceMetadata = VirtualDeviceMetadata()
    created_at: StoredTime = Field(default_factory=_now)
    updated_at: StoredTime = Field(default_factory=_now)
    is_heterogeneous: bool = False
    member_capabilities: Mapping[DeviceId, MemberCapability] = {}

    @property
    def model(self) -> str:
        return f"{self.name} (Virtual Group)"

    @property
    def stored_volume_ranges(self) -> Mapping[DeviceId, MemberCapability]:
        return self.member_capabilities if self.is_heterogeneous else {}


def store_path() -> Path:
    base = Path(settings.config_path)
    base.mkdir(parents=True, exist_ok=True)
    return base.joinpath(STORE_FILE_NAME)


_definitions_adapter = TypeAdapter(list[VirtualDeviceDefinition])


def store_text(definitions: list[VirtualDeviceDefinition]) -> str:
    return json.dumps(_definitions_adapter.dump_python(definitions, mode="json", exclude_none=True), indent=4)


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
        parser = StoredFileParser(STORE_FILE_NAME)
        definitions = parser.salvage(_definitions_adapter, loaded) or []
        parser.warn_about_dropped_values()
        return definitions

    return await asyncio.to_thread(_read)


def volume_meta(device: DlnaDevice) -> VolumeMeta:
    return VolumeMeta(min=device.volume_min, max=device.volume_max, step=device.volume_step)


def member_snapshot(device: DlnaDevice) -> MemberSnapshot:
    return MemberSnapshot(
        name=device.name, ip=device.ip, model=device.model, capabilities_hash=capability_signature(device)
    )


def capability_signature(device: DlnaDevice) -> str:
    fingerprint = {
        "services": sorted(device.services.keys()),
        "volume": volume_meta(device).model_dump(),
        "model": device.model,
        "extra": device.description.fingerprint.model_dump(by_alias=True, exclude_none=True),
    }
    serialized = json.dumps(fingerprint, sort_keys=True, default=str)
    return uuid.uuid5(uuid.NAMESPACE_DNS, serialized).hex


class CapabilitySnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    services: tuple[str, ...]
    volume: VolumeMeta
    model: str
    capabilities_hash: str
    members: tuple[DeviceId, ...]
