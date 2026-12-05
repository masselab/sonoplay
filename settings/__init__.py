# SPDX-License-Identifier: GPL-3.0-or-later
#
# Original work Copyright (C) 2021 songchenwen
# Modified work Copyright (C) 2025 plexdlnaplayer-enhanced contributors
#
# This file is part of plexdlnaplayer-enhanced, a fork of plexdlnaplayer.
# Original project: https://github.com/songchenwen/plexdlnaplayer
#
# Modifications from original:
#   - Added atomic JSON writes to prevent data corruption
#   - Added device statistics persistence (play count, duration)
#   - Added onboarding state management
#   - Added device status tracking (online/offline)
#   - Integrated DataStore abstraction layer
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
from typing import ClassVar, TextIO

from pydantic import PrivateAttr
from pydantic_settings import BaseSettings

from settings.datastore import (
    SONOS_MAX_SAMPLE_RATE_HZ,
    TRANSCODE_THRESHOLD_KBPS_ABOVE_CD_QUALITY,
    AudioSettingsDict,
    DataStoreMap,
    DeviceQuirksDict,
    DeviceRecordDict,
    DeviceStatsDict,
    JSONDataStore,
    JsonObject,
    JsonPrimitive,
    JsonValue,
    OnboardingStateDict,
    data_file_lock,
)

logger = logging.getLogger(__name__)

def _dump_json_to_disk[V: JsonValue](file: TextIO, data: Mapping[str, V]) -> None:
    json.dump(data, file, indent=4)
    file.flush()
    os.fsync(file.fileno())


def atomic_write_json[V: JsonValue](path: Path, data: Mapping[str, V]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    sibling_temp_path = path.with_suffix(path.suffix + ".tmp")

    try:
        with open(sibling_temp_path, mode="w") as f:
            _dump_json_to_disk(f, data)
        os.replace(sibling_temp_path, path)
    except PermissionError:
        logger.warning(
            "Cannot create temp file for atomic write in %s "
            "(permission denied). Falling back to direct write.",
            path.parent,
        )
        with open(path, mode="w") as f:
            _dump_json_to_disk(f, data)
    except Exception:
        if sibling_temp_path.exists():
            try:
                sibling_temp_path.unlink()
            except Exception as e:
                logger.debug("Expected cleanup error removing temp file: %s", e)
        raise


DEFAULT_STATS: DeviceStatsDict = {
    "play_count": 0,
    "play_duration_ms": 0,
    "status": "offline",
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
        alias = data.get(uuid, {}).get('alias', None)
        if alias is not None:
            return str(alias)
        if not settings.aliases:
            return name
        aliases = settings.aliases.split(",")
        for alias in aliases:
            k, v = alias.split(":")
            if k.strip() in [uuid.strip(), name.strip(), ip.strip()]:
                return v.strip()
        return name

    def save_dlna_name_alias(self, uuid: str, alias: str) -> None:
        with data_file_lock:
            data = self.load_data()
            info = data.get(uuid, {})
            info['alias'] = alias
            data[uuid] = info
            self.save_data(data)

    def load_data(self) -> DataStoreMap:
        with data_file_lock:
            cache: DataStoreMap | None = getattr(self, "_data_cache", None)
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
                    object.__setattr__(self, "_data_cache", loaded)
                    return loaded
            except Exception:
                fallback: DataStoreMap = {}
                object.__setattr__(self, "_data_cache", fallback)
                return fallback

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
            info['token'] = token
            d[uuid] = info
            self.save_data(d)

    def get_device_stats(self, uuid: str) -> DeviceStatsDict:
        data = self.load_data()
        info = data.get(uuid, {})
        raw_stats = info.get("stats")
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
            info['stats'] = merged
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
            play_count = stats.get('play_count', 0)
            stats['play_count'] = (play_count if isinstance(play_count, int) else 0) + 1
            stats['status'] = 'playing'
            stats['last_seen'] = datetime.now(UTC).isoformat()
        self._mutate_device_stats(uuid, mutator)

    def add_play_duration_ms(self, uuid: str, delta_ms: int) -> None:
        def mutator(stats: JsonObject) -> None:
            play_duration = stats.get('play_duration_ms', 0)
            stats['play_duration_ms'] = (play_duration if isinstance(play_duration, int) else 0) + max(0, delta_ms)
            stats['last_seen'] = datetime.now(UTC).isoformat()
        self._mutate_device_stats(uuid, mutator)

    def mark_device_status(self, uuid: str, status: str) -> None:
        self.update_device_stats(uuid, status=status, last_seen=datetime.now(UTC))


settings = Settings()
datastore = JSONDataStore(settings)
object.__setattr__(settings, "datastore", datastore)

__all__ = [
    "AudioSettingsDict",
    "DEFAULT_STATS",
    "DataStoreMap",
    "DeviceQuirksDict",
    "DeviceRecordDict",
    "DeviceStatsDict",
    "JSONDataStore",
    "JsonObject",
    "JsonPrimitive",
    "JsonValue",
    "OnboardingStateDict",
    "Settings",
    "atomic_write_json",
    "datastore",
    "settings",
]
