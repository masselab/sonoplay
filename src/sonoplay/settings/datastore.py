from abc import ABC, abstractmethod
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from enum import StrEnum
import logging
import threading
from typing import TYPE_CHECKING, Annotated, NotRequired, TypedDict

from pydantic import BeforeValidator, ConfigDict, Field, TypeAdapter, ValidationError, with_config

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
WRITTEN_BY_US = ConfigDict(strict=True)


class DeviceStatus(StrEnum):
    ONLINE = "online"
    OFFLINE = "offline"
    PLAYING = "playing"
    PAUSED = "paused"


@with_config(WRITTEN_BY_US)
class DeviceStatsDict(TypedDict):
    play_count: int
    play_duration_ms: int
    status: Annotated[DeviceStatus, Field(strict=False)]
    last_seen: str | None
    current_session_ms: NotRequired[int]


def fresh_device_stats() -> DeviceStatsDict:
    return {
        "play_count": 0,
        "play_duration_ms": 0,
        "status": DeviceStatus.OFFLINE,
        "last_seen": None,
    }


def _fill_stats_keys_missing_from_old_files(stored: JsonValue) -> JsonValue:
    if not isinstance(stored, dict):
        return stored
    defaults = fresh_device_stats()
    stats_from_old_file_with_defaults: JsonObject = {
        "play_count": defaults["play_count"],
        "play_duration_ms": defaults["play_duration_ms"],
        "status": defaults["status"],
        "last_seen": defaults["last_seen"],
    }
    stats_from_old_file_with_defaults.update(stored)
    return stats_from_old_file_with_defaults


@with_config(WRITTEN_BY_US)
class DeviceRecordDict(TypedDict, total=False):
    token: str | None
    alias: str
    stats: Annotated[DeviceStatsDict, BeforeValidator(_fill_stats_keys_missing_from_old_files)]
    quirks: JsonObject


@with_config(WRITTEN_BY_US)
class StoredOnboardingDict(TypedDict, total=False):
    completed: bool
    completed_at: str | None
    steps: JsonObject


@with_config(WRITTEN_BY_US)
class StoredAudioSettingsDict(TypedDict, total=False):
    bitrate_kbps: int | None
    sample_rate_hz: int | None


@with_config(WRITTEN_BY_US)
class MetaRecordDict(TypedDict, total=False):
    onboarding: StoredOnboardingDict
    audio_settings: StoredAudioSettingsDict


class OnboardingStateDict(TypedDict):
    completed: bool
    completed_at: str | None
    steps: JsonObject


class AudioSettingsDict(TypedDict):
    bitrate_kbps: int | None
    sample_rate_hz: int | None


@dataclass
class DataFileContents:
    devices: dict[str, DeviceRecordDict] = field(default_factory=dict)
    meta: MetaRecordDict = field(default_factory=MetaRecordDict)


_device_record_adapter = TypeAdapter(DeviceRecordDict)
_meta_record_adapter = TypeAdapter(MetaRecordDict)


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


def _paths_to_drop(error: ValidationError) -> list[tuple[str | int, ...]]:
    paths = []
    for issue in error.errors():
        location = tuple(issue["loc"])
        missing_value_means_its_container_is_unusable = issue["type"] == "missing"
        paths.append(location[:-1] if missing_value_means_its_container_is_unusable else location)
    return sorted(set(paths), reverse=True)


def validate_keeping_valid_fields[T](adapter: TypeAdapter[T], raw: JsonValue, entry_name: str) -> T | None:
    if not isinstance(raw, dict):
        logger.warning("dropping stored entry %s: expected a JSON object", entry_name)
        return None
    remaining: JsonValue = deepcopy(raw)
    dropped: list[str] = []
    for _ in range(MAX_INVALID_VALUE_DROP_ROUNDS):
        try:
            validated = adapter.validate_python(remaining)
        except ValidationError as error:
            paths = _paths_to_drop(error)
            if any(not path for path in paths) or not any(_remove_value_at(remaining, path) for path in paths):
                break
            dropped.extend(".".join(str(step) for step in path) for path in paths)
            continue
        if dropped:
            logger.warning("dropping invalid values %s of stored entry %s", sorted(dropped), entry_name)
        return validated
    logger.warning("dropping stored entry %s: invalid values %s", entry_name, sorted(dropped))
    return None


def parse_data_file(raw: JsonObject) -> DataFileContents:
    contents = DataFileContents()
    for key, value in raw.items():
        if key == META_KEY:
            meta = validate_keeping_valid_fields(_meta_record_adapter, value, key)
            if meta is not None:
                contents.meta = meta
            continue
        record = validate_keeping_valid_fields(_device_record_adapter, value, key)
        if record is not None:
            contents.devices[key] = record
    return contents


class DataStore(ABC):
    @abstractmethod
    def get_all_device_uuids(self) -> list[str]: ...

    @abstractmethod
    def get_onboarding_state(self) -> OnboardingStateDict: ...

    @abstractmethod
    def set_onboarding_state(
        self,
        *,
        completed: bool | None = None,
        steps: JsonObject | None = None,
        completed_at: str | None = None,
    ) -> None: ...

    @abstractmethod
    def get_audio_settings(self) -> AudioSettingsDict: ...

    @abstractmethod
    def set_audio_settings(
        self,
        *,
        bitrate_kbps: int | None = None,
        sample_rate_hz: int | None = None,
    ) -> None: ...


DEFAULT_AUDIO_SETTINGS: AudioSettingsDict = {
    "bitrate_kbps": TRANSCODE_THRESHOLD_KBPS_ABOVE_CD_QUALITY,
    "sample_rate_hz": SONOS_MAX_SAMPLE_RATE_HZ,
}

DEFAULT_ONBOARDING_STATE: OnboardingStateDict = {
    "completed": False,
    "completed_at": None,
    "steps": {},
}


class JSONDataStore(DataStore):
    def __init__(self, settings_instance: "Settings") -> None:
        self._settings = settings_instance

    def _mutate_meta(self, mutator: Callable[[MetaRecordDict], None]) -> None:
        with data_file_lock:
            meta = self._settings.load_meta()
            mutator(meta)
            self._settings.save_meta(meta)

    def get_all_device_uuids(self) -> list[str]:
        return list(self._settings.load_data())

    def get_onboarding_state(self) -> OnboardingStateDict:
        stored = self._settings.load_meta().get("onboarding", StoredOnboardingDict())
        return {
            "completed": stored.get("completed", DEFAULT_ONBOARDING_STATE["completed"]),
            "completed_at": stored.get("completed_at", DEFAULT_ONBOARDING_STATE["completed_at"]),
            "steps": dict(stored.get("steps", DEFAULT_ONBOARDING_STATE["steps"])),
        }

    def set_onboarding_state(
        self,
        *,
        completed: bool | None = None,
        steps: JsonObject | None = None,
        completed_at: str | None = None,
    ) -> None:
        def mutator(meta: MetaRecordDict) -> None:
            onboarding = meta.setdefault("onboarding", StoredOnboardingDict())
            if completed is not None:
                onboarding["completed"] = completed
            if steps is not None:
                onboarding["steps"] = dict(steps)
            if completed_at is not None:
                onboarding["completed_at"] = completed_at

        self._mutate_meta(mutator)

    def get_audio_settings(self) -> AudioSettingsDict:
        stored = self._settings.load_meta().get("audio_settings", StoredAudioSettingsDict())
        return {
            "bitrate_kbps": stored.get("bitrate_kbps", DEFAULT_AUDIO_SETTINGS["bitrate_kbps"]),
            "sample_rate_hz": stored.get("sample_rate_hz", DEFAULT_AUDIO_SETTINGS["sample_rate_hz"]),
        }

    def set_audio_settings(
        self,
        *,
        bitrate_kbps: int | None = None,
        sample_rate_hz: int | None = None,
    ) -> None:
        def mutator(meta: MetaRecordDict) -> None:
            audio = meta.setdefault("audio_settings", StoredAudioSettingsDict())
            if bitrate_kbps is not None:
                audio["bitrate_kbps"] = bitrate_kbps if bitrate_kbps > 0 else None
            if sample_rate_hz is not None:
                audio["sample_rate_hz"] = sample_rate_hz if sample_rate_hz > 0 else None

        self._mutate_meta(mutator)
