from collections.abc import Callable
import copy
from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
from typing import Annotated, ClassVar, TextIO

from pydantic import AliasChoices, BeforeValidator, Field, PrivateAttr
from pydantic_settings import BaseSettings, NoDecode

from sonoplay.core.ids import (
    ConnectionHost,
    HostIp,
    LocationUrl,
    PlexToken,
    parse_connection_host,
    parse_host_ip,
    parse_location_url,
    parse_plex_token,
)
from sonoplay.core.logging import LogLevel, parse_log_level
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
        try:
            sibling_temp_path.unlink(missing_ok=True)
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


def _configured_host_ip(raw: str | None) -> HostIp | None:
    if raw is None:
        return None
    host_ip = parse_host_ip(raw)
    if host_ip is None and raw.strip() not in ("", "0.0.0.0"):
        logger.warning("ignoring HOST_IP %r: not an IP address", raw)
    return host_ip


def _configured_location_url(raw: str | None) -> LocationUrl | None:
    if raw is None:
        return None
    location_url = parse_location_url(raw)
    if location_url is None and raw.strip():
        logger.warning("ignoring LOCATION_URL %r: not an http(s) URL with a host", raw)
    return location_url


def _blank_as_none(raw: str | None) -> str | None:
    return None if raw is None else raw.strip() or None


DEFAULT_PRODUCT = "SonoPlay"


def _product_or_default(raw: str) -> str:
    return raw.strip() or DEFAULT_PRODUCT


def _configured_connection_host(env_name: str) -> Callable[[str | None], ConnectionHost | None]:
    def parse(raw: str | None) -> ConnectionHost | None:
        if raw is None or not raw.strip():
            return None
        host = parse_connection_host(raw)
        if host is None:
            logger.warning("ignoring %s %r: not an IP address or host name", env_name, raw)
        return host

    return parse


def _parse_connection_hosts(raw: str) -> tuple[ConnectionHost, ...]:
    hosts: list[ConnectionHost] = []
    for entry in filter(None, (part.strip() for part in raw.split(","))):
        host = parse_connection_host(entry)
        if host is None:
            logger.warning("ignoring EXTRA_CONNECTION_HOSTS entry %r: not an IP address or host name", entry)
            continue
        hosts.append(host)
    return tuple(dict.fromkeys(hosts))


class Settings(BaseSettings):
    datastore: ClassVar[JSONDataStore]
    _data_cache: DataFileContents | None = PrivateAttr(default=None)
    http_port: int = 32488
    log_level: Annotated[LogLevel, BeforeValidator(parse_log_level)] = LogLevel.INFO
    host_ip: Annotated[HostIp | None, BeforeValidator(_configured_host_ip)] = None
    product: Annotated[str, BeforeValidator(_product_or_default)] = DEFAULT_PRODUCT
    aliases: str = ""
    location_url: Annotated[LocationUrl | None, BeforeValidator(_configured_location_url)] = None
    version: str = "1"
    platform: str = "Linux"
    platform_version: str = "1"
    client_device: Annotated[str | None, BeforeValidator(_blank_as_none)] = None
    client_model: Annotated[str | None, BeforeValidator(_blank_as_none)] = None
    client_profile: Annotated[str | None, BeforeValidator(_blank_as_none)] = None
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
    pms_address: Annotated[ConnectionHost | None, BeforeValidator(_configured_connection_host("PMS_ADDRESS"))] = None
    extra_connection_hosts: Annotated[
        tuple[ConnectionHost, ...],
        NoDecode,
        BeforeValidator(_parse_connection_hosts),
        Field(
            validate_default=False,
            validation_alias=AliasChoices("extra_connection_hosts", "extra_connection_host"),
        ),
    ] = ()
    dlna_callback_host: Annotated[
        ConnectionHost | None, BeforeValidator(_configured_connection_host("DLNA_CALLBACK_HOST"))
    ] = None

    def dlna_name_alias(self, uuid: str, name: str, ip: str) -> str:
        alias = self._device_record(uuid).get("alias")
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
        self._mutate_device_record(uuid, lambda record: record.update({"alias": alias}))

    def _device_record(self, uuid: str) -> DeviceRecordDict:
        return self.load_data().get(uuid, DeviceRecordDict())

    def _data_file_path(self) -> Path:
        return Path(self.config_path).joinpath(self.data_file_name)

    def _read_data_file(self) -> DataFileContents:
        path = self._data_file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            return DataFileContents()
        loaded: JsonValue = None
        try:
            with open(path) as f:
                loaded = json.load(f)
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass
        except OSError as exc:
            logger.error("cannot read %s (%s); using an empty store", path, exc)
            return DataFileContents()
        if isinstance(loaded, dict):
            return parse_data_file(loaded)
        quarantine_corrupt_file(path)
        return DataFileContents()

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

    def get_token_for_uuid(self, uuid: str) -> PlexToken | None:
        return parse_plex_token(self._device_record(uuid).get("token"))

    def set_token_for_uuid(self, uuid: str, token: PlexToken | None) -> None:
        self._mutate_device_record(uuid, lambda record: record.update({"token": token}))

    def get_device_stats(self, uuid: str) -> DeviceStatsDict:
        stored = self._device_record(uuid).get("stats")
        return stored.copy() if stored is not None else fresh_device_stats()

    def _mutate_device_stats(self, uuid: str, mutator: Callable[[DeviceStatsDict], None]) -> None:
        with data_file_lock:
            self._data_cache = None

            def record_mutator(record: DeviceRecordDict) -> None:
                stats = record.setdefault("stats", fresh_device_stats())
                mutator(stats)
                stats["last_seen"] = datetime.now(UTC).isoformat()

            self._mutate_device_record(uuid, record_mutator)

    def increment_play_count(self, uuid: str) -> None:
        def mutator(stats: DeviceStatsDict) -> None:
            stats["play_count"] += 1
            stats["status"] = DeviceStatus.PLAYING

        self._mutate_device_stats(uuid, mutator)

    def add_play_duration_ms(self, uuid: str, delta_ms: int) -> None:
        def mutator(stats: DeviceStatsDict) -> None:
            stats["play_duration_ms"] += max(0, delta_ms)

        self._mutate_device_stats(uuid, mutator)

    def mark_device_status(self, uuid: str, status: DeviceStatus) -> None:
        self._mutate_device_stats(uuid, lambda stats: stats.update({"status": status}))


settings = Settings()
datastore = JSONDataStore(settings)
object.__setattr__(settings, "datastore", datastore)
