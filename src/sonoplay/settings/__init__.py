from collections.abc import Callable, Mapping
from dataclasses import replace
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
    DeviceId,
    HostIp,
    LocationUrl,
    PlexToken,
    parse_connection_host,
    parse_host_ip,
    parse_location_url,
)
from sonoplay.core.logging import LogLevel, parse_log_level
from sonoplay.settings.datastore import (
    SONOS_MAX_SAMPLE_RATE_HZ,
    TRANSCODE_THRESHOLD_KBPS_ABOVE_CD_QUALITY,
    AudioLimit,
    DataFileContents,
    DeviceRecord,
    DeviceStats,
    DeviceStatus,
    JSONDataStore,
    JsonValue,
    MetaRecord,
    data_file_lock,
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


type NameAliases = tuple[tuple[str, str], ...]


def _parse_aliases(raw: str) -> NameAliases:
    aliases: list[tuple[str, str]] = []
    for entry in filter(None, (part.strip() for part in raw.split(","))):
        key, separator, alias = entry.rpartition(":")
        if not separator or not key.strip() or not alias.strip():
            logger.warning("ignoring malformed ALIASES entry %r (expected key:alias)", entry)
            continue
        aliases.append((key.strip(), alias.strip()))
    return tuple(aliases)


class _DataFileCache:
    def __init__(self) -> None:
        self._contents: DataFileContents | None = None

    def get(self, read: Callable[[], DataFileContents]) -> DataFileContents:
        if self._contents is None:
            self._contents = read()
        return self._contents

    def put(self, contents: DataFileContents) -> None:
        self._contents = contents

    def invalidate(self) -> None:
        self._contents = None


def _seen_now(stats: DeviceStats) -> DeviceStats:
    return DeviceStats(
        play_count=stats.play_count,
        play_duration_ms=stats.play_duration_ms,
        status=stats.status,
        last_seen=datetime.now(UTC),
    )


EMPTY_DEVICE_RECORD = DeviceRecord()


class Settings(BaseSettings):
    datastore: ClassVar[JSONDataStore]
    _data_cache: _DataFileCache = PrivateAttr(default_factory=_DataFileCache)
    http_port: int = 32488
    log_level: Annotated[LogLevel, BeforeValidator(parse_log_level)] = LogLevel.INFO
    host_ip: Annotated[HostIp | None, BeforeValidator(_configured_host_ip)] = None
    product: Annotated[str, BeforeValidator(_product_or_default)] = DEFAULT_PRODUCT
    aliases: Annotated[NameAliases, NoDecode, BeforeValidator(_parse_aliases), Field(validate_default=False)] = ()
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
    audio_transcode_threshold_kbps: AudioLimit = TRANSCODE_THRESHOLD_KBPS_ABOVE_CD_QUALITY
    audio_transcode_max_sample_rate_hz: AudioLimit = SONOS_MAX_SAMPLE_RATE_HZ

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

    def dlna_name_alias(self, uuid: DeviceId, name: str, ip: str) -> str:
        stored_alias = self.device_record(uuid).alias
        if stored_alias is not None:
            return stored_alias
        candidates = {uuid.strip(), name.strip(), ip.strip()}
        return next((alias for key, alias in self.aliases if key in candidates), name)

    def save_dlna_name_alias(self, uuid: DeviceId, alias: str) -> None:
        self._mutate_device_record(uuid, lambda record: record.model_copy(update={"alias": alias}))

    def device_record(self, uuid: DeviceId) -> DeviceRecord:
        return self.load_data().get(uuid, EMPTY_DEVICE_RECORD)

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
            return parse_data_file(loaded, path.name)
        quarantine_corrupt_file(path)
        return DataFileContents()

    def _load_contents(self) -> DataFileContents:
        with data_file_lock:
            return self._data_cache.get(self._read_data_file)

    def _write_contents(self, contents: DataFileContents) -> None:
        atomic_write_text(self._data_file_path(), json.dumps(contents.on_disk(), indent=4))
        self._data_cache.put(contents)

    def load_data(self) -> Mapping[DeviceId, DeviceRecord]:
        return self._load_contents().devices

    def load_meta(self) -> MetaRecord:
        return self._load_contents().meta

    def save_meta(self, meta: MetaRecord) -> None:
        with data_file_lock:
            self._write_contents(replace(self._load_contents(), meta=meta))

    def _mutate_device_record(self, uuid: DeviceId, mutator: Callable[[DeviceRecord], DeviceRecord]) -> None:
        with data_file_lock:
            contents = self._load_contents()
            updated = mutator(contents.devices.get(uuid, EMPTY_DEVICE_RECORD))
            self._write_contents(replace(contents, devices={**contents.devices, uuid: updated}))

    def get_token_for_uuid(self, uuid: DeviceId) -> PlexToken | None:
        return self.device_record(uuid).token

    def set_token_for_uuid(self, uuid: DeviceId, token: PlexToken | None) -> None:
        self._mutate_device_record(uuid, lambda record: record.model_copy(update={"token": token}))

    def get_device_stats(self, uuid: DeviceId) -> DeviceStats:
        return self.device_record(uuid).stats

    def _mutate_device_stats(self, uuid: DeviceId, changes: Callable[[DeviceStats], DeviceStats]) -> None:
        with data_file_lock:
            self._data_cache.invalidate()
            self._mutate_device_record(
                uuid, lambda record: record.model_copy(update={"stats": _seen_now(changes(record.stats))})
            )

    def increment_play_count(self, uuid: DeviceId) -> None:
        self._mutate_device_stats(
            uuid,
            lambda stats: stats.model_copy(update={"play_count": stats.play_count + 1, "status": DeviceStatus.PLAYING}),
        )

    def add_play_duration_ms(self, uuid: DeviceId, delta_ms: int) -> None:
        self._mutate_device_stats(
            uuid, lambda stats: stats.model_copy(update={"play_duration_ms": stats.play_duration_ms + max(0, delta_ms)})
        )

    def mark_device_status(self, uuid: DeviceId, status: DeviceStatus) -> None:
        self._mutate_device_stats(uuid, lambda stats: stats.model_copy(update={"status": status}))


settings = Settings()
datastore = JSONDataStore(settings)
object.__setattr__(settings, "datastore", datastore)
