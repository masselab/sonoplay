from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
import json
import logging
import threading
from typing import TYPE_CHECKING, Annotated, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    ModelWrapValidatorHandler,
    NonNegativeInt,
    PlainSerializer,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    model_serializer,
    model_validator,
)
from pydantic_core import ErrorDetails

from sonoplay.core.ids import DeviceId, PlexToken, parse_plex_token

if TYPE_CHECKING:
    from sonoplay.settings import Settings

logger = logging.getLogger(__name__)

type JsonPrimitive = str | int | float | bool | None
type JsonValue = JsonPrimitive | list[JsonValue] | dict[str, JsonValue]
type JsonObject = dict[str, JsonValue]

data_file_lock = threading.RLock()

TRANSCODE_THRESHOLD_KBPS_ABOVE_CD_QUALITY = 1500
SONOS_MAX_SAMPLE_RATE_HZ = 48000
META_KEY = "__meta__"
STORED = ConfigDict(frozen=True, strict=True)


def _positive_or_none(limit: int | None) -> int | None:
    return limit if limit is not None and limit > 0 else None


type StoredTime = Annotated[AwareDatetime, PlainSerializer(datetime.isoformat, when_used="json")]
type AudioLimit = Annotated[int | None, AfterValidator(_positive_or_none)]
type Alias = Annotated[str, StringConstraints(min_length=1)]
type StoredToken = Annotated[PlexToken | None, AfterValidator(parse_plex_token)]


class DeviceStatus(StrEnum):
    ONLINE = "online"
    OFFLINE = "offline"
    PLAYING = "playing"
    PAUSED = "paused"


class DeviceStats(BaseModel):
    model_config = STORED

    play_count: NonNegativeInt = 0
    play_duration_ms: NonNegativeInt = 0
    status: DeviceStatus = DeviceStatus.OFFLINE
    last_seen: StoredTime | None = None


class QuirkOverrides(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="allow")

    ignore_premature_stopped: bool = True
    wait_for_can_play: bool = False
    detect_end_by_elapsed: bool = False
    subscription_timeout: int | None = None
    control_timeout: int | float | None = None
    _stored_key_order: tuple[str, ...] = PrivateAttr(default=())

    @model_validator(mode="wrap")
    @classmethod
    def _remember_stored_key_order(cls, raw: JsonValue, handler: ModelWrapValidatorHandler[Self]) -> Self:
        overrides = handler(raw)
        if isinstance(raw, dict):
            overrides._stored_key_order = tuple(raw)
        return overrides

    @model_serializer(mode="wrap")
    def _keep_stored_key_order(self, handler: SerializerFunctionWrapHandler) -> JsonObject:
        dumped: JsonObject = handler(self)
        stored_first = [key for key in self._stored_key_order if key in dumped]
        return {key: dumped[key] for key in [*stored_first, *(key for key in dumped if key not in stored_first)]}

    def unknown_keys(self) -> set[str]:
        return self.model_fields_set - type(self).model_fields.keys()

    def layered_over(self, base: Self) -> Self:
        return base.model_copy(update=self.model_dump(include=set(type(self).model_fields), exclude_unset=True))


class DeviceRecord(BaseModel):
    model_config = STORED

    token: StoredToken = None
    alias: Alias | None = None
    stats: DeviceStats = DeviceStats()
    quirks: QuirkOverrides = QuirkOverrides()


class Onboarding(BaseModel):
    model_config = STORED

    completed: bool = False
    completed_at: StoredTime | None = None
    steps: JsonObject = {}


class AudioSettings(BaseModel):
    model_config = STORED

    bitrate_kbps: AudioLimit = None
    sample_rate_hz: AudioLimit = None


class MetaRecord(BaseModel):
    model_config = STORED

    onboarding: Onboarding = Onboarding()
    audio_settings: AudioSettings = AudioSettings()


@dataclass(frozen=True)
class DataFileContents:
    devices: Mapping[DeviceId, DeviceRecord] = field(default_factory=dict[DeviceId, DeviceRecord])
    meta: MetaRecord = MetaRecord()

    def on_disk(self) -> JsonObject:
        on_disk: JsonObject = {
            uuid: record.model_dump(mode="json", exclude_unset=True) for uuid, record in self.devices.items()
        }
        meta = self.meta.model_dump(mode="json", exclude_unset=True)
        return {**on_disk, META_KEY: meta} if meta else on_disk


_device_record_adapter = TypeAdapter(DeviceRecord)
_meta_adapter = TypeAdapter(MetaRecord)


MAX_INVALID_VALUE_DROP_ROUNDS = 10


def _remove_value_at(root: JsonValue, path: tuple[str | int, ...]) -> bool:
    container = root
    for step in path[:-1]:
        if isinstance(container, dict) and isinstance(step, str) and step in container:
            container = container[step]
        elif isinstance(container, list) and isinstance(step, int) and 0 <= step < len(container):
            container = container[step]
        else:
            return False
    last = path[-1]
    if isinstance(container, dict) and isinstance(last, str) and last in container:
        del container[last]
        return True
    if isinstance(container, list) and isinstance(last, int) and 0 <= last < len(container):
        del container[last]
        return True
    return False


def _deepest_existing_path(root: JsonValue, path: tuple[str | int, ...]) -> tuple[str | int, ...]:
    container = root
    for depth, step in enumerate(path):
        if isinstance(container, dict) and isinstance(step, str) and step in container:
            container = container[step]
        elif isinstance(container, list) and isinstance(step, int) and 0 <= step < len(container):
            container = container[step]
        else:
            return path[:depth]
    return path


def _path_to_drop(issue: ErrorDetails) -> tuple[str | int, ...]:
    location = tuple(issue["loc"])
    missing_value_means_its_container_is_unusable = issue["type"] == "missing"
    return location[:-1] if missing_value_means_its_container_is_unusable else location


def _paths_to_drop(error: ValidationError, remaining: JsonValue) -> list[tuple[str | int, ...]]:
    return sorted({_deepest_existing_path(remaining, _path_to_drop(issue)) for issue in error.errors()}, reverse=True)


class StoredFileParser:
    def __init__(self, file_name: str) -> None:
        self._file_name = file_name
        self._dropped: list[str] = []

    def salvage[T](self, adapter: TypeAdapter[T], raw: JsonValue, *location: str) -> T | None:
        remaining = deepcopy(raw)
        for _ in range(MAX_INVALID_VALUE_DROP_ROUNDS):
            try:
                return adapter.validate_json(json.dumps(remaining))
            except ValidationError as error:
                paths = _paths_to_drop(error, remaining)
                if any(not path for path in paths) or not any(_remove_value_at(remaining, path) for path in paths):
                    break
                self._dropped.extend(".".join(str(step) for step in (*location, *path)) for path in paths)
        self._dropped.append(".".join(location) or self._file_name)
        return None

    def warn_about_dropped_values(self) -> None:
        if self._dropped:
            logger.warning("dropping invalid stored values of %s: %s", self._file_name, sorted(self._dropped))


def parse_data_file(raw: JsonObject, file_name: str) -> DataFileContents:
    parser = StoredFileParser(file_name)
    devices: dict[DeviceId, DeviceRecord] = {}
    for key, value in raw.items():
        record = None if key == META_KEY else parser.salvage(_device_record_adapter, value, key)
        if record is not None:
            devices[DeviceId(key)] = record
    contents = DataFileContents(
        devices=devices,
        meta=parser.salvage(_meta_adapter, raw.get(META_KEY, {}), META_KEY) or MetaRecord(),
    )
    parser.warn_about_dropped_values()
    return contents


class JSONDataStore:
    def __init__(self, settings_instance: Settings) -> None:
        self._settings = settings_instance

    def _mutate_meta(self, mutator: Callable[[MetaRecord], MetaRecord]) -> None:
        with data_file_lock:
            self._settings.save_meta(mutator(self._settings.load_meta()))

    def get_all_device_uuids(self) -> list[DeviceId]:
        return list(self._settings.load_data())

    def get_onboarding_state(self) -> Onboarding:
        return self._settings.load_meta().onboarding

    def update_onboarding_state(self, change: Callable[[Onboarding], Onboarding]) -> None:
        self._mutate_meta(lambda meta: meta.model_copy(update={"onboarding": change(meta.onboarding)}))

    def get_audio_settings(self) -> AudioSettings:
        from_environment = AudioSettings(
            bitrate_kbps=self._settings.audio_transcode_threshold_kbps,
            sample_rate_hz=self._settings.audio_transcode_max_sample_rate_hz,
        )
        return from_environment.model_copy(
            update=self._settings.load_meta().audio_settings.model_dump(exclude_unset=True)
        )

    def update_audio_settings(self, change: Callable[[AudioSettings], AudioSettings]) -> None:
        self._mutate_meta(lambda meta: meta.model_copy(update={"audio_settings": change(meta.audio_settings)}))
