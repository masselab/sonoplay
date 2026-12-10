import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from sonoplay.core.ids import PlexToken
from sonoplay.dlna.virtual import registry, store
from sonoplay.dlna.virtual.devices import VirtualDlnaDevice
from sonoplay.dlna.virtual.store import MemberCapabilityDict, VirtualDeviceDefinition
from sonoplay.settings import Settings
from sonoplay.settings.datastore import JsonValue


def _stored_json(path: Path) -> JsonValue:
    return json.loads(path.read_text())


def _settings_in(directory: Path, aliases: str = "") -> Settings:
    return Settings(config_path=str(directory), aliases=aliases)


def test_malformed_alias_entries_are_skipped_instead_of_breaking_discovery(tmp_path: Path) -> None:
    settings = _settings_in(tmp_path, aliases="no-colon,, :empty-key,uuid:RINCON_1:Kitchen,10.0.0.7:Office,")

    assert settings.dlna_name_alias("uuid:RINCON_1", "Sonos One", "10.0.0.5") == "Kitchen"
    assert settings.dlna_name_alias("uuid:other", "HEOS", "10.0.0.7") == "Office"
    assert settings.dlna_name_alias("uuid:other", "HEOS", "10.0.0.9") == "HEOS"


def test_corrupt_data_file_is_quarantined_not_overwritten(tmp_path: Path) -> None:
    data_file = tmp_path / "data.json"
    data_file.write_text('{"uuid:a": {"token": "secret"')
    settings = _settings_in(tmp_path)

    assert settings.load_data() == {}
    settings.set_token_for_uuid("uuid:b", PlexToken("new"))

    quarantined = list(tmp_path.glob("data.json.corrupt-*"))
    assert len(quarantined) == 1
    assert "secret" in quarantined[0].read_text()
    assert json.loads(data_file.read_text()) == {"uuid:b": {"token": "new"}}


def _heterogeneous_definition() -> VirtualDeviceDefinition:
    return VirtualDeviceDefinition(
        uuid="virtual-1",
        name="Living room",
        member_uuids=["uuid:a", "uuid:b"],
        capabilities_hash="hash",
        is_heterogeneous=True,
        member_capabilities={
            "uuid:a": MemberCapabilityDict(volume_min=0, volume_max=60, volume_step=1, capability_hash="a"),
            "uuid:b": MemberCapabilityDict(volume_min=0, volume_max=100, volume_step=1, capability_hash="b"),
        },
    )


@pytest.fixture
def isolated_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    store_file = tmp_path / "virtual_devices.json"
    monkeypatch.setattr(registry, "store_path", lambda: store_file)
    monkeypatch.setattr(store, "store_path", lambda: store_file)
    monkeypatch.setattr(registry, "_virtual_devices", {})
    monkeypatch.setattr(registry, "_ensure_virtual_runtime", AsyncMock())
    monkeypatch.setattr(VirtualDlnaDevice, "refresh_member_snapshot", AsyncMock())
    monkeypatch.setattr(VirtualDlnaDevice, "summary", AsyncMock(return_value={}))
    return store_file


async def test_rename_keeps_heterogeneous_volume_data(isolated_registry: Path) -> None:
    device = VirtualDlnaDevice(_heterogeneous_definition())
    registry._virtual_devices[device.uuid] = device

    await registry.update_virtual_device(device.uuid, registry.RenameVirtualDevice("Downstairs"))

    [stored] = _stored_json(isolated_registry)
    assert stored["name"] == "Downstairs"
    assert stored["is_heterogeneous"] is True
    assert stored["member_capabilities"]["uuid:a"]["volume_max"] == 60


async def test_corrupt_registry_is_quarantined(isolated_registry: Path) -> None:
    await asyncio.to_thread(isolated_registry.write_text, "[{")

    assert await store.read_store() == []
    assert list(isolated_registry.parent.glob("virtual_devices.json.corrupt-*"))


async def test_deleting_a_group_releases_its_members(isolated_registry: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "announce_device_disconnected", AsyncMock())
    monkeypatch.setattr(registry, "settings", MagicMock())
    device = VirtualDlnaDevice(_heterogeneous_definition())
    registry._virtual_devices[device.uuid] = device
    member = MagicMock()
    device._attached_adapters["uuid:a"] = member

    await registry.delete_virtual_device(device.uuid)

    member.detach_virtual_controller.assert_called_once_with(device)
    assert _stored_json(isolated_registry) == []


def test_corrupt_data_file_that_cannot_be_moved_still_loads_as_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "data.json").write_text("{")

    def refuse(*_: str | Path) -> None:
        raise PermissionError("read-only volume")

    monkeypatch.setattr("sonoplay.settings.os.replace", refuse)

    assert _settings_in(tmp_path).load_data() == {}
