from collections.abc import Callable
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from sonoplay.core.ids import PlexToken
from sonoplay.dlna import quirks as quirks_module
from sonoplay.dlna.quirks import get_device_quirks
from sonoplay.dlna.virtual import store
from sonoplay.settings import Settings
from sonoplay.settings.datastore import DeviceStats, DeviceStatus, JSONDataStore, JsonObject, JsonValue, parse_data_file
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
    assert settings.get_device_stats("uuid:a") == DeviceStats(play_count=3)
    assert settings.dlna_name_alias("uuid:b", "HEOS", "10.0.0.7") == "Kitchen"
    assert datastore.get_all_device_uuids() == ["uuid:a", "uuid:b"]
    assert datastore.get_audio_settings().model_dump() == {"bitrate_kbps": 320, "sample_rate_hz": 48000}
    assert datastore.get_onboarding_state().model_dump() == {"completed": True, "completed_at": None, "steps": {}}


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
    assert settings.get_device_stats("uuid:a").play_count == 0
    assert settings.get_device_stats("uuid:a").play_duration_ms == 5
    assert settings.get_token_for_uuid("uuid:b") is None
    assert settings.dlna_name_alias("uuid:b", "HEOS", "10.0.0.7") == "Office"
    assert settings.get_device_stats("uuid:c").status == DeviceStatus.OFFLINE
    assert settings.get_device_stats("uuid:c").play_count == 1
    assert "uuid:d" not in settings.load_data()
    assert datastore.get_audio_settings().bitrate_kbps == 1500
    assert not list(tmp_path.glob("data.json.corrupt-*"))


@pytest.mark.parametrize("bad_timeout", ["5", True, [1], {"a": 1}])
def test_a_wrong_typed_union_quirk_drops_only_that_quirk(bad_timeout: JsonValue) -> None:
    stored: JsonObject = {
        "uuid:a": {"token": "abc", "quirks": {"control_timeout": bad_timeout, "custom": 1}},
        "uuid:b": {"token": "def", "alias": "Kitchen"},
    }

    assert parse_data_file(stored, "data.json").on_disk() == {
        "uuid:a": {"token": "abc", "quirks": {"custom": 1}},
        "uuid:b": {"token": "def", "alias": "Kitchen"},
    }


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
                {
                    "uuid": "virtual-3",
                    "name": "Renamed",
                    "metadata": {"model": "Stale (Virtual Group)", "ip": "virtual", "volume": {"min": 0}},
                },
            ]
        )
    )

    definitions = await store.read_store()

    assert [definition.uuid for definition in definitions] == ["virtual-1", "virtual-3"]
    old_group, renamed = definitions
    assert old_group.capabilities_hash == ""
    assert old_group.member_capabilities == {}
    assert old_group.is_heterogeneous is False
    assert old_group.model == "Old group (Virtual Group)"
    assert renamed.model == "Renamed (Virtual Group)"
    assert renamed.metadata.ip is None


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


def test_stats_mutation_writes_every_stats_key_and_keeps_the_rest_sparse(tmp_path: Path) -> None:
    settings = _settings_with_data_file(tmp_path, json.dumps({"uuid:a": {"token": "secret"}}))

    settings.mark_device_status("uuid:a", DeviceStatus.ONLINE)

    on_disk = json.loads((tmp_path / "data.json").read_text())
    stats = on_disk["uuid:a"].pop("stats")
    assert on_disk == {"uuid:a": {"token": "secret"}}
    last_seen = stats.pop("last_seen")
    assert datetime.fromisoformat(last_seen).isoformat() == last_seen
    assert stats == {"play_count": 0, "play_duration_ms": 0, "status": "online"}


def test_invalid_stored_values_are_dropped_with_one_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    stored = {
        "uuid:a": {"alias": "", "stats": {"play_count": -3, "last_seen": "yesterday"}},
        "uuid:b": {"stats": {"last_seen": "2026-01-02T03:04:05+00:00"}},
        "__meta__": {"onboarding": {"completed_at": "soon"}},
    }
    settings = _settings_with_data_file(tmp_path, json.dumps(stored))

    with caplog.at_level(logging.WARNING):
        assert settings.dlna_name_alias("uuid:a", "HEOS", "10.0.0.7") == "HEOS"
        assert settings.get_device_stats("uuid:a") == DeviceStats()
        assert settings.get_device_stats("uuid:b").last_seen == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        assert JSONDataStore(settings).get_onboarding_state().completed_at is None

    [warning] = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert "uuid:a.alias" in warning
    assert "uuid:a.stats.play_count" in warning
    assert "__meta__.onboarding.completed_at" in warning


def test_stored_zero_audio_limit_means_no_limit(tmp_path: Path) -> None:
    settings = _settings_with_data_file(tmp_path, json.dumps({"__meta__": {"audio_settings": {"sample_rate_hz": 0}}}))

    assert JSONDataStore(settings).get_audio_settings().model_dump() == {"bitrate_kbps": 1500, "sample_rate_hz": None}


@pytest.mark.parametrize(("environment_value", "limit"), [("0", None), ("-5", None), ("900", 900)])
def test_audio_limit_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment_value: str, limit: int | None
) -> None:
    monkeypatch.setenv("AUDIO_TRANSCODE_THRESHOLD_KBPS", environment_value)

    assert Settings(config_path=str(tmp_path)).audio_transcode_threshold_kbps == limit


def _heos(uuid: str) -> MagicMock:
    device = MagicMock()
    device.uuid, device.manufacturer, device.model = uuid, "Denon", "HEOS 1"
    return device


@pytest.fixture
def stored_quirks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[JsonObject], Settings]:
    def store(quirks: JsonObject) -> Settings:
        settings = _settings_with_data_file(tmp_path, json.dumps({"uuid:heos": {"quirks": quirks}}))
        monkeypatch.setattr(quirks_module, "settings", settings)
        monkeypatch.setattr(quirks_module, "_quirks_cache", {})
        return settings

    return store


def test_user_quirks_override_builtin_ones_and_unknown_keys_round_trip(
    tmp_path: Path, stored_quirks: Callable[[JsonObject], Settings]
) -> None:
    stored: JsonObject = {
        "custom": [1],
        "control_timeout": 5,
        "subscription_timeout": 9000,
        "ignore_premature_stopped": False,
    }
    settings = stored_quirks(stored)

    quirks = get_device_quirks(_heos("uuid:heos"))
    settings.set_token_for_uuid("uuid:heos", PlexToken("token"))

    assert (quirks.subscription_timeout, quirks.control_timeout, quirks.ignore_premature_stopped) == (3600, 5.0, False)
    on_disk = (tmp_path / "data.json").read_text()
    assert json.dumps(json.loads(on_disk)["uuid:heos"]["quirks"]) == json.dumps(stored)


def test_invalid_user_quirks_fall_back_to_builtin_ones(stored_quirks: Callable[[JsonObject], Settings]) -> None:
    stored_quirks({"subscription_timeout": 120.7, "ignore_premature_stopped": "false"})

    quirks = get_device_quirks(_heos("uuid:heos"))

    assert (quirks.subscription_timeout, quirks.ignore_premature_stopped) == (540, True)


def test_a_null_subscription_timeout_clears_the_builtin_one(stored_quirks: Callable[[JsonObject], Settings]) -> None:
    settings = stored_quirks({"subscription_timeout": None})

    assert get_device_quirks(_heos("uuid:heos")).subscription_timeout == settings.dlna_subscribe_timeout


def test_control_timeout_defaults_to_the_dlna_http_timeout(stored_quirks: Callable[[JsonObject], Settings]) -> None:
    settings = stored_quirks({})

    assert get_device_quirks(_heos("uuid:heos")).control_timeout == settings.http_timeout_dlna


async def test_virtual_store_round_trips_a_saved_group(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store_file = tmp_path / "virtual_devices.json"
    monkeypatch.setattr(store, "store_path", lambda: store_file)
    saved = store.VirtualDeviceDefinition(
        uuid="virtual-1",
        name="Den",
        member_uuids=("uuid:a",),
        metadata=store.VirtualDeviceMetadata(services=("AVTransport",)),
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
        updated_at=datetime(2026, 1, 3, tzinfo=UTC),
    )
    store_file.write_text(store.store_text([saved]))

    assert json.loads(store_file.read_text())[0]["created_at"] == "2026-01-02T00:00:00+00:00"
    assert await store.read_store() == [saved]
