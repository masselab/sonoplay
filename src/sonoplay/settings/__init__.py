from collections.abc import Callable, Mapping
from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
from typing import ClassVar, TextIO

from pydantic import PrivateAttr
from pydantic_settings import BaseSettings

from sonoplay.settings.datastore import (
    SONOS_MAX_SAMPLE_RATE_HZ,
    TRANSCODE_THRESHOLD_KBPS_ABOVE_CD_QUALITY,
    DataStoreMap,
    DeviceStatsDict,
    DeviceStatus,
    JSONDataStore,
    JsonObject,
    JsonPrimitive,
    JsonValue,
    data_file_lock,
    parse_device_status,
)

logger = logging.getLogger(__name__)


def _write_text_to_disk(file: TextIO, text: str) -> None:
    file.write(text)
    file.flush()
    os.fsync(file.fileno())


def atomic_write_json[V: JsonValue](path: Path, data: Mapping[str, V]) -> None:
    atomic_write_text(path, json.dumps(data, indent=4))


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


DEFAULT_STATS: DeviceStatsDict = {
    "play_count": 0,
    "play_duration_ms": 0,
    "status": DeviceStatus.OFFLINE,
    "last_seen": None,
}


class Settings(BaseSettings):
    datastore: ClassVar[JSONDataStore]
    _data_cache: DataStoreMap | None = PrivateAttr(default=None)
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
        data = self.load_data()
        alias = data.get(uuid, {}).get("alias", None)
        if alias is not None:
            return str(alias)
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
        with data_file_lock:
            data = self.load_data()
            info = data.get(uuid, {})
            info["alias"] = alias
            data[uuid] = info
            self.save_data(data)

    def load_data(self) -> DataStoreMap:
        with data_file_lock:
            cache: DataStoreMap | None = self._data_cache
            if cache is not None:
                return cache
            p = Path(self.config_path).joinpath(self.data_file_name)
            p.parent.mkdir(parents=True, exist_ok=True)
            if not p.exists():
                empty: DataStoreMap = {}
                object.__setattr__(self, "_data_cache", empty)
                return empty
            try:
                with open(p) as f:
                    loaded: DataStoreMap = json.load(f)
            except (json.JSONDecodeError, UnicodeDecodeError):
                quarantine_corrupt_file(p)
                loaded = {}
            except OSError as exc:
                logger.error("cannot read %s (%s); using an empty store", p, exc)
                loaded = {}
            object.__setattr__(self, "_data_cache", loaded)
            return loaded

    def save_data(self, data: DataStoreMap) -> None:
        with data_file_lock:
            p = Path(self.config_path).joinpath(self.data_file_name)
            atomic_write_json(p, data)
            object.__setattr__(self, "_data_cache", data)

    def get_token_for_uuid(self, uuid: str) -> str | None:
        d = self.load_data()
        token = d.get(uuid, {}).get("token", None)
        return token if isinstance(token, str) else None

    def set_token_for_uuid(self, uuid: str, token: str | None) -> None:
        with data_file_lock:
            d = self.load_data()
            info = d.get(uuid, {})
            info["token"] = token
            d[uuid] = info
            self.save_data(d)

    def get_device_stats(self, uuid: str) -> DeviceStatsDict:
        data = self.load_data()
        info = data.get(uuid, {})
        raw_stats = info.get("stats")
        stats_map = raw_stats if isinstance(raw_stats, dict) else {}
        play_count = stats_map.get("play_count", 0)
        play_duration_ms = stats_map.get("play_duration_ms", 0)
        last_seen = stats_map.get("last_seen")
        return {
            "play_count": play_count if isinstance(play_count, int) else 0,
            "play_duration_ms": play_duration_ms if isinstance(play_duration_ms, int) else 0,
            "status": parse_device_status(stats_map.get("status")),
            "last_seen": last_seen if isinstance(last_seen, str) else None,
        }

    def _mutate_device_stats(self, uuid: str, mutator: Callable[[JsonObject], None]) -> None:
        with data_file_lock:
            object.__setattr__(self, "_data_cache", None)
            data = self.load_data()
            info = data.get(uuid, {})
            raw_stats = info.get("stats")
            merged: JsonObject = {
                "play_count": DEFAULT_STATS["play_count"],
                "play_duration_ms": DEFAULT_STATS["play_duration_ms"],
                "status": DEFAULT_STATS["status"],
                "last_seen": DEFAULT_STATS["last_seen"],
            }
            if isinstance(raw_stats, dict):
                merged.update(raw_stats)
            mutator(merged)
            info["stats"] = merged
            data[uuid] = info
            self.save_data(data)

    def update_device_stats(self, uuid: str, **kwargs: JsonPrimitive | datetime) -> None:
        def mutator(stats: JsonObject) -> None:
            for key, value in kwargs.items():
                if isinstance(value, datetime):
                    stats[key] = value.isoformat()
                else:
                    stats[key] = value

        self._mutate_device_stats(uuid, mutator)

    def increment_play_count(self, uuid: str) -> None:
        def mutator(stats: JsonObject) -> None:
            play_count = stats.get("play_count", 0)
            stats["play_count"] = (play_count if isinstance(play_count, int) else 0) + 1
            stats["status"] = DeviceStatus.PLAYING
            stats["last_seen"] = datetime.now(UTC).isoformat()

        self._mutate_device_stats(uuid, mutator)

    def add_play_duration_ms(self, uuid: str, delta_ms: int) -> None:
        def mutator(stats: JsonObject) -> None:
            play_duration = stats.get("play_duration_ms", 0)
            stats["play_duration_ms"] = (play_duration if isinstance(play_duration, int) else 0) + max(0, delta_ms)
            stats["last_seen"] = datetime.now(UTC).isoformat()

        self._mutate_device_stats(uuid, mutator)

    def mark_device_status(self, uuid: str, status: DeviceStatus) -> None:
        self.update_device_stats(uuid, status=status, last_seen=datetime.now(UTC))


settings = Settings()
datastore = JSONDataStore(settings)
object.__setattr__(settings, "datastore", datastore)
