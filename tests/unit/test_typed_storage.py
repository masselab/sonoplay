import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from sonoplay.dlna.virtual import store
from sonoplay.settings import Settings
from sonoplay.settings.datastore import DeviceStatus, JSONDataStore
from sonoplay.web.routes.api import router as api_router
from sonoplay.web.routes.ui import router as ui_router


def _settings_with_data_file(directory: Path, contents: str) -> Settings:
    (directory / "data.json").write_text(contents)
    return Settings(config_path=str(directory))


def test_old_data_file_without_newer_keys_loads_with_defaults(tmp_path: Path) -> None:
    old_file = {
        "uuid:a": {"token": "secret", "stats": {"play_count": 3}},
        "uuid:b": {"alias": "Kitchen"},
        "__meta__": {"onboarding": {"completed": True}, "audio_settings": {"bitrate_kbps": 320}},
    }
    settings = _settings_with_data_file(tmp_path, json.dumps(old_file))
    datastore = JSONDataStore(settings)

    assert settings.get_token_for_uuid("uuid:a") == "secret"
    assert settings.get_device_stats("uuid:a") == {
        "play_count": 3,
        "play_duration_ms": 0,
        "status": DeviceStatus.OFFLINE,
        "last_seen": None,
    }
    assert settings.dlna_name_alias("uuid:b", "HEOS", "10.0.0.7") == "Kitchen"
    assert datastore.get_all_device_uuids() == ["uuid:a", "uuid:b"]
    assert datastore.get_audio_settings() == {"bitrate_kbps": 320, "sample_rate_hz": 48000}
    assert datastore.get_onboarding_state() == {"completed": True, "completed_at": None, "steps": {}}


@pytest.mark.parametrize("stored_token", ["", "   "])
def test_a_blank_stored_token_reads_as_unlinked(tmp_path: Path, stored_token: str) -> None:
    settings = _settings_with_data_file(tmp_path, json.dumps({"uuid:a": {"token": stored_token}}))

    assert settings.get_token_for_uuid("uuid:a") is None


def test_saving_keeps_the_on_disk_shape(tmp_path: Path) -> None:
    settings = _settings_with_data_file(tmp_path, json.dumps({"__meta__": {"audio_settings": {"bitrate_kbps": None}}}))

    settings.increment_play_count("uuid:a")

    on_disk = json.loads((tmp_path / "data.json").read_text())
    assert on_disk["uuid:a"]["stats"]["play_count"] == 1
    assert on_disk["uuid:a"]["stats"]["status"] == "playing"
    assert on_disk["__meta__"] == {"audio_settings": {"bitrate_kbps": None}}


def test_wrong_typed_fields_are_dropped_without_losing_the_rest(tmp_path: Path) -> None:
    stored = {
        "uuid:a": {"token": "secret", "stats": {"play_count": "7", "play_duration_ms": 5}},
        "uuid:b": {"token": 42, "alias": "Office"},
        "uuid:c": {"stats": {"play_count": 1, "play_duration_ms": 0, "status": "dancing", "last_seen": None}},
        "uuid:d": ["not", "a", "record"],
        "__meta__": {"audio_settings": {"bitrate_kbps": True}},
    }
    settings = _settings_with_data_file(tmp_path, json.dumps(stored))
    datastore = JSONDataStore(settings)

    assert settings.get_token_for_uuid("uuid:a") == "secret"
    assert settings.get_device_stats("uuid:a")["play_count"] == 0
    assert settings.get_device_stats("uuid:a")["play_duration_ms"] == 5
    assert settings.get_token_for_uuid("uuid:b") is None
    assert settings.dlna_name_alias("uuid:b", "HEOS", "10.0.0.7") == "Office"
    assert settings.get_device_stats("uuid:c")["status"] == DeviceStatus.OFFLINE
    assert settings.get_device_stats("uuid:c")["play_count"] == 1
    assert "uuid:d" not in settings.load_data()
    assert datastore.get_audio_settings()["bitrate_kbps"] == 1500
    assert not list(tmp_path.glob("data.json.corrupt-*"))


def test_data_file_that_is_not_an_object_is_quarantined(tmp_path: Path) -> None:
    settings = _settings_with_data_file(tmp_path, "[1, 2]")

    assert settings.load_data() == {}
    assert list(tmp_path.glob("data.json.corrupt-*"))


async def test_virtual_store_drops_bad_entries_and_defaults_old_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_file = tmp_path / "virtual_devices.json"
    monkeypatch.setattr(store, "store_path", lambda: store_file)
    store_file.write_text(
        json.dumps(
            [
                {"uuid": "virtual-1", "name": "Old group", "member_uuids": ["uuid:a"]},
                {"uuid": "virtual-2", "name": 7},
                {"uuid": "virtual-3", "name": "Bad volume", "metadata": {"volume": {"min": "0", "max": 1, "step": 1}}},
            ]
        )
    )

    definitions = await store.read_store()

    assert [definition.uuid for definition in definitions] == ["virtual-1", "virtual-3"]
    old_group, bad_volume = definitions
    assert old_group.capabilities_hash == ""
    assert old_group.member_capabilities == {}
    assert old_group.is_heterogeneous is False
    assert bad_volume.metadata == {}


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(api_router)
    app.include_router(ui_router)
    return TestClient(app)


@pytest.mark.parametrize(
    "body",
    [
        {"name": "   ", "member_uuids": ["RINCON_000E58123456789"]},
        {"name": "Group", "member_uuids": []},
        {"name": "Group", "member_uuids": ["not a device id!"]},
        {"name": 5, "member_uuids": ["RINCON_000E58123456789"]},
    ],
)
def test_invalid_virtual_device_payload_is_rejected(client: TestClient, body: dict[str, str | int | list[str]]) -> None:
    assert client.post("/api/virtual-devices", json=body).status_code == 422


def test_out_of_range_audio_settings_are_rejected(client: TestClient) -> None:
    assert client.post("/api/audio-settings", json={"bitrate_kbps": -1}).status_code == 422
    assert client.post("/api/audio-settings", json={"sample_rate_hz": "fast"}).status_code == 422


def test_link_form_rejects_non_boolean_flags(client: TestClient) -> None:
    response = client.post("/", data={"uuid": "RINCON_000E58123456789", "check_status": "maybe"})

    assert response.status_code == 422
