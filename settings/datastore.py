# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025 plexdlnaplayer-enhanced contributors
#
# This file is part of plexdlnaplayer-enhanced, a fork of plexdlnaplayer.
# Original project: https://github.com/songchenwen/plexdlnaplayer
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from abc import ABC, abstractmethod
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime
import threading
from typing import TYPE_CHECKING, NotRequired, TypedDict

if TYPE_CHECKING:
    from settings import Settings

type JsonPrimitive = str | int | float | bool | None
type JsonValue = JsonPrimitive | list[JsonValue] | dict[str, JsonValue]
type JsonObject = dict[str, JsonValue]
type DataStoreMap = dict[str, JsonObject]

data_file_lock = threading.RLock()

TRANSCODE_THRESHOLD_KBPS_ABOVE_CD_QUALITY = 1500
SONOS_MAX_SAMPLE_RATE_HZ = 48000


class DeviceStatsDict(TypedDict):
    play_count: int
    play_duration_ms: int
    status: str
    last_seen: str | None
    current_session_ms: NotRequired[int]


class DeviceQuirksDict(TypedDict, total=False):
    ignore_premature_stopped: bool
    wait_for_can_play: bool
    subscription_timeout: int | None
    detect_end_by_elapsed: bool
    control_timeout: float | None


class DeviceRecordDict(TypedDict, total=False):
    token: str | None
    alias: str
    stats: DeviceStatsDict
    quirks: DeviceQuirksDict


class OnboardingStateDict(TypedDict):
    completed: bool
    completed_at: str | None
    steps: JsonObject


class AudioSettingsDict(TypedDict):
    bitrate_kbps: int | None
    sample_rate_hz: int | None


class DataStore(ABC):
    @abstractmethod
    def get_device_stats(self, uuid: str) -> DeviceStatsDict:
        ...

    @abstractmethod
    def save_device_stats(self, uuid: str, stats: DeviceStatsDict) -> None:
        ...

    @abstractmethod
    def increment_play_count(self, uuid: str) -> None:
        ...

    @abstractmethod
    def add_play_duration_ms(self, uuid: str, duration_ms: int) -> None:
        ...

    @abstractmethod
    def mark_device_status(self, uuid: str, status: str) -> None:
        ...

    @abstractmethod
    def get_token_for_uuid(self, uuid: str) -> str | None:
        ...

    @abstractmethod
    def set_token_for_uuid(self, uuid: str, token: str) -> None:
        ...

    @abstractmethod
    def get_dlna_name_alias(self, uuid: str) -> str | None:
        ...

    @abstractmethod
    def save_dlna_name_alias(self, uuid: str, name: str) -> None:
        ...

    @abstractmethod
    def get_all_device_uuids(self) -> list[str]:
        ...

    @abstractmethod
    def get_onboarding_state(self) -> OnboardingStateDict:
        ...

    @abstractmethod
    def set_onboarding_state(
        self,
        *,
        completed: bool | None = None,
        steps: JsonObject | None = None,
        completed_at: str | None = None,
    ) -> None:
        ...

    @abstractmethod
    def get_audio_settings(self) -> AudioSettingsDict:
        ...

    @abstractmethod
    def set_audio_settings(
        self,
        *,
        bitrate_kbps: int | None = None,
        sample_rate_hz: int | None = None,
    ) -> None:
        ...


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

    _META_KEY = "__meta__"

    def _load_data(self) -> DataStoreMap:
        return dict(self._settings.load_data())

    def _mutate_entry(self, uuid: str, mutator: Callable[[JsonObject], None]) -> None:
        with data_file_lock:
            data = self._load_data()
            raw_entry = data.get(uuid)
            entry: JsonObject = dict(raw_entry) if isinstance(raw_entry, dict) else {}
            mutator(entry)
            data[uuid] = entry
            self._settings.save_data(data)

    def _mutate_meta(self, mutator: Callable[[JsonObject], None]) -> None:
        with data_file_lock:
            data = self._load_data()
            raw_meta = data.get(self._META_KEY)
            meta: JsonObject = dict(raw_meta) if isinstance(raw_meta, dict) else {}
            mutator(meta)
            data[self._META_KEY] = meta
            self._settings.save_data(data)

    def get_device_stats(self, uuid: str) -> DeviceStatsDict:
        data = self._load_data()
        entry = data.get(uuid)
        raw_stats = entry.get("stats") if isinstance(entry, dict) else None
        stats_map = raw_stats if isinstance(raw_stats, dict) else {}
        play_count = stats_map.get("play_count", 0)
        play_duration_ms = stats_map.get("play_duration_ms", 0)
        status = stats_map.get("status", "offline")
        last_seen = stats_map.get("last_seen")
        return {
            "play_count": play_count if isinstance(play_count, int) else 0,
            "play_duration_ms": play_duration_ms if isinstance(play_duration_ms, int) else 0,
            "status": status if isinstance(status, str) else "offline",
            "last_seen": last_seen if isinstance(last_seen, str) else None,
        }

    def save_device_stats(self, uuid: str, stats: DeviceStatsDict) -> None:
        def mutator(entry: JsonObject) -> None:
            stats_obj: JsonObject = {
                "play_count": stats["play_count"],
                "play_duration_ms": stats["play_duration_ms"],
                "status": stats["status"],
                "last_seen": stats["last_seen"],
            }
            if "current_session_ms" in stats:
                stats_obj["current_session_ms"] = stats["current_session_ms"]
            entry["stats"] = stats_obj

        self._mutate_entry(uuid, mutator)

    @staticmethod
    def _stamp_last_seen(stats: DeviceStatsDict) -> None:
        stats["last_seen"] = datetime.now(UTC).isoformat()

    def increment_play_count(self, uuid: str) -> None:
        stats = self.get_device_stats(uuid)
        stats["play_count"] = stats["play_count"] + 1
        stats["status"] = "playing"
        self._stamp_last_seen(stats)
        self.save_device_stats(uuid, stats)

    def add_play_duration_ms(self, uuid: str, duration_ms: int) -> None:
        stats = self.get_device_stats(uuid)
        stats["play_duration_ms"] = stats["play_duration_ms"] + duration_ms
        self._stamp_last_seen(stats)
        self.save_device_stats(uuid, stats)

    def mark_device_status(self, uuid: str, status: str) -> None:
        stats = self.get_device_stats(uuid)
        stats["status"] = status
        self._stamp_last_seen(stats)
        self.save_device_stats(uuid, stats)

    def get_token_for_uuid(self, uuid: str) -> str | None:
        data = self._load_data()
        entry = data.get(uuid)
        token = entry.get("token") if isinstance(entry, dict) else None
        return token if isinstance(token, str) else None

    def set_token_for_uuid(self, uuid: str, token: str) -> None:
        def mutator(entry: JsonObject) -> None:
            entry["token"] = token

        self._mutate_entry(uuid, mutator)

    def get_dlna_name_alias(self, uuid: str) -> str | None:
        data = self._load_data()
        entry = data.get(uuid)
        alias = entry.get("alias") if isinstance(entry, dict) else None
        return alias if isinstance(alias, str) else None

    def save_dlna_name_alias(self, uuid: str, name: str) -> None:
        def mutator(entry: JsonObject) -> None:
            entry["alias"] = name

        self._mutate_entry(uuid, mutator)

    def get_all_device_uuids(self) -> list[str]:
        data = self._load_data()
        return [uuid for uuid in data.keys() if uuid != self._META_KEY]

    def get_onboarding_state(self) -> OnboardingStateDict:
        data = self._load_data()
        raw_meta = data.get(self._META_KEY)
        meta: JsonObject = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        onboarding: OnboardingStateDict = deepcopy(DEFAULT_ONBOARDING_STATE)
        stored_state = meta.get("onboarding")
        if isinstance(stored_state, dict):
            completed = stored_state.get("completed")
            if isinstance(completed, bool):
                onboarding["completed"] = completed
            completed_at = stored_state.get("completed_at")
            if isinstance(completed_at, str) or completed_at is None:
                onboarding["completed_at"] = completed_at
            steps = stored_state.get("steps")
            onboarding["steps"] = dict(steps) if isinstance(steps, dict) else {}
        return onboarding

    def set_onboarding_state(
        self,
        *,
        completed: bool | None = None,
        steps: JsonObject | None = None,
        completed_at: str | None = None,
    ) -> None:
        def mutator(meta: JsonObject) -> None:
            raw_onboarding = meta.get("onboarding")
            onboarding: JsonObject = dict(raw_onboarding) if isinstance(raw_onboarding, dict) else {}
            if completed is not None:
                onboarding["completed"] = completed
            if steps is not None:
                onboarding["steps"] = dict(steps)
            if completed_at is not None:
                onboarding["completed_at"] = completed_at
            meta["onboarding"] = onboarding

        self._mutate_meta(mutator)

    def get_audio_settings(self) -> AudioSettingsDict:
        data = self._load_data()
        raw_meta = data.get(self._META_KEY)
        meta: JsonObject = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        audio: AudioSettingsDict = deepcopy(DEFAULT_AUDIO_SETTINGS)
        stored = meta.get("audio_settings")
        if isinstance(stored, dict):
            if "bitrate_kbps" in stored:
                bitrate = stored["bitrate_kbps"]
                if isinstance(bitrate, int) or bitrate is None:
                    audio["bitrate_kbps"] = bitrate
            if "sample_rate_hz" in stored:
                sample_rate = stored["sample_rate_hz"]
                if isinstance(sample_rate, int) or sample_rate is None:
                    audio["sample_rate_hz"] = sample_rate
        return audio

    def set_audio_settings(
        self,
        *,
        bitrate_kbps: int | None = None,
        sample_rate_hz: int | None = None,
    ) -> None:
        def mutator(meta: JsonObject) -> None:
            raw_audio = meta.get("audio_settings")
            audio: JsonObject = dict(raw_audio) if isinstance(raw_audio, dict) else {}
            if bitrate_kbps is not None:
                audio["bitrate_kbps"] = bitrate_kbps if bitrate_kbps > 0 else None
            if sample_rate_hz is not None:
                audio["sample_rate_hz"] = sample_rate_hz if sample_rate_hz > 0 else None
            meta["audio_settings"] = audio

        self._mutate_meta(mutator)
