from collections.abc import Callable
import copy
from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
from typing import ClassVar, TextIO

from pydantic import PrivateAttr
from pydantic_settings import BaseSettings

from sonoplay.settings.datastore import (
    META_KEY,
    SONOS_MAX_SAMPLE_RATE_HZ,
    TRANSCODE_THRESHOLD_KBPS_ABOVE_CD_QUALITY,
    DataFileContents,
    DeviceRecordDict,
    DeviceStatsDict,
    DeviceStatus,
    JSONDataStore,
    JsonValue,
    MetaRecordDict,
    data_file_lock,
    fresh_device_stats,
    parse_data_file,
)

logger = logging.getLogger(__name__)


def _write_text_to_disk(file: TextIO, text: str) -> None:
    file.write(text)
    file.flush()
    os.fsync(file.fileno())


def atomic_write_text(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    sibling_temp_path = path.with_suffix(path.suffix + ".tmp")

    try:
        with open(sibling_temp_path, mode="w") as f:
            _write_text_to_disk(f, text)
        os.replace(sibling_temp_path, path)
    except PermissionError:
        logger.warning(
            "Cannot create temp file for atomic write in %s (permission denied). Falling back to direct write.",
            path.parent,
        )
        with open(path, mode="w") as f:
            _write_text_to_disk(f, text)
    except Exception:
        if sibling_temp_path.exists():
            try:
                sibling_temp_path.unlink()
            except Exception as e:
                logger.debug("Expected cleanup error removing temp file: %s", e)
        raise


def quarantine_corrupt_file(path: Path) -> None:
    quarantined = path.with_name(f"{path.name}.corrupt-{datetime.now(UTC):%Y%m%dT%H%M%SZ}")
    try:
        os.replace(path, quarantined)
    except OSError as exc:
        logger.error("%s is not valid JSON and could not be moved aside (%s); starting from an empty store", path, exc)
        return
    logger.error("%s is not valid JSON; moved it to %s and starting from an empty store", path, quarantined)


class Settings(BaseSettings):
    datastore: ClassVar[JSONDataStore]
    _data_cache: DataFileContents | None = PrivateAttr(default=None)
    http_port: int = 32488
    log_level: str = "INFO"
    host_ip: str | None = None
    product: str = "SonoPlay"
    aliases: str = ""
    location_url: str | None = None
    version: str = "1"
    platform: str = "Linux"
    platform_version: str = "1"
    client_device: str | None = None
    client_device_name: str | None = None
    client_model: str | None = None
    client_profile: str | None = None
    plex_notify_interval: float = 0.5
    config_path: str = "config"
    data_file_name: str = "data.json"
    enable_onboarding_wizard: bool = True
    audio_transcode_threshold_kbps: int | None = TRANSCODE_THRESHOLD_KBPS_ABOVE_CD_QUALITY
    audio_transcode_max_sample_rate_hz: int | None = SONOS_MAX_SAMPLE_RATE_HZ

    http_timeout_default: float = 10.0
    http_timeout_connect: float = 5.0
    http_timeout_plex_tv: float = 10.0
    http_timeout_dlna: float = 10.0

    subscriber_ttl_seconds: int = 300
    dlna_subscribe_timeout: int = 120
    adapter_idle_interval: int = 60
    pin_cache_max_size: int = 100
    pms_address: str | None = None
    extra_connection_host: str | None = None
    dlna_callback_host: str | None = None

    def dlna_name_alias(self, uuid: str, name: str, ip: str) -> str:
        alias = self.load_data().get(uuid, DeviceRecordDict()).get("alias")
        if alias is not None:
            return alias
        candidates = {uuid.strip(), name.strip(), ip.strip()}
        for entry in filter(None, (part.strip() for part in self.aliases.split(","))):
            key, separator, value = entry.rpartition(":")
            if not separator or not key.strip() or not value.strip():
                logger.warning("ignoring malformed ALIASES entry %r (expected key:alias)", entry)
                continue
            if key.strip() in candidates:
                return value.strip()
        return name

    def save_dlna_name_alias(self, uuid: str, alias: str) -> None:
        def mutator(record: DeviceRecordDict) -> None:
            record["alias"] = alias

        self._mutate_device_record(uuid, mutator)

    def _data_file_path(self) -> Path:
        return Path(self.config_path).joinpath(self.data_file_name)

    def _read_data_file(self) -> DataFileContents:
        path = self._data_file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            return DataFileContents()
        try:
            with open(path) as f:
                loaded: JsonValue = json.load(f)
        except (json.JSONDecodeError, UnicodeDecodeError):
            quarantine_corrupt_file(path)
            return DataFileContents()
        except OSError as exc:
            logger.error("cannot read %s (%s); using an empty store", path, exc)
            return DataFileContents()
        if not isinstance(loaded, dict):
            quarantine_corrupt_file(path)
            return DataFileContents()
        return parse_data_file(loaded)

    def _load_contents(self) -> DataFileContents:
        with data_file_lock:
            if self._data_cache is None:
                self._data_cache = self._read_data_file()
            return self._data_cache

    def _write_contents(self, contents: DataFileContents) -> None:
        on_disk: dict[str, DeviceRecordDict | MetaRecordDict] = dict(contents.devices)
        if contents.meta:
            on_disk[META_KEY] = contents.meta
        atomic_write_text(self._data_file_path(), json.dumps(on_disk, indent=4))
        self._data_cache = contents

    def load_data(self) -> dict[str, DeviceRecordDict]:
        return self._load_contents().devices

    def save_data(self, devices: dict[str, DeviceRecordDict]) -> None:
        with data_file_lock:
            self._write_contents(DataFileContents(devices=devices, meta=self._load_contents().meta))

    def load_meta(self) -> MetaRecordDict:
        return self._load_contents().meta

    def save_meta(self, meta: MetaRecordDict) -> None:
        with data_file_lock:
            self._write_contents(DataFileContents(devices=self._load_contents().devices, meta=meta))

    def _mutate_device_record(self, uuid: str, mutator: Callable[[DeviceRecordDict], None]) -> None:
        with data_file_lock:
            devices = copy.deepcopy(self.load_data())
            mutator(devices.setdefault(uuid, DeviceRecordDict()))
            self.save_data(devices)

    def get_token_for_uuid(self, uuid: str) -> str | None:
        return self.load_data().get(uuid, DeviceRecordDict()).get("token")

    def set_token_for_uuid(self, uuid: str, token: str | None) -> None:
        def mutator(record: DeviceRecordDict) -> None:
            record["token"] = token

        self._mutate_device_record(uuid, mutator)

    def get_device_stats(self, uuid: str) -> DeviceStatsDict:
        stored = self.load_data().get(uuid, DeviceRecordDict()).get("stats")
        return stored.copy() if stored is not None else fresh_device_stats()

    def _mutate_device_stats(self, uuid: str, mutator: Callable[[DeviceStatsDict], None]) -> None:
        with data_file_lock:
            self._data_cache = None

            def record_mutator(record: DeviceRecordDict) -> None:
                stats = record.setdefault("stats", fresh_device_stats())
                mutator(stats)

            self._mutate_device_record(uuid, record_mutator)

    def increment_play_count(self, uuid: str) -> None:
        def mutator(stats: DeviceStatsDict) -> None:
            stats["play_count"] += 1
            stats["status"] = DeviceStatus.PLAYING
            stats["last_seen"] = datetime.now(UTC).isoformat()

        self._mutate_device_stats(uuid, mutator)

    def add_play_duration_ms(self, uuid: str, delta_ms: int) -> None:
        def mutator(stats: DeviceStatsDict) -> None:
            stats["play_duration_ms"] += max(0, delta_ms)
            stats["last_seen"] = datetime.now(UTC).isoformat()

        self._mutate_device_stats(uuid, mutator)

    def mark_device_status(self, uuid: str, status: DeviceStatus) -> None:
        def mutator(stats: DeviceStatsDict) -> None:
            stats["status"] = status
            stats["last_seen"] = datetime.now(UTC).isoformat()

        self._mutate_device_stats(uuid, mutator)


settings = Settings()
datastore = JSONDataStore(settings)
object.__setattr__(settings, "datastore", datastore)
